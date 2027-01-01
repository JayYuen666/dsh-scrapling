"""py/adapters.py —— Scrapling 各引擎的薄封装。

只做三件事：把协议里的参数映射到 Scrapling 的调用、把 ``Response`` 归一成一份可
JSON 序列化的字典、把 Scrapling 的异常翻译成协议错误码。**不掺策略判断** —— URL 的
安全判定由 Host 侧与 guard.py 各做一遍，这里只负责「按调度好的方式把请求打出去」。

引擎对照（``scrapling/fetchers/``）::

    Fetcher             curl_cffi 静态抓取，只有 get/post/put/delete，没有 fetch()
    StealthyFetcher     patchright Chromium

Scrapling 0.5 删掉了纯 Playwright 后端（``DynamicFetcher``/``DynamicSession``），
浏览器抓取只剩上面那一套，所以本模块不再有「普通浏览器 / 反检测浏览器」两档。

两者的返回都是 ``Response``，而 ``Response`` 继承 ``Selector``，所以抓完可以直接
css/xpath。浏览器引擎是**一次性 session**：每次调用开进程、结束即关。会话复用
必须走 ``*Session`` 类（``scrapling.fetchers`` 导出），不能靠本模块复用。
"""

from __future__ import annotations

import codecs
import concurrent.futures
import contextlib
import contextvars
import json
import os
import queue
import re
import shutil
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple, TypeVar
from urllib.parse import urljoin, urlparse

import document
import extraction
import guard as guard  # 显式重导出：测试要替换 adapters.guard
import media as media  # 显式重导出：测试要替换 adapters.media
import search
from cancellation import RequestCancelled, current_token, raise_if_cancelled
from redact import redact_url_secrets as redact_url_secrets  # 显式重导出：测试要替换它

# Scrapling 缺失时不要让整个 sidecar 起不来：桥接层会把它报成能力缺失，
# 而不是让 Host 侧只看到一个「进程崩了」。
try:  # pragma: no cover —— 取决于运行环境是否装了 scrapling
    from scrapling.fetchers import Fetcher as Fetcher
    from scrapling.fetchers import StealthyFetcher as StealthyFetcher
except ImportError:  # pragma: no cover
    # 两个 ignore 各管一件事：misc 是「不能给类型赋值」，assignment 是「None 不是类」。
    Fetcher = StealthyFetcher = None  # type: ignore[misc,assignment]

# 真实的 Scrapling Fetcher 类（测试会把 adapters.Fetcher 换成替身）。只有它需要
# 由本包自己进入一个 FetcherSession，才能拿到可挂 RESOLVE 的 curl 会话对象。
_SCRAPLING_FETCHER = Fetcher
_SCRAPLING_FETCHER_GET = getattr(Fetcher, "get", None)

SCRAPLING_AVAILABLE = Fetcher is not None

# 支持的 Scrapling 地板。0.5.4 是登录态存取与广告拦截换实现的那一版：`save_state` /
# `load_state` 只收状态目录（`SCRAPLING_STATE_DIR`）下的裸文件名，广告拦截移到
# `playwright_blocker.inject`，JSON 层从 orjson 换成 msgspec。
MIN_SCRAPLING = (0, 5, 4)
MIN_SCRAPLING_TEXT = ".".join(str(part) for part in MIN_SCRAPLING)


def _scrapling_version() -> str:
    """读 Scrapling 版本号；读不到给空串，不让能力探测整体失败。"""
    try:
        import scrapling

        return str(scrapling.__version__)
    except Exception:  # noqa: BLE001
        return ""


SCRAPLING_VERSION = _scrapling_version()


def _version_tuple(text: str) -> tuple[int, int, int] | None:
    """取版本串的前三段；解析不出给 None（按不支持处理）。

    :param text: 形如 ``"0.5.4"`` 或 ``"0.5.4.dev1"`` 的版本串
    :returns: 前三段整数，或 None
    """
    match = re.match(r"\s*(\d+)\.(\d+)\.(\d+)", text)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _version_supported() -> bool:
    """当前装上的 Scrapling 是否达到地板。"""
    parsed = _version_tuple(SCRAPLING_VERSION)
    return parsed is not None and parsed >= MIN_SCRAPLING


DEFAULT_EXTRACTION = "markdown"
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_TIMEOUT_MS = 30_000
# Playwright 的 timeoutMs 是单个操作的等待上限；模型给一个天数级的数字没有意义，
# 只会让一次调用永久占住 worker。10 分钟是「慢页面 + 慢截图」的宽上限。
MAX_TIMEOUT_MS = 600_000
DEFAULT_MAX_CONTENT_CHARS = 200_000
# 一次读网络历史的条目数、单条正文与总正文三条上限。上游为每条响应体存下的是 1 MiB
# 量级，而这份摘要是给模型看的 —— 三条预算都由本包定，不由上游存了多少决定。
DEFAULT_NETWORK_ENTRIES = 50
NETWORK_MAX_ENTRIES = 200
NETWORK_MAX_BODY_CHARS = 20_000
NETWORK_MAX_TOTAL_BODY_CHARS = 120_000
DEFAULT_NETWORK_BODY_CHARS = NETWORK_MAX_BODY_CHARS
EXTRACTION_TYPES = ("markdown", "html", "text", "json")
# adaptive 指纹库的文件名。**相对路径**：bridge 由宿主以部署侧的 dataDir 为工作目录拉起
# （见 host.ts 的 sidecar env），相对路径正好把库落进 dataDir —— Scrapling 自己的默认值
# 是包目录内的绝对路径，那在只读的 site-packages 里写不了，也不是用户该找的地方。
ADAPTIVE_STORAGE_FILE = "elements_storage.db"

_T = TypeVar("_T")


class AdapterError(RuntimeError):
    """带机器可读错误码的抓取失败。"""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


def _require(engine: object) -> None:
    """引擎不可用或低于地板时给出可执行的提示，而不是抛一个只有 AttributeError 的错。"""
    if engine is None:
        # 带上解释器路径：装在哪份 Python 里是这条错误的全部信息量，而用户手上通常不止一份。
        raise AdapterError(
            "SCRAPLING_MISSING",
            f'Scrapling is not importable in {sys.executable}. Install it with: pip install "scrapling[rag]"',
        )
    if not _version_supported():
        # 旧版不是「装错了」而是「装旧了」：两者要分开说，否则用户会去重装同一版。
        raise AdapterError(
            "SCRAPLING_UNSUPPORTED",
            f"Scrapling {MIN_SCRAPLING_TEXT}+ is required, but {sys.executable} has "
            f"{SCRAPLING_VERSION or 'an unreadable version'}. Upgrade it with: "
            f'pip install "scrapling[rag]>={MIN_SCRAPLING_TEXT},<0.6"',
        )


def _positive_int(value: Any, field: str, default: int) -> int:
    """取一个正整数；类型不对就报错，而不是静默用默认值。"""
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise AdapterError("BAD_ARGS", f"{field} must be a positive integer")
    return value


def _non_negative_int(value: Any, field: str, default: int) -> int:
    """取一个非负整数；类型不对或为负就报错，而不是静默用默认值。

    ``retries`` 用它：上游静态 Fetcher 把 0 和 None 都按「请求一次、不重试」处理
    （``max(1, retries or 1)``），本包不应比上游更严。调用方需要上游正整数约束时
    自行夹紧（例如浏览器会话的 ``RetriesCount``）。
    """
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise AdapterError("BAD_ARGS", f"{field} must be a non-negative integer")
    return value


def _bounded_int(value: Any, field: str, default: int, maximum: int) -> int:
    """取一个 ``1..maximum`` 的整数。

    上限不是本包随口定的：上游把浏览器会话的 ``PagesCount`` 写成 ``Annotated[int,
    Meta(ge=1, le=50)]``，越界值不在 Scrapling 里被拒，而是在它的 msgspec 校验层炸成
    ``TypeError``，再由本包归成一次抓取失败。这里先判，是为了把「旋钮拧过了」说成一句
    参数错误。
    """
    number = _positive_int(value, field, default)
    if number > maximum:
        raise AdapterError("BAD_ARGS", f"{field} must be between 1 and {maximum}")
    return number


def _positive_number(value: Any, field: str, default: float) -> float:
    """取一个正数。"""
    if value is None:
        return default
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        raise AdapterError("BAD_ARGS", f"{field} must be a positive number")
    return float(value)


def _string_map(value: Any, field: str) -> dict[str, str] | None:
    """把一个对象参数字典压成 ``dict[str, str]``；不是对象则报错。

    key/value 里出现 CR/LF/NUL 时直接拒绝：HTTP 头注入不需要完整的头名校验就能成立，
    而 cookies 与 headers 共用这一层，先把控制字符挡在所有落点之前。
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise AdapterError("BAD_ARGS", f"{field} must be an object or null")
    mapped: dict[str, str] = {}
    for key, item in value.items():
        name = str(key)
        text = str(item)
        for part in (name, text):
            if "\r" in part or "\n" in part or "\x00" in part:
                raise AdapterError("BAD_ARGS", f"{field} contains a control character")
        mapped[name] = text
    return mapped


def _cookie_map(value: Any, field: str) -> dict[str, str] | None:
    """Cookie 名值表：值里的 ``;`` / ``,`` 会拼出调用方没声明的额外 Cookie。

    ``_string_map`` 只挡控制字符；Cookie 请求头用 ``; `` 分隔键值对，名字或值里出现
    分号就能注入另一条 Cookie（例如 ``session=abc; admin=1``），逗号在部分解析器里
    同义。``=`` 是值的一部分（base64/JSON 常见），不在这里拒。
    """
    cookies = _string_map(value, field)
    if cookies is None:
        return None
    for name, text in cookies.items():
        if any(separator in part for part in (name, text) for separator in (";", ",")):
            raise AdapterError("BAD_ARGS", f"{field} contains a cookie separator")
    return cookies


# RFC 9110 的 field-name 是 token；这里按最保守的 ASCII token 校验。非 ASCII 头名在
# curl 里会被按字节送出去，服务端与中间件对它的解释并不一致，不能当成「用户自己的事」。
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
# 头值里除 HTAB 之外的 C0 控制字符都会被拒绝；CR/LF 是请求夹带的核心，其余是协议噪声。
_HEADER_VALUE_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
# 这些头由传输层自己生成，或能改变请求边界/路由。让模型直接写它们，等于把 Host
# 覆盖、请求走私与代理凭据注入的入口重新打开；需要鉴权请用 Authorization/Bearer。
_FORBIDDEN_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "cookie",
        "expect",
        "host",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


def _url_blocked_error(url: str, reason: str) -> AdapterError:
    """构造一条已脱敏的 URL_BLOCKED。

    URL 里的 userinfo 与查询串 token 属于凭据面：错误信息会原样回给模型与工具卡，
    任何一条都不能把 ``user:pass@`` 或 ``?token=`` 带出去。``redact_url_secrets``
    是 guard 与网络摘要已经在用的同一份实现，这里不再写第二套规则。
    """
    return AdapterError("URL_BLOCKED", f"{redact_url_secrets(url)}: {reason}")


def _header_map(value: Any, field: str) -> dict[str, str] | None:
    """取一份可安全交给 HTTP 客户端的头表。

    这是不可信输入的白名单闸门：头名必须是 token、头值不得含控制字符、传输层头与
    Host 一律拒绝。它同时服务一次性抓取、会话抓取、document 与 download —— 四个入口
    共用一份判据，避免「一个入口修了、另一个入口还开着」。
    """
    headers = _string_map(value, field)
    if headers is None:
        return None
    for name, text in headers.items():
        if _HEADER_NAME.fullmatch(name) is None:
            raise AdapterError("BAD_ARGS", f"{field} contains an invalid header name: {name!r}")
        if name.lower() in _FORBIDDEN_HEADERS:
            raise AdapterError("BAD_ARGS", f"{field} must not set the {name!r} header")
        if _HEADER_VALUE_CONTROL.search(text) is not None:
            raise AdapterError("BAD_ARGS", f"{field} contains a control character in {name!r}")
    return headers


def clip(text: str, limit: int) -> tuple[str, bool]:
    """按字符数截断，返回 (文本, 是否被截断)。

    截在代理对中间会产生孤立高代理，进会话日志后会让后续 Messages 请求整体失败，
    所以末尾的孤立高代理要丢掉。
    """
    if len(text) <= limit:
        return text, False
    cut = text[:limit]
    if 0xD800 <= ord(cut[-1]) <= 0xDBFF:
        cut = cut[:-1]
    return cut, True


def _jsonable(value: Any) -> Any:
    """把 Scrapling 返回的对象归一成可 JSON 序列化的结构。"""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return str(value)


# 查询串与 authority 的凭据脱敏在 py/redact.py：guard 的日志与网络摘要共用同一份。

_SENSITIVE_HEADERS = frozenset(
    {
        "set-cookie",
        "cookie",
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "x-auth-token",
        "x-access-token",
        "x-session-id",
        "x-session-token",
        "x-csrf-token",
        "x-xsrf-token",
        "x-amz-security-token",
        "x-goog-api-key",
    }
)


def _safe_headers(headers: Any) -> dict[str, str]:
    """只回非凭据响应头；cookie 与鉴权头一律不出口。"""
    if not isinstance(headers, dict):
        return {}
    return {str(key): str(value) for key, value in headers.items() if str(key).lower() not in _SENSITIVE_HEADERS}


def _network_summary_with_count(
    network: Any,  # 上游的 NetworkRecorder
    *,
    query: _NetworkQuery,
) -> tuple[list[dict[str, Any]], int]:
    """把会话网络历史压成给模型看的条目，并独立报告过滤后的记录数。

    只取 XHR/fetch 与 HTTP 错误（``include_static=False``）：这条路径的用途是「页面数据来自
    接口而不是 DOM 时，找到那个接口」，静态资源只会把列表淹掉。

    ``count`` 在 ``networkLimit`` 与逐条投影之前计算：上游 ``NetworkRecorder.search`` 的
    ``limit=None`` 返回全部过滤结果，因此单条投影失败也不会把总数一起减掉。

    正文只在显式要求时回传，并按 ``max_body_chars`` 逐条截断；所有条目的正文字符总数另受
    ``NETWORK_MAX_TOTAL_BODY_CHARS`` 约束。上游为每条响应体设了 1 MiB、会话总量 20 MiB 的
    硬上限，那几十倍于模型预算的量级不该由「上游记了什么」决定「模型看见什么」。没存下正文时
    上游会在 ``meta['body_note']`` 里写原因，一并带出去，这样「这条接口没正文」与「这个接口
    本来就空」不是同一件事。

    URL 里的凭据型查询参数在这一层就脱敏：这份摘要是给模型看的，而模型用不上一个
    access token 却会把整条 URL 原样复述出去。
    """
    summary: list[dict[str, Any]] = []
    total_body_chars = 0
    try:
        if query.request_id is not None:
            record = network.get(query.request_id)
            records = [] if record is None else [record]
        else:
            records = network.search(
                url_pattern=query.pattern,
                method=query.method,
                resource_type=query.resource_type,
                status=query.status,
                after_id=query.after_id,
                limit=None,
                include_static=query.include_static,
            )
    except Exception:  # noqa: BLE001 —— 记录器未启用或上游改了口径：当成「没有历史」
        return summary, 0
    count = len(records)
    for item in records[: query.limit]:
        try:
            meta = item.meta if isinstance(item.meta, dict) else {}
            body = item.body
            entry: dict[str, Any] = {
                "id": int(meta.get("network_id") or 0),
                "url": redact_url_secrets(str(item.url)),
                "status": item.status,
                "bytes": len(body) if body else 0,
                # 上游把方法记在 Response.method 上；从 meta / request_headers 读会退化成 GET，
                # POST 的 XHR 在摘要里一律显示成 GET。
                "method": str(getattr(item, "method", "GET")),
                "resourceType": str(meta.get("resource_type") or ""),
            }
            if query.include_headers:
                entry["headers"] = _safe_headers(getattr(item, "headers", {}))
            if not body:
                note = meta.get("body_note")
                if isinstance(note, str) and note:
                    entry["bodyNote"] = note
            elif query.include_body:
                text = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)
                remaining = NETWORK_MAX_TOTAL_BODY_CHARS - total_body_chars
                if remaining == 0:
                    entry["body"] = ""
                    entry["bodyTruncated"] = True
                else:
                    clipped, truncated = clip(text, min(query.body_chars, remaining))
                    entry["body"] = clipped
                    total_body_chars += len(clipped)
                    if truncated:
                        entry["bodyTruncated"] = True
            summary.append(entry)
        # 单条摘要失败不该拖垮整次读取；继续处理下一条。
        except Exception:  # noqa: BLE001, S112  # nosec B112
            continue
    return summary, count


def _network_summary(
    network: Any,  # 上游的 NetworkRecorder
    *,
    query: _NetworkQuery,
) -> list[dict[str, Any]]:
    """只返回投影后的条目；一次性 capture 不需要过滤后的总数。"""
    return _network_summary_with_count(network, query=query)[0]


def _extraction(args: dict[str, Any]) -> tuple[str, str | None, bool, int]:
    """抽出四个抽取相关参数并校验。

    :param args: 协议参数
    :returns: (extraction_type, css_selector, main_content_only, max_content_chars)
    """
    extraction_type = str(args.get("extractionType", DEFAULT_EXTRACTION))
    if extraction_type not in EXTRACTION_TYPES:
        raise AdapterError("BAD_ARGS", f"unknown extractionType: {extraction_type}")
    css_selector = args.get("cssSelector")
    if css_selector is not None and not isinstance(css_selector, str):
        raise AdapterError("BAD_ARGS", "cssSelector must be a string or null")
    return (
        extraction_type,
        css_selector,
        bool(args.get("mainContentOnly", True)),
        _positive_int(args.get("maxContentChars"), "maxContentChars", DEFAULT_MAX_CONTENT_CHARS),
    )


_HIDDEN_ATTRIBUTE_WARNED = threading.Event()


def _drop_hidden_elements(page: Any) -> Any:
    """去掉 HTML 里明确声明为不可见的节点。

    上游 0.5.4 的 ``_HIDDEN_XPATH`` 只选 ``[@style]``、``aria-hidden``、
    ``slot[hidden]`` 和 ``template``；它**不选** ``[hidden]`` 属性，也不选
    ``input[type=hidden]``。这两个是标准 HTML 的隐藏方式，未过滤时 ``<div hidden>`` 的正文
    会原样进入 markdown/html/text。这里在已经 sanitize 过的副本上补这一刀。

    class 对应的 CSS 隐藏不在本函数的判定范围：它需要解析样式表或计算样式，只靠 DOM
    属性无法可靠判断；上游的 inline style 分支仍由 ``_sanitize_for_ai`` 处理。

    :param page: 已清洗的页面树
    :returns: 同一个页面树（``_root`` 已就地删掉隐藏节点）
    """
    root = getattr(page, "_root", None)
    if root is None or not hasattr(root, "iter"):
        if not _HIDDEN_ATTRIBUTE_WARNED.is_set():
            _HIDDEN_ATTRIBUTE_WARNED.set()
            print(
                "[adapters] page._root has no iter(); [hidden] elements were not stripped",
                file=sys.stderr,
                flush=True,
            )
        return page
    # 逆序遍历：先删深层节点，再删外层节点。反过来时，外层 drop_tree() 会把内层从
    # 文档里摘掉，后面的内层再 drop_tree() 就在操作一棵已脱离的子树。
    for element in reversed(list(root.iter())):
        # lxml 的 attrib 是 _Attrib，不是 dict 子类 —— 这里只能鸭子类型判断。
        attrib = getattr(element, "attrib", None)
        if attrib is None or not hasattr(attrib, "get"):
            continue
        tag = str(getattr(element, "tag", "") or "").lower()
        hidden_attribute = attrib.get("hidden") is not None
        hidden_input = tag == "input" and str(attrib.get("type") or "").strip().lower() == "hidden"
        if not (hidden_attribute or hidden_input):
            continue
        if element is root:
            # 根节点（例如 <html hidden>）不能被 drop_tree()，否则页面树本身没了；
            # 清空它的内容与属性，效果同样是「这一页不可见」。
            element.clear()
        else:
            element.drop_tree()
    return page


def _has_hidden_ancestor(page: Any) -> bool:
    """页面树的祖先链上是否有 ``[hidden]``。

    ``main_content_only=True`` 会先选中 ``<body>``；若隐藏的是 ``<html hidden>``，它不在
    body 子树里，``_drop_hidden_elements`` 看不到。浏览器对整页隐藏的判定必须沿祖先链查，
    否则默认路径仍会把 body 正文送进模型上下文。

    :param page: 页面树（通常是 body Selector）
    :returns: 祖先链上存在 hidden 属性时为真
    """
    root = getattr(page, "_root", None)
    parent = getattr(root, "getparent", None)
    while parent is not None:
        ancestor = parent()
        if ancestor is None:
            break
        if ancestor.get("hidden") is not None:
            return True
        parent = getattr(ancestor, "getparent", None)
    return False


def _sanitized_page(response: Any, *, main_content_only: bool) -> Any:
    """按 ``Response.markdown()`` 的口径拿到清洗过的树。

    markdown 那条路径走的是 ``Convertor._sanitize_for_ai(Convertor._strip_noise_tags(page))``，
    与 ``main_content_only`` 无关、无条件执行。直接取 ``response.html_content`` /
    ``get_all_text`` 就绕开了它，于是 script、display:none、aria-hidden、template、
    noscript 的内容会原样进模型上下文。这里对齐 markdown 的口径，顺带让 main_content_only
    对三条路径含义一致，并补上 Scrapling ``_HIDDEN_XPATH`` 漏掉的 ``[hidden]`` /
    ``input[type=hidden]``。
    """
    from scrapling.core.shell import Convertor

    page = (response.css("body").first or response) if main_content_only else response
    hidden_ancestor = _has_hidden_ancestor(page)
    sanitized = Convertor._sanitize_for_ai(Convertor._strip_noise_tags(page))
    if hidden_ancestor:
        sanitized._root.clear()
    return _drop_hidden_elements(sanitized)


def _markdown_page(response: Any, *, css_selector: str | None, main_content_only: bool) -> str:
    """按 ``Response.markdown()`` 的转换口径输出，但先跑本仓的 ``_sanitized_page``。

    不能直接调 ``response.markdown()``：它内部的 ``_sanitize_for_ai`` 只认
    ``_HIDDEN_XPATH``，不认 ``[hidden]`` / ``input[type=hidden]``。这里复用
    ``_sanitized_page`` 的 strip + sanitize + hidden 过滤，再按上游 ``Response.markdown``
    的三段式收尾（body 选择、CSS 收窄、``"\\n\\n".join`` 转换）。
    """
    from scrapling.core.shell import Convertor

    page = _sanitized_page(response, main_content_only=main_content_only)
    pages = [page] if not css_selector else page.css(css_selector)
    return "\n\n".join(Convertor._convert_to_markdown(element.html_content) for element in pages)


_ACTIVE_CONTENT_WARNED = threading.Event()


def _strip_active_content(page: Any) -> None:
    """去掉元素上的可执行残留，让清洗后的 HTML 真的只剩内容。

    ``_strip_noise_tags`` / ``_sanitize_for_ai`` 只处理元素与文本，**不碰属性**。实测
    清洗后 ``onclick`` 照样在，``<meta http-equiv=refresh>`` 与 ``srcdoc`` 也照样在 ——
    那些是事件处理器与跳转指令，直接把内网地址带进模型上下文。html 那条路径还回传
    完整标签，所以得在这里补一刀；text 路径取的是文本，不受属性影响。

    拿不到可迭的 ``_root`` 时不能静默放行：那意味着上游的树形态变了，本函数从「补一刀」
    退化成「什么都不做」。每个进程只报一次，避免逐条抽取刷屏。
    """
    root = getattr(page, "_root", None)
    if root is None or not hasattr(root, "iter"):
        if not _ACTIVE_CONTENT_WARNED.is_set():
            _ACTIVE_CONTENT_WARNED.set()
            print(
                "[adapters] page._root has no iter(); active-content attributes were not stripped",
                file=sys.stderr,
                flush=True,
            )
        return
    for element in list(root.iter()):
        tag = str(getattr(element, "tag", "") or "").lower()
        # lxml 的 attrib 是 _Attrib，不是 dict 子类 —— 这里只能鸭子类型判断。
        attrib = getattr(element, "attrib", None)
        if attrib is None or not hasattr(attrib, "keys"):
            continue
        # meta refresh 能把浏览器导航到内网地址；base 的 href 指挥相对地址怎么解析、
        # 同样只影响解析而不贡献内容，两者都整段清掉属性。meta 只清带了 http-equiv 的
        # （charset 声明无害且有用），base 不看属性名 —— <base href> 没有 http-equiv，
        # 按属性名判它就永远清不到。
        if tag == "base" or (tag == "meta" and "http-equiv" in attrib):
            attrib.clear()
            continue
        for name in [
            key
            for key in list(attrib.keys())
            if key.lower().startswith("on") or key.lower() in ("srcdoc", "formaction")
        ]:
            del attrib[name]


# Markdown 里的一行内嵌 data URI 图片：![alt](data:...)。base64 的字母表是 A-Za-z0-9+/=
# （百分号编码形式则多出 %），两者都不含右括号，所以这个非贪婪匹配不会提前截断。
_MD_DATA_IMAGE = re.compile(r"!\[([^\]]*)\]\(\s*data:[^)]*\)", re.IGNORECASE)
# HTML 路径：<img src="data:..."> 与 <source srcset="data:...">。
_HTML_DATA_ATTR = re.compile(r"""(data:image/[^"'\s>]+)""", re.IGNORECASE)
# JSON 字符串值里的裸 data URI：没有 Markdown 的 ![](...) 外壳，按属性正则之外的字符集收口。
_BARE_DATA_IMAGE = re.compile(r"""data:image/[^\s"'<>\\]+""", re.IGNORECASE)
# 代码围栏的分隔行。围栏**内部**的 data URI 必须原样保留 —— 那可能是教程里教的示例代码，
# 剥掉它等于把文档本身改了。
_FENCE = re.compile(r"\A\s*(?:```|~~~)")


def drop_data_uris(text: str, *, html: bool = False) -> str:
    """把内嵌的 data: URI 图片换成占位，代码围栏内原样保留。

    为什么值得做：这类图片对模型是**纯 token 噪音**。一段 base64 SVG 编码进上下文要按字符
    计费，而模型从里面读不出任何图形信息。不含内联图的页面逐字节不变；含内联的页面省掉的量
    取决于内联图有多少 —— 站点要么一个都不内联，要么就是一整面 logo 墙，中间态很少。

    为什么在文本层做而不是 DOM 层：markdown / html / text 三条路径的转换器各不相同
    （``Response.markdown`` 内部自己复制一棵树），改原树不保证影响 markdown 那条；而文本
    出口只有一个。代价是要自己避开代码围栏，用一个逐行的开关处理即可。

    保留 alt 文本：那是图片**唯一**携带的可读信息，剥成空等于连作者写的说明一起丢了。

    ``html=True`` 走属性形态那条规则，**只**对 html 路径用：对 markdown 文本无差别地跑它，
    会把代码围栏里 ``![x](data:image/png;base64,QQ==)`` 吃到右括号为止、把地址缩成
    ``data:…`` —— 围栏保护就此失效，而围栏里恰恰是最该原样保留的内容。

    :param text: 三条路径之一产出的正文
    :param html: 正文是不是 html 形态
    :returns: 剥掉内嵌图片后的正文
    """
    if html:
        # html 路径没有「围栏」概念，代码示例会以 <pre><code> 的形态出现；那种情况同样不该
        # 动，但 html 文本里判断「在不在代码块里」要解析标签，得不偿失 —— html 路径本身就
        # 是给「要看原始结构」用的，这条路径上少一层保护是可接受的取舍。
        return _HTML_DATA_ATTR.sub("data:…", text)
    out: list[str] = []
    in_fence = False
    for line in text.split("\n"):
        if _FENCE.match(line):
            in_fence = not in_fence
            out.append(line)
        elif in_fence:
            out.append(line)
        else:
            out.append(_MD_DATA_IMAGE.sub(lambda m: f"[{m.group(1)}]", line))
    return "\n".join(out)


def _drop_json_data_uris(value: Any) -> Any:
    """递归清掉 JSON 值里的内嵌图片 data URI，保留代码围栏内文本。

    JSON 响应常把整段 Markdown 或原始 data URI 放在字符串字段里；只在序列化后的整段文本
    上跑 Markdown 规则会漏掉 ``{"image":"data:image/png;base64,..."}`` 这种裸字符串，而
    先解析再逐字段处理既能覆盖两种形态，也不会把 JSON 结构当成正文改写。
    """
    if isinstance(value, str):
        out: list[str] = []
        in_fence = False
        for line in value.split("\n"):
            if _FENCE.match(line):
                in_fence = not in_fence
                out.append(line)
            elif in_fence:
                out.append(line)
            else:
                cleaned = _MD_DATA_IMAGE.sub(lambda m: f"[{m.group(1)}]", line)
                out.append(_BARE_DATA_IMAGE.sub("data:…", cleaned))
        return "\n".join(out)
    if isinstance(value, list):
        return [_drop_json_data_uris(item) for item in value]
    if isinstance(value, dict):
        return {key: _drop_json_data_uris(item) for key, item in value.items()}
    return value


def _scoped_pages(page: Any, css_selector: str | None) -> list[Any]:  # 同上
    """按 ``css_selector`` 把清洗过的树收窄成若干棵子树；没给选择器就是整棵。

    口径与 Scrapling 自家 ``Convertor._extract_content`` 一致：命中 0 个元素就是空表，
    三条提取路径都据此产出空正文 —— **不回退成整页**。此前只有 markdown 那条路径
    （``Response.markdown``）吃选择器，html/text 拿到它却悄悄忽略、返回整页，模型无从
    发现自己要的东西没被收窄。

    :param page: 已清洗的页面树
    :param css_selector: 收窄用的 CSS 选择器；None 或空串表示不收窄
    :returns: 待提取的元素列表
    """
    if not css_selector:
        return [page]
    return list(page.css(css_selector))


def _header_value(headers: Any, name: str) -> str:
    """按大小写不敏感读一个响应头；缺失给空串。"""
    if not isinstance(headers, dict):
        return ""
    wanted = name.lower()
    for key, value in headers.items():
        if str(key).lower() == wanted:
            return str(value)
    return ""


def _response_metadata(response: Any, redirects: int) -> dict[str, Any]:
    """只收安全子集：不返回 cookie、set-cookie 或任何鉴权头。"""
    headers = getattr(response, "headers", {}) or {}
    request = getattr(response, "request", None)
    method = getattr(response, "method", None)
    if not method:
        method = getattr(request, "method", None) or "GET"
    return {
        "contentType": _header_value(headers, "content-type"),
        "encoding": str(getattr(response, "encoding", "") or ""),
        "reason": str(getattr(response, "reason", "") or ""),
        "redirects": redirects,
        "method": str(method),
    }


def _protocol_text(content: Any, extraction_type: str) -> str:
    """把提取结果转成协议文本；None 不能悄悄变成字符串 ``"None"``。

    ``Response.markdown`` 的签名承诺 ``str``，但插件跨 Scrapling 版本运行，上游返回
    ``None`` 时直接 ``str(None)`` 会把四个字节的假正文送进模型上下文。这里显式判失败，
    让调用方拿到可归因的 ``EXTRACTION_FAILED``，而不是一条看起来正常的空/假结果。

    :param content: 提取结果
    :param extraction_type: 用于错误文案的提取类型
    :returns: 协议文本
    :raises AdapterError: 提取结果为 None
    """
    if content is None:
        raise AdapterError("EXTRACTION_FAILED", f"{extraction_type} extraction returned None")
    return str(content)


def to_payload(
    response: Any,
    *,
    extraction_type: str,
    css_selector: str | None,
    main_content_only: bool,
    max_content_chars: int,
    strip_inline_images: bool = True,
    include_metadata: bool = False,
) -> dict[str, Any]:
    """把 Scrapling 的 ``Response`` 归一成协议载荷。

    反注入清洗对三条提取路径都无条件发生（``Convertor._strip_noise_tags`` +
    ``_sanitize_for_ai``，以及本仓补的 ``[hidden]`` / ``input[type=hidden]`` 过滤）
    —— 这里**不提供关闭它的开关**。官方 MCP server 在 ``main_content_only=False`` 时
    会绕过清洗，本插件不重复这个错。

    ``json`` 是数据而不是正文：直接解析并序列化，不过 markdown 反注入清洗；但序列化后的
    文本照旧剥 data URI（内联图片对模型不可读，还会白吃 ``maxContentChars`` 的额度）并受
    同一个 ``maxContentChars`` 封顶——与 html/text/markdown 三条路径同一套封顶流程。
    """
    raise_if_cancelled()
    if extraction_type == "json":
        try:
            parsed = response.json()
        except Exception as error:
            raw = getattr(response, "html_content", "") or getattr(response, "text", "")
            raise AdapterError("NOT_JSON", f"response is not JSON: {str(raw)[:200]}") from error
        if strip_inline_images:
            parsed = _drop_json_data_uris(parsed)
        text = json.dumps(parsed, ensure_ascii=False)
        # JSON 文本与正文走同一条剥图/清洗再封顶的路径：序列化之后的 data URI
        # 同样会白吃 maxContentChars 的额度，而且内联图片是模型读不懂的字节。
        clipped, truncated = clip(text, max_content_chars)
    else:
        if extraction_type == "html":
            page = _sanitized_page(response, main_content_only=main_content_only)
            _strip_active_content(page)
            content = "\n".join(element.html_content for element in _scoped_pages(page, css_selector))
        elif extraction_type == "text":
            page = _sanitized_page(response, main_content_only=main_content_only)
            content = "\n".join(
                element.get_all_text(
                    strip=True,
                    ignore_tags=("script", "style", "noscript", "svg", "iframe"),
                )
                for element in _scoped_pages(page, css_selector)
            )
        else:
            content = _markdown_page(
                response,
                css_selector=css_selector,
                main_content_only=main_content_only,
            )
        text = _protocol_text(content, extraction_type)
        # 先剥再封顶：被剥掉的那几十 KB 不该占 max_content_chars 的额度，否则一页内联图就能把
        # 真正文挤出预算 —— 顺序反了等于白剥。
        if strip_inline_images:
            text = drop_data_uris(text, html=extraction_type == "html")
        clipped, truncated = clip(text, max_content_chars)

    redirects = len(getattr(response, "history", ()) or ())
    payload: dict[str, Any] = {
        "url": response.url,
        "status": response.status,
        "extractionType": extraction_type,
        "content": clipped,
        "truncated": truncated,
        "redirects": redirects,
    }
    if include_metadata:
        payload["metadata"] = _response_metadata(response, redirects)
    raise_if_cancelled()
    return payload


def _strip_inline_images(args: dict[str, Any]) -> bool:
    """读部署命名空间里的输出形态开关；没给就按「剥」处理。

    只从 ``deployment`` 读、不看顶层：顶层是模型可传的透传表，而「所有抓取要不要剥内嵌图」
    是部署级的取舍。缺省为真 —— 噪声进上下文没有好处，要原始 data URI 的场景是例外。

    :param args: 协议参数
    :returns: 是否剥掉内嵌 data URI 图片
    """
    deployment = args.get("deployment")
    if isinstance(deployment, dict):
        value = deployment.get("stripInlineImages")
        if isinstance(value, bool):
            return value
    return True


def _static_params(args: dict[str, Any], url: str) -> dict[str, Any]:
    """静态抓取的公共参数。

    ``follow_redirects="safe"`` 仍是这层参数的兜底：任何绕过 ``_static_follow`` 的
    直接调用都不会跟随到私网。正常路径一律由 ``_static_follow`` 手动逐跳，并在同一跳
    判定后做连接钉扎（见 README）。

    ``proxies`` 只在用户配了代理或绕过清单时才出现（guard 那边返回 None 表示
    「本包不表态」），那时由本包决定走哪个出口；否则一个字都不传，让 curl_cffi
    按自己的 trust_env 读环境 —— 与本包不介入时逐字节一致。轮换列表至少两项且该 URL
    未被绕过时，改传 ``proxy_rotator``（由 Scrapling 每次请求/重试轮换）。
    """
    params: dict[str, Any] = {
        "timeout": _positive_number(args.get("timeoutSeconds"), "timeoutSeconds", DEFAULT_TIMEOUT_SECONDS),
        "follow_redirects": "safe",
        "retries": _non_negative_int(args.get("retries"), "retries", 3),
    }
    rotator = guard.proxy_rotator_for(url)
    if rotator is not None:
        params["proxy_rotator"] = rotator
    else:
        proxies = guard.proxies_for(url)
        if proxies is not None:
            params["proxies"] = proxies
    headers = _header_map(args.get("headers"), "headers")
    if headers is not None:
        params["headers"] = headers
    return params


def _object_param(value: Any, field: str) -> dict[str, Any] | None:
    """取一个可选的对象参数；类型不对就报错。"""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise AdapterError("BAD_ARGS", f"{field} must be an object or null")
    return value


def _string_set(value: Any, field: str) -> set[str] | None:
    """取一个可选的字符串数组并转成集合。"""
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise AdapterError("BAD_ARGS", f"{field} must be an array of non-empty strings or null")
    return set(value)


def _cookie_list(value: Any) -> list[dict[str, Any]] | None:
    """校验 Playwright 兼容的 cookie 列表；只要求 name/value 是字符串。"""
    if value is None:
        return None
    if not isinstance(value, list):
        raise AdapterError("BAD_ARGS", "cookies must be an array or null")
    cookies: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise AdapterError("BAD_ARGS", "cookies must contain objects")
        name = item.get("name")
        cookie_value = item.get("value")
        if not isinstance(name, str) or not name or not isinstance(cookie_value, str):
            raise AdapterError("BAD_ARGS", "each cookie needs string name and value fields")
        cookies.append(dict(item))
    return cookies


def _url(args: dict[str, Any]) -> str:
    """取必填的 url 参数。"""
    url = args.get("url")
    if not isinstance(url, str) or not url:
        raise AdapterError("BAD_ARGS", "url is required")
    return url


def _static_request_payload(args: dict[str, Any], method: str) -> dict[str, Any]:
    """静态请求的查询串、请求体、编码与重试细节。

    先校验再交给写方法门禁：``form`` 与 ``json`` 同时给出是参数错误（``BAD_ARGS``），
    不该被写方法那条部署表态盖掉。
    """
    query = _object_param(args.get("params"), "params")
    form = _object_param(args.get("form"), "form")
    json_body = args.get("json")
    if form is not None and json_body is not None:
        raise AdapterError("BAD_ARGS", "form and json are mutually exclusive")
    if args.get("body") is not None and (form is not None or json_body is not None):
        raise AdapterError("BAD_ARGS", "body cannot be combined with form or json")
    default_encoding = args.get("defaultEncoding")
    if default_encoding is not None and not isinstance(default_encoding, str):
        raise AdapterError("BAD_ARGS", "defaultEncoding must be a string or null")
    retry_delay = _positive_int(args.get("retryDelay"), "retryDelay", 1) if args.get("retryDelay") is not None else None
    stealthy_headers = args.get("stealthyHeaders", True)
    if not isinstance(stealthy_headers, bool):
        raise AdapterError("BAD_ARGS", "stealthyHeaders must be a boolean")

    payload: dict[str, Any] = {}
    if query is not None:
        payload["params"] = query
    cookies = _cookie_map(args.get("cookies"), "cookies")
    if cookies is not None:
        payload["cookies"] = cookies
    if isinstance(default_encoding, str) and default_encoding:
        # default_encoding 不在 Scrapling 声明的 GET/POST 参数表里，它是 _merge_request_args
        # 原样透传给 curl_cffi 的 Session.request 的那一位；编码名先经 codecs 归一，
        # 但 curl_cffi 若改名，这一位会由它自己报错而不是在这里被拦住。
        try:
            payload["default_encoding"] = codecs.lookup(default_encoding).name
        except LookupError as error:
            raise AdapterError("BAD_ARGS", f"defaultEncoding is not a known encoding: {default_encoding}") from error
    if retry_delay is not None:
        payload["retry_delay"] = retry_delay
    if stealthy_headers is False:
        payload["stealthy_headers"] = False

    if method != "GET":
        if form is not None:
            payload["data"] = form
        elif json_body is not None:
            payload["json"] = _jsonable(json_body)
        else:
            body = args.get("body")
            if isinstance(body, str):
                payload["data"] = body
            elif body is not None:
                # 数组、数字、布尔也是合法的 JSON 请求体（curl_cffi 的 ``json=`` 照收）。此前只有
                # dict 走 json、str 走 data，其余**静默丢弃** —— 模型发一个 `body: [1, 2]`，请求照
                # 发、对端收到空体，而回包上没有一行能看出这件事。
                payload["json"] = _jsonable(body)
    return payload


# 请求体本身就是写意图：给了这些键却把方法留空时按 POST 发，而不是把它们丢进一次
# GET（那会「发出去但语义错了」，而回包上没有任何一行能看出这件事）。
_WRITE_BODY_KEYS = ("form", "json", "body")


def _static_method(args: dict[str, Any]) -> str:
    """定静态抓取的方法：显式 ``method`` 优先，没给时由请求体推。

    缺省一律 GET 的写法会让 ``form`` / ``json`` / ``body`` **静默落地**：请求照发、
    对端收到空体。所以这三个键在场时默认按 POST 发；而显式 GET 配它们是无解的组
    合 —— 那是参数错误，不是可以静默降级的默认值。

    :param args: 协议参数
    :returns: ``GET`` / ``POST`` / ``PUT`` / ``DELETE``
    :raises AdapterError: 方法不支持，或显式 GET 带了请求体
    """
    raw = args.get("method")
    method = str(raw).upper() if raw is not None and raw != "" else ""
    if not method:
        return "POST" if any(args.get(key) is not None for key in _WRITE_BODY_KEYS) else "GET"
    if method not in ("GET", "POST", "PUT", "DELETE"):
        raise AdapterError("BAD_ARGS", f"unsupported method: {method}")
    if method == "GET" and any(args.get(key) is not None for key in _WRITE_BODY_KEYS):
        raise AdapterError(
            "BAD_ARGS",
            "GET cannot carry a request body; drop body/form/json or use a write method such as POST",
        )
    return method


def _static_origin(raw: str) -> tuple[str, str, int]:
    """静态重定向的同源判定：scheme + host + 有效端口。"""
    parsed = urlparse(raw)
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme.lower() == "https" else 80
    return parsed.scheme.lower(), (parsed.hostname or "").lower(), port


@contextlib.contextmanager
def _pinned_curl_session(curl_session: Any, pin_options: dict[int, list[str]] | None) -> Iterator[None]:
    """把这一跳的 DNS 钉扎写进 curl 会话级选项，调用结束后恢复。

    curl_cffi 0.17 的 ``Session.request`` / ``AsyncSession.request`` 都不收
    ``curl_options``（传进去就是 TypeError），RESOLVE 只能放在会话的
    ``curl_options`` 字典上。写会话级选项有并发副作用，调用方保证互斥：一次性抓取
    独占一个 FetcherSession，session.fetch 的静态分支在会话锁内串行。
    """
    options = getattr(curl_session, "curl_options", None)
    if pin_options is None:
        yield
        return
    if not isinstance(options, dict):
        raise AdapterError(
            "FETCH_FAILED", "DNS pinning requested but the static client exposes no curl session options"
        )
    from curl_cffi.const import CurlOpt

    had_resolve = CurlOpt.RESOLVE in options
    previous = options.get(CurlOpt.RESOLVE)
    options.update(pin_options)
    try:
        yield
    finally:
        if had_resolve:
            options[CurlOpt.RESOLVE] = previous
        else:
            options.pop(CurlOpt.RESOLVE, None)


def _static_follow(
    method: str,
    url: str,
    params: dict[str, Any],
    *,
    client: Any = None,
) -> Any:
    """静态抓取：手动逐跳，跨源立即丢弃凭据，并把同一批判定地址钉给 curl。

    ``follow_redirects="safe"`` 只拦私网，不会在跨源时收走 ``X-Api-Key`` 这类自定义头
    （libcurl 只自动剥 Authorization），也不做连接钉扎。把整条链交给它，等于把调用方
    的鉴权头送到重定向目标；这里改为 ``follow_redirects=False``，每一跳自己判 guard、
    自己决定是否继续携带 headers/cookies，并用同一跳判定交回的地址做
    ``CURLOPT_RESOLVE``。

    :param client: 实际发请求的会话或 ``Fetcher`` 类；默认用模块级 ``Fetcher``
    """
    import guard

    target = Fetcher if client is None else client
    allowed, reason = guard.url_allowed(url)
    if not allowed:
        raise _url_blocked_error(url, reason)
    with contextlib.ExitStack() as stack:
        if (
            target is _SCRAPLING_FETCHER
            and target is not None
            and _SCRAPLING_FETCHER_GET is not None
            and getattr(target, "get", None) == _SCRAPLING_FETCHER_GET
        ):
            # Scrapling 的 Fetcher 类每次调用都临时新建并关闭 curl 会话，没有可挂
            # RESOLVE 的会话对象；改为进入一个 FetcherSession，同一个 curl 会话在
            # 整条重定向链上复用，也是逐跳钉扎唯一能落下去的地方（默认配置与
            # Fetcher 类一致）。类的请求方法被替换（测试桩）时不再走这条，直接
            # 当作普通客户端调用，替换后的钩子仍会被执行。
            from scrapling.fetchers import FetcherSession

            target = stack.enter_context(FetcherSession())
        current_url = url
        current_method = method
        headers = params.get("headers")
        cookies = params.get("cookies")
        first_origin = _static_origin(url)
        history: list[Any] = []
        for _ in range(10):
            request_params = dict(params)
            request_params["follow_redirects"] = False
            # 代理按**当前这一跳**重新选：初始 URL 命中代理、重定向目标命中 NO_PROXY 时，
            # 不能继续把目标交给初始那台代理（反之亦然）。轮换模式用共享 proxy_rotator；
            # 否则 proxies_for 返回 {"all": ""} 表示明确直连，必须显式传给 curl 才能压掉
            # 环境里的代理。
            request_params.pop("proxies", None)
            request_params.pop("proxy_rotator", None)
            hop_rotator = guard.proxy_rotator_for(current_url)
            if hop_rotator is not None:
                request_params["proxy_rotator"] = hop_rotator
            else:
                hop_proxies = guard.proxies_for(current_url)
                if hop_proxies is not None:
                    request_params["proxies"] = hop_proxies
            # 钉扎只在 guard 刚刚判过的同一批地址上生成：``static_pin_options`` 读的是
            # ``url_allowed`` 写进同上下文的那一份记录，不再解析第二次。没有记录（例如
            # 调用方替换了 guard）就不钉，绝不拿旧地址去连。
            pin_options = media.static_pin_options(current_url)
            if headers is None:
                request_params.pop("headers", None)
            else:
                request_params["headers"] = headers
            if cookies is None:
                request_params.pop("cookies", None)
            else:
                request_params["cookies"] = cookies
            call = getattr(target, current_method.lower())
            curl_session = getattr(target, "_curl_session", None)
            if curl_session is None and pin_options is not None:
                # 没有 curl 会话的替身（测试假客户端）保留请求级 curl_options 约定；
                # 真实 Fetcher 已经被换成 FetcherSession，会话对象总有 _curl_session。
                request_params["curl_options"] = pin_options
                response = call(current_url, **request_params)
            else:
                with _pinned_curl_session(curl_session, pin_options):
                    response = call(current_url, **request_params)
            status = int(getattr(response, "status", getattr(response, "status_code", 0)))
            location = _header_value(getattr(response, "headers", {}) or {}, "Location")
            if 300 <= status < 400 and location:
                next_url = urljoin(current_url, str(location))
                allowed, reason = guard.url_allowed(next_url)
                if not allowed:
                    raise _url_blocked_error(next_url, reason)
                cross_origin = _static_origin(next_url) != first_origin
                if cross_origin and current_method != "GET" and status in (307, 308):
                    # 307/308 要求原样重发请求体；跨源时那等于把调用方交给本站的正文
                    # 转给另一个站点。严格默认：拒绝这条重定向，不静默降级成 GET。
                    raise AdapterError(
                        "FETCH_FAILED",
                        "cross-origin 307/308 redirect would forward the request body; refusing it",
                    )
                if cross_origin:
                    # 跨源后整份调用方凭据都不再转发；目标自己需要的头由它自己协商。
                    headers = None
                    cookies = None
                # 重定向目标 URL 自带查询串，不能再把初始 URL 的 params 叠加到每一跳上；
                # 否则 A?token=… 跳到 B 时，token 会跟着被送到 B。
                params.pop("params", None)
                if current_method != "GET" and status in (301, 302, 303):
                    current_method = "GET"
                    for key in ("data", "json", "content", "files", "multipart", "body"):
                        params.pop(key, None)
                history.append(response)
                current_url = next_url
                continue
            with contextlib.suppress(AttributeError, TypeError):
                response.history = history
            return response
        raise AdapterError("FETCH_FAILED", "static fetch exceeded 10 redirects")


def static_request(
    method: str,
    url: str,
    params: dict[str, Any],
    *,
    client: Any = None,
) -> Any:
    """公开给同进程其它网络路径复用的静态逐跳实现。

    ``search.py`` 不能从模块顶层 import ``adapters``：``adapters`` 顶层已经
    ``import search``，那会形成循环导入。搜索后端在真正发请求时才经这个薄入口
    取同一份 ``_static_follow``，从而复用逐跳 guard、跨源凭据剥离、307/308
    正文拒绝与 DNS 钉扎，而不是各自再写一套重定向策略。

    :param method: ``GET`` / ``POST`` 等静态方法
    :param url: 起始 URL
    :param params: 交给 curl_cffi 的请求参数
    :param client: 可替换的 Fetcher/Session；测试与注入点
    :returns: 上游 ``Response``
    """
    return _static_follow(method, url, params, client=client)


def fetch(args: dict[str, Any]) -> dict[str, Any]:
    """静态抓取（curl_cffi）。不需要浏览器。

    :param args: 协议参数
    :returns: 归一后的载荷
    :raises AdapterError: 方法不支持、部署未开放写方法，或抓取失败
    """
    _require(Fetcher)
    url = _url(args)
    extraction_type, css_selector, main_content_only, limit = _extraction(args)
    method = _static_method(args)
    request_payload = _static_request_payload(args, method)
    if method != "GET" and not guard.ALLOW_WRITE_METHODS:
        # 插件侧是硬拒，不依赖 Host 有没有把入参摆出来：手搓一帧 stdin 也写不出去。
        raise AdapterError(
            "WRITE_DISABLED",
            f"{method} changes state on the remote side; the deployment must set "
            f"allowWriteMethods (env {guard.ALLOW_WRITE_METHODS_ENV}) to allow it",
        )
    params = _static_params(args, url)
    params.update(request_payload)
    impersonate = args.get("impersonate")
    if isinstance(impersonate, str) and impersonate:
        params["impersonate"] = impersonate

    # Host 侧闸门判过之后到 curl_cffi 真解析、真建连之间隔着一个进程边界（TOCTOU），
    # 所以这里在发车之前用同一份 guard 复判一次 —— 浏览器路径由 page.route 逐请求拦截，
    # 静态路径没有那一层，不在这里补就是「两道防线」只说了一半。判在写方法之后：那一条是
    # 部署表态（非 GET 一律拒），与目标地址无关，不该被一条 URL_BLOCKED 盖掉。
    allowed, reason = guard.url_allowed(url)
    if not allowed:
        raise _url_blocked_error(url, reason)
    raise_if_cancelled()
    try:
        # 所有静态抓取都走同一条手动逐跳：每一跳都复核 guard，并把同一批判定地址钉给
        # curl。只对带凭据的请求做逐跳会留下「无凭据请求跟随 302 到另一台机器」的
        # TOCTOU 窗口，而这条路径没有浏览器侧的逐请求路由可依赖。
        response = _static_follow(method, url, params)
    except Exception as error:
        # 非法的 impersonate 不是「抓取失败」而是参数错误：curl_cffi 在**请求时**才
        # 校验它，抛的是 ``ImpersonateError``（构造 Session 那一层不校验，所以只能在
        # 这里接）。原文与堆栈对模型没有信息量，换成一句能自己纠正的 BAD_ARGS。
        if type(error).__name__ == "ImpersonateError":
            raise AdapterError(
                "BAD_ARGS",
                f"impersonate {impersonate!r} is not supported by curl_cffi; use one of its supported browser presets",
            ) from error
        raise
    return to_payload(
        response,
        extraction_type=extraction_type,
        css_selector=css_selector,
        main_content_only=main_content_only,
        max_content_chars=limit,
        strip_inline_images=_strip_inline_images(args),
        include_metadata=bool(args.get("includeMetadata", False)),
    )


def _url_pattern(args: dict[str, Any]) -> str | None:
    """取网络历史的 URL 过滤正则，并确认它编译得过。

    上游 ``NetworkRecorder.search`` 拿它做 ``re.compile``，编译不过会抛 ValueError；那一层
    报的是「Invalid URL pattern: ...」，读的人看不出根因是自己正则写错了。所以在读历史
    之前就地判。

    :param args: 协议参数
    :returns: 正则文本；没给或为空串时给 None（上游据此不过滤）
    :raises AdapterError: 正则编译不过
    """
    raw = args.get("urlPattern")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        re.compile(raw)
    except re.error as error:
        raise AdapterError("BAD_ARGS", f"urlPattern is not a valid regex: {error}") from error
    return raw


# ``StealthySession.fetch`` 只认这份名单（上游 ``engines/_browsers/_validators.py`` 的
# ``_fetch_params`` 字段，外加实现自己 ``pop`` 出来的 ``proxy``）。名单之外的键**不报错、
# 不生效**：``validate_fetch`` 只从 kwargs 里挑认识的字段，其余原样丢掉。
#
# 所以会话路径上必须按层级分家：这些键在 fetch 层传了等于没传，唯一生效的地方是会话构造
# （``StealthySession(...)``）。``py/tests/contract_probe.py`` 会拿真实上游校验这张表与
# ``_fetch_params`` 是否仍然一致。
FETCH_LEVEL_KEYS = frozenset(
    {
        "blocked_domains",
        "disable_resources",
        "extra_headers",
        "google_search",
        "load_dom",
        "network_idle",
        "page_action",
        "page_setup",
        "pierce_shadow",
        "proxy",
        "selector_config",
        "solve_cloudflare",
        "timeout",
        "wait",
        "wait_selector",
        "wait_selector_state",
    }
)

# 会话构造期要带上的键。它和 `FETCH_LEVEL_KEYS` 不是互斥关系：交集里的五项
# （blocked_domains / disable_resources / google_search / load_dom / wait_selector_state）
# 在构造期是会话默认值，在 fetch 层也认、可以逐次覆盖；两张表做交集是预期行为，不是漂移。
#
# 它也不是上游构造字段的全集。`retries`、`retry_delay`、`max_pages` 只在模型显式传入时
# 进入会话构造参数，未传入时沿用上游默认值；`extra_flags`、`selector_config`、
# `wait_selector` 等不在会话构造路径上。
# 刻意排除的两项是 `proxy`（会话开场时在 `_make_session` 另按 `default_proxy()` 定一次）与
# `proxy_rotator`（上游轮换模式每次 fetch 新建 context，会丢掉会话的 cookie 与登录态）。
# `contract_probe` 只对照 `FETCH_LEVEL_KEYS` 与上游 `_fetch_params`，不拿本表与上游比全集。
#
# `record_requests` / `max_recorded_requests` 只在构造期生效，逐次 fetch 传等于没传
# （这正是 0.5 用会话网络历史替代 `capture_xhr` 那套方案的核心）。
SESSION_ONLY_KEYS = frozenset(
    {
        "additional_args",
        "allow_webgl",
        "block_ads",
        "block_webrtc",
        "blocked_domains",
        "cookies",
        "disable_resources",
        "dns_over_https",
        "google_search",
        "headless",
        "hide_canvas",
        "init_script",
        "load_dom",
        "locale",
        "max_pages",
        "max_recorded_requests",
        "real_chrome",
        "record_requests",
        "retries",
        "retry_delay",
        "timezone_id",
        "useragent",
        "user_data_dir",
        "wait_selector_state",
    }
)


# 浏览器二进制的交付通道：Scrapling 0.5.2 起只从环境变量读取（构造参数 executable_path
# 已删除）。Host 把部署值写进这个环境变量，引擎与存在性探针都从它取。
EXECUTABLE_ENV = "SCRAPLING_EXECUTABLE_PATH"


# 部署命名空间里的浏览器旋钮：源键 → 引擎参数名 → 期望类型。类型逐项写死，是因为这一层
# 与模型入参走同一条通道而它承载的是**部署表态**：类型错了静默生效比报错更糟（例如
# maxRecordedRequests 收到字符串，上游会拿它当容量直接炸会话构造）。
#
# CDP 端点不在这张表里：它只属于 RemoteSession 的构造参数，递给 StealthySession
# 会被上游明确拒绝。remote 分支在 _make_session 里单独读取并校验部署值。
# 浏览器二进制路径也不在这张表里：它走 EXECUTABLE_ENV，见上面的说明。
_DEPLOYMENT_KNOBS: tuple[tuple[str, str, type], ...] = (
    ("browserInitScript", "init_script", str),
    ("browserRealChrome", "real_chrome", bool),
    ("browserDnsOverHttps", "dns_over_https", bool),
    ("recordRequests", "record_requests", bool),
    ("maxRecordedRequests", "max_recorded_requests", int),
)


def _knob_value(kind: type, value: Any) -> Any:  # 收的是部署载荷里的任意 JSON 值
    """按声明的类型收下一枚部署旋钮值；类型不符给 None。

    类型必须真的对得上：这一层承载的是部署表态，把字符串塞进一个整数旋钮（或反过来）时
    静默生效比报错更糟 —— 上游会拿它当参数，直接把会话构造炸掉。
    """
    if kind is str:
        return value if isinstance(value, str) and value else None
    if kind is bool:
        return value if isinstance(value, bool) else None
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _browser_params(args: dict[str, Any], url: str, *, level: str = "session") -> dict[str, Any]:
    """浏览器抓取的公共参数。

    ``level`` 决定这份参数**送给哪一层**：一次性抓取（``StealthyFetcher.fetch``）与会话构造
    收的是完整的会话级参数面；而会话内每次 fetch 只认 ``FETCH_LEVEL_KEYS`` 那十几个键，其余
    一律被上游静默丢弃（见上面那张表的注释）。所以 ``level="fetch"`` 时按名单过滤 ——
    宁可少发一个键，也不要发一个「看起来在生效其实没生效」的键：后者的排查成本是整条链路。

    WebRTC 防泄露只走 ``block_webrtc`` 开关本身。0.4.15 时代这里还要往启动参数里塞两条
    flag，因为那时的 ``config.extra_flags`` 会**顶掉**内建那套反检测 flag；0.5 把它改成
    叠加（上游 PR #430），而浏览器抓取也只剩 patchright 一套，``block_webrtc`` 一条开关
    两件事都覆盖，于是那条绕行路径连同它要回避的坑一起消失。

    ``block_ads`` 由部署设置决定，可以打开：它并不会与 SSRF 守卫抢 handler。0.5.3 起上游
    把广告拦截移进 ``playwright_blocker.inject``（0.5.4 升到 v1.2）：它按 ``block_ads`` /
    ``blocked_domains`` 自己注册一条 ``page.route``，命中就 ``abort()``、未命中走
    ``route.fallback()``。它同样在
    ``page_setup`` **之前**注册，守卫在 ``page_setup`` 里后注册、因而先跑；守卫放行时走
    ``route.fallback()``，请求才交给上游那条，于是两层能叠加而 SSRF 判定不被绕过。三项全关时
    上游的 blocker 不注册（``enabled`` 为假），页面里只有守卫这一条路由。

    上游 0.5.3 起的 ``SCRAPLING_INTERNAL_REQUESTS``（默认 ``1``）会把同样的私网判定再挂进
    blocker 与静态抓取。本包**不动**这枚变量：守卫已经按 ``allowedHosts`` 的部署放行清单判过
    一遍，把它设成 ``0`` 会让上游在请求发出前再拦一道，被放行的内网目标反而全部失败。

    ``blocked_domains`` / ``disable_resources`` 仍固定关闭：本包没有对应的部署设置，
    而打开它们只是给上游那条 blocker 加料，不会削弱守卫。

    代理在这里显式交给引擎，是浏览器这条路径上唯一必须这么做的地方：Chromium 不读
    ``HTTP_PROXY``/``ALL_PROXY``，只读系统代理设置，于是一台只在 shell 里 export 过代理
    的机器上静态抓取走代理、浏览器抓取却直连。传 ``proxy`` 给 ``StealthyFetcher.fetch``
    时它落进**会话**配置（fetchers/stealth_chrome.py 里是 ``StealthySession(**kwargs)``），
    进 ``launch_persistent_context`` 的 context 选项 —— 所以是一次抓取一个 context，
    与一次性会话的既有形态一致，且不会丢 cookie。轮换列表至少两项且该 URL 未被绕过时
    改传 ``proxy_rotator``，由上游为每次 fetch/重试新建带对应代理的 context。

    :param args: 协议参数
    :param url: 本次抓取的地址，用来定代理
    :param level: ``session``（会话级全量）或 ``fetch``（只发 fetch 层认得的键）
    :returns: 引擎参数
    """
    params: dict[str, Any] = {
        "headless": bool(args.get("headless", True)),
        "timeout": _bounded_int(args.get("timeoutMs"), "timeoutMs", DEFAULT_TIMEOUT_MS, MAX_TIMEOUT_MS),
        "block_ads": bool(args.get("blockAds", False)),
        # Scrapling 在 _base.py 把 service_workers 硬编码成 "allow"；SW 接管的请求
        # 不经过 page.route，只有关掉它才能保证逐跳守卫覆盖全部出网。additional_args
        # 是上游公开的覆盖通道（见 _base.py __generate_context_options__）。
        "additional_args": {"service_workers": "block"},
        # 这里刻意**不**预置 blocked_domains / disable_resources：见上方 docstring。模型
        # 显式给了才在下面按条件覆盖；没给就交给上游沿用会话配置。
    }
    rotator = guard.browser_proxy_rotator_for(url)
    if rotator is not None:
        params["proxy_rotator"] = rotator
    else:
        proxy = guard.browser_proxy(url)
        if proxy is not None:
            params["proxy"] = proxy
    cookies = _cookie_list(args.get("cookies"))
    if cookies is not None:
        params["cookies"] = cookies
    blocked_domains = _string_set(args.get("blockedDomains"), "blockedDomains")
    if blocked_domains is not None:
        params["blocked_domains"] = blocked_domains
    if isinstance(args.get("disableResources"), bool):
        params["disable_resources"] = args["disableResources"]
    # 这两条的默认值由本包定死，不再跟随上游：0.5.4 把上游默认从 True 翻成 False，
    # 而本包对外承诺的是「loadDom 默认 true、googleSearch 默认 false」。写死以后，
    # 同一份参数在 0.5.x 各补丁版上得到的行为一致，模型侧的说明也不必随上游改口。
    load_dom = args.get("loadDom")
    params["load_dom"] = load_dom if isinstance(load_dom, bool) else True
    google_search = args.get("googleSearch")
    params["google_search"] = google_search if isinstance(google_search, bool) else False
    if args.get("retries") is not None:
        retries = _non_negative_int(args.get("retries"), "retries", 3)
        if retries > 10:
            raise AdapterError("BAD_ARGS", "retries must be between 0 and 10")
        # 上游 PlaywrightConfig 的 RetriesCount 是 1..10，0 在这里表示「只尝试一次、
        # 不重试」，对应上游的最小值 1。
        params["retries"] = max(1, retries)
    if args.get("retryDelay") is not None:
        params["retry_delay"] = _positive_int(args.get("retryDelay"), "retryDelay", 1)
    if args.get("maxPages") is not None:
        params["max_pages"] = _bounded_int(args.get("maxPages"), "maxPages", 1, 50)
    if args.get("networkIdle"):
        params["network_idle"] = True
    for key, name in (
        ("waitSelector", "wait_selector"),
        ("waitSelectorState", "wait_selector_state"),
        ("useragent", "useragent"),
        ("locale", "locale"),
        ("timezoneId", "timezone_id"),
    ):
        value = args.get(key)
        if isinstance(value, str) and value:
            params[name] = value
    # open shadow root 里的内容默认不进正文 —— 页面把那部分内容藏在 shadow 里时，
    # 不打开这个开关在 HTML 里根本看不到它。
    if args.get("pierceShadow"):
        params["pierce_shadow"] = True
    deployment = args.get("deployment")
    if isinstance(deployment, dict):
        for source, target, kind in _DEPLOYMENT_KNOBS:
            value = _knob_value(kind, deployment.get(source))
            if value is not None:
                params[target] = value
    wait_ms = args.get("waitMs")
    if isinstance(wait_ms, (int, float)) and not isinstance(wait_ms, bool) and wait_ms > 0:
        params["wait"] = wait_ms
    extra_headers = _header_map(args.get("extraHeaders"), "extraHeaders")
    if extra_headers is not None:
        params["extra_headers"] = extra_headers
    # 四条反检测参数只在浏览器那套的参数表里。solve_cloudflare 逐次 fetch 也认，其余三条
    # 只有会话构造认 —— 两层的分家由上面那两张名单做。
    params["solve_cloudflare"] = bool(args.get("solveCloudflare", False))
    params["hide_canvas"] = bool(args.get("hideCanvas", False))
    # 走代理时强制为真，不看模型入参：WebRTC 泄露的是访客的真实出口 IP，而访客用这个
    # 插件正是为了不泄露它。
    params["block_webrtc"] = bool(args.get("blockWebrtc", False)) or "proxy" in params or "proxy_rotator" in params
    params["allow_webgl"] = bool(args.get("allowWebgl", True))
    if level == "fetch":
        return {key: value for key, value in params.items() if key in FETCH_LEVEL_KEYS}
    return params


def _session_browser_params(args: dict[str, Any]) -> dict[str, Any]:
    """会话构造期的浏览器参数：收 `SESSION_ONLY_KEYS` 与 `timeout`。

    会话内每次 fetch 传 ``block_ads`` / ``record_requests`` / ``locale`` / ``timezone_id`` /
    ``useragent`` / ``headless`` 会被 ``validate_fetch`` 丢掉，而这些旋钮在设置卡上有入口，
    会话路径必须把它们放在唯一生效的构造期，否则它们会安静地不生效。

    代理不在这张表里：会话的代理在开场时按 ``default_proxy()`` 定一次（中途换代理要新建
    context，等于丢掉 cookie 与登录态，而那正是会话存在的理由），见 :func:`_make_session`。
    轮换列表至少两项时这里也定成第一项，不向会话传 ``proxy_rotator``：上游的浏览器轮换
    模式每次 fetch 新建 context，同样会丢会话的 cookie 与登录态。

    :param args: 协议参数
    :returns: 会话构造参数
    """
    # url 只用来定代理，而会话级代理另在 _make_session 里定，这里给空串即可。
    full = _browser_params(args, "")
    # timeout 在两层都认，会话构造必须带上它，否则整个会话回落到上游的 30s 页面超时。
    keep = SESSION_ONLY_KEYS | {"timeout"}
    return {key: value for key, value in full.items() if key in keep}


def render(args: dict[str, Any]) -> dict[str, Any]:
    """浏览器抓取（patchright）。0.5 起这是唯一的浏览器引擎。

    :param args: 协议参数
    :returns: 归一后的载荷
    """
    _require(StealthyFetcher)
    url = _url(args)
    extraction_type, css_selector, main_content_only, limit = _extraction(args)

    params = _browser_params(args, url)
    setup_failure: list[AdapterError] = []
    params["page_setup"] = _browser_page_setup(
        url,
        params.get("extra_headers"),
        setup_failure,
        action="render",
    )
    raise_if_cancelled()
    try:
        response = StealthyFetcher.fetch(url, **params)
    except Exception as error:
        if setup_failure:
            raise setup_failure[0] from error
        raise
    if setup_failure:
        # 上游吞掉 page_setup 异常却仍然返回了响应：这份响应没有 CDP 的逐跳头过滤，
        # 不能当成成功结果交出去。
        raise setup_failure[0]
    return to_payload(
        response,
        extraction_type=extraction_type,
        css_selector=css_selector,
        main_content_only=main_content_only,
        max_content_chars=limit,
        strip_inline_images=_strip_inline_images(args),
        include_metadata=bool(args.get("includeMetadata", False)),
    )


class _NetworkQuery(NamedTuple):
    """一次网络历史读取的全部过滤与投影参数。"""

    pattern: str | None
    limit: int
    include_body: bool
    body_chars: int
    method: str | None
    status: int | None
    resource_type: str | None
    include_static: bool
    after_id: int
    include_headers: bool
    request_id: int | None


def _network_read(args: dict[str, Any]) -> _NetworkQuery:
    """抽出「读网络历史」的过滤与投影参数并校验。

    条目数与单条正文只压上限，不把 0、负数或非整数静默改成合法值；总正文在
    ``_network_summary`` 逐条累计。

    :param args: 协议参数
    :returns: 归一后的查询参数
    """
    method = args.get("method")
    if method is not None and (not isinstance(method, str) or not method):
        raise AdapterError("BAD_ARGS", "method must be a non-empty string or null")
    status = args.get("status")
    if status is not None and (not isinstance(status, int) or isinstance(status, bool) or not 100 <= status <= 599):
        raise AdapterError("BAD_ARGS", "status must be an integer between 100 and 599")
    resource_type = args.get("resourceType")
    if resource_type is not None and (not isinstance(resource_type, str) or not resource_type):
        raise AdapterError("BAD_ARGS", "resourceType must be a non-empty string or null")
    after_id = args.get("afterId", 0)
    if not isinstance(after_id, int) or isinstance(after_id, bool) or after_id < 0:
        raise AdapterError("BAD_ARGS", "afterId must be a non-negative integer")
    request_id = args.get("requestId")
    if request_id is not None and (not isinstance(request_id, int) or isinstance(request_id, bool) or request_id <= 0):
        raise AdapterError("BAD_ARGS", "requestId must be a positive integer or null")
    return _NetworkQuery(
        pattern=_url_pattern(args),
        limit=min(
            _positive_int(args.get("networkLimit"), "networkLimit", DEFAULT_NETWORK_ENTRIES),
            NETWORK_MAX_ENTRIES,
        ),
        include_body=bool(args.get("includeBody", False)),
        body_chars=min(
            _positive_int(args.get("maxBodyChars"), "maxBodyChars", DEFAULT_NETWORK_BODY_CHARS),
            NETWORK_MAX_BODY_CHARS,
        ),
        method=method.upper() if isinstance(method, str) else None,
        status=status,
        resource_type=resource_type,
        include_static=bool(args.get("includeStatic", False)),
        after_id=after_id,
        include_headers=bool(args.get("includeHeaders", False)),
        request_id=request_id,
    )


def _capture_once(
    args: dict[str, Any],
    *,
    url: str,
    query: _NetworkQuery,
) -> tuple[Any, list[dict[str, Any]]]:
    """在一个临时会话里抓一次，并把这次抓取记下的网络条目一起读出来。

    记录开关在这条路径上**不跟随部署设置**：这个方法的全部意义就是那份历史，不开记录
    等于白抓一次。容量（``max_recorded_requests``）仍由部署设置决定。

    :param args: 协议参数
    :param url: 要抓的地址
    :param query: 网络历史的过滤与投影参数
    :returns: (response, 网络条目)
    """
    from scrapling.fetchers import StealthySession

    raise_if_cancelled()
    session_params = _session_browser_params(args)
    # 与 _make_session 对齐：浏览器会话的代理只能在构造期给，而 _session_browser_params
    # 按 SESSION_ONLY_KEYS 把它连同 block_webrtc 一起过滤掉了。不在这里补，配了代理的
    # 机器上这条路径的 Chromium 会直连 —— 泄露真实出口 IP，三条浏览器路径行为不一致。
    proxy = guard.split_proxy(guard.default_proxy())
    if proxy is not None:
        session_params["proxy"] = proxy
    # 走代理时强制为真，与 _make_session 同一条理由：WebRTC 泄露的是访客真实出口 IP。
    session_params["block_webrtc"] = bool(args.get("blockWebrtc")) or proxy is not None
    session_params["record_requests"] = True
    fetch_params = _browser_params(args, url, level="fetch")
    # 会话的代理在构造期就定死了，逐次 fetch 再给一次只会被上游丢掉。
    fetch_params.pop("proxy", None)
    setup_failure: list[AdapterError] = []
    fetch_params["page_setup"] = _browser_page_setup(
        url,
        fetch_params.get("extra_headers"),
        setup_failure,
        action="capture",
    )
    session = StealthySession(**session_params)
    try:
        session.start()
        raise_if_cancelled()
        try:
            response = session.fetch(url, **fetch_params)
        except Exception as error:
            if setup_failure:
                raise setup_failure[0] from error
            raise
        if setup_failure:
            raise setup_failure[0]
        raise_if_cancelled()
        records = _network_summary(session.network, query=query)
        raise_if_cancelled()
    finally:
        # 这条会话不进注册表，所以没有别人会替它收尸 —— 成败都要在这里关掉。
        with contextlib.suppress(Exception):
            session.close()  # type: ignore[no-untyped-call]  # 上游会话的 close 没有类型注解
    return response, records


def capture(args: dict[str, Any]) -> dict[str, Any]:
    """抓一个 URL，并把这次抓取记下的 XHR/fetch 一起交回去。

    0.5 删掉了 ``capture_xhr``：一次性 fetch 的响应上不再挂 XHR 列表，替代方案是「会话
    构造期打开 ``record_requests``，之后读 ``session.network``」。所以这条路径自己起一个
    会话 —— 但对模型仍然是一次动作：就地开、就地关，不进会话注册表，既不占会话名额，
    也不会把 cookie 留到下一次调用。

    :param args: 协议参数
    :returns: 页面载荷，外加这次抓取记下的网络条目
    :raises AdapterError: 参数非法，或抓取失败
    """
    _require(StealthyFetcher)
    url = _url(args)
    extraction_type, css_selector, main_content_only, limit = _extraction(args)
    query = _network_read(args)

    # 整条链路投到一条专属线程上：patchright 的同步 API 与创建它的线程绑定（greenlet），
    # 而 bridge 的 worker 线程是「谁抢到帧谁处理」，所以这里建一条自己的、用完就收。
    worker = _SessionWorker()
    try:
        response, records = worker.run(lambda: _capture_once(args, url=url, query=query))
    finally:
        worker.stop()

    payload = to_payload(
        response,
        extraction_type=extraction_type,
        css_selector=css_selector,
        main_content_only=main_content_only,
        max_content_chars=limit,
        strip_inline_images=_strip_inline_images(args),
        include_metadata=bool(args.get("includeMetadata", False)),
    )
    payload["xhr"] = records
    return payload


def _fake_response(html: str, url: str, status: int, method: str = "GET") -> Any:
    """造一个不带网络的 ``Response``，让已有 HTML 走与抓取同一条归一化路径。

    调用方是 :mod:`session_page`（读会话当前页的 DOM）与测试夹具：正文清洗与截断只写在
    :func:`to_payload` 一处，离线进来的 HTML 不许绕过它。
    """
    from scrapling.engines.toolbelt.custom import Response

    return Response(
        url=url,
        content=html,
        status=status,
        reason="",
        cookies={},
        headers={},
        request_headers={},
        method=method,
    )


def _adaptive_kwargs(args: dict[str, Any], url: str) -> dict[str, Any]:
    """按部署表态给出 adaptive 指纹库的 storage 与 storage_args。

    ``deployment.adaptiveStorage`` 只认 ``sqlite``（默认）与 ``redis``；Redis 那一支把连接
    串与按注册域分桶的 ``url`` 一起交给 ``RedisStorageSystem``。存储层连不上时不让抽取
    失败：调用方降级为不带 adaptive 的普通抽取，notice 带 ``ADAPTIVE_STORAGE_FAILED``
    与原因。
    """
    deployment = args.get("deployment")
    settings = deployment if isinstance(deployment, dict) else {}
    backend = settings.get("adaptiveStorage")
    if backend is None or backend == "sqlite":
        return {"storage_args": {"storage_file": ADAPTIVE_STORAGE_FILE, "url": url}}
    if backend != "redis":
        raise AdapterError("BAD_ARGS", f"unknown adaptiveStorage: {backend}")
    redis_url = settings.get("redisUrl")
    if redis_url is not None and not isinstance(redis_url, str):
        raise AdapterError("BAD_ARGS", "redisUrl must be a string")
    from redis_storage import DEFAULT_REDIS_URL, RedisStorageSystem

    return {
        "storage": RedisStorageSystem,
        "storage_args": {"redis_url": redis_url or DEFAULT_REDIS_URL, "url": url},
    }


def select(args: dict[str, Any]) -> dict[str, Any]:
    """对已有 HTML 做选择，返回命中文本、属性或多字段行。"""
    from scrapling.parser import Selector

    raise_if_cancelled()

    html = args.get("html")
    if not isinstance(html, str):
        raise AdapterError("BAD_ARGS", "html must be a string")
    selector = args.get("selector")
    if not isinstance(selector, str) or not selector:
        raise AdapterError("BAD_ARGS", "selector is required")
    attribute = args.get("attribute")
    if attribute is not None and not isinstance(attribute, str):
        raise AdapterError("BAD_ARGS", "attribute must be a string or null")
    url = args.get("url")
    if url is not None and not isinstance(url, str):
        raise AdapterError("BAD_ARGS", "url must be a string or null")

    use_xpath = bool(args.get("useXpath", False))
    query_type = args.get("queryType")
    if query_type is not None and not isinstance(query_type, str):
        raise AdapterError("BAD_ARGS", "queryType must be a string")
    query_type = query_type or ("xpath" if use_xpath else "css")
    if query_type not in ("css", "xpath", "text", "regex", "similar"):
        raise AdapterError("BAD_ARGS", f"unknown queryType: {query_type}")

    adaptive_alias = bool(args.get("adaptive", False))
    adaptive_save = bool(args.get("adaptiveSave", False)) or adaptive_alias
    adaptive_relocate = bool(args.get("adaptiveRelocate", False)) or adaptive_alias
    adaptive = adaptive_save or adaptive_relocate
    if adaptive and query_type not in ("css", "xpath"):
        raise AdapterError("BAD_ARGS", "adaptive currently requires queryType css or xpath")

    identifier = args.get("identifier")
    if identifier is not None and not isinstance(identifier, str):
        raise AdapterError("BAD_ARGS", "identifier must be a string or null")
    percentage = args.get("percentage")
    if percentage is not None and (
        not isinstance(percentage, int) or isinstance(percentage, bool) or not 1 <= percentage <= 100
    ):
        raise AdapterError("BAD_ARGS", "percentage must be an integer between 1 and 100")
    similarity_threshold = args.get("similarityThreshold")
    if similarity_threshold is not None and (
        not isinstance(similarity_threshold, (int, float))
        or isinstance(similarity_threshold, bool)
        or not 0 <= similarity_threshold <= 1
    ):
        raise AdapterError("BAD_ARGS", "similarityThreshold must be a number between 0 and 1")
    ignore_attributes = args.get("ignoreAttributes")
    if ignore_attributes is None:
        ignore_attributes = ("href", "src")
    elif not isinstance(ignore_attributes, (list, tuple)) or not all(
        isinstance(item, str) for item in ignore_attributes
    ):
        raise AdapterError("BAD_ARGS", "ignoreAttributes must be an array of strings")

    def query_nodes(target: Any, *, use_adaptive: bool) -> tuple[Any, str]:
        """在给好的 Selector 上跑一次查询；``use_adaptive`` 决定带不带指纹参数。

        降级路径要能拿**同一个**查询再跑一遍，所以查询本身收进闭包：自适应与普通两条路
        必须跑的是同一套 rules，否则「降级」会悄悄改变语义。
        """
        if query_type in ("css", "xpath"):
            method = target.xpath if query_type == "xpath" else target.css
            try:
                selected = method(
                    selector,
                    identifier=identifier or "",
                    adaptive=adaptive_relocate if use_adaptive else False,
                    auto_save=adaptive_save if use_adaptive else False,
                    percentage=percentage if percentage is not None else 40,
                )
            except Exception as error:  # noqa: BLE001 —— 只按类型名区分语法错误与运行故障
                extraction._raise_if_bad_selector(error, selector, query_type)
            return selected, ""
        found, user_notice = extraction.query_nodes(
            target,
            selector,
            query_type,
            use_xpath=use_xpath,
            partial=bool(args.get("partial", False)),
            case_sensitive=bool(args.get("caseSensitive", False)),
            clean_match=bool(args.get("cleanMatch", True)),
            similarity_threshold=float(similarity_threshold) if similarity_threshold is not None else 0.2,
            ignore_attributes=ignore_attributes,
            match_text=bool(args.get("matchText", False)),
        )
        return found, user_notice

    notice = ""
    if adaptive:
        # storage_args 必须把 url 一起带上：Scrapling 对「给了部分 storage_args」是整体
        # 替换而不是补齐，漏了 url 全部指纹都会落进 default 桶。url 为空时也显式传空串，
        # 存储层把它归入 default 桶（StorageSystemMixin 对空值有兜底）。
        #
        # 存储故障**不使抽取失败** —— 降级为不带 adaptive 的普通
        # Selector 再抽一次，正文照常返回，notice 带 ADAPTIVE_STORAGE_FAILED 与原因。
        # sqlite 与 redis 两侧同解：指纹库坏了不该让模型连正文都拿不到。
        try:
            page = Selector(html, url=url or "", adaptive=True, **_adaptive_kwargs(args, url or ""))
            nodes, notice = query_nodes(page, use_adaptive=True)
        except AdapterError:
            raise
        except ValueError as error:
            # 选择器/正则语法错误是调用方输入问题，不能降级成「存储失败」再试一次。
            raise AdapterError("BAD_ARGS", str(error)) from error
        except Exception as error:  # noqa: BLE001 —— 存储后端的异常类型由它自己决定
            page = Selector(html, url=url or "")
            try:
                nodes, notice = query_nodes(page, use_adaptive=False)
            except ValueError as bad_input:
                raise AdapterError("BAD_ARGS", str(bad_input)) from bad_input
            notice = f"ADAPTIVE_STORAGE_FAILED: {type(error).__name__}: {error}"
    else:
        page = Selector(html, url=url or "")
        try:
            nodes, notice = query_nodes(page, use_adaptive=False)
        except ValueError as error:
            raise AdapterError("BAD_ARGS", str(error)) from error

    raise_if_cancelled()
    limit = _bounded_int(args.get("limit"), "limit", 200, extraction.MAX_LIMIT)
    try:
        extraction._content_budget(args.get("maxContentChars"))
    except ValueError as error:
        raise AdapterError("BAD_ARGS", str(error)) from error
    include_attributes = bool(args.get("includeAttributes", False))
    include_html = bool(args.get("includeHtml", False))
    resolve_urls = bool(args.get("resolveUrls", False))
    fields = args.get("fields")

    if fields is not None:
        if not isinstance(fields, dict):
            raise AdapterError("BAD_ARGS", "fields must be an object or null")
        raise_if_cancelled()
        try:
            rows = extraction.collect_fields(
                nodes[:limit],
                fields,
                page=page,
                resolve_urls=resolve_urls,
            )
        except ValueError as error:
            raise AdapterError("BAD_ARGS", str(error)) from error
        raise_if_cancelled()
        return {
            "count": len(nodes),
            "truncated": len(nodes) > limit,
            "rows": _jsonable(rows),
            "notice": notice,
        }

    matches: list[dict[str, Any]] = []
    for node in nodes:
        raise_if_cancelled()
        if len(matches) >= limit:
            break
        matches.append(
            extraction.serialize_match(
                node,
                page=page,
                attribute=attribute,
                include_attributes=include_attributes,
                include_html=include_html,
                resolve_urls=resolve_urls,
            )
        )
    raise_if_cancelled()
    return {
        "count": len(nodes),
        "truncated": len(nodes) > len(matches),
        "matches": _jsonable(matches),
        "notice": notice,
    }


def page_setup(page: object) -> None:
    """Scrapling ``page_setup`` 回调：装上网络守卫。

    绝不能把这个回调本身暴露成模型可传的参数 —— 那等于给被 prompt 注入的模型一个
    任意代码执行入口。Scrapling 官方 MCP 的 ``_EXCLUDED_FETCH_KEYS`` 是同一个道理。
    """
    from guard import install

    install(page)


def _browser_page_setup(
    url: str,
    headers: dict[str, str] | None,
    setup_failure: list[AdapterError],
    *,
    action: str,
) -> Callable[[object], None]:
    """构造一次抓取的 ``page_setup``：先装 CDP 逐跳头拦截，再装网络守卫。

    Scrapling 会吞掉 ``page_setup`` 的异常（``_stealth.py`` 只记日志后继续
    ``page.goto``），所以任何失败都要先把页关掉，并把错误记进 ``setup_failure``；
    调用方在 fetch 返回或抛错后复查这份记录，绝不能把没有按 origin 收头的响应交出去。

    :param url: 本次抓取的初始 URL
    :param headers: 已校验的自定义头
    :param setup_failure: 调用方持有的失败记录
    :param action: 错误文案里的动作名（render / capture / session fetch）
    :returns: 可直接交给引擎的 page_setup
    """

    def setup(page: object) -> None:
        """先 CDP 头拦截，后网络守卫。"""
        # 无自定义头时也要调用：CDP 逐跳 SSRF 判定是主职，头只是副产物；会话页复用后
        # 上一次的拦截状态也必须清空。装不上 CDP 时不能继续导航。
        if not media._install_browser_header_guard(page, url, headers):
            error = AdapterError(
                "BAD_ARGS",
                f"browser {action} cannot safely apply the per-request SSRF guard without CDP support",
            )
            setup_failure.append(error)
            media._close_browser_page(page)
            raise error
        try:
            page_setup(page)
        except Exception as error:
            wrapped = (
                error
                if isinstance(error, AdapterError)
                else AdapterError("FETCH_FAILED", f"browser page setup failed: {type(error).__name__}: {error}")
            )
            setup_failure.append(wrapped)
            media._close_browser_page(page)
            raise wrapped from error

    return setup


def _probe_browser(module_name: str) -> bool:
    """起一次浏览器再关掉，确认浏览器二进制真的可用。

    为什么直接用引擎而不走 ``engine.fetch``：Scrapling 的 fetch 会在 ``page.goto`` 返回
    None 时抛 "Failed to get response"，而 ``data:`` 与 ``about:blank`` 这类 URL 恰好不
    产生 response。拿它们当探针 URL 会稳定地假失败，还会被 ``retries`` 放大成几秒钟的重试
    风暴。

    要验的其实只有一件事：**浏览器二进制装没装**。``patchright install chromium`` 装的是
    patchright 自己那一份，缺了它会在真正调用时才炸。

    :param module_name - 要探的引擎模块名，目前只有 ``"patchright.sync_api"``
    :returns: 浏览器能否启动
    """
    import importlib

    # 部署指定了浏览器二进制时必须探那一份：只装了自定义 Chromium、没装 patchright
    # 自带浏览器的机器上，不传它会把「浏览器可用」报成 false，浏览器工具全部不注册。
    executable = os.environ.get(EXECUTABLE_ENV)
    launch_options: dict[str, Any] = {"headless": True}
    if executable:
        launch_options["executable_path"] = executable
    try:
        sync_playwright = importlib.import_module(module_name).sync_playwright
        with sync_playwright() as driver:
            browser = driver.chromium.launch(**launch_options)
            browser.close()
    except Exception:  # noqa: BLE001 —— 探针只关心起没起得来，细节由 Host 侧提示用户
        return False
    return True


def _websocket_guard_capability() -> bool:
    """不启浏览器就判断 WebSocket 握手拦不拦得住。

    ``route_web_socket`` 挂在 Page 类上而不是实例上，所以握手那一刻就能答，不必等第一
    个页面建起来 —— 而 README 承诺的正是「能力报告里如实标出覆盖面」。

    :returns: 当前安装的 patchright 是否支持拦截 WebSocket 握手（缺包算不支持）
    """
    try:
        from patchright.sync_api import Page
    except ImportError:
        return False
    return guard.websocket_guard_supported(Page)


def _remote_session_available() -> bool:
    """当前 Scrapling 是否导出 RemoteSession；不连接端点也能判断。"""
    try:
        from scrapling.fetchers import RemoteSession
    except ImportError:
        return False
    return callable(RemoteSession)


def capabilities() -> dict[str, Any]:
    """报告本进程当前具备的能力，供 Host 侧决定注册哪些工具。"""
    report: dict[str, Any] = {
        "scrapling": SCRAPLING_AVAILABLE,
        "static": SCRAPLING_AVAILABLE,
        "extract": SCRAPLING_AVAILABLE,
        "documents": document.available(),
        "browser": False,
        "remote": False,
        # 写方法这一档**与 scrapling 在不在无关**：它是部署表态，而排障的人得能一眼看出
        # 「这台到底许不许写」，而不是等到发 POST 被拒才发现环境里少一个变量。
        "writeMethods": guard.ALLOW_WRITE_METHODS,
    }
    if not SCRAPLING_AVAILABLE:
        return report
    report["version"] = SCRAPLING_VERSION
    # 0.5 只剩 patchright 那一套浏览器，所以这一项就是「浏览器抓取能不能用」的全部答案 ——
    # 0.4.15 时代那两个「普通浏览器 / 反检测浏览器」各自探测的规则已经没有第二个引擎可标。
    # 浏览器能力以「能起浏览器」且「能拦 WebSocket 握手」两项同时成立为准。旧版
    # Playwright 起得来但拦不住 WS 时，不能把浏览器/远程工具注册成可用：那样调用方
    # 会在安全的假象下拿到一条已知可绕过的路径。
    browser_guard = _websocket_guard_capability()
    report["browser"] = _probe_browser("patchright.sync_api") and browser_guard
    report["remote"] = _remote_session_available() and browser_guard
    # 浏览器守卫覆盖面的那一半（WebSocket 握手）在这里报出：拦不住时 install 只会往 stderr
    # 记一行，而那要等第一个页面建起来才看得见 —— 排障的人得在装载阶段就知道。
    report["websocketGuard"] = browser_guard
    # 出口如实上报：用户得能一眼看出抓取会从哪里出去、以及本包到底有没有在管这件事。
    # server 只含 scheme://host:port，凭据不出现（见 guard.proxy_settings）。
    report["proxy"] = guard.proxy_settings()
    return report


_RUNTIME_GUARD_ENV_NAMES: tuple[str, ...] = (
    guard.ALLOWED_HOSTS_ENV,
    guard.NAT64_PREFIXES_ENV,
    guard.SYNTHETIC_RANGES_ENV,
    guard.PROXY_ENV,
    guard.PROXY_LIST_ENV,
    guard.PROXY_ROTATION_STRATEGY_ENV,
    guard.PROXY_BYPASS_ENV,
    guard.ALLOW_WRITE_METHODS_ENV,
    guard.ALLOW_BROWSER_ACTIONS_ENV,
    guard.ALLOW_FILE_DOWNLOADS_ENV,
)


def guard_configure(args: dict[str, Any]) -> dict[str, Any]:
    """按宿主当前设置刷新守卫与代理配置，不重启 sidecar。

    宿主在 volatile 设置变化后、下一次真正请求之前调用：guard.py 的 configure_from_env
    本来就支持二次调用（空值写回，撤掉的白名单不会继续有效），这里只负责校验新值写入
    进程环境并触发重算。

    :param args - 协议参数，形如 ``{"env": {环境变量名: 字符串值}}``
    :returns - ``{applied: True, proxy: 代理摘要}``
    :raises AdapterError: 载荷不是对象、带未知键或值不是字符串
    """
    raw = args.get("env")
    if not isinstance(raw, dict):
        raise AdapterError("BAD_ARGS", "guard.configure requires env to be an object")
    unknown = next((key for key in raw if key not in _RUNTIME_GUARD_ENV_NAMES), None)
    if unknown is not None:
        raise AdapterError("BAD_ARGS", f"guard.configure got unknown env key: {unknown!r}")
    updates: dict[str, str] = {}
    for key in _RUNTIME_GUARD_ENV_NAMES:
        if key not in raw:
            continue
        value = raw[key]
        if not isinstance(value, str):
            raise AdapterError("BAD_ARGS", f"guard.configure env[{key!r}] must be a string")
        updates[key] = value
    guard.apply_runtime_env(updates)
    return {"applied": True, "proxy": guard.proxy_settings()}


def _wrap_extraction(fn: Callable[[dict[str, Any]], dict[str, Any]], args: dict[str, Any]) -> dict[str, Any]:
    """把 extraction 的 ValueError 归成协议里的 BAD_ARGS。"""
    raise_if_cancelled()
    try:
        result = fn(args)
    except ValueError as error:
        raise AdapterError("BAD_ARGS", str(error)) from error
    raise_if_cancelled()
    return result


def _wrap_search(fn: Callable[[dict[str, Any]], dict[str, Any]], args: dict[str, Any]) -> dict[str, Any]:
    """把 SearchError 的码原样转成协议错误。"""
    raise_if_cancelled()
    try:
        result = fn(args)
    except search.SearchError as error:
        raise AdapterError(error.code, str(error)) from error
    raise_if_cancelled()
    return result


def search_discover(args: dict[str, Any]) -> dict[str, Any]:
    """协议入口：检索发现。"""
    return _wrap_search(search.discover, args)


def search_images(args: dict[str, Any]) -> dict[str, Any]:
    """协议入口：文字描述搜图。"""
    return _wrap_search(search.search_images, args)


METHODS = {
    "ping": lambda _args: {"pong": True},
    "capabilities": lambda _args: capabilities(),
    "fetch": fetch,
    "render": render,
    "capture": capture,
    "select": select,
    "locate": lambda args: _wrap_extraction(extraction.locate, args),
    "links": lambda args: _wrap_extraction(extraction.links, args),
    "document.read": lambda args: document.read(args),
    "search.discover": search_discover,
    "search.images": search_images,
}


# ---------------------------------------------------------------------------
# 会话
#
# 一次性抓取每次都新开进程/新会话，cookie、登录态、浏览器实例全部丢失。
# 会话把这份状态留在 sidecar 进程里跨请求复用 —— 这是 Scrapling 相对
# 「每次调用都重新来」最实用的一块。
#
# 三种类型与 Scrapling 的一一对应：
#   static  -> FetcherSession（curl_cffi）
#   stealth -> StealthySession（patchright，本机启动浏览器）
#   remote  -> RemoteSession（patchright，连接部署指定的 CDP 浏览器）
# ---------------------------------------------------------------------------

_SESSION_CLASSES = {
    "static": "FetcherSession",
    "stealth": "StealthySession",
    "remote": "RemoteSession",
}

# 浏览器类会话：名额与专属执行线程都按它判。remote 不启动本机进程，但仍占用 page pool。
_BROWSER_KINDS = frozenset({"stealth", "remote"})

# 会话注册表。sidecar 是常驻进程，这里就是它的内存；进程退出时全部随之消失。
# 值里存 {"session": <对象>, "type": <str>, "created_at": <iso8601>, "lock": Lock,
# "worker": _SessionWorker | None}；正在构造中的条目只有
# {"pending": True, "type": <str>, "lock": Lock}，那样它就已经占了名额。
# lock 从占位那一刻就存在，所以构造期与使用期是同一把锁；worker 只在 stealth/remote
# 上出现（见下），static 为 None。
_SESSIONS: dict[str, dict[str, Any]] = {}

# bridge 有多个 worker 线程，注册表从它们手里并发读写。判重与判名额必须原子，否则并发
# 的 session_open 会各自判完再各自开出一个会话 —— id 重复时后者覆盖前者（漏一个已经在
# 跑的 Chromium），名额判完再开等于没判。
_SESSION_LOCK = threading.Lock()

# 同开几个会话。浏览器会话每开一个就是一个真实的 Chromium 进程，而 sessionType 是
# **模型可选**的参数 —— 不设上限的话，「开 → 不关」重复几次就能把机器的内存吃光。
# 因此在登记之前就判，而不是指望模型记得调 session_close。
MAX_SESSIONS = 8
# 其中最多几个可以是吃内存的浏览器会话。static 只是连接池，便宜得多。
MAX_BROWSER_SESSIONS = 3

# 等属主线程回结果的预算。这是**兜底**，不是抓取超时：单次调用的超时由它自己的
# timeoutSeconds 管（浏览器导航可能合法地跑上几分钟），这里只负责把「线程已经不在了」
# 从「调用很慢」里分出来。取 10 分钟是为了让最长的合法抓取仍先于它触发。
_WORKER_RESULT_TIMEOUT_SECONDS = 600.0


class _SessionWorker:
    """一个会话的**专属执行线程**：这份会话上的全部远端调用都在它上面排队执行。

    为什么必须有它：Playwright 的同步 API 靠 greenlet 与创建线程绑定 —— sync 对象上
    任何一次远端调用都必须发生在 ``sync_playwright()`` 所在的那个 OS 线程，换线程直接
    ``greenlet.error: cannot switch to a different thread``。而 bridge 的 worker 是
    「谁抢到帧谁处理」，还会空闲 50ms 就退出换新线程：会话在 A 线程里开、下一个请求
    几乎必然落在 B 线程。按会话加锁只能保证「不同时用」，保证不了「同一线程用」——
    所以每个 stealth/remote 会话配一条专用线程，open/fetch/close 全部投递到它，
    串行执行；调用线程原地等结果。static（curl_cffi）没有线程亲和，不走这套。
    """

    def __init__(self) -> None:
        self._jobs: "queue.SimpleQueue[tuple[Callable[[], Any], concurrent.futures.Future[Any]] | None]"
        self._jobs = queue.SimpleQueue()
        # stop() 之后 _loop 已经取走哨兵并返回：此后投进来的任务永远排在一个没人消费的
        # 队列里，而 run() 的 done.result() 没有超时 —— 调用方会永久阻塞。用这个标记把
        # 「已停止」变成立刻可见的错误，而不是一次等不到回音的等待。
        self._closed = threading.Event()
        # 检查 _closed 与入队、置 _closed 与投哨兵必须分别原子：否则 run 可能检查通过后
        # 被 stop 抢先把哨兵排在前面，任务落在哨兵之后永远没人执行。
        self._state_lock = threading.Lock()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="session-worker")
        self._thread.start()

    def _loop(self) -> None:
        """取任务、执行、回填结果；收到哨兵就退出。

        每个任务的异常原样塞回 Future：调用方在 ``run`` 里等到的就是它自己那次调用的错。
        """
        while True:
            job = self._jobs.get()
            if job is None:
                return
            fn, done = job
            try:
                done.set_result(fn())
            except BaseException as error:  # noqa: BLE001 —— 任务异常必须回到调用方线程
                done.set_exception(error)

    def run(self, fn: Callable[[], _T], *, cancellable: bool = True) -> _T:
        """把 fn 投递到属主线程执行，并阻塞调用线程直到它结束。

        :param fn: 要在属主线程上执行的调用
        :param cancellable: 请求任务在真实操作前复查取消；关闭会话等清理任务传 False
        :returns: fn 的返回值
        :raises AdapterError: 这条线程已经停止，投进去也没有人会执行
        :raises BaseException: fn 抛什么这里就抛什么
        """
        # 投递与 stop() 的哨兵入队在 _state_lock 下串行：任务要么在哨兵之前被执行，要么
        # 看到已关闭直接失败。result 超时仍保留为任务自身卡死的兜底。
        done: concurrent.futures.Future[_T] = concurrent.futures.Future()
        # 新线程不会自动继承调用线程的 contextvar；每笔任务复制当前请求上下文，
        # 否则会话抓取/动作在属主线程上看不到 bridge 绑定的取消 token。
        context = contextvars.copy_context()

        def invoke() -> _T:
            # 入队前取消只是第一道检查；任务可能在队列里等很久，必须出队后、真实操作前
            # 再查一次。清理任务显式豁免，否则取消中的 close 会把自己跳过并漏掉浏览器。
            if cancellable:
                raise_if_cancelled()
            return fn()

        with self._state_lock:
            if self._closed.is_set():
                raise AdapterError("NO_SUCH_SESSION", "session has already been closed")
            self._jobs.put((lambda: context.run(invoke), done))
        try:
            return done.result(timeout=_WORKER_RESULT_TIMEOUT_SECONDS)
        except concurrent.futures.TimeoutError:
            # fn 里真实的长调用（浏览器导航、大页面抓取）不该走到这里：那个预算由它自己的
            # 超时管。到这里说明这条线程已经不在了，继续等只会把调用方一起挂死。
            raise AdapterError("SESSION_CLOSED", "session worker did not answer; the session is gone") from None

    def stop(self) -> None:
        """发哨兵收线程。队列里的任务会先跑完，所以 close 之后 stop 是安全的。"""
        with self._state_lock:
            self._closed.set()
            self._jobs.put(None)
        self._thread.join(timeout=5.0)

    def alive(self) -> bool:
        """属主线程是否还在跑（只读判据，不改动任何状态）。"""
        return not self._closed.is_set() and self._thread.is_alive()


def _new_session_id() -> str:
    """生成一个短的会话 id。

    :returns: 会话 id
    """
    return uuid.uuid4().hex[:12]


def _remote_cdp_url(args: dict[str, Any]) -> str:
    """读取部署级 CDP 端点；缺失或协议不符时在连接前报参数错误。"""
    deployment = args.get("deployment")
    raw = deployment.get("browserCdpUrl") if isinstance(deployment, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        raise AdapterError("BAD_ARGS", "remote sessions require deployment.browserCdpUrl")
    endpoint = raw.strip()
    parsed = urlparse(endpoint)
    if parsed.scheme not in {"ws", "wss", "http", "https"} or not parsed.netloc:
        raise AdapterError("BAD_ARGS", "browserCdpUrl must be a ws/wss/http/https URL with a host")
    return endpoint


def _remote_reuse_login(args: dict[str, Any]) -> bool:
    """读取 remote 会话是否复用远端默认 context（登录态）；默认隔离。

    :param args: 创建参数
    :returns: True 表示复用远端已有的默认 context
    :raises AdapterError: 部署值不是布尔
    """
    deployment = args.get("deployment")
    value = deployment.get("browserRemoteReuseLogin", False) if isinstance(deployment, dict) else False
    if not isinstance(value, bool):
        raise AdapterError("BAD_ARGS", "deployment.browserRemoteReuseLogin must be a boolean")
    return value


def _align_sync_page_capacity(session: Any, max_pages: int | None) -> None:
    """补齐 0.5.4 同步浏览器会话未转发的页池容量。

    同步 ``StealthySession`` 和 ``RemoteSession`` 会校验 ``max_pages``，但调用
    ``SyncSession`` 时没有传入该参数，导致 ``page_pool.max_pages`` 保持默认值。
    ``start()`` 不会重建页池，因此在启动前同步实例与页池容量。
    """
    if max_pages is None:
        return
    session.max_pages = max_pages
    page_pool = getattr(session, "page_pool", None)
    if page_pool is not None:
        page_pool.max_pages = max_pages


def _make_session(kind: str, args: dict[str, Any]) -> Any:
    """按类型造一个**已启动**的会话对象。

    代理在浏览器会话上是**开的时候定一次**而不是每次 fetch 定：Playwright 的代理挂在
    BrowserContext 上，中途换代理只能新建 context，而新建就等于丢掉这个会话攒下来的
    cookie 与登录态 —— 那是会话存在的理由。绕过清单因此对浏览器会话不逐 URL 生效（对
    静态会话生效，那边是每次请求各自的参数，换代理不丢任何东西）。轮换列表至少两项时
    静态会话逐请求轮换；浏览器会话固定用列表第一项（``default_proxy()``），因为上游的
    浏览器轮换模式每次 fetch 新建 context 并禁用 save_state / load_state。

    :param kind: static / stealth / remote
    :param args: 创建参数
    :returns: 已 start（或已进入上下文）的会话对象
    :raises AdapterError: 类型不认识，或构造/启动失败
    """
    if kind not in _SESSION_CLASSES:
        raise AdapterError("BAD_ARGS", f"unknown session type: {kind}")

    if kind == "static":
        from scrapling.fetchers import FetcherSession

        wrapper = FetcherSession(
            impersonate=args.get("impersonate") or "chrome",
            timeout=args.get("timeoutSeconds", DEFAULT_TIMEOUT_SECONDS),
        )
        # FetcherSession 自己没有 get/post —— 那些方法在 __enter__ 返回的
        # _SyncSessionLogic 上。存错对象的话，调用时会报 'no attribute get'。
        logic = wrapper.__enter__()
        # wrapper 要留在登记条目里，close 时才能 __exit__。
        return logic, wrapper

    # 只有开场才生效的那些设置（block_ads / record_requests / headless / locale /
    # timezone_id / useragent / timeout）必须在这里进会话：
    # fetch 层传过去会被 validate_fetch 静默丢掉（见 FETCH_LEVEL_KEYS）。
    common: dict[str, Any] = _session_browser_params(args)
    # 每会话的记录开关：模型可以为这一次会话打开记录（部署侧那枚是默认值）。记录不改变
    # 请求行为，只是把已经发生的流量留在内存里，所以它不是部署级强能力。
    if args.get("recordNetwork") is True:
        common["record_requests"] = True
    # 会话开的时候还不知道要访问哪个主机，所以按「配了代理就用代理」定档；显式填过
    # proxyBypass 的主机在会话里也跟着走代理 —— 见上面的取舍说明。
    proxy = guard.split_proxy(guard.default_proxy())
    if proxy is not None:
        common["proxy"] = proxy
    # 走代理时强制为真，不看模型入参：WebRTC 泄露的是访客的真实出口 IP，而访客用这个
    # 插件正是为了不泄露它。
    #
    # 判据**只能**是这里算出的那份 proxy：`_session_browser_params` 里那条是按
    # `browser_proxy("")` 定的，而空 URL 没有主机名，绕过清单里的任何主机名条目都命中
    # 不了它 —— 只有 `default_proxy()` 认的那个「整台机器直连」的 `*` 例外。于是
    # `proxyBypass=*` 时上面那条会算出「有代理」并把 block_webrtc 钉成真，而会话其实
    # 是直连的：模型明确填了 blockWebrtc=false 也会被静默盖掉。
    # 这里整体重写，不继承那份结论。
    common["block_webrtc"] = bool(args.get("blockWebrtc")) or proxy is not None
    session: Any
    if kind == "remote":
        from scrapling.fetchers import RemoteSession

        endpoint = _remote_cdp_url(args)
        # RemoteSession 只接受 context 级参数；real_chrome 会被上游明确拒绝，
        # headless 则只对本机启动有意义。
        common.pop("real_chrome", None)
        common.pop("headless", None)
        # 默认新建隔离 context；部署方显式要求时才复用远端已有的默认 context（登录态）。
        session = RemoteSession(
            cdp_url=endpoint,
            new_context=not _remote_reuse_login(args),
            **common,
        )
    else:
        from scrapling.fetchers import StealthySession

        session = StealthySession(**common)
    _align_sync_page_capacity(session, common.get("max_pages"))
    session.start()
    return session, session


def _enforce_session_limits(kind: str) -> None:
    """在开新会话之前判一下名额，超了就明确报错而不是让机器被吃光。

    判否而不是自动关掉最旧的那个：关一个模型还握着的会话，会让它的下一次请求莫名断掉，
    而「到上限了，请先 close 一个」是模型自己能纠正的。

    :param kind: 即将开的会话类型
    :raises AdapterError: 总数或浏览器类会话数已到上限
    """
    from adapters import AdapterError

    if len(_SESSIONS) >= MAX_SESSIONS:
        raise AdapterError(
            "SESSION_LIMIT",
            f"{len(_SESSIONS)} sessions are already open (limit {MAX_SESSIONS}); "
            "close one with session.close before opening another",
        )
    if kind in _BROWSER_KINDS:
        browsers = sum(1 for entry in _SESSIONS.values() if entry["type"] in _BROWSER_KINDS)
        if browsers >= MAX_BROWSER_SESSIONS:
            raise AdapterError(
                "SESSION_LIMIT",
                f"{browsers} browser sessions are already open "
                f"(limit {MAX_BROWSER_SESSIONS}); close one before opening another",
            )


def _schedule_session_close(session_id: str) -> None:
    """在取消回调里异步关闭一个会话。

    回调由 bridge 的读线程执行，不能让它等属主线程的 browser close（那会阻塞后续
    取消帧的阅读）；关会话本身仍走 ``_close_entry``，browser 的 close 会转交属主线程。
    """

    def close() -> None:
        try:
            _close_entry(session_id)
        except Exception as error:  # noqa: BLE001 —— 清理失败留在 stderr，不拆 sidecar
            print(
                f"[session] cancel cleanup failed for {session_id}: {type(error).__name__}: {error}",
                file=sys.stderr,
            )

    threading.Thread(target=close, daemon=True, name=f"session-cancel-{session_id}").start()


def session_open(args: dict[str, Any]) -> dict[str, Any]:
    """开一个会话并登记。

    :param args: 协议参数
    :returns: 会话信息
    :raises AdapterError: 类型不认识 / id 重复 / 构造失败
    """
    kind = str(args.get("sessionType", "static"))
    session_id = args.get("sessionId") or _new_session_id()
    if not isinstance(session_id, str) or not session_id:
        raise AdapterError("BAD_ARGS", "sessionId must be a string")

    # 「判重复 + 判名额 + 占位」三步必须原子。sidecar 有多个 worker 线程：并发的
    # session_open 各自判完再各自开 —— 于是 id 重复时后者覆盖前者（漏一个已经在跑的
    # Chromium），名额判完再开等于没判（开满 8 个之后还能继续开）。开一个浏览器要几百
    # 毫秒，这个窗口足够宽。所以先在锁里占位，真正的构造放在锁外。
    with _SESSION_LOCK:
        if session_id in _SESSIONS:
            raise AdapterError("BAD_ARGS", f"session already exists: {session_id}")
        _enforce_session_limits(kind)
        # 锁在占位时就建好：构造期占用的也是它，所以「造到一半」与「用着」互斥。
        placeholder = {"pending": True, "type": kind, "lock": threading.Lock()}
        _SESSIONS[session_id] = placeholder
    entry_lock = placeholder["lock"]

    # stealth/remote 先起属主线程，构造（含 sync_playwright 的启动）整个发生在它上面
    # —— greenlet 绑定从此指向这条线程，之后每次 fetch/close 都转交回来。static 没有
    # 线程亲和，留在调用线程即可。
    worker: _SessionWorker | None = None
    try:
        if kind == "static":
            usable, closer = _make_session(kind, args)
        else:
            worker = _SessionWorker()
            usable, closer = worker.run(lambda: _make_session(kind, args))
    except RequestCancelled:
        if worker is not None:
            worker.stop()
        with _SESSION_LOCK:
            if _SESSIONS.get(session_id) is placeholder:
                _SESSIONS.pop(session_id, None)
        raise
    except BaseException as error:
        if worker is not None:
            worker.stop()
        with _SESSION_LOCK:
            # 构造期间 close_all_sessions 可能在异常到达前已经摘走占位并放出同名 id，
            # 别的请求随后登记的新会话不能被这里无条件删掉。
            if _SESSIONS.get(session_id) is placeholder:
                _SESSIONS.pop(session_id, None)
        if isinstance(error, AdapterError):
            raise
        raise AdapterError("SESSION_OPEN_FAILED", f"{type(error).__name__}: {error}") from error

    # 最终检查与注册之间还有一小段窗口：取消如果落在检查之后、_SESSIONS 写入之前，
    # 旧路径会把会话登记进去而宿主已经拿不到 sessionId 去关。回调覆盖这段窗口；
    # 它异步执行，避免阻塞读线程，且 _close_entry 会同时处理占位/已登记两种状态。
    token = current_token()
    if token is not None:
        token.on_cancel(lambda: _schedule_session_close(session_id))

    try:
        # 构造可能耗时数百毫秒；返回后先复查，取消时刚建好的浏览器必须先关掉，绝不能
        # 插进注册表等一个永远不会到来的请求。清理任务在属主线程执行且不受取消影响。
        raise_if_cancelled()
    except RequestCancelled:
        abandoned_entry = {"closer": closer, "type": kind, "lock": entry_lock}
        if worker is not None:
            with contextlib.suppress(Exception):
                worker.run(lambda: _release_entry(abandoned_entry), cancellable=False)
            worker.stop()
        else:
            _release_entry(abandoned_entry)
        with _SESSION_LOCK:
            if _SESSIONS.get(session_id) is placeholder:
                _SESSIONS.pop(session_id, None)
        raise

    with _SESSION_LOCK:
        abandoned = placeholder.get("closed_while_pending") is True
        if abandoned:
            created_at = ""
        else:
            _SESSIONS[session_id] = {
                "session": usable,  # 真正发请求的对象
                "closer": closer,  # 关它用的对象（static 是 wrapper，浏览器是自身）
                "type": kind,
                "created_at": datetime.now(timezone.utc).isoformat(),
                # 非敏感设置摘要：在开场时把生效值记下来，session.list 不必回头去
                # 猜（凭据一类的东西永远不进这份摘要）。
                "settings": _session_settings(kind, args),
                # 同一把锁：占位时建的那把，盖回来而不是新建 —— 新建会让构造期与使用期各锁各的。
                "lock": entry_lock,
                # stealth/remote 的专属执行线程；static 为 None（见 _SessionWorker 的说明）。
                "worker": worker,
            }
            created_at = _SESSIONS[session_id]["created_at"]
    if abandoned:
        # 构造期间已经被要求关闭（sidecar 关机走的就是 close_all_sessions）：这一份刚建好的
        # 会话绝不能登记 —— 登记了就没有任何人会再去关它，浏览器进程会活过 sidecar 自己。
        abandoned_entry = {"closer": closer, "type": kind, "lock": entry_lock}
        if worker is not None:
            # 浏览器会话的 close 必须在属主线程上跑：Playwright 的同步 API 与创建它的线程
            # 绑定，跨线程调用抛 greenlet 错误，而 _release_entry 会 suppress 掉它 ——
            # 随后 stop() 又把属主线程收掉，这个 Chromium 就再没有任何线程能关。
            worker.run(lambda: _release_entry(abandoned_entry), cancellable=False)
            worker.stop()
        else:
            _release_entry(abandoned_entry)
    # 注册临界区内收到的取消可能刚好落在最后一次 raise_if_cancelled 之后：此时
    # 回调可能还没来得及跑，不能把一个已经关闭的 sessionId 当成成功返回。先把会话
    # 关掉（回调与这里幂等），再按取消语义上抛。
    if token is not None and token.cancelled:
        _close_entry(session_id)
        raise RequestCancelled("session.open was cancelled")
    return {
        "sessionId": session_id,
        "sessionType": kind,
        "createdAt": created_at,
    }


def _get_session(session_id: Any) -> dict[str, Any]:
    """按 id 取已登记的会话。

    正在构造中的条目也占着 id，所以「存在」不等于「可用」：拿到这种条目时明确报错，
    而不是让调用方在 entry["session"] 上撞 KeyError。

    :param session_id: 会话 id
    :returns: 登记条目
    :raises AdapterError: id 缺失、不存在，或该 id 还在构造中
    """
    if not isinstance(session_id, str) or not session_id:
        raise AdapterError("BAD_ARGS", "sessionId is required")
    with _SESSION_LOCK:
        entry = _SESSIONS.get(session_id)
        if entry is None:
            raise AdapterError("NO_SUCH_SESSION", f"no such session: {session_id}")
        if entry.get("pending") is True:
            raise AdapterError("NO_SUCH_SESSION", f"session {session_id} is still being created; retry shortly")
    return entry


def session_fetch(args: dict[str, Any]) -> dict[str, Any]:
    """用已开好的会话抓一个 URL。

    :param args: 协议参数
    :returns: 归一后的载荷
    :raises AdapterError: 会话不存在 / 类型不支持 / 抓取失败 / 把 static 专属的键给了浏览器会话
    """
    session_id = args.get("sessionId")
    entry = _get_session(session_id)
    session = entry["session"]
    extraction_type, css_selector, main_content_only, limit = _extraction(args)
    url = _url(args)
    # 这两枚在载荷阶段才用到；提前读一次，让协议对表看到它们不是死键。
    strip_inline_images = _strip_inline_images(args)
    include_metadata = bool(args.get("includeMetadata", False))

    # 一份会话同一时刻只服务一个请求：static 靠 entry 锁，浏览器会话靠属主线程天然串行。
    # 两种实现也都对「多线程同时用同一份会话」零容忍 —— Playwright 的同步 API 靠 greenlet
    # 一次只服务一个线程，curl_cffi 的 Session 文档原话是「一个时刻一个会话」。表现是看不懂
    # 的崩溃，甚至是上下文串台 —— 所以在结构上就不给这个可能。
    raise_if_cancelled()
    setup_failure: list[AdapterError] = []
    try:
        if entry["type"] == "static":
            with entry["lock"]:
                # 取到条目之后、拿到锁之前，close 可能已经把它摘下并关掉了。未置位时
                # 会持锁使用一份已关闭的会话，异常最终被归成 FETCH_FAILED——语义错位。
                if entry.get("closed") is True:
                    raise AdapterError("NO_SUCH_SESSION", f"no such session: {session_id}")
                raise_if_cancelled()
                # 与一次性 fetch 同一条复判：static 会话的请求不经过浏览器的 page.route，
                # 少了这一道，「Host 判完 → curl_cffi 自己再解析」之间就是敞开的。
                allowed, reason = guard.url_allowed(url)
                if not allowed:
                    raise _url_blocked_error(url, reason)
                # 方法与一次性 fetch 同源：显式 method 优先，没给时由 form/json/body
                # 推 POST，显式 GET 带体会报错。只看 form/json 的两行写法会让
                # session.fetch 的 method=PUT/DELETE 与只带 body 的请求静默落地（请求照发、
                # 语义错了），而调用方从回包上看不出这件事。
                static_method = _static_method(args)
                if static_method != "GET" and not guard.ALLOW_WRITE_METHODS:
                    raise AdapterError(
                        "WRITE_DISABLED",
                        f"{static_method} changes state on the remote side; the deployment must set "
                        f"allowWriteMethods (env {guard.ALLOW_WRITE_METHODS_ENV}) to allow it",
                    )
                static_params = _static_params(args, url)
                # extraHeaders 在浏览器那条路是请求头（上游的 extra_headers），static 这条路
                # 没有同名旋钮 —— 不合并的话它会被静默丢掉：调用成功、对端却没收到那个头。
                # 同名键以 extraHeaders 为准（它比 headers 更具体，也是浏览器侧的语义）。
                extra_headers = _header_map(args.get("extraHeaders"), "extraHeaders")
                if extra_headers is not None:
                    merged = dict(static_params.get("headers") or {})
                    merged.update(extra_headers)
                    static_params["headers"] = merged
                static_params.update(_static_request_payload(args, static_method))
                # 与一次性 fetch 同一套手动逐跳：session 的 follow_redirects="safe"
                # 只判私网，不会在跨源时收走调用方的自定义头/Cookie，也不做连接钉扎。
                response = _static_follow(static_method, url, static_params, client=session)
        else:
            # 浏览器会话的代理在开场时就定死了（见 _make_session），这里不再逐 URL
            # 覆盖 —— 覆盖的做法是新建 context，cookie 与登录态会随之清空。
            #
            # level="fetch" 是这条路径的关键：会话内每次 fetch 只认 FETCH_LEVEL_KEYS，
            # 其余键（block_ads / record_requests / headless / locale / timezone_id /
            # useragent，以及 hide_canvas / block_webrtc / allow_webgl）会被
            # validate_fetch **静默丢掉**。那些设置已经在 session.open
            # 时经 _session_browser_params 进过会话了，这里再发一遍只会制造「拧了没反应」
            # 的假象。
            params = _browser_params(args, url, level="fetch")
            params.pop("proxy", None)
            params["page_setup"] = _browser_page_setup(
                url,
                params.get("extra_headers"),
                setup_failure,
                action="session fetch",
            )
            # headers / retries 只有 static 那条路读得懂（_static_params）：浏览器会话的请求头
            # 是 extra_headers，重试则是会话构造期的 config.retries。传错了不生效，而上游连
            # 一声都不抱怨 —— 这里替它抱怨，因为「拧了没反应」正是本包在消灭的那类故障，而
            # 一句 "use extraHeaders" 是模型自己能纠正的。判在参数算完之后再抛：那个顺序让
            # py/tests/contract_probe.py 的读取记录保持完整（它按「读过哪些键」出结论）。
            #
            # 空的没给（`{}` / `[]` / null）不算写意图：模型「不带任何请求头」时传的就是空表，
            # 为它报一条错等于把一个无害的调用说成非法。
            for key, hint in (
                ("headers", "extraHeaders"),
                ("retries", "scrapling_session_open"),
                ("cookies", "scrapling_session_open"),
                ("params", "a static session"),
                ("form", "a static session"),
                ("json", "a static session"),
            ):
                if args.get(key) not in (None, {}, []):
                    raise AdapterError(
                        "BAD_ARGS",
                        f"{key} only applies to static sessions; use {hint} for a {entry['type']} session",
                    )
            # 转交到属主线程执行：greenlet 绑定在那里（见 _SessionWorker）。排队期间调用
            # 线程原地等 —— 并发的 fetch 因此天然串行，entry 锁对浏览器会话是多余的。
            worker: _SessionWorker | None = entry["worker"]
            if worker is None:  # pragma: no cover —— 浏览器条目必有属主线程
                raise AdapterError("NO_SUCH_SESSION", "session has no owner thread")
            raise_if_cancelled()
            try:
                response = worker.run(lambda: session.fetch(url, **params))
            except Exception as error:
                if setup_failure:
                    raise setup_failure[0] from error
                raise
            if setup_failure:
                # 上游吞掉 page_setup 异常后继续导航并返回页面：没有逐跳头过滤的
                # 响应不能交回调用方，尤其不能把跨源请求当成成功。
                raise setup_failure[0]
    except RequestCancelled:
        raise
    except AdapterError:
        raise
    except Exception as error:
        raise AdapterError("FETCH_FAILED", f"{type(error).__name__}: {error}") from error

    payload = to_payload(
        response,
        extraction_type=extraction_type,
        css_selector=css_selector,
        main_content_only=main_content_only,
        max_content_chars=limit,
        strip_inline_images=strip_inline_images,
        include_metadata=include_metadata,
    )
    payload["sessionId"] = args.get("sessionId")
    return payload


def session_read(args: dict[str, Any]) -> dict[str, Any]:
    """读浏览器会话当前页的正文，不再发一次请求。"""
    entry = _get_session(args.get("sessionId"))
    if entry["type"] == "static":
        raise AdapterError("BAD_ARGS", "only browser sessions keep a current page")
    extraction_type, css_selector, main_content_only, limit = _extraction(args)
    snapshot_type = args.get("snapshotType", "text")
    if not isinstance(snapshot_type, str) or snapshot_type not in {"text", "aria"}:
        raise AdapterError("BAD_ARGS", "snapshotType must be text or aria")
    worker: _SessionWorker | None = entry["worker"]
    if worker is None:  # pragma: no cover —— 浏览器条目必有属主线程
        raise AdapterError("NO_SUCH_SESSION", "session has no owner thread")
    from session_page import read_current_page

    return worker.run(
        lambda: read_current_page(
            entry["session"],
            extraction_type=extraction_type,
            css_selector=css_selector,
            main_content_only=main_content_only,
            max_content_chars=limit,
            include_metadata=bool(args.get("includeMetadata", False)),
            strip_inline_images=_strip_inline_images(args),
            snapshot_type=snapshot_type,
        )
    )


def session_act(args: dict[str, Any]) -> dict[str, Any]:
    """在一个浏览器会话的当前页上执行结构化动作。"""
    if not guard.ALLOW_BROWSER_ACTIONS:
        raise AdapterError(
            "ACTION_DISABLED",
            f"browser actions are disabled; the deployment must set {guard.ALLOW_BROWSER_ACTIONS_ENV}",
        )
    entry = _get_session(args.get("sessionId"))
    if entry["type"] == "static":
        raise AdapterError("BAD_ARGS", "only browser sessions support actions")
    max_actions = _positive_int(args.get("maxActions"), "maxActions", 20)
    if max_actions > 50:
        raise AdapterError("BAD_ARGS", "maxActions cannot exceed 50")
    timeout_ms = _bounded_int(args.get("timeoutMs"), "timeoutMs", DEFAULT_TIMEOUT_MS, MAX_TIMEOUT_MS)
    worker: _SessionWorker | None = entry["worker"]
    if worker is None:  # pragma: no cover —— 浏览器条目必有属主线程
        raise AdapterError("NO_SUCH_SESSION", "session has no owner thread")
    from session_page import run_actions

    return worker.run(
        lambda: run_actions(
            entry["session"],
            actions=args.get("actions"),
            slowly=args.get("slowly") is True,
            max_actions=max_actions,
            timeout_ms=timeout_ms,
        )
    )


_DOWNLOAD_TOKENS: dict[str, tuple[str, bool, float]] = {}
_DOWNLOAD_TOKENS_LOCK = threading.Lock()
_DOWNLOAD_TOKEN_TTL_SECONDS = 600.0
_DOWNLOAD_TOKEN_LIMIT = 1024


def _sweep_download_tokens(now: float) -> None:
    """清掉过期与超量的 token；未提交的那一类连同文件一起删。

    ``commit`` 只把条目标记成已提交、不立刻移除：Host 的 commit 请求可能已经
    落盘却在回程超时，随后按协议发 ``abort``；此时 token 还在，abort 才能删掉
    那份文件。已提交的条目过期后只清映射，文件保留（commit 已生效）。
    """
    for token, (path, committed, expires) in list(_DOWNLOAD_TOKENS.items()):
        if expires > now:
            continue
        _DOWNLOAD_TOKENS.pop(token, None)
        if not committed:
            with contextlib.suppress(OSError):
                Path(path).unlink(missing_ok=True)
    while len(_DOWNLOAD_TOKENS) > _DOWNLOAD_TOKEN_LIMIT:
        oldest = next(iter(_DOWNLOAD_TOKENS))
        path, committed, _expires = _DOWNLOAD_TOKENS.pop(oldest)
        if not committed:
            with contextlib.suppress(OSError):
                Path(path).unlink(missing_ok=True)


def download(args: dict[str, Any]) -> dict[str, Any]:
    """受门禁保护的下载入口；文件落盘后登记一个提交 token。

    Host 侧拿到结果后必须先校验字段，再发 ``download.commit``；校验失败/取消/超时
    发 ``download.abort`` 删掉这次写出的文件。token 到路径的映射只存在于本进程，
    Host 不能指定路径，abort 只能删本次下载写出的那一个文件。
    """
    result = media.download(args)
    token = uuid.uuid4().hex
    now = time.monotonic()
    with _DOWNLOAD_TOKENS_LOCK:
        _sweep_download_tokens(now)
        _DOWNLOAD_TOKENS[token] = (result["path"], False, now + _DOWNLOAD_TOKEN_TTL_SECONDS)
    return {**result, "token": token}


def _download_token(args: dict[str, Any]) -> str:
    token = args.get("token")
    if not isinstance(token, str) or not token:
        raise AdapterError("BAD_ARGS", "token is required")
    return token


def download_commit(args: dict[str, Any]) -> dict[str, Any]:
    """确认一次下载：文件保留，token 标记为已提交（重复 commit 幂等）。

    条目留在表里直到过期，是为了让「commit 已执行、回程超时、Host 改发 abort」
    这一态仍然删得掉文件；已提交的条目过期时只清映射，不动文件。
    """
    token = _download_token(args)
    with _DOWNLOAD_TOKENS_LOCK:
        entry = _DOWNLOAD_TOKENS.get(token)
        if entry is None:
            raise AdapterError("BAD_ARGS", "unknown or expired download token")
        path, _committed, expires = entry
        _DOWNLOAD_TOKENS[token] = (path, True, expires)
    return {"path": path}


def download_abort(args: dict[str, Any]) -> dict[str, Any]:
    """撤回一次下载：删掉刚写出的文件；token 未知时幂等返回。"""
    token = _download_token(args)
    with _DOWNLOAD_TOKENS_LOCK:
        entry = _DOWNLOAD_TOKENS.pop(token, None)
    if entry is not None:
        with contextlib.suppress(OSError):
            Path(entry[0]).unlink(missing_ok=True)
    return {}


def document_read(args: dict[str, Any]) -> document.DocumentReadResult:
    """PDF 文本读取入口。"""
    return document.read(args)


def screenshot(args: dict[str, Any]) -> dict[str, Any]:
    """截当前会话页；不会新建浏览器。"""
    entry = _get_session(args.get("sessionId"))
    if entry["type"] == "static":
        raise AdapterError("BAD_ARGS", "only browser sessions can take screenshots")
    image_type = args.get("imageType", "png")
    if not isinstance(image_type, str):
        raise AdapterError("BAD_ARGS", "imageType must be a string")
    selector = args.get("selector")
    if selector is not None and not isinstance(selector, str):
        raise AdapterError("BAD_ARGS", "selector must be a string or null")
    quality = args.get("quality")
    timeout_ms = _bounded_int(args.get("timeoutMs"), "timeoutMs", DEFAULT_TIMEOUT_MS, MAX_TIMEOUT_MS)
    # 部署侧的 screenshotMaxBytes 是硬上限；Host 已按 schema 收到 1..6 MiB，
    # 这里再收一次，防协议直连绕过 Host 的 schema。
    max_bytes = _bounded_int(
        args.get("maxBytes"),
        "maxBytes",
        media.DEFAULT_SCREENSHOT_MAX_BYTES,
        media.DEFAULT_SCREENSHOT_MAX_BYTES,
    )
    worker: _SessionWorker | None = entry["worker"]
    if worker is None:  # pragma: no cover —— 浏览器条目必有属主线程
        raise AdapterError("NO_SUCH_SESSION", "session has no owner thread")
    return worker.run(
        lambda: media.screenshot(
            entry["session"],
            image_type=image_type,
            full_page=args.get("fullPage") is True,
            quality=quality,
            selector=selector,
            timeout_ms=timeout_ms,
            max_bytes=max_bytes,
        )
    )


def _session_settings(kind: str, args: dict[str, Any]) -> dict[str, Any]:
    """会话的非敏感设置摘要。

    只收「这次会话是怎么配的」的开关，绝不包含 cookies、代理凭据或任何 key —— 这份
    摘要会被模型读到。静态会话没有浏览器那一组开关，逐项给 null。

    :param kind: 会话类型
    :param args: session.open 的协议参数
    :returns: 可 JSON 序列化的摘要
    """
    deployment = args.get("deployment")
    knobs = deployment if isinstance(deployment, dict) else {}
    browser = kind != "static"
    headless = args.get("headless", True)
    locale = args.get("locale")
    timezone_id = args.get("timezoneId")
    recorded = browser and (args.get("recordNetwork") is True or _knob_value(bool, knobs.get("recordRequests")) is True)
    return {
        "type": kind,
        "headless": bool(headless) if browser else None,
        "recordNetwork": recorded,
        "maxRecordedRequests": _knob_value(int, knobs.get("maxRecordedRequests")),
        "locale": locale if isinstance(locale, str) and locale else None,
        "timezone": timezone_id if isinstance(timezone_id, str) and timezone_id else None,
    }


def _session_alive(entry: dict[str, Any]) -> bool:
    """会话是否还能用：构造中的占位不算，浏览器会话还要属主线程活着。

    :param entry: 登记条目
    :returns: 是否可用
    """
    if entry.get("pending") is True:
        return False
    worker = entry.get("worker")
    if worker is not None:
        return worker.alive() is True
    return entry.get("session") is not None


def _pool_stats(entry: dict[str, Any]) -> dict[str, int] | None:
    """浏览器会话的页池统计；没有这条能力或取不到时给 None（绝不抛）。

    ``poolStats`` 是可选字段：一只已经跑完开始收尾的会话也可能在取统计的一瞬
    出错，那不该把整个 session.list 变成一次失败。

    :param entry: 登记条目
    :returns: 页池统计，或 None
    """
    if entry.get("type") == "static":
        return None
    session = entry.get("session")
    getter = getattr(session, "get_pool_stats", None)
    if not callable(getter):
        return None
    try:
        stats = getter()
    except Exception:  # noqa: BLE001 —— 统计拿不到时省略，不许让 list 整体失败
        return None
    if not isinstance(stats, dict):
        return None
    return {str(key): value for key, value in stats.items() if isinstance(value, int) and not isinstance(value, bool)}


def session_list(_args: dict[str, Any]) -> dict[str, Any]:
    """列出当前所有会话（不含任何凭据）。

    每行除 id / type / createdAt 之外还带 ``alive``、``settings``（非敏感设置摘要）与
    ``poolStats``（浏览器会话取得到页池统计时才给；取不到就省略，绝不因此让 list 失败）。

    :param _args: 协议参数，本方法不用
    :returns: 会话列表
    """
    # 字典遍历期间被别的线程插入/删除会抛 RuntimeError，而那正是 bridge 多 worker 下的
    # 常态。进锁里把清单复制出来，遍历就与并发改写无关。
    with _SESSION_LOCK:
        entries = list(_SESSIONS.items())
    rows: list[dict[str, Any]] = []
    for session_id, entry in entries:
        row: dict[str, Any] = {
            "sessionId": session_id,
            "sessionType": entry["type"],
            # 构造中的条目还没有创建时间；报空串而不是 KeyError。
            "createdAt": entry.get("created_at", ""),
            "alive": _session_alive(entry),
            "settings": entry.get("settings") or _session_settings(str(entry.get("type", "")), {}),
        }
        stats = _pool_stats(entry)
        if stats is not None:
            row["poolStats"] = stats
        rows.append(row)
    return {"sessions": rows}


def _release_entry(entry: dict[str, Any]) -> None:
    """把一个已构造好的会话条目关掉。

    :param entry: 登记条目
    """
    # suppress 而不是 try/except/pass：关不掉也不能让桥接层挂掉，而那正是 suppress 的
    # 既有语义 —— 少一层缩进，意图也一样清楚。
    with contextlib.suppress(Exception):
        entry["closer"].close() if entry["type"] != "static" else entry["closer"].__exit__(None, None, None)


def _close_entry(session_id: Any) -> None:
    """关掉一个会话并从注册表移除。

    :param session_id: 会话 id；JSON 载荷里来的，也可能是登记表的键
    """
    with _SESSION_LOCK:
        entry = _SESSIONS.pop(session_id, None)
        if entry is not None and entry.get("pending") is True:
            # 墓碑必须与 pop 在同一个临界区：session_open 是在 _SESSION_LOCK 里读它的。
            # 写在锁外会留下这个时序 —— 这里已 pop 并释放锁，构造方接着在锁内读到 False
            # 并把建好的会话登记回 _SESSIONS，之后才轮到写 True，那条会话就没人关了。
            entry["closed_while_pending"] = True
        elif entry is not None:
            # 已构造好的条目：置位与摘除同一临界区，之后抢到 entry 锁的 fetch 会看到它。
            entry["closed"] = True
    if entry is None:
        return
    if entry.get("pending") is True:
        # 还没构造完：构造方自己会在成功时覆盖这一条，或在失败时把它摘掉。这里不能碰
        # closer —— 它还不存在。但墓碑已经留下：构造方一会儿会把建好的会话登记回来，
        # 那一步要看见这次关闭，否则刚建好的浏览器没有任何人会再去关它。
        return
    worker: _SessionWorker | None = entry.get("worker")
    if worker is not None:
        # 浏览器会话的 close 是一次 Playwright 远端调用，必须在属主线程上做；转交进去
        # 还天然排在在途 fetch 之后 —— 「抓取进行中收到 close」会等抓取落地再关，而
        # 不是把一次正在跑的抓取从底下抽走。
        try:
            worker.run(lambda: _release_entry(entry), cancellable=False)
        except AdapterError:
            # 属主线程已停止（或让不出执行权）：远端关闭已经做不到，至少直接尽力释放
            # 本地句柄，不能让 closer 永远没人调。
            _release_entry(entry)
        finally:
            worker.stop()
        return
    # static 没有属主线程，用 entry 锁：否则「抓取进行中收到 close」会把一次正在跑的
    # 抓取从底下抽走，而 close 这条路径看到的是一个已经拆掉的会话。
    with entry["lock"]:
        _release_entry(entry)


def session_close(args: dict[str, Any]) -> dict[str, Any]:
    """关掉一个会话。

    :param args: 协议参数
    :returns: 关闭结果
    """
    session_id = args.get("sessionId")
    # _get_session 已确认它是非空字符串；这里直接用它，而 _close_entry 的入参标 Any 是因为
    # 两个调用来源不同 —— 本条路径来自 JSON 载荷，close_all_sessions 来自登记表的键。
    _get_session(session_id)
    _close_entry(session_id)
    return {"sessionId": session_id, "closed": True}


def session_network(args: dict[str, Any]) -> dict[str, Any]:
    """读一个已开会话记下的网络历史。

    记录是**会话构造期**的开关：部署侧那枚是默认值，模型可以在 ``session.open`` 时用
    ``recordNetwork`` 为本会话打开。逐次 fetch 传不上去（见 SESSION_ONLY_KEYS）。所以没开
    记录时报一句可读的错，而不是回一个空列表 —— 「没开记录」与「这次没抓到接口」是两件
    要采取不同行动的事。

    :param args: 协议参数
    :returns: 命中的网络条目
    :raises AdapterError: 会话不存在 / 静态会话没有网络历史 / 这个会话没开记录
    """
    session_id = args.get("sessionId")
    entry = _get_session(session_id)
    if entry["type"] == "static":
        raise AdapterError("BAD_ARGS", "static sessions keep no network history")
    query = _network_read(args)
    recorder = getattr(entry["session"], "network", None)
    if recorder is None or not getattr(recorder, "enabled", False):
        raise AdapterError(
            "NETWORK_NOT_RECORDED",
            "this session is not recording requests; open it with recordNetwork:true "
            "(or set the deployment knob recordRequests) to keep its history",
        )
    worker: _SessionWorker | None = entry["worker"]
    if worker is None:  # pragma: no cover —— 浏览器条目必有属主线程
        raise AdapterError("NO_SUCH_SESSION", "session has no owner thread")
    matches, count = worker.run(lambda: _network_summary_with_count(recorder, query=query))
    return {"sessionId": session_id, "count": count, "matches": matches}


def _state_path(args: dict[str, Any]) -> str:
    """解析会话状态文件的落点。

    目录**只从部署命名空间取**，因为这是**写文件**的能力：让模型选路径等于给它一个任意文件
    写入口（写到某个被 source 的脚本里就够了）。模型只能给这个名字，且必须是那个目录下的
    直接子项。

    0.5.4 起上游自己也会再判一次：``save_state`` / ``load_state`` 只接受状态目录
    （``SCRAPLING_STATE_DIR``，默认 ``.scrapling_sessions/``）下的**裸文件名**且后缀必须是
    ``.json``。Host 在拉起 sidecar 时把部署目录写进那枚环境变量，所以这里的绝对路径与上游的
    落点是同一个；两处分叉时由 :func:`_session_state` 在调用前拒绝，不静默写到别处。

    :param args: 协议参数
    :returns: 状态文件的绝对路径
    :raises AdapterError: 部署没配目录，或名字不是纯文件名
    """
    deployment = args.get("deployment")
    directory = deployment.get("sessionStateDir") if isinstance(deployment, dict) else None
    if not isinstance(directory, str) or not directory:
        raise AdapterError(
            "STATE_DISABLED",
            "this deployment has no sessionStateDir configured; browser login state cannot be saved or loaded",
        )
    name = args.get("name")
    if not isinstance(name, str) or not name:
        raise AdapterError("BAD_ARGS", "name is required")
    # NUL 让 `Path(name).name` 仍然等于 name，却能进到后面的文件调用里：那一层会以一条
    # 语焉不详的错误收场，而不是在这里点名说清。
    if name != Path(name).name or name.startswith(".") or "\x00" in name:
        raise AdapterError("BAD_ARGS", f"name must be a plain file name, got {name!r}")
    stem = name[:-5] if name.lower().endswith(".json") else name
    return str(Path(directory) / f"{stem}.json")


def _upstream_state_dir() -> Path:
    """上游解析出的状态目录（``SCRAPLING_STATE_DIR`` 在 scrapling 导入时求值一次）。

    :returns: 上游真正会写文件的那个目录
    """
    from scrapling.engines._browsers._base import _STATE_DIR

    return Path(_STATE_DIR)


def _session_state(args: dict[str, Any], *, saving: bool) -> dict[str, Any]:
    """存取浏览器会话的登录态。

    0.5 起上游提供 ``save_state`` / ``load_state``（Playwright 兼容的 JSON：cookie、
    localStorage、IndexedDB），于是「登录一次、下次复用」不必再让模型把站点爬两遍。
    0.5.4 起这两条只收裸文件名，目录由 ``SCRAPLING_STATE_DIR`` 决定：本函数把部署目录与上游
    目录对齐之后，只把**文件名的最后一段**交给上游，自己的临时文件与原子替换仍按绝对路径做。

    :param args: 协议参数
    :param saving: True 存、False 取
    :returns: 落点与结果
    :raises AdapterError: 会话不存在 / 静态会话没有浏览器状态 / 落点非法 / 目录与上游不一致 / 上游报错
    """
    session_id = args.get("sessionId")
    entry = _get_session(session_id)
    if entry["type"] == "static":
        raise AdapterError("BAD_ARGS", "static sessions have no browser state")
    raise_if_cancelled()
    target_path = Path(_state_path(args))
    upstream_dir = _upstream_state_dir()
    if target_path.parent.resolve() != upstream_dir:
        # 两侧目录必须是同一个：不一致时交给上游只会按它自己的目录写，用户配的那个目录里
        # 什么都不会出现，而调用还报成功。这里直接失败，并把修法说清。
        # 两处绝对路径都不进文案：这条错误会回到模型侧，宿主目录属于部署信息。
        raise AdapterError(
            "STATE_FAILED",
            "Scrapling's state directory does not match sessionStateDir; restart the host so the "
            "sidecar picks up SCRAPLING_STATE_DIR",
        )
    if saving:
        # Playwright 的 save_state 不创建父目录：目录缺失时抛 FileNotFoundError，落进下面的
        # 映射会被说成「文件不存在」。downloads/ 由 media.download 自建，登录态目录在这里
        # 补齐同一待遇；建不出来（权限、父级是文件等）让它以原始异常类型进 STATE_FAILED，
        # 文案里分得清是目录这一层的问题。
        target_path.parent.mkdir(parents=True, exist_ok=True)
    worker: _SessionWorker | None = entry["worker"]
    if worker is None:  # pragma: no cover —— 浏览器条目必有属主线程
        raise AdapterError("NO_SUCH_SESSION", "session has no owner thread")
    session = entry["session"]
    temporary: Path | None = None
    backup: Path | None = None
    try:
        if saving:
            # 先写同目录临时名，取消检查通过后再原子替换目标：这样取消发生在
            # save_state 写盘途中时，旧状态文件仍原样保留，临时文件由 finally 清掉。
            # 临时名同样要落在上游的规则里：裸文件名 + `.json` 后缀，否则上游直接拒绝。
            temporary = target_path.with_name(f".{target_path.stem}.{uuid.uuid4().hex}.part.json")
            # 先取出裸文件名：mypy 看不进闭包里对 `temporary` 的收窄，而这一层要传的正是一段字符串。
            temporary_name = temporary.name
            worker.run(lambda: session.save_state(temporary_name))
            # 登录态文件是凭据一类的东西（cookie / localStorage / IndexedDB），写到磁盘后
            # 收到 0600。Windows 上 chmod 只动只读位，失败也不该让存取整体失败。
            with contextlib.suppress(OSError):
                temporary.chmod(0o600)
            raise_if_cancelled()
            # 替身/上游若不落文件，保持旧的「调用成功即成功」语义；真实 save_state 会写。
            if temporary.exists():
                if target_path.exists():
                    backup = target_path.with_name(f".{target_path.stem}.{uuid.uuid4().hex}.bak")
                    shutil.copy2(target_path, backup)
                    with contextlib.suppress(OSError):
                        backup.chmod(0o600)
                    raise_if_cancelled()
                os.replace(temporary, target_path)
                temporary = None
                try:
                    raise_if_cancelled()
                except RequestCancelled:
                    # 已替换但宿主已丢弃响应：有旧文件就恢复，没有就删掉这次新建的。
                    if backup is not None:
                        with contextlib.suppress(OSError):
                            os.replace(backup, target_path)
                        backup = None
                    else:
                        with contextlib.suppress(OSError):
                            target_path.unlink(missing_ok=True)
                    raise
                if backup is not None:
                    with contextlib.suppress(OSError):
                        backup.unlink(missing_ok=True)
                        backup = None
        else:
            worker.run(lambda: session.load_state(target_path.name))
            raise_if_cancelled()
    except RequestCancelled:
        raise
    except FileNotFoundError as error:
        if saving:
            # save 路径的 FileNotFoundError 只能是目录在 mkdir 之后又不可用（竞态、权限）：
            # 与 load 的「文件还没存过」是两件事，采取的行动不同，不能共用一句文案。
            raise AdapterError("STATE_FAILED", f"state directory is not usable: {target_path.parent}") from error
        # 上游的原文里带着**宿主绝对路径**（「[Errno 2] No such file or directory:
        # '/Users/…/login.json'」）：那是部署的信息，对模型既没用又是泄露。点名
        # 那个模型自己给的文件名就够了。
        raise AdapterError("STATE_FAILED", f"state file does not exist: {target_path.name}") from error
    except json.JSONDecodeError as error:
        raise AdapterError("STATE_FAILED", f"state file is not valid JSON: {target_path.name}") from error
    except Exception as error:  # 上游的其余文件/JSON 错误一律翻成可路由的码
        raise AdapterError("STATE_FAILED", f"{type(error).__name__}: {error}") from error
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
        if backup is not None:
            with contextlib.suppress(OSError):
                backup.unlink(missing_ok=True)
    return {"sessionId": session_id, "path": str(target_path), "saved": saving}


def session_state_save(args: dict[str, Any]) -> dict[str, Any]:
    """把会话的登录态存成一个文件。

    :param args: 协议参数
    :returns: 落点与结果
    """
    return _session_state(args, saving=True)


def session_state_load(args: dict[str, Any]) -> dict[str, Any]:
    """把一个状态文件载入会话（载入后要重新抓一次页面才用上它）。

    :param args: 协议参数
    :returns: 落点与结果
    """
    return _session_state(args, saving=False)


def close_all_sessions() -> None:
    """关掉全部会话。进程退出与 sidecar 重启时调用。

    浏览器会话留着不管的话，Chromium 进程会活过 sidecar 本身。逐个隔离：一条会话
    关不掉时仍要把其余的关完，不然一个坏条目会带着全部浏览器进程一起漏掉。
    """
    for session_id in list(_SESSIONS):
        try:
            _close_entry(session_id)
        except Exception as error:  # noqa: BLE001 —— 单个会话的失败不能中断其余会话关闭
            print(
                f"[sessions] failed to close {session_id}: {type(error).__name__}: {error}",
                file=sys.stderr,
            )


# 爬虫放在独立模块：它要 import 本模块的 AdapterError，放进来就得绕开循环依赖。
from crawl import METHODS as CRAWL_METHODS  # noqa: E402

METHODS.update(
    {
        "guard.configure": guard_configure,
        "session.open": session_open,
        "session.fetch": session_fetch,
        "session.list": session_list,
        "session.close": session_close,
        "session.network": session_network,
        "session.read": session_read,
        "session.act": session_act,
        "download": download,
        "download.commit": download_commit,
        "download.abort": download_abort,
        "screenshot": screenshot,
        "session.state_save": session_state_save,
        "session.state_load": session_state_load,
    }
)
METHODS.update(CRAWL_METHODS)
