"""py/redact.py —— 把 URL 里像凭据的部分换成占位符。

guard 的日志与 adapters 的网络摘要在「给日志、给模型看」之前都要过这里。单独成模块
是因为 guard 不能 import adapters（adapters 顶层 import guard，反过来就是环）。
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import SplitResult, unquote, urlsplit, urlunsplit

# 查询串的两种合法分隔符：`&` 与 `;`（HTML 4 / RFC 1738）。切片时保留分隔符本身，
# 于是 `split` 的奇数位就是分隔符。片段额外把 `?` 当分隔符：片段里的 `?` 既可能是
# 「路由 + 查询」的分界，也可能是嵌套 URL 的查询起点，两种都要能继续往下判。
_QUERY_SEPARATOR = re.compile(r"([&;])")
_FRAGMENT_SEPARATOR = re.compile(r"([&;?])")
# 一段 `name=value`。名字允许空（`?=x` 是畸形但存在），值允许空（`?token=`）。
_QUERY_PAIR = re.compile(r"(?P<name>[^=]*)=(?P<value>.*)", re.DOTALL)
# 路径矩阵参数（Java 的 `;jsessionid=…`）不是查询串，但同样是会话凭据。
_PATH_PARAM = re.compile(r";([^;=?#/]+)=([^;?#/]*)")
# 任意 `scheme://authority` 里的 userinfo。它不只处理最外层：`?next=https://user:pass@...`
# 这种嵌套 URL 也必须摘掉。锚在 `://` 上，不会碰 `mailto:` 这类没有 `//` 的地址。
_URL_USERINFO = re.compile(r"(?i)([a-z][a-z0-9+.!-]*://)[^/\s?#]*@")
# 协议相对的嵌套 URL（`?next=//user:pass@host`）没有 scheme 可锚；只在分隔符之后认
# `//`，避免把路径里的 `//b@c` 当成 authority。
_PROTOCOL_RELATIVE_USERINFO = re.compile(r"(?i)(^|[=(&#])//[^/\s?#]*@")
# 没有 `//` 的 opaque URI：只处理 mailto/data/file 三种。`mailto:user@example.com` 是
# 地址本身，保留；`mailto:pass@proxy:8080` 的 host 带端口，按代理 userinfo 处理。
_OPAQUE_URI = re.compile(r"(?i)\b(mailto|data|file):([^\s]+)")
# 这些 scheme 的 ``@`` 属于地址本身（mailto/tel 之类），不是 user:pass@host 的 authority。
_NON_AUTHORITY_SCHEMES = frozenset({"mailto", "tel", "data", "javascript", "urn", "about", "blob"})
# C0 控制字符与 DEL 会伪造日志行或把一段 URL 截成两段；输出前一律剔除。
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

# 查询串里这些名字的参数装的是凭据而不是筛选条件。XHR 摘要与守卫日志都是要离开本进程的
# 文本——摘要进会话上下文、进第三方 provider，日志进宿主日志——而真实站点把 access
# token、会话 id、签名都放在查询串里。抓到一条就等于把凭据抄进载体，而读者既用不上它、
# 也拦不住它被复述出来。值的部分一律换成固定占位符：定位接口靠的是路径与参数名，不是那个
# token。
_SECRET_QUERY_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "client_secret",
        "csrf_token",
        "jsessionid",
        "phpsessid",
        "session_token",
        "sid",
        "x-api-key",
        "x-amz-credential",
        "x-amz-signature",
        "x-amz-security-token",
        "x-goog-signature",
        "private_key",
        "jwt",
        "auth",
        "auth_token",
        "authorization",
        "code",
        "credential",
        "id_token",
        "key",
        "password",
        "pwd",
        "refresh_token",
        "secret",
        "session",
        "sessionid",
        "session_id",
        "sig",
        "signature",
        "sign",
        "token",
    }
)
# 参数名判据的归一形态：去掉 `-` 与 `_` 再比对。浏览器端 JS 拼接口时最常写 `accessToken`
# / `clientSecret` / `idToken`（驼峰），而集合里记的是下划线形式 —— 只做 `strip().lower()`
# 时 `accessToken`.lower() 是 `accesstoken`，命中不了 `access_token`，凭据于是原样进摘要。
# 归一方向只有一个：两边都去掉 `-`/`_` 再比，集合与输入用同一套规则。
_SECRET_QUERY_KEYS_FLAT = frozenset(key.replace("-", "").replace("_", "") for key in _SECRET_QUERY_KEYS)


def _is_secret_query_key(name: str) -> bool:
    """判一个查询参数名是否装凭据；`_`/`-`/大小写/百分号编码都不敏感。

    参数名可能经过浏览器或中间层百分号编码：`access%5Ftoken` 与 `access_token` 是
    同一个名字。只对「判名」做一次解码，输出仍保留原写法；解码失败不抛，按原文判。

    :param name: 参数名（可能带空白、混合大小写或百分号编码）
    :returns: 命中凭据名单时为真
    """
    decoded = unquote(name).replace("+", "_")
    flat = decoded.strip().lower().replace("-", "").replace("_", "")
    return flat in _SECRET_QUERY_KEYS_FLAT


def _redacted_query(text: str, separator: re.Pattern[str] = _QUERY_SEPARATOR) -> str:
    """把一段查询串里像凭据的参数值换成占位符；没有命中时原样返回。

    与 :func:`redact_url_secrets` 同一套参数名判据，片段也复用它 —— OAuth2 隐式流程把
    令牌放在 ``#access_token=`` 里，那同样是「离开本进程就等于抄出去」的凭据。

    :param text: 查询串（或片段的查询部分）
    :param separator: 参数分隔符；普通查询用 `&`/`;`，片段额外允许 `?`
    :returns: 脱敏后的文本
    """
    if not text:
        return text
    changed = False
    pieces: list[str] = []
    # **不能只按 `&` 切**：`;` 在 HTML 4 与 RFC 1738 里也是合法的参数分隔符，真实站点至今仍在用
    # `?a=1;token=…`，而 Python 3.10 起 `parse_qsl` 不再把 `;` 当分隔符 —— 整串于是被读成一个
    # 名字 `a`、值 `1;token=abc`，参数名判据命中不了，凭据原样进日志。这里自己按 `&` 与 `;` 切、
    # 逐段判名，分隔符原样保留（重排或替换分隔符会让日志里的 URL 与真实请求对不上）。
    for position, token in enumerate(separator.split(text)):
        if position % 2 == 1 or not token:
            pieces.append(token)
            continue
        match = _QUERY_PAIR.fullmatch(token)
        name = match.group("name") if match is not None else token
        value = match.group("value") if match is not None else None
        if value is not None and _is_secret_query_key(name):
            pieces.append(f"{name}=<redacted>")
            changed = True
        else:
            pieces.append(token)
    if not changed:
        return text
    return "".join(pieces)


def _redacted_path(path: str) -> str:
    """把路径矩阵参数里的会话凭据换成占位符；普通路径段不动。

    Java 应用常把会话 id 写成 ``/path;jsessionid=…``，它不在查询串里，按查询参数名
    判的那条路盖不到。

    :param path: URL 的 path 段
    :returns: 脱敏后的 path
    """

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        return f";{name}=<redacted>" if _is_secret_query_key(name) else match.group(0)

    return _PATH_PARAM.sub(replace, path)


def _redacted_fragment(fragment: str) -> str:
    """把片段里像查询串的那一段脱敏；没有命中时原样返回。

    片段有三种藏令牌的写法：OAuth2 隐式流程把整个片段当查询串（``#access_token=…``），
    单页应用的路由则是先路径后查询（``#!/list?token=…``），以及 ``#access_token=…&next=``
    这种「第一个 `?` 出现在嵌套 URL 里」的形态。第三种不能只处理第一个 `?` 之后：那样
    会把 ``access_token=`` 整段原样留下。这里先判第一个 `?` 之前的 head，再判之后的 query。

    :param fragment: URL 的 fragment 段
    :returns: 脱敏后的 fragment
    """
    head, separator, query = fragment.partition("?")
    if "=" in head:
        head = _redacted_query(head, _FRAGMENT_SEPARATOR)
    if separator:
        return f"{head}?{_redacted_query(query, _FRAGMENT_SEPARATOR)}"
    return head


def _strip_authority_userinfo(text: str) -> str:
    """只摘 authority 段里的 userinfo，不碰路径里看起来像 `//user@` 的文本。

    ``urlsplit`` 抛 ``ValueError`` 时没有 ``parsed.netloc`` 可用，只能自己找 authority 的
    边界：`scheme://` 之后、第一个 `/`/`?`/`#`/空白之前。边界以外的 `//b@c` 是路径，
    不能按 userinfo 删掉。

    :param text: 解析失败的原始 URL 文本
    :returns: 已摘掉 authority userinfo 的文本
    """
    match = re.match(r"(?i)^([a-z][a-z0-9+.!-]*://)(.*)$", text)
    if match is not None:
        prefix, rest = match.groups()
        authority, slash, tail = _partition_authority(rest)
        return f"{prefix}{authority.rpartition('@')[2]}{slash}{tail}"
    if text.startswith("//"):
        authority, slash, tail = _partition_authority(text[2:])
        return f"//{authority.rpartition('@')[2]}{slash}{tail}"
    # 没有 scheme 的裸代理：只处理第一个 `/` 之前的 `user:pass@host`。
    authority, slash, tail = text.partition("/")
    if "@" in authority:
        return f"{authority.rpartition('@')[2]}{slash}{tail}"
    return text


def _partition_authority(rest: str) -> tuple[str, str, str]:
    """把 ``scheme://`` 之后的文本切成 authority、分隔符、剩余部分。

    :param rest: ``scheme://`` 之后的文本
    :returns: ``(authority, slash, tail)``；``slash`` 为空表示没有路径/查询/片段
    """
    end = len(rest)
    for marker in ("/", "?", "#", " "):
        index = rest.find(marker)
        if index != -1:
            end = min(end, index)
    return rest[:end], rest[end : end + 1], rest[end + 1 :]


def _redact_malformed(text: str) -> str:
    """对 ``urlsplit`` 解析失败的字符串做结构化兜底。

    不再用一条前缀正则去猜：先按 authority 边界摘 userinfo，再把 `?` 之后按 `&`/`;`
    逐段判名，最后把 `#` 之后按片段规则处理。这样既能覆盖全部名单键，也不会把
    普通名字（``keyword``/``author``）误伤，更不会改路径里的 ``//b@c``。

    :param text: 解析失败的原始 URL 文本
    :returns: 兜底脱敏后的文本
    """
    text = _strip_authority_userinfo(text)
    main, hash_separator, fragment = text.partition("#")
    base, query_separator, query = main.partition("?")
    base = _redacted_path(base)
    if query_separator:
        base = f"{base}?{_redacted_query(query)}"
    if hash_separator:
        base = f"{base}#{_redacted_fragment(fragment)}"
    return base


def _redact_opaque_userinfo(text: str) -> str:
    """遮掉 ``mailto``/``data``/``file`` 里像代理 userinfo 的那一段。

    ``mailto:user@example.com`` 是普通地址，保留；``mailto:pass@proxy:8080`` 的 host
    带端口，按 userinfo 处理；``mailto:user:pass@example.com`` 的 local 带冒号，也处理。
    ``data:`` 的正文可能包含逗号/分号与 `@`，这类内容不碰，避免把正文改坏。

    :param text: 原始 URL 或包含 URL 的文本
    :returns: 已遮掉 opaque userinfo 的文本
    """

    def replace(match: re.Match[str]) -> str:
        scheme, rest = match.group(1), match.group(2)
        if "," in rest or ";" in rest or "@" not in rest:
            return match.group(0)
        local, host = rest.rsplit("@", 1)
        if ":" in local or ":" in host or host.startswith("["):
            return f"{scheme}:<redacted>@{host}"
        return match.group(0)

    return _OPAQUE_URI.sub(replace, text)


def _urlsplit(raw: str) -> SplitResult:
    """调用 ``urlsplit``，随后清掉它的进程级缓存。

    CPython 3.14 的 ``urlsplit`` 带 ``lru_cache``；原始 URL 会作为 key 留在进程里。用户
    明确要求「调用后清缓存」，所以这里在 finally 里清，解析失败也清。3.9 没有这个属性，
    直接跳过。

    :param raw: 原始 URL
    :returns: ``urllib.parse.SplitResult``
    """
    try:
        return urlsplit(raw)
    finally:
        clear = getattr(urlsplit, "cache_clear", None)
        if clear is not None:
            clear()


def _restore_url_format(original: str, rendered: str) -> str:
    """把 ``urlunsplit`` 丢掉的格式信息补回来（scheme 大小写、空的 `?`/`#`）。

    ``urlsplit`` 会把 scheme 收成小写，``urlunsplit`` 也不会重建空查询/空片段的
    分隔符；脱敏后的日志应当仍能对回原始请求，不能因为遮凭据把 URL 的形状改掉。

    :param original: 原始 URL 文本
    :param rendered: ``urlunsplit`` 的结果
    :returns: 补回格式信息后的 URL 文本
    """
    original_scheme = re.match(r"(?i)^([a-z][a-z0-9+.!-]*)://", original)
    rendered_scheme = re.match(r"(?i)^([a-z][a-z0-9+.!-]*)://", rendered)
    if original_scheme is not None and rendered_scheme is not None:
        rendered = original_scheme.group(1) + rendered[rendered_scheme.end(1) :]
    main, hash_separator, fragment = original.partition("#")
    if "?" in main and main.partition("?")[2] == "":
        if "#" in rendered:
            head, tail = rendered.split("#", 1)
            rendered = f"{head}?#{tail}"
        else:
            rendered = f"{rendered}?"
    if hash_separator and fragment == "":
        rendered = f"{rendered}#"
    return rendered


def redact_url_secrets(raw: str) -> str:
    """把 URL 里像凭据的部分替换成占位符。

    三处各藏一类凭据：查询串与片段的查询部分按**参数名**判（真实站点把 access token、
    会话 id、签名放在那里），authority 里的 ``user:pass@`` 整段丢掉（代理与 Basic 认证
    的接口都爱这么写）。值的部分一律换成固定占位符：定位接口靠的是路径与参数名，不是
    那个 token。

    只按参数名判断、不看值 —— 值本身无法可靠判定（短 token 与普通 id 长得一样）。
    认不出来的参数原样保留：把 ``?page=2`` 也涂掉只会让摘要失去意义，而那不是凭据。

    :param raw: 原始 URL
    :returns: 已脱敏的 URL；解析不出时走结构化兜底，不再整串放行
    :raises TypeError: ``raw`` 不是字符串
    """
    if not isinstance(raw, str):
        raise TypeError("raw must be a string")
    # 先处理嵌套 URL 的 userinfo 与 opaque URI：这两类不依赖 urlsplit 成功，放在解析前。
    text = _URL_USERINFO.sub(r"\1", raw)
    text = _PROTOCOL_RELATIVE_USERINFO.sub(r"\1//", text)
    text = _redact_opaque_userinfo(text)
    try:
        parsed = _urlsplit(text)
    except ValueError:
        return _CONTROL_CHARS.sub("", _redact_malformed(text))

    # 没有 scheme 的 ``user:pass@host:8080`` 会被 urlsplit 读成 scheme='user'、
    # path='pass@host:8080'：netloc 为空，下面按 netloc 摘 userinfo 的那一步什么都不做，
    # 整条代理口令于是原样漏进日志（PROXY_URL 不可用那条日志正是这么来的）。这种形态的
    # authority 落在 path 的第一段上，按同一套规则摘掉；带端口的代理丢掉被误读的 scheme，
    # 没有端口的自定义 URI 保留 scheme，避免把 ``myapp:user@...`` 改成 ``example.com/...``。
    authority, slash, rest = parsed.path.partition("/")
    standalone_authority = (
        not parsed.netloc and "@" in authority and parsed.scheme.lower() not in _NON_AUTHORITY_SCHEMES
    )
    scheme = parsed.scheme
    if standalone_authority:
        host = authority.rpartition("@")[2]
        path = host + slash + rest
        if ":" in host or host.startswith("["):
            scheme = ""
        netloc = ""
    else:
        path = parsed.path
        # rpartition 取最后一段：IPv6 字面量与端口都留在主机名那一段，只把用户信息摘掉。
        netloc = parsed.netloc.rpartition("@")[2]
    path = _redacted_path(path)
    query = _redacted_query(parsed.query)
    fragment = _redacted_fragment(parsed.fragment)
    if (
        text == raw
        and path == parsed.path
        and netloc == parsed.netloc
        and query == parsed.query
        and fragment == parsed.fragment
    ):
        return _CONTROL_CHARS.sub("", raw)
    return _CONTROL_CHARS.sub("", _restore_url_format(text, urlunsplit((scheme, netloc, path, query, fragment))))


_URL_IN_TEXT = re.compile(r"(?i)\b(?:https?|wss?|ftp|file|mailto|data):[^\s\"'<>]+")
_URL_SCHEME = re.compile(r"(?i)^(?:[a-z][a-z0-9+.!-]*://|//|[/?#])")
# 日志文本里没有 scheme 的代理口令：只在 token 边界起认，避免把普通英文句子改坏。
_STANDALONE_USERINFO = re.compile(r"(?<![\w:/@.-])([^\s:/@]+:[^\s/@]+)@([^\s/?#]+)")
# 错误文案里可能只剩「?token=」「#access_token=」这一段：没有 scheme 可交给 URL 正则，
# 但参数名判据与完整 URL 是同一条，不能因为缺 scheme 就放行。
_TEXT_QUERY = re.compile(r"[?#][^\s\"'<>]*")


def redact_url_fields(value: Any) -> Any:
    """递归遮掉结构化数据里以 ``scheme://`` 开头的字符串。

    爬虫的 feed 行是目标站点给的对象，URL 可能藏在任意层级的字段里；只脱敏顶层
    ``url`` 会让嵌套的 ``href`` / ``link`` 原样进模型上下文。普通文本（例如商品名、
    邮箱）不动，避免把正文改坏。

    :param value: 任意 JSON 形状的数据
    :returns: 同形状的副本，URL 字符串已脱敏
    """
    if isinstance(value, str):
        return redact_url_secrets(value) if _URL_SCHEME.match(value) else value
    if isinstance(value, list):
        return [redact_url_fields(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_url_fields(item) for key, item in value.items()}
    return value


def redact_urls_in_text(text: str) -> str:
    """把任意错误文案/日志文本里的 URL 逐个脱敏。

    错误消息经常是「请求 https://… 失败」这种拼接文本，不能拿整串去 ``urlsplit``（它
    不是 URL）。这里挑出带 scheme 的 URL 片段交给 :func:`redact_url_secrets`；没有
    scheme 的 ``user:pass@host`` 代理口令另按 token 边界摘掉。

    :param text: 任意文本
    :returns: URL 片段已脱敏的文本
    """
    if not isinstance(text, str):
        return text
    text = _CONTROL_CHARS.sub("", text)
    text = _STANDALONE_USERINFO.sub(r"\2", text)
    text = _URL_IN_TEXT.sub(lambda match: redact_url_secrets(match.group(0)), text)
    return _TEXT_QUERY.sub(lambda match: redact_url_secrets(match.group(0)), text)
