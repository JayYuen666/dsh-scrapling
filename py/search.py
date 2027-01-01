"""检索层：Tavily / Bing / Brave / Serper / DuckDuckGo / SearXNG 六条发现路径。

Scrapling 本身不是搜索引擎；这里只负责拿 URL 列表，正文渲染仍由 Host 侧的
search provider 交给本 sidecar 的 fetch/render。每条后端都按各家**文档里的**
请求与响应形状实现。Tavily 与 Bing 在本机打过真实端点；其余后端只有文档形状
与夹具，未在真实端点验证。

分页合同：``offset`` 一律表示**跳过多少条结果**，不是后端页号。Brave / Serper
这类固定页大小的后端由 {@link _walk_pages} 换算页号并补页；SearXNG 的页大小由
实例决定，因此逐页收集到窗口足够为止；Tavily 只有前 20 条，超出窗口时回
``truncated`` 与可读说明，绝不把第 1 页冒充第 N 页。``truncated`` 表示结果被窗口或
后端上限截断、可能还有更多未返回；结果短于请求量说明已经取完，不算截断。所有后端都经
``adapters.static_request`` 发请求，复用抓取层的手动逐跳、跨源凭据剥离与 DNS 钉扎。
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit, urlunsplit

DEFAULT_TAVILY_ENDPOINT = "https://api.tavily.com/search"
DEFAULT_BING_ENDPOINT = "https://www.bing.com/search"
DEFAULT_BRAVE_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
DEFAULT_SERPER_ENDPOINT = "https://google.serper.dev/search"
DEFAULT_DUCKDUCKGO_ENDPOINT = "https://html.duckduckgo.com/html/"
BACKENDS = ("auto", "tavily", "bing", "brave", "serper", "duckduckgo", "searxng")
DEFAULT_SEARCH_RESULTS = 8
DEFAULT_SEARCH_TIMEOUT_SECONDS = 30.0
MAX_SEARCH_RESULTS = 100
MAX_SEARCH_OFFSET = 100
MAX_SEARCH_TIMEOUT_SECONDS = 3600.0
MAX_QUERY_CHARS = 400
MAX_URL_CHARS = 4096
MAX_TITLE_CHARS = 300
MAX_SNIPPET_CHARS = 2000
MAX_DATE_CHARS = 64
# 一次发现最多补多少个后端页。Brave 的 offset 上限是 9（10 页），Tavily 只有 1 页；
# 这个上限同时兜住 SearXNG 实例页很大/很小时的请求数，超出窗口由 truncated 明说。
MAX_PAGE_REQUESTS = 10
# Brave Web Search API 的 `count` 与 Tavily 的 `max_results` 都是 1..20（上游文档口径）。
# 上层 `lib/search-provider.ts` 的 MAX_SOURCES 是 100，会把这个值一路放到 100 ——
# 那两条后端拿到 100 只会判参数错，回执里看不到「被夹到 20」这件事。
BRAVE_MAX_COUNT = 20
TAVILY_MAX_RESULTS = 20
# 每个后端**每一页**只发一次请求，重试交给协议层（`lib/search-provider.ts` 的 timeoutMs
# 是整次调用的预算）。固定页大小的后端最多补 MAX_PAGE_REQUESTS 页，所以总请求数仍有界。
# 上游 Fetcher 默认 retries=3、retry_delay=1，一次慢后端最坏要花 `3 × timeout + 2s`，
# 比协议层先到期的超时还长 —— 于是 SEARCH_TIMEOUT 永远走不到，模型看到的是一条含义更
# 模糊的协议层超时。显式传 1 让两层的预算对齐。
SEARCH_RETRIES = 1
_HAN_QUERY = re.compile(r"[\u3400-\u9fff]")
_KANA_QUERY = re.compile(r"[\u3040-\u30ff]")
_HANGUL_QUERY = re.compile(r"[\uac00-\ud7af]")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})?)?$")


class SearchError(ValueError):
    """带机器可读错误码的检索失败。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _positive_int(value: Any, field: str, default: int, *, maximum: int | None = None) -> int:
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise SearchError("BAD_ARGS", f"{field} must be a positive integer")
    if maximum is not None and value > maximum:
        raise SearchError("BAD_ARGS", f"{field} must be at most {maximum}")
    return value


def _offset(value: Any) -> int:
    if value is None:
        return 0
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise SearchError("BAD_ARGS", "offset must be a non-negative integer")
    if value > MAX_SEARCH_OFFSET:
        raise SearchError("BAD_ARGS", f"offset must be at most {MAX_SEARCH_OFFSET}")
    return value


def _timeout(value: Any) -> float:
    if value is None:
        return DEFAULT_SEARCH_TIMEOUT_SECONDS
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise SearchError("BAD_ARGS", "timeoutSeconds must be a positive finite number")
    if value > MAX_SEARCH_TIMEOUT_SECONDS:
        raise SearchError("BAD_ARGS", f"timeoutSeconds must be at most {MAX_SEARCH_TIMEOUT_SECONDS:g}")
    return float(value)


def _endpoint(value: Any, default: str, field: str) -> str:
    """校验并归一部署侧端点：只收无凭据、无查询串/片段的 http(s) 地址。"""
    raw = default if value is None else value
    if not isinstance(raw, str):
        raise SearchError("BAD_ARGS", f"{field} must be a non-empty http(s) URL")
    text = raw.strip()
    if not text:
        raise SearchError("BAD_ARGS", f"{field} must be a non-empty http(s) URL")
    try:
        parts = urlsplit(text)
        _ = parts.hostname
    except ValueError as error:
        raise SearchError("BAD_ARGS", f"{field} is not a valid URL") from error
    if (
        parts.scheme.lower() not in ("http", "https")
        or not parts.netloc
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise SearchError("BAD_ARGS", f"{field} must be a plain http(s) URL without credentials, query, or fragment")
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, "", ""))


def _required_endpoint(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SearchError("SEARCH_AUTH", f"{field} is not configured")
    return _endpoint(value, "", field)


def _searxng_url(value: Any) -> str:
    """拼 SearXNG 的 `/search` 端点；查询串/片段在 _endpoint 就拒掉，避免把 `q=x` 拼成路径。"""
    endpoint = _required_endpoint(value, "searxngEndpoint")
    parts = urlsplit(endpoint)
    path = parts.path.rstrip("/")
    if not path.endswith("/search"):
        path = f"{path}/search"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _clip_text(value: Any, maximum: int) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return text[:maximum] if len(text) > maximum else text


def _published_at(value: Any) -> str:
    """只把能归一成 ISO-8601 的日期交给宿主；相对日期（Serper 的 `date`）宁可省略。"""
    text = _clip_text(value, MAX_DATE_CHARS)
    if not text:
        return ""
    if _ISO_DATE.fullmatch(text):
        return text.replace(" ", "T", 1)
    try:
        parsed = parsedate_to_datetime(text)
    except TypeError, ValueError, OverflowError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat()


def _http_url(raw: Any) -> str:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_URL_CHARS:
        return ""
    try:
        parts = urlsplit(raw)
        _ = parts.hostname
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc or parts.username or parts.password:
        return ""
    return raw


def _retry_after(response: Any) -> str:
    headers = getattr(response, "headers", None)
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return ""
    raw = getter("Retry-After")
    if raw is None:
        raw = getter("retry-after")
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    return text[:64] if text else ""


def _status_error(status: int, backend: str, response: Any = None) -> SearchError | None:
    if status in (401, 403):
        if backend == "searxng":
            return SearchError(
                "SEARCH_AUTH",
                "searxng answered 401/403; most instances ship with the json format disabled — "
                "enable it in the instance's settings.yml (search.formats: [html, json]), "
                "and check whether the instance requires a reverse-proxy login",
            )
        if backend in ("bing", "duckduckgo"):
            return SearchError(
                "SEARCH_AUTH",
                f"{backend} rejected the public search request; it may require cookies or be blocking "
                "automated traffic, so configure an API-backed search backend or a permitted endpoint",
            )
        return SearchError(
            "SEARCH_AUTH",
            f"{backend} rejected the credentials; check the configured API key",
        )
    if status == 429:
        retry = _retry_after(response)
        suffix = f"; retry after {retry}" if retry else ""
        return SearchError("SEARCH_RATE_LIMIT", f"{backend} rate limit reached{suffix}")
    if status >= 400:
        return SearchError("SEARCH_FAILED", f"{backend} answered HTTP {status}")
    return None


def _request(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float,
    backend: str,
) -> Any:
    """搜索请求统一走抓取层的 static_request，复用逐跳与凭据边界。"""
    from adapters import static_request
    from scrapling.fetchers import Fetcher

    request: dict[str, Any] = {"timeout": timeout, "retries": SEARCH_RETRIES}
    if params is not None:
        request["params"] = params
    if data is not None:
        request["data"] = data
    if json_body is not None:
        request["json"] = json_body
    if headers is not None:
        request["headers"] = headers
    try:
        return static_request(method, url, request, client=Fetcher)
    except Exception as error:  # noqa: BLE001 —— 只翻译成带码的失败，不回显请求体
        raise _translate(error, backend) from None


def _tavily(args: dict[str, Any], query: str, limit: int, offset: int, timeout: float) -> dict[str, Any]:
    key = _require_key(args, "tavily")
    endpoint = _endpoint(args.get("apiEndpoint"), DEFAULT_TAVILY_ENDPOINT, "apiEndpoint")
    requested = min(offset + limit, TAVILY_MAX_RESULTS)
    response = _request(
        "POST",
        endpoint,
        json_body={"query": query, "max_results": requested, "search_depth": "basic"},
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        timeout=timeout,
        backend="tavily",
    )
    failed = _status_error(int(getattr(response, "status", 0)), "tavily", response)
    if failed is not None:
        raise failed
    payload = _json_body(response, "tavily")
    hits = _collect(
        payload.get("results"),
        backend="tavily",
        limit=requested,
        url_key="url",
        title_key="title",
        snippet_key="content",
        summary_key="summary",
        date_key="published_date",
    )
    window = hits[offset : offset + limit]
    # truncated 表示「来源数被窗口截断、可能还有更多未返回」，不是「结果比请求的少」。
    # 后端结果少于请求量说明已经取完；窗口填满或越过 Tavily 的 20 条上限才是截断。
    truncated = offset + limit > TAVILY_MAX_RESULTS or len(window) >= limit
    result: dict[str, Any] = {"backend": "tavily", "hits": window, "truncated": truncated}
    if offset + limit > TAVILY_MAX_RESULTS:
        result["note"] = (
            f"tavily exposes only the first {TAVILY_MAX_RESULTS} results; "
            f"the requested window ends at {offset + limit}, beyond that window"
        )
    return result


def _bing_target(href: str) -> str:
    """解包 Bing 的 ck/a 跳板；只接受 Bing 自家主机与 http(s) 目标。"""
    try:
        parts = urlsplit(href)
        _ = parts.hostname
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if not (host == "bing.com" or host.endswith(".bing.com")) or parts.path != "/ck/a":
        return _http_url(href)
    token = parse_qs(parts.query).get("u", [""])[0]
    if not token.startswith("a1"):
        return ""
    encoded = token[2:]
    try:
        target = base64.b64decode(
            encoded + "=" * (-len(encoded) % 4),
            altchars=b"-_",
            validate=True,
        ).decode("utf-8")
    except ValueError, binascii.Error, UnicodeDecodeError:
        return ""
    return _http_url(target)


def _bing_language(query: str) -> str:
    if _KANA_QUERY.search(query):
        return "ja"
    if _HANGUL_QUERY.search(query):
        return "ko"
    if _HAN_QUERY.search(query):
        return "zh-hans"
    return "en"


def _bing(args: dict[str, Any], query: str, limit: int, offset: int, timeout: float) -> dict[str, Any]:
    endpoint = _endpoint(args.get("bingEndpoint"), DEFAULT_BING_ENDPOINT, "bingEndpoint")
    response = _request(
        "GET",
        endpoint,
        params={
            "q": query,
            "first": offset + 1,
            "count": limit,
            "setlang": _bing_language(query),
        },
        timeout=timeout,
        backend="bing",
    )
    failed = _status_error(int(getattr(response, "status", 0)), "bing", response)
    if failed is not None:
        raise failed

    from scrapling import Selector

    page = Selector(content=response.html_content)
    hits: list[dict[str, Any]] = []
    for node in page.css("li.b_algo"):
        link = node.css("h2 a").first
        if link is None:
            continue
        href = link.attrib.get("href")
        if not isinstance(href, str) or not href:
            continue
        target = _bing_target(href)
        if not target:
            continue
        snippet_node = node.css(".b_caption p").first or node.css("p").first
        hits.append(
            {
                "url": target,
                "title": _clip_text(link.get_all_text(strip=True), MAX_TITLE_CHARS),
                "snippet": _clip_text(
                    snippet_node.get_all_text(strip=True) if snippet_node is not None else "",
                    MAX_SNIPPET_CHARS,
                ),
            }
        )
        if len(hits) >= limit:
            break
    result: dict[str, Any] = {"backend": "bing", "hits": hits, "truncated": len(hits) >= limit}
    if not hits:
        result["note"] = "bing returned no li.b_algo results; the page layout may have changed"
    return result


def _require_key(args: dict[str, Any], backend: str) -> str:
    """取这条后端的 API key；缺了就报 `SEARCH_AUTH` 并点名该配哪一个设置。"""
    raw = args.get("apiKey")
    if not isinstance(raw, str) or not raw.strip():
        raise SearchError(
            "SEARCH_AUTH",
            f"{backend} needs an API key; configure the matching key setting or switch searchBackend",
        )
    return raw.strip()


def _json_body(response: Any, backend: str) -> dict[str, Any]:
    """读回一份 JSON 对象；解析不了或带回错误对象就是这条后端的失败，不是空结果。"""
    try:
        payload = response.json()
    except Exception as error:  # 各家解析器的异常类型不同
        raise SearchError("SEARCH_FAILED", f"{backend} answered with invalid JSON") from error
    if not isinstance(payload, dict):
        raise SearchError("SEARCH_FAILED", f"{backend} answered with a non-object JSON body")
    if payload.get("error"):
        raise SearchError("SEARCH_FAILED", f"{backend} answered with an error object")
    return payload


def _collect(
    items: Any,
    *,
    backend: str = "search",
    limit: int,
    url_key: str,
    title_key: str,
    snippet_key: str,
    summary_key: str | None = None,
    date_key: str | None = None,
) -> list[dict[str, Any]]:
    """把各家形状不同的结果表收成同一份 hits。

    结果键不是数组时抛 ``SEARCH_FAILED``：HTTP 200 + `{}` / `{"results": "x"}` 是回包
    形状坏了，不是「这个词没有结果」。数组里的坏条目仍逐条剔除，不能让一条广告/空行
    把整次搜索判死。
    """
    if not isinstance(items, list):
        raise SearchError("SEARCH_FAILED", f"{backend} answered without a results array")
    hits: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = _http_url(item.get(url_key))
        if not url:
            continue
        title = item.get(title_key)
        snippet = item.get(snippet_key)
        summary = item.get(summary_key) if summary_key is not None else None
        published = item.get(date_key) if date_key is not None else None
        published_at = _published_at(published)
        hits.append(
            {
                "url": url,
                "title": _clip_text(title, MAX_TITLE_CHARS),
                "snippet": _clip_text(snippet, MAX_SNIPPET_CHARS),
                **({"summary": _clip_text(summary, MAX_SNIPPET_CHARS)} if isinstance(summary, str) and summary else {}),
                **({"publishedAt": published_at} if published_at else {}),
            }
        )
        if len(hits) >= limit:
            break
    return hits


def _nested(payload: dict[str, Any], *keys: str) -> Any:
    """按路径取一层嵌套对象；中间不是对象就给 None。"""
    current: Any = payload
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _walk_pages(
    fetch_page: Callable[[int, int], list[dict[str, Any]]],
    *,
    offset: int,
    limit: int,
    page_size: int,
    max_pages: int,
) -> tuple[list[dict[str, Any]], bool]:
    """把条目 offset 换算成固定页大小的页号与页内跳过量。

    ``fetch_page(page_number, count)`` 必须返回该页从第 0 条开始的结果；``count`` 始终
    是固定页大小，否则会改变以页号为基准的后端（Brave）的分页边界。某页少于固定页大小
    或返回空页说明结果已取完；窗口填满或补页次数耗尽时 ``truncated`` 为真。
    """
    page_number = offset // page_size
    skip = offset % page_size
    remaining = limit
    collected: list[dict[str, Any]] = []
    fetched = 0
    exhausted = False
    while remaining > 0 and fetched < max_pages:
        page_hits = fetch_page(page_number, page_size)
        if len(page_hits) < page_size:
            exhausted = True
        if skip:
            page_hits = page_hits[skip:]
            skip = 0
        if not page_hits:
            break
        collected.extend(page_hits)
        remaining = limit - len(collected)
        fetched += 1
        page_number += 1
        if exhausted:
            break
    truncated = len(collected) > limit or not exhausted
    return collected[:limit], truncated


def _brave_page(
    endpoint: str,
    key: str,
    query: str,
    page_number: int,
    count: int,
    timeout: float,
) -> list[dict[str, Any]]:
    response = _request(
        "GET",
        endpoint,
        params={"q": query, "count": count, "offset": page_number},
        headers={"X-Subscription-Token": key, "Accept": "application/json"},
        timeout=timeout,
        backend="brave",
    )
    failed = _status_error(int(getattr(response, "status", 0)), "brave", response)
    if failed is not None:
        raise failed
    payload = _json_body(response, "brave")
    return _collect(
        _nested(payload, "web", "results"),
        backend="brave",
        limit=count,
        url_key="url",
        title_key="title",
        snippet_key="description",
    )


def _brave(args: dict[str, Any], query: str, limit: int, offset: int, timeout: float) -> dict[str, Any]:
    key = _require_key(args, "brave")
    endpoint = _endpoint(args.get("braveEndpoint"), DEFAULT_BRAVE_ENDPOINT, "braveEndpoint")
    hits, truncated = _walk_pages(
        lambda page_number, count: _brave_page(endpoint, key, query, page_number, count, timeout),
        offset=offset,
        limit=limit,
        page_size=BRAVE_MAX_COUNT,
        max_pages=MAX_PAGE_REQUESTS,
    )
    return {"backend": "brave", "hits": hits, "truncated": truncated}


def _serper_page(
    endpoint: str,
    key: str,
    query: str,
    page_number: int,
    page_size: int,
    timeout: float,
) -> list[dict[str, Any]]:
    response = _request(
        "POST",
        endpoint,
        json_body={"q": query, "num": page_size, "page": page_number + 1},
        headers={"X-API-KEY": key, "Content-Type": "application/json", "Accept": "application/json"},
        timeout=timeout,
        backend="serper",
    )
    failed = _status_error(int(getattr(response, "status", 0)), "serper", response)
    if failed is not None:
        raise failed
    payload = _json_body(response, "serper")
    return _collect(
        payload.get("organic"),
        backend="serper",
        limit=page_size,
        url_key="link",
        title_key="title",
        snippet_key="snippet",
        date_key="date",
    )


def _serper(args: dict[str, Any], query: str, limit: int, offset: int, timeout: float) -> dict[str, Any]:
    key = _require_key(args, "serper")
    endpoint = _endpoint(args.get("serperEndpoint"), DEFAULT_SERPER_ENDPOINT, "serperEndpoint")
    # Serper 的 num 是「每页条数」；把它固定在至少 10（官方最小值）且不超过 100，
    # page 才能和条目 offset 用同一个基准。num 大于 limit 时，_walk_pages 仍按
    # page_size 跳页，只在窗口内切片。
    page_size = min(max(limit, 10), MAX_SEARCH_RESULTS)
    hits, truncated = _walk_pages(
        lambda page_number, _count: _serper_page(endpoint, key, query, page_number, page_size, timeout),
        offset=offset,
        limit=limit,
        page_size=page_size,
        max_pages=MAX_PAGE_REQUESTS,
    )
    return {"backend": "serper", "hits": hits, "truncated": truncated}


def _duckduckgo_target(href: str) -> str:
    """DuckDuckGo 的结果链接是 `/l/?uddg=<enc>` 跳板；取出真正的目标。"""
    absolute = f"https:{href}" if href.startswith("//") else href
    try:
        parts = urlsplit(absolute)
        _ = parts.hostname
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    # 跳板可能以相对形式出现（netloc 为空）；主机按 hostname 精确/后缀匹配，
    # 子串判断会把 duckduckgo.com.evil.example 也当成自家跳板。
    is_wrapper = parts.path.startswith("/l/") and (
        host == "" or host == "duckduckgo.com" or host.endswith(".duckduckgo.com")
    )
    if is_wrapper:
        target = parse_qs(parts.query).get("uddg")
        if target:
            return _http_url(target[0])
    return _http_url(urlunsplit(parts))


def _ddg_vqd(html: str) -> str:
    """从 DDG 首页表单的隐藏 input 取 vqd；没有就说明它回了验证码/挑战页。"""
    from scrapling import Selector

    try:
        node = Selector(content=html).css('input[name="vqd"]').first
    except Exception:  # noqa: BLE001 —— 上游解析器对畸形 HTML 的异常形状不稳定
        return ""
    if node is None:
        return ""
    value = node.attrib.get("value")
    return value if isinstance(value, str) and value else ""


def _duckduckgo_page(endpoint: str, query: str, offset: int, timeout: float) -> str:
    """取 DDG 的一页。offset>0 时先取 vqd，再按 HTML 表单 POST，不能只发 GET ?s=。"""
    if offset == 0:
        response = _request(
            "GET",
            endpoint,
            params={"q": query},
            timeout=timeout,
            backend="duckduckgo",
        )
    else:
        probe = _request(
            "GET",
            endpoint,
            params={"q": query},
            timeout=timeout,
            backend="duckduckgo",
        )
        probe_failed = _status_error(int(getattr(probe, "status", 0)), "duckduckgo", probe)
        if probe_failed is not None:
            raise probe_failed
        vqd = _ddg_vqd(probe.html_content)
        if not vqd:
            raise SearchError(
                "SEARCH_FAILED",
                "duckduckgo did not expose a vqd token; it may be showing a captcha or blocking automated traffic",
            )
        response = _request(
            "POST",
            endpoint,
            data={"q": query, "s": str(offset), "dc": str(offset + 1), "v": "l", "vqd": vqd},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=timeout,
            backend="duckduckgo",
        )
    failed = _status_error(int(getattr(response, "status", 0)), "duckduckgo", response)
    if failed is not None:
        raise failed
    return str(response.html_content)


def _duckduckgo(args: dict[str, Any], query: str, limit: int, offset: int, timeout: float) -> dict[str, Any]:
    endpoint = _endpoint(args.get("duckduckgoEndpoint"), DEFAULT_DUCKDUCKGO_ENDPOINT, "duckduckgoEndpoint")
    html = _duckduckgo_page(endpoint, query, offset, timeout)

    from scrapling import Selector

    page = Selector(content=html)
    hits: list[dict[str, Any]] = []
    for node in page.css("div.result"):
        link = node.css("a.result__a").first
        if link is None:
            continue
        href = link.attrib.get("href")
        if not isinstance(href, str) or not href:
            continue
        target = _duckduckgo_target(href)
        if not target:
            continue
        snippet_node = node.css(".result__snippet").first
        hits.append(
            {
                "url": target,
                "title": _clip_text(link.get_all_text(strip=True), MAX_TITLE_CHARS),
                "snippet": _clip_text(
                    snippet_node.get_all_text(strip=True) if snippet_node is not None else "",
                    MAX_SNIPPET_CHARS,
                ),
            }
        )
        if len(hits) >= limit:
            break
    result: dict[str, Any] = {"backend": "duckduckgo", "hits": hits, "truncated": len(hits) >= limit}
    if not hits:
        result["note"] = "duckduckgo returned no div.result entries; it may be showing a captcha"
    return result


def _searxng_page(
    endpoint: str,
    query: str,
    page_number: int,
    timeout: float,
    limit: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    response = _request(
        "GET",
        endpoint,
        params={"q": query, "format": "json", "pageno": page_number},
        timeout=timeout,
        backend="searxng",
    )
    failed = _status_error(int(getattr(response, "status", 0)), "searxng", response)
    if failed is not None:
        raise failed
    payload = _json_body(response, "searxng")
    hits = _collect(
        payload.get("results"),
        backend="searxng",
        limit=limit,
        url_key="url",
        title_key="title",
        snippet_key="content",
        date_key="publishedDate",
    )
    return hits, payload


def _searxng(args: dict[str, Any], query: str, limit: int, offset: int, timeout: float) -> dict[str, Any]:
    url = _searxng_url(args.get("searxngEndpoint"))
    target = offset + limit
    collected: list[dict[str, Any]] = []
    last_payload: dict[str, Any] = {}
    # 空页 break 说明结果集本来就到头了；不记录这一位的话，offset 超过总数时会被误报成
    # 「页数上限内仍凑不够」或「结果为空，检查 json 格式」。
    exhausted = False
    for page_number in range(1, MAX_PAGE_REQUESTS + 1):
        page_hits, last_payload = _searxng_page(url, query, page_number, timeout, target)
        if not page_hits:
            exhausted = True
            break
        collected.extend(page_hits)
        if len(collected) >= target:
            break
    hits = collected[offset : offset + limit]
    # 空页才说明结果取尽；填满窗口或补页次数用尽时可能还有更多结果未返回。
    truncated = not exhausted
    result: dict[str, Any] = {"backend": "searxng", "hits": hits, "truncated": truncated}
    if not hits:
        engines = last_payload.get("unresponsive_engines")
        names = ""
        if offset == 0 and isinstance(engines, list) and engines:
            names = ", ".join(_clip_text(str(item), 80) for item in engines[:5] if _clip_text(str(item), 80))
        if names:
            result["note"] = f"searxng returned no results; unresponsive engines: {names}"
        elif exhausted:
            if offset == 0 or not collected:
                result["note"] = "searxng returned no results; check the instance's json format and engine health"
            else:
                result["note"] = f"searxng returned only {len(collected)} results; fewer than offset {offset}"
        else:
            result["note"] = f"searxng returned fewer than offset {offset} results within {MAX_PAGE_REQUESTS} pages"
    return result


def _image_endpoint(
    value: Any,
    default: str,
    field: str,
    *,
    web_suffix: str,
    image_suffix: str,
) -> str:
    """从各家文搜端点推导图片端点的路径；端点不带熟悉后缀时追加图片路径。"""
    endpoint = _endpoint(value, default, field)
    parts = urlsplit(endpoint)
    path = parts.path
    path = path[: -len(web_suffix)] + image_suffix if path.endswith(web_suffix) else path.rstrip("/") + image_suffix
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _image_entry(
    *,
    page: Any,
    image: Any,
    title: Any = "",
    snippet: Any = "",
    thumbnail: Any = "",
    origin: Any = "",
    alt: Any = "",
    published: Any = "",
) -> dict[str, Any] | None:
    """把各后端的一条图片条目归一成宿主图片搜索需要的 source 形状。"""
    primary = _http_url(image) or _http_url(thumbnail) or _http_url(origin)
    if not primary:
        return None
    page_url = _http_url(page) or primary
    entry: dict[str, Any] = {"url": page_url}
    title_text = _clip_text(title, MAX_TITLE_CHARS)
    if title_text:
        entry["title"] = title_text
    snippet_text = _clip_text(snippet, MAX_SNIPPET_CHARS)
    if snippet_text:
        entry["snippet"] = snippet_text
    published_at = _published_at(published)
    if published_at:
        entry["publishedAt"] = published_at
    image_obj: dict[str, Any] = {"url": primary}
    origin_url = _http_url(origin)
    if origin_url and origin_url != primary:
        image_obj["originUrl"] = origin_url
    thumbnail_url = _http_url(thumbnail)
    if thumbnail_url and thumbnail_url != primary:
        image_obj["thumbnailUrl"] = thumbnail_url
    alt_text = _clip_text(alt, MAX_TITLE_CHARS)
    if alt_text:
        image_obj["alt"] = alt_text
    entry["image"] = image_obj
    return entry


def _image_result(backend: str, sources: list[dict[str, Any]], *, truncated: bool, note: str = "") -> dict[str, Any]:
    result: dict[str, Any] = {"backend": backend, "sources": sources, "truncated": truncated}
    if note:
        result["note"] = note
    return result


def _collect_image_sources(
    items: Any,
    *,
    backend: str,
    limit: int,
    mapper: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> list[dict[str, Any]]:
    """把图片结果数组逐条归一；形状不对的结果表直接报后端失败。"""
    if not isinstance(items, list):
        raise SearchError("SEARCH_FAILED", f"{backend} answered without an image results array")
    sources: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        entry = mapper(item)
        if entry is None:
            continue
        sources.append(entry)
        if len(sources) >= limit:
            break
    return sources


def _brave_image_item(item: dict[str, Any]) -> dict[str, Any] | None:
    thumbnail = _nested(item, "thumbnail", "src")
    original = _nested(item, "thumbnail", "original")
    props = _nested(item, "properties", "url")
    origin = props if isinstance(props, str) and props else original
    image = origin if isinstance(origin, str) and origin else thumbnail
    return _image_entry(
        page=item.get("url"),
        title=item.get("title"),
        snippet=item.get("description"),
        image=image,
        thumbnail=thumbnail,
        origin=origin,
        alt=item.get("title"),
        published=item.get("page_age"),
    )


def _brave_images(args: dict[str, Any], query: str, limit: int, timeout: float) -> dict[str, Any]:
    key = _require_key(args, "brave")
    endpoint = _image_endpoint(
        args.get("braveEndpoint"),
        DEFAULT_BRAVE_ENDPOINT,
        "braveEndpoint",
        web_suffix="/web/search",
        image_suffix="/images/search",
    )
    requested = min(limit, BRAVE_MAX_COUNT)
    response = _request(
        "GET",
        endpoint,
        params={"q": query, "count": requested, "offset": 0},
        headers={"X-Subscription-Token": key, "Accept": "application/json"},
        timeout=timeout,
        backend="brave",
    )
    failed = _status_error(int(getattr(response, "status", 0)), "brave", response)
    if failed is not None:
        raise failed
    payload = _json_body(response, "brave")
    sources = _collect_image_sources(
        payload.get("results"),
        backend="brave",
        limit=requested,
        mapper=_brave_image_item,
    )
    truncated = limit > BRAVE_MAX_COUNT or len(sources) >= limit
    return _image_result("brave", sources, truncated=truncated)


def _tavily_images(args: dict[str, Any], query: str, limit: int, timeout: float) -> dict[str, Any]:
    key = _require_key(args, "tavily")
    endpoint = _endpoint(args.get("apiEndpoint"), DEFAULT_TAVILY_ENDPOINT, "apiEndpoint")
    requested = min(limit, TAVILY_MAX_RESULTS)
    response = _request(
        "POST",
        endpoint,
        json_body={
            "query": query,
            "max_results": requested,
            "search_depth": "basic",
            "include_images": True,
            "include_image_descriptions": True,
        },
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        timeout=timeout,
        backend="tavily",
    )
    failed = _status_error(int(getattr(response, "status", 0)), "tavily", response)
    if failed is not None:
        raise failed
    payload = _json_body(response, "tavily")
    results = payload.get("results")
    top_images = payload.get("images")
    if results is not None and not isinstance(results, list):
        raise SearchError("SEARCH_FAILED", "tavily answered without a results array")
    if top_images is not None and not isinstance(top_images, list):
        raise SearchError("SEARCH_FAILED", "tavily answered without an images array")
    sources: list[dict[str, Any]] = []
    seen: set[str] = set()

    def push(entry: dict[str, Any] | None) -> None:
        if entry is None or len(sources) >= requested:
            return
        image = entry["image"]
        key_url = str(image.get("originUrl") or image["url"])
        if key_url in seen:
            return
        seen.add(key_url)
        sources.append(entry)

    for result in results or []:
        if not isinstance(result, dict):
            continue
        images = result.get("images")
        if not isinstance(images, list):
            continue
        for image in images:
            if not isinstance(image, dict):
                continue
            push(
                _image_entry(
                    page=result.get("url"),
                    title=result.get("title"),
                    snippet=result.get("content"),
                    image=image.get("url"),
                    alt=image.get("description"),
                )
            )
    for image in top_images or []:
        if not isinstance(image, dict):
            continue
        url = image.get("url")
        description = image.get("description")
        push(_image_entry(page=url, image=url, snippet=description, alt=description))
    truncated = limit > TAVILY_MAX_RESULTS or len(sources) >= requested
    return _image_result("tavily", sources, truncated=truncated)


def _serper_image_item(item: dict[str, Any]) -> dict[str, Any] | None:
    return _image_entry(
        page=item.get("link"),
        title=item.get("title"),
        snippet=item.get("source"),
        image=item.get("imageUrl"),
        thumbnail=item.get("thumbnailUrl"),
        origin=item.get("imageUrl"),
        alt=item.get("title"),
    )


def _serper_images(args: dict[str, Any], query: str, limit: int, timeout: float) -> dict[str, Any]:
    key = _require_key(args, "serper")
    endpoint = _image_endpoint(
        args.get("serperEndpoint"),
        DEFAULT_SERPER_ENDPOINT,
        "serperEndpoint",
        web_suffix="/search",
        image_suffix="/images",
    )
    requested = min(limit, MAX_SEARCH_RESULTS)
    response = _request(
        "POST",
        endpoint,
        json_body={"q": query, "num": requested, "page": 1},
        headers={"X-API-KEY": key, "Content-Type": "application/json", "Accept": "application/json"},
        timeout=timeout,
        backend="serper",
    )
    failed = _status_error(int(getattr(response, "status", 0)), "serper", response)
    if failed is not None:
        raise failed
    payload = _json_body(response, "serper")
    sources = _collect_image_sources(
        payload.get("images"),
        backend="serper",
        limit=requested,
        mapper=_serper_image_item,
    )
    return _image_result("serper", sources, truncated=len(sources) >= limit)


def _bing_images(args: dict[str, Any], query: str, limit: int, timeout: float) -> dict[str, Any]:
    endpoint = _image_endpoint(
        args.get("bingEndpoint"),
        DEFAULT_BING_ENDPOINT,
        "bingEndpoint",
        web_suffix="/search",
        image_suffix="/images/search",
    )
    requested = min(limit, MAX_SEARCH_RESULTS)
    response = _request(
        "GET",
        endpoint,
        params={"q": query, "first": 1, "count": requested, "setlang": _bing_language(query)},
        timeout=timeout,
        backend="bing",
    )
    failed = _status_error(int(getattr(response, "status", 0)), "bing", response)
    if failed is not None:
        raise failed
    from scrapling import Selector

    page = Selector(content=response.html_content)
    sources: list[dict[str, Any]] = []
    for node in page.css("a.iusc"):
        raw = node.attrib.get("m")
        if not isinstance(raw, str) or not raw:
            continue
        try:
            data = json.loads(raw)
        except TypeError, ValueError:
            continue
        if not isinstance(data, dict):
            continue
        purl = data.get("purl")
        target = _bing_target(purl) if isinstance(purl, str) and purl else ""
        entry = _image_entry(
            page=target,
            title=data.get("t"),
            snippet=data.get("desc"),
            image=data.get("murl"),
            thumbnail=data.get("turl"),
            origin=data.get("murl"),
            alt=data.get("desc"),
        )
        if entry is None:
            continue
        sources.append(entry)
        if len(sources) >= requested:
            break
    note = "bing image search returned no a.iusc results; the page layout may have changed" if not sources else ""
    return _image_result("bing", sources, truncated=len(sources) >= limit, note=note)


def _ddg_image_vqd(html: str) -> str:
    """取图片搜索的 vqd：优先表单 input，退回页面脚本里的 vqd=... 字面量。"""
    value = _ddg_vqd(html)
    if value:
        return value
    match = re.search(r"""vqd[=:]\s*['"]?([\w-]+)""", html)
    return match.group(1) if match else ""


def _duckduckgo_image_item(item: dict[str, Any]) -> dict[str, Any] | None:
    return _image_entry(
        page=item.get("url"),
        title=item.get("title"),
        snippet=item.get("source"),
        image=item.get("image"),
        thumbnail=item.get("thumbnail"),
        origin=item.get("image"),
        alt=item.get("title"),
    )


def _duckduckgo_images(args: dict[str, Any], query: str, limit: int, timeout: float) -> dict[str, Any]:
    endpoint = _endpoint(args.get("duckduckgoEndpoint"), DEFAULT_DUCKDUCKGO_ENDPOINT, "duckduckgoEndpoint")
    parts = urlsplit(endpoint)
    root = urlunsplit((parts.scheme, parts.netloc, "/", "", ""))
    probe = _request(
        "GET",
        root,
        params={"q": query, "iax": "images", "ia": "images"},
        timeout=timeout,
        backend="duckduckgo",
    )
    failed = _status_error(int(getattr(probe, "status", 0)), "duckduckgo", probe)
    if failed is not None:
        raise failed
    vqd = _ddg_image_vqd(str(probe.html_content))
    if not vqd:
        raise SearchError(
            "SEARCH_FAILED",
            "duckduckgo did not expose an image search vqd token; "
            "it may be showing a captcha or blocking automated traffic",
        )
    response = _request(
        "GET",
        urlunsplit((parts.scheme, parts.netloc, "/i.js", "", "")),
        params={"l": "us-en", "o": "json", "q": query, "vqd": vqd, "f": ",,,", "p": 1},
        timeout=timeout,
        backend="duckduckgo",
    )
    failed = _status_error(int(getattr(response, "status", 0)), "duckduckgo", response)
    if failed is not None:
        raise failed
    payload = _json_body(response, "duckduckgo")
    sources = _collect_image_sources(
        payload.get("results"),
        backend="duckduckgo",
        limit=limit,
        mapper=_duckduckgo_image_item,
    )
    note = "duckduckgo returned no image results; it may be showing a captcha" if not sources else ""
    return _image_result("duckduckgo", sources, truncated=len(sources) >= limit, note=note)


def _searxng_image_item(item: dict[str, Any]) -> dict[str, Any] | None:
    return _image_entry(
        page=item.get("url"),
        title=item.get("title"),
        snippet=item.get("content"),
        image=item.get("img_src"),
        thumbnail=item.get("thumbnail_src"),
        origin=item.get("img_src"),
        alt=item.get("title"),
    )


def _searxng_images(args: dict[str, Any], query: str, limit: int, timeout: float) -> dict[str, Any]:
    url = _searxng_url(args.get("searxngEndpoint"))
    response = _request(
        "GET",
        url,
        params={"q": query, "format": "json", "categories": "images", "pageno": 1},
        timeout=timeout,
        backend="searxng",
    )
    failed = _status_error(int(getattr(response, "status", 0)), "searxng", response)
    if failed is not None:
        raise failed
    payload = _json_body(response, "searxng")
    sources = _collect_image_sources(
        payload.get("results"),
        backend="searxng",
        limit=limit,
        mapper=_searxng_image_item,
    )
    note = ""
    if not sources:
        engines = payload.get("unresponsive_engines")
        names = ""
        if isinstance(engines, list) and engines:
            names = ", ".join(_clip_text(str(item), 80) for item in engines[:5] if _clip_text(str(item), 80))
        if names:
            note = f"searxng returned no image results; unresponsive engines: {names}"
        else:
            note = "searxng returned no image results; check the instance's json format and engine health"
    return _image_result("searxng", sources, truncated=len(sources) >= limit, note=note)


def search_images(args: dict[str, Any]) -> dict[str, Any]:
    """按 ``backend`` 用文字描述搜图；查询图搜图只支持 DeepSeek 直连路径。"""
    if not isinstance(args, dict):
        raise SearchError("BAD_ARGS", "image search parameters must be an object")
    if "image" in args and args["image"] is not None:
        raise SearchError("BAD_ARGS", "image-to-image search is only supported by the deepseek backend")
    backend = args.get("backend", "auto")
    if not isinstance(backend, str) or backend not in BACKENDS:
        raise SearchError("BAD_ARGS", f"unknown search backend: {backend}")
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise SearchError("BAD_ARGS", "query must be a non-empty string")
    query = query.strip()
    if len(query) > MAX_QUERY_CHARS:
        raise SearchError("BAD_ARGS", f"query must be at most {MAX_QUERY_CHARS} characters")
    limit = _positive_int(args.get("maxResults"), "maxResults", DEFAULT_SEARCH_RESULTS, maximum=MAX_SEARCH_RESULTS)
    timeout = _timeout(args.get("timeoutSeconds"))
    resolved = _resolve_backend(args, backend)
    handlers = {
        "tavily": _tavily_images,
        "bing": _bing_images,
        "brave": _brave_images,
        "serper": _serper_images,
        "duckduckgo": _duckduckgo_images,
        "searxng": _searxng_images,
    }
    try:
        return handlers[resolved](args, query, limit, timeout)
    except SearchError:
        raise
    except Exception as error:  # noqa: BLE001 —— 坏 HTML/解析器故障也是这条后端的失败，不是协议内部错误
        raise _translate(error, resolved) from None


def _translate(error: Exception, backend: str) -> SearchError:
    name = type(error).__name__.lower()
    text = str(error).lower()
    if getattr(error, "code", None) == "URL_BLOCKED":
        return SearchError("SEARCH_FAILED", f"{backend} request was blocked by the URL policy")
    if "timeout" in name or "timed out" in text or "timeout" in text:
        return SearchError("SEARCH_TIMEOUT", f"{backend} timed out")
    return SearchError("SEARCH_FAILED", f"{backend} request failed: {type(error).__name__}")


def _resolve_backend(args: dict[str, Any], backend: str) -> str:
    """解析 auto：只挑部署真的配好了的后端，公共引擎回退默认关闭。"""
    if backend != "auto":
        return backend
    key = args.get("apiKey")
    searxng_endpoint = args.get("searxngEndpoint")
    searxng_ready = isinstance(searxng_endpoint, str) and bool(searxng_endpoint.strip())
    public_fallback = args.get("publicFallback") is True
    if isinstance(key, str) and key.strip():
        return "tavily"
    if searxng_ready:
        return "searxng"
    if public_fallback:
        return "bing"
    raise SearchError(
        "SEARCH_BACKEND_MISSING",
        "no search backend is configured: set a Tavily API key or a SearXNG endpoint, "
        "or enable searchPublicFallback to allow the public Bing fallback",
    )


def discover(args: dict[str, Any]) -> dict[str, Any]:
    """按 ``backend`` 取回一组搜索结果。"""
    if not isinstance(args, dict):
        raise SearchError("BAD_ARGS", "search parameters must be an object")
    backend = args.get("backend", "auto")
    if not isinstance(backend, str) or backend not in BACKENDS:
        raise SearchError("BAD_ARGS", f"unknown search backend: {backend}")
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise SearchError("BAD_ARGS", "query must be a non-empty string")
    query = query.strip()
    if len(query) > MAX_QUERY_CHARS:
        raise SearchError("BAD_ARGS", f"query must be at most {MAX_QUERY_CHARS} characters")
    limit = _positive_int(args.get("maxResults"), "maxResults", DEFAULT_SEARCH_RESULTS, maximum=MAX_SEARCH_RESULTS)
    offset = _offset(args.get("offset"))
    timeout = _timeout(args.get("timeoutSeconds"))
    resolved = _resolve_backend(args, backend)
    handlers = {
        "tavily": _tavily,
        "bing": _bing,
        "brave": _brave,
        "serper": _serper,
        "duckduckgo": _duckduckgo,
        "searxng": _searxng,
    }
    try:
        return handlers[resolved](args, query, limit, offset, timeout)
    except SearchError:
        raise
    except Exception as error:  # noqa: BLE001 —— 坏 HTML/解析器故障也是这条后端的失败，不是协议内部错误
        raise _translate(error, resolved) from None
