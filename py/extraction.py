"""选择器查询与字段抽取的纯函数。

只做 HTML 到 Python 值的转换；不读环境、不发请求、不处理 protocol 帧。
`adapters.select` 负责参数错误码，`locate`/`links` 复用这里的查询与序列化。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, Iterable, NoReturn, cast

_URL_ATTRIBUTES = frozenset({"href", "src", "action"})

# 内容预算的对外合同是「整个 sidecar 响应帧」，由 bridge 的最终 gate 精确执行；
# 这里保留同一组上下界，供各适配器在进入工作前先拒绝明显不可能的请求。
DEFAULT_MAX_CONTENT_CHARS = 200_000
MIN_CONTENT_CHARS = 128
MAX_CONTENT_CHARS = 8 * 1024 * 1024
MAX_LIMIT = 10_000
MAX_LINK_PROCESS_STEPS = 32
MAX_LINK_PROCESS_PATTERN_CHARS = 2048

# 这些异常类型来自 cssselect / lxml / re，统一归成「输入里的选择器或正则写错了」。
# 不能把所有异常都归成 BAD_ARGS：抓取/存储故障必须继续走 FETCH_FAILED。
_BAD_SELECTOR_NAMES = frozenset(
    {
        "SelectorSyntaxError",
        "ExpressionError",
        "XPathError",
        "XPathEvalError",
        "XPathSyntaxError",
    }
)


def _resolve_url(page: Any, value: str) -> str:
    """把相对地址拼成绝对地址；空值或拼不出来时保留原值。

    只吞 URL 解析本身的错误（``ValueError`` / ``TypeError``）。``page`` 没有
    ``urljoin`` 时退到标准库，让「页面对象形状不对」不再被伪装成「地址拼不出来」。
    """
    if not value:
        return value
    try:
        join = getattr(page, "urljoin", None)
        if callable(join):
            return str(join(value))
        from urllib.parse import urljoin

        return urljoin(str(getattr(page, "url", "") or ""), value)
    except TypeError, ValueError:
        return value


def _raise_if_bad_selector(error: BaseException, selector: str, kind: str) -> NoReturn:
    """把 CSS/XPath/正则的语法错误归成 ValueError，其余异常原样放行。"""
    if isinstance(error, re.error) or type(error).__name__ in _BAD_SELECTOR_NAMES:
        raise ValueError(f"invalid {kind} selector: {selector!r}: {error}") from error
    raise error


def _query_type(query_type: str | None, use_xpath: bool) -> str:
    """把旧的 ``useXpath`` 布尔值归一到 queryType：显式 queryType 优先，其次 useXpath，最后 css。"""
    return query_type or ("xpath" if use_xpath else "css")


def query_nodes(
    page: Any,
    selector: str,
    query_type: str | None = None,
    *,
    use_xpath: bool = False,
    partial: bool = False,
    case_sensitive: bool = False,
    clean_match: bool = True,
    similarity_threshold: float = 0.2,
    ignore_attributes: Iterable[str] = ("href", "src"),
    match_text: bool = False,
) -> tuple[list[Any], str]:
    """按 queryType 返回节点列表与一条可读说明。

    ``similar`` 无种子时返回空列表与说明，绝不回退成整页。
    """
    if not isinstance(selector, str) or not selector:
        raise ValueError("selector is required")
    kind = _query_type(query_type, use_xpath)
    if kind == "css":
        try:
            return list(page.css(selector)), ""
        except Exception as error:  # noqa: BLE001 —— 只按类型名区分语法错误与运行故障
            _raise_if_bad_selector(error, selector, "css")
    if kind == "xpath":
        try:
            return list(page.xpath(selector)), ""
        except Exception as error:  # noqa: BLE001 —— 只按类型名区分语法错误与运行故障
            _raise_if_bad_selector(error, selector, "xpath")
    if kind == "text":
        found = page.find_by_text(
            selector,
            first_match=False,
            partial=partial,
            case_sensitive=case_sensitive,
            clean_match=clean_match,
        )
        return list(found or []), ""
    if kind == "regex":
        try:
            found = page.find_by_regex(
                selector,
                first_match=False,
                case_sensitive=case_sensitive,
                clean_match=clean_match,
            )
        except Exception as error:  # noqa: BLE001 —— re.error 归 BAD_ARGS，其余放行
            _raise_if_bad_selector(error, selector, "regex")
        return list(found or []), ""
    if kind == "similar":
        seeds = list(page.xpath(selector) if use_xpath else page.css(selector))
        if not seeds:
            return [], "similar seed matched nothing"
        found = seeds[0].find_similar(
            similarity_threshold=similarity_threshold,
            ignore_attributes=list(ignore_attributes),
            match_text=match_text,
        )
        return list(found or []), ""
    raise ValueError(f"unknown queryType: {kind}")


def serialize_match(
    node: Any,
    *,
    page: Any,
    attribute: str | None = None,
    include_attributes: bool = False,
    include_html: bool = False,
    resolve_urls: bool = False,
) -> dict[str, Any]:
    """把一条元素/文本节点归一成匹配载荷。

    ``attribute`` 缺失时不再写空串：空串与「属性真的等于空」不可区分，字段路径已经
    用 ``None`` 表示缺失，匹配路径必须与它同义。``includeHtml`` 也不再被 ``attribute``
    短路：两者是独立的展示开关。
    """
    item: dict[str, Any] = {"tag": str(getattr(node, "tag", "") or "")}
    if attribute:
        if attribute in node.attrib:
            value = str(node.attrib[attribute])
            item["value"] = _resolve_url(page, value) if resolve_urls and attribute in _URL_ATTRIBUTES else value
    else:
        item["text"] = str(node.get_all_text(strip=True))
    if include_html:
        item["html"] = str(node.html_content)
    if include_attributes:
        attributes = {str(key): str(value) for key, value in node.attrib.items()}
        if resolve_urls:
            attributes = {
                key: _resolve_url(page, value) if key in _URL_ATTRIBUTES else value for key, value in attributes.items()
            }
        item["attributes"] = attributes
    return item


def _field_spec(spec: Any) -> tuple[str, str, str | None, bool, str]:
    """把字段描述归一成 (selector, mode, attribute, all, selectorType)。

    默认语义是**相对当前记录**的 CSS。以 ``/`` 或 ``//`` 开头的 XPath 是文档级查询，
    必须显式写 ``selectorType: "xpath-document"``；不静默改写，否则同一份字段表在
    「逐条记录」与「整页取第一个」之间切换而调用方毫无察觉。
    """
    selector: str
    mode: str
    attribute: str | None
    many: bool
    selector_type: str | None
    if isinstance(spec, str):
        selector, mode, attribute, many, selector_type = spec, "text", None, False, None
    elif isinstance(spec, dict):
        raw_selector = spec.get("selector")
        if not isinstance(raw_selector, str) or not raw_selector:
            raise ValueError("field selector is required")
        selector = raw_selector
        attribute = spec.get("attribute")
        if attribute is not None and not isinstance(attribute, str):
            raise ValueError("field attribute must be a string or null")
        if attribute == "":
            raise ValueError("field attribute must not be empty")
        raw_mode = spec.get("mode")
        if raw_mode is not None and not isinstance(raw_mode, str):
            raise ValueError("field mode must be a string")
        mode = raw_mode or ("attribute" if attribute else "text")
        if mode not in ("text", "html", "attribute"):
            raise ValueError(f"unknown field mode: {mode}")
        if mode == "attribute" and not attribute:
            raise ValueError("attribute mode requires an attribute name")
        if mode != "attribute" and attribute is not None:
            raise ValueError("field attribute is only valid with mode='attribute'")
        raw_many = spec.get("all")
        if raw_many is not None and not isinstance(raw_many, bool):
            raise ValueError("field all must be a boolean")
        many = bool(raw_many)
        raw_type = spec.get("selectorType")
        if raw_type is not None and not isinstance(raw_type, str):
            raise ValueError("field selectorType must be a string")
        if raw_type is not None and raw_type not in ("css", "xpath", "xpath-document"):
            raise ValueError(f"unknown field selectorType: {raw_type}")
        selector_type = raw_type
    else:
        raise ValueError("field spec must be a string or an object")
    if not selector:
        raise ValueError("field selector is required")
    if selector_type is None:
        if selector.startswith("/"):
            raise ValueError(
                "field selector starting with '/' is document-level XPath; set selectorType='xpath-document' to opt in"
            )
        selector_type = "xpath" if selector.startswith(".//") or selector.startswith("./") else "css"
    if selector_type == "css" and selector.startswith("/"):
        raise ValueError("CSS field selector must not start with '/'; use selectorType='xpath-document'")
    if selector_type == "xpath" and not selector.startswith("."):
        raise ValueError(
            "relative XPath field selector must start with '.'; use selectorType='xpath-document' for '//' or '/'"
        )
    if selector_type == "xpath-document" and not selector.startswith("/"):
        raise ValueError("xpath-document field selector must start with '/'")
    return selector, mode, attribute if isinstance(attribute, str) else None, many, selector_type


def _select_field_nodes(node: Any, selector: str, selector_type: str) -> list[Any]:
    """按归一后的 selectorType 在当前记录上执行字段查询。"""
    if selector_type == "css":
        return list(node.css(selector))
    return list(node.xpath(selector))


def _field_value_normalized(
    node: Any,
    selector: str,
    selector_type: str,
    mode: str,
    attribute: str | None,
    many: bool,
    *,
    page: Any,
    resolve_urls: bool,
) -> Any:
    """取一个字段的值；缺失给 None，all=true 时给与命中节点等长的列表。"""
    found = _select_field_nodes(node, selector, selector_type)
    if many:
        # 保留 None 占位：列表下标必须与命中节点一一对应，否则模型无法把 ids 与 texts
        # 对齐。缺失属性是 None，不是「这个节点不存在」。
        return [_field_scalar(item, mode, attribute, page, resolve_urls) for item in found]
    if not found:
        return None
    # 单值模式取**首个命中节点**的值；首个节点缺属性时返回 None，不跳到后面的节点。
    return _field_scalar(found[0], mode, attribute, page, resolve_urls)


def field_value(
    node: Any,
    spec: Any,
    *,
    page: Any,
    resolve_urls: bool = False,
) -> Any:
    """取一个字段的值；字段描述的校验与查询语义见 :func:`_field_spec`。"""
    selector, mode, attribute, many, selector_type = _field_spec(spec)
    return _field_value_normalized(
        node,
        selector,
        selector_type,
        mode,
        attribute,
        many,
        page=page,
        resolve_urls=resolve_urls,
    )


def _field_scalar(
    item: Any,
    mode: str,
    attribute: str | None,
    page: Any,
    resolve_urls: bool,
) -> Any:
    """从一个命中节点取 text/html/attribute 值；属性缺席给 None。"""
    if mode == "html":
        return str(item.html_content)
    if mode == "attribute":
        if attribute not in item.attrib:
            return None
        text = str(item.attrib[attribute])
        return _resolve_url(page, text) if resolve_urls and (attribute or "") in _URL_ATTRIBUTES else text
    return str(item.get_all_text(strip=True))


def collect_fields(
    nodes: Iterable[Any],
    fields: dict[Any, Any],
    *,
    page: Any,
    resolve_urls: bool = False,
) -> list[dict[str, Any]]:
    """把记录节点按字段表收成行。

    内容预算不在这里执行：对外合同是「整个 sidecar 响应帧」，只有 bridge 知道帧外壳
    （id/ok/result）的真实长度。这里只负责把值取全，超预算由最终 gate 收缩。
    """
    if not isinstance(fields, dict) or not fields:
        raise ValueError("fields must be a non-empty object")
    normalized: list[tuple[str, str, str, str | None, bool, str]] = []
    for name, spec in fields.items():
        selector, mode, attribute, many, selector_type = _field_spec(spec)
        normalized.append((str(name), selector, mode, attribute, many, selector_type))
    names = [item[0] for item in normalized]
    if len(set(names)) != len(names):
        # 1 与 "1" 在 JSON 对象里是同一个键；先拒绝，避免 A 被 B 静默覆盖而预算还按两列算。
        raise ValueError("field names must be unique after string conversion")
    rows: list[dict[str, Any]] = []
    for node in nodes:
        row: dict[str, Any] = {}
        for name, selector, mode, attribute, many, selector_type in normalized:
            row[name] = _field_value_normalized(
                node,
                selector,
                selector_type,
                mode,
                attribute,
                many,
                page=page,
                resolve_urls=resolve_urls,
            )
        rows.append(row)
    return rows


def _similarity_threshold(value: Any) -> float:
    """校验 ``similarityThreshold``：0..1 的实数，显式 null 也按缺省 0.2 处理。

    直接 ``float(args.get(...))`` 会在模型显式传 ``null`` 时抛 ``TypeError``（键在、值是 None），
    而 ``adapters._wrap_extraction`` 只把 ``ValueError`` 归成 ``BAD_ARGS`` —— ``TypeError``
    会一路穿到 bridge 的兜底分支变成 ``FETCH_FAILED``，错误码与成因对不上。
    """
    if value is None:
        return 0.2
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1:
        raise ValueError("similarityThreshold must be a number between 0 and 1")
    return float(value)


def _ignore_attributes(value: Any) -> tuple[str, ...]:
    """校验 ``ignoreAttributes``：字符串数组；未给时用默认的 href/src。

    不校验的后果是静默错误：字符串 ``"href"`` 会被 ``list(...)`` 拆成 ``['h','r','e','f']``，
    dict 会被拆成键名列表 —— 两种都变成一组不存在的属性名，``find_similar`` 不会报错。
    """
    if value is None:
        return ("href", "src")
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise ValueError("ignoreAttributes must be an array of strings")
    return tuple(value)


def locate(args: dict[str, Any]) -> dict[str, Any]:
    """定位元素并返回生成选择器；不发网络请求，不写 adaptive 指纹。

    ``maxContentChars`` 只在这里做入口校验，真正的收缩由 bridge 对最终响应帧执行：
    帧外壳（id/ok/result）与每条 item 的固定结构都占字符，只有 bridge 量得准。
    """
    from scrapling.parser import Selector

    html = args.get("html")
    if not isinstance(html, str):
        raise ValueError("html must be a string")
    selector = args.get("selector")
    if not isinstance(selector, str) or not selector:
        raise ValueError("selector is required")
    url = args.get("url")
    if url is not None and not isinstance(url, str):
        raise ValueError("url must be a string or null")
    query_type = args.get("queryType")
    if query_type is not None:
        if not isinstance(query_type, str):
            raise ValueError("queryType must be a string")
        if query_type not in ("css", "xpath", "text", "regex", "similar"):
            raise ValueError(f"unknown queryType: {query_type}")
    # 缺省留 None 交给 query_nodes 归一：显式 queryType 优先，其次 useXpath，最后 css。
    # 这里先落成 "css" 会让调用方传的 useXpath 永远失效（"//p" 被当 CSS 选择器，命中 0）。
    limit = _positive_int(args.get("limit"), "limit", 200, maximum=MAX_LIMIT)
    _content_budget(args.get("maxContentChars"))
    include_ancestors = bool(args.get("includeAncestors", True))
    generate_selectors = bool(args.get("generateSelectors", True))
    page = Selector(html, url=url or "")
    nodes, notice = query_nodes(
        page,
        selector,
        query_type,
        use_xpath=bool(args.get("useXpath", False)),
        partial=bool(args.get("partial", False)),
        case_sensitive=bool(args.get("caseSensitive", False)),
        clean_match=bool(args.get("cleanMatch", True)),
        similarity_threshold=_similarity_threshold(args.get("similarityThreshold")),
        ignore_attributes=_ignore_attributes(args.get("ignoreAttributes")),
        match_text=bool(args.get("matchText", False)),
    )
    matches: list[dict[str, Any]] = []
    for node in nodes:
        if len(matches) >= limit:
            break
        matches.append(
            {
                "tag": str(getattr(node, "tag", "") or ""),
                "text": str(node.get_all_text(strip=True)),
                "attributes": {str(key): str(value) for key, value in node.attrib.items()},
                "cssSelector": str(node.generate_css_selector) if generate_selectors else "",
                "xpathSelector": str(node.generate_xpath_selector) if generate_selectors else "",
                "fullCssSelector": str(node.generate_full_css_selector) if generate_selectors else "",
                "fullXpathSelector": str(node.generate_full_xpath_selector) if generate_selectors else "",
                "ancestors": (
                    [
                        {
                            "tag": str(getattr(ancestor, "tag", "") or ""),
                            "attributes": {str(key): str(value) for key, value in ancestor.attrib.items()},
                        }
                        for ancestor in node.iterancestors()
                    ]
                    if include_ancestors
                    else []
                ),
            }
        )
    return {
        "count": len(nodes),
        "truncated": len(nodes) > len(matches),
        "matches": matches,
        "notice": notice,
    }


def _next_reason(
    text: str,
    url: str,
    *,
    rel: str = "",
    aria: str = "",
    classes: str = "",
    alt: str = "",
) -> str:
    """给分页候选一个可读的结构化原因；没有命中或明确是上一页时给空串。"""
    rel_tokens = {token.lower() for token in rel.split()}
    if "next" in rel_tokens:
        return "rel:next"
    if rel_tokens & {"prev", "previous"}:
        return ""
    aria_label = aria.strip().lower()
    if "next" in aria_label or "下一页" in aria or "下页" in aria:
        return "aria:next"
    if any(token in aria_label for token in ("prev", "previous", "上一页", "上页")):
        return ""
    class_tokens = {token.lower() for token in classes.split()}
    if any("next" in token for token in class_tokens):
        return "class:next"
    alt_text = alt.strip().lower()
    if "next" in alt_text or "下一页" in alt or "下页" in alt:
        return "alt:next"
    lowered = text.lower()
    if "prev" in lowered or "previous" in lowered or "上一页" in text or "前一页" in text:
        return ""
    if "load more" in lowered:
        return "text:load more"
    if "next" in lowered:
        return "text:next"
    if "下一页" in text or "下页" in text or "后一页" in text:
        return "text:next-zh"
    if "more" in lowered:
        return "text:more"
    if text.strip() in {"→", "›", "»"}:
        return "text:arrow"
    lowered_url = url.lower()
    if "page=" in lowered_url:
        return "url:page"
    if "/page/" in lowered_url:
        return "url:page-path"
    if "offset=" in lowered_url:
        return "url:offset"
    return ""


def links(args: dict[str, Any]) -> dict[str, Any]:
    """对已有 HTML 跑 LinkExtractor，并给出过滤版与原始版分页候选。"""
    from scrapling.parser import Selector
    from scrapling.spiders import LinkExtractor

    # 上游没有显式导出这两个名字，但 LinkExtractor 的 canonicalize 路径自己就在用。
    from scrapling.spiders.links import (  # type: ignore[attr-defined]
        canonicalize_url,
        safe_url_string,
    )

    html = args.get("html")
    if not isinstance(html, str):
        raise ValueError("html must be a string")
    base_url = args.get("baseUrl")
    if base_url is not None and not isinstance(base_url, str):
        raise ValueError("baseUrl must be a string or null")
    page = Selector(html, url=base_url or "")
    limit = _positive_int(args.get("limit"), "limit", 200, maximum=MAX_LIMIT)
    _content_budget(args.get("maxContentChars"))
    find_next = bool(args.get("findNext", True))
    options: dict[str, Any] = {}
    for source, target in (
        ("allow", "allow"),
        ("deny", "deny"),
        ("allowDomains", "allow_domains"),
        ("denyDomains", "deny_domains"),
        ("restrictCss", "restrict_css"),
        ("restrictXpath", "restrict_xpath"),
        ("tags", "tags"),
        ("attrs", "attrs"),
        ("denyExtensions", "deny_extensions"),
    ):
        value = args.get(source)
        if value is not None:
            options[target] = value
    for source, target in (
        ("canonicalize", "canonicalize"),
        ("strip", "strip"),
        ("keepFragment", "keep_fragment"),
    ):
        value = args.get(source)
        if isinstance(value, bool):
            options[target] = value
    process = _link_process(args.get("process"))
    if process is not None:
        options["process"] = process
    try:
        extractor = LinkExtractor(**options)
    except Exception as error:
        raise ValueError(f"invalid link rule: {error}") from error
    # 上游把注解写成 Response，实际只读 .url 与 .css；传 Selector 实测可用。
    urls = list(extractor.extract(cast(Any, page)))
    truncated = len(urls) > limit
    kept = urls[:limit]

    def identity(url: str) -> str:
        """把候选 URL 归一成与 LinkExtractor 相同的形状，再与主列表比成员。"""
        try:
            return safe_url_string(
                canonicalize_url(
                    url,
                    keep_fragments=bool(options.get("keep_fragment", False)),
                ),
                encoding=str(getattr(page, "encoding", "") or "utf-8"),
            )
        except TypeError, ValueError:
            return url

    filtered_urls = {identity(url) for url in urls}

    def processed_identity(url: str) -> str:
        """对候选先跑与主提取同一份 process，再做 LinkExtractor 的归一形状。"""
        processed = process(url) if process is not None else url
        if not processed:
            return ""
        return identity(processed)

    raw_all: list[dict[str, str]] = []
    seen: set[str] = set()
    if find_next:
        for element in page.css("a, area"):
            href = element.attrib.get("href")
            if not href:
                continue
            text = str(element.get_all_text(strip=True))
            reason = _next_reason(
                text,
                href,
                rel=str(element.attrib.get("rel", "")),
                aria=str(element.attrib.get("aria-label", "")),
                classes=str(element.attrib.get("class", "")),
                alt=str(element.attrib.get("alt", "")),
            )
            if not reason:
                continue
            # href 来自被抓页面（不可信输入）：`http://[` 这类值会让 urljoin 抛 ValueError，
            # 而这条路径上的异常会被 _wrap_extraction 归成 BAD_ARGS —— 参数其实没问题，
            # 是页面内容坏了。复用 _resolve_url 的兜底（拼不出来就保留原值）。
            url = _resolve_url(page, href)
            if url in seen:
                continue
            seen.add(url)
            raw_all.append({"url": url, "text": text, "reason": reason})
    # 原始版：把页面上所有看起来像分页的链接都交出来，明确标记不可自动访问。
    raw_truncated = len(raw_all) > limit
    raw = [{**item, "unfiltered": True, "autoFollowable": False} for item in raw_all[:limit]]
    # 过滤版：与主链接列表同一套规则。主列表已经跑过 LinkExtractor，成员判定直接用它
    # 的结果，避免在这里复制一份 allow/deny/域名/restrict/tags/attrs 的判断。
    filtered_all: list[dict[str, Any]] = []
    filtered_seen: set[str] = set()
    for item in raw_all:
        normalized = processed_identity(item["url"])
        if not normalized or normalized not in filtered_urls or normalized in filtered_seen:
            continue
        filtered_seen.add(normalized)
        filtered_all.append({**item, "url": normalized})
    filtered_truncated = len(filtered_all) > limit
    filtered = filtered_all[:limit]
    return {
        "count": len(urls),
        "truncated": truncated,
        "links": [{"url": url} for url in kept],
        "nextCandidates": filtered,
        "nextCandidatesTruncated": filtered_truncated,
        "rawNextCandidates": raw,
        "rawNextCandidatesTruncated": raw_truncated,
    }


def _link_process(value: Any) -> Callable[[str], str | None] | None:
    """把声明的链接改写规则编译成上游 ``LinkExtractor(process=)`` 接受的函数。

    每条规则是 ``{pattern, replacement}``（正则替换）或 ``{pattern, drop: true}``
    （命中即丢弃）；按数组顺序逐条应用，替换成空串等价于丢弃该 URL。
    """
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > MAX_LINK_PROCESS_STEPS:
        raise ValueError(f"process must be an array of at most {MAX_LINK_PROCESS_STEPS} steps")
    steps: list[tuple[re.Pattern[str], str, bool]] = []
    for spec in value:
        if not isinstance(spec, dict):
            raise ValueError("each process step must be an object")
        unknown = set(spec) - {"pattern", "replacement", "drop"}
        if unknown:
            raise ValueError(f"process step has unknown keys: {sorted(unknown)!r}")
        pattern = spec.get("pattern")
        if not isinstance(pattern, str) or not pattern or len(pattern) > MAX_LINK_PROCESS_PATTERN_CHARS:
            raise ValueError(
                f"process step pattern must be a non-empty string of at most "
                f"{MAX_LINK_PROCESS_PATTERN_CHARS} characters"
            )
        drop = spec.get("drop", False)
        replacement = spec.get("replacement")
        if not isinstance(drop, bool):
            raise ValueError("process step drop must be a boolean")
        if replacement is not None and not isinstance(replacement, str):
            raise ValueError("process step replacement must be a string")
        if drop and replacement is not None:
            raise ValueError("process step cannot set both drop and replacement")
        if not drop and replacement is None:
            raise ValueError("process step must set replacement or drop")
        try:
            compiled = re.compile(pattern)
        except re.error as error:
            raise ValueError(f"invalid process pattern: {error}") from error
        steps.append((compiled, replacement if replacement is not None else "", drop))

    def apply(url: str) -> str | None:
        current = url
        for compiled, replacement, drop in steps:
            if drop:
                if compiled.search(current):
                    return None
            else:
                current = compiled.sub(replacement, current)
                if not current:
                    return None
        return current

    return apply


def _content_budget(value: Any) -> int:
    """校验 ``maxContentChars``；真正的整帧收缩在 bridge 的最终 gate。"""
    return _positive_int(
        value,
        "maxContentChars",
        DEFAULT_MAX_CONTENT_CHARS,
        minimum=MIN_CONTENT_CHARS,
        maximum=MAX_CONTENT_CHARS,
    )


def _positive_int(
    value: Any,
    field: str,
    default: int,
    *,
    minimum: int = 1,
    maximum: int | None = None,
) -> int:
    """取一个有界整数；非法值抛 ValueError，由 adapters 转成 BAD_ARGS。"""
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{field} must be a positive integer")
    if value < minimum:
        if minimum == 1:
            raise ValueError(f"{field} must be a positive integer")
        raise ValueError(f"{field} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{field} must be an integer between {minimum} and {maximum}")
    return value
