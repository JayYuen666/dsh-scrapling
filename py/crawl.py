"""py/crawl.py —— 爬虫：用 Scrapling 自带的 Spider 框架在后台跑一个站点。

为什么用 Spider 而不是自己写循环：Scrapling 已经实现了并发、限速（AutoThrottle）、
robots.txt 遵守、断点续爬、链接提取与去重 —— 这些我们不想重写一遍。

为什么放到后台：一次爬取是分钟级的，而一次请求-响应撑不了那么久。所以这里**起一个
daemon 线程**跑 spider，主线程立刻返回 crawl id；进度通过「没有 id 的事件帧」推给宿主，
宿主把它接到后台作业的输出环形缓冲上，模型就能边跑边看，而不是干等一个超时。
"""

from __future__ import annotations

import copy
import json
import re
import sys
import threading as threading  # 显式重导出：测试要注入 crawl.threading
import time
import uuid
from contextlib import suppress
from typing import Any, cast
from urllib.parse import urljoin, urlparse

from cancellation import RequestCancelled, current_token, raise_if_cancelled
from guard import proxies_for, url_allowed
from redact import redact_url_fields, redact_url_secrets, redact_urls_in_text

# 正在跑的爬虫：crawl id -> {"thread": Thread, "crawl_id": str, "state": dict}
_CRAWLS: dict[str, dict[str, Any]] = {}

# 关机收尾窗口：close_all_crawls 正在叫停时，新的 crawl_run 必须被拒绝，不能趁清表
# 的间隙登记一只谁也叫不停的蜘蛛。窗口只覆盖 close_all 本身，结束后测试/新进程仍可再起。
_CLOSING = threading.Event()

# bridge 有多个 worker 线程，crawl_run 会并发进来。判名额与登记必须原子，否则两个调用
# 各自数到「还没满」再各自起一条 Spider，MAX_CONCURRENT_CRAWLS 就名存实亡。判定与登记
# 之间隔着造 Spider（要建会话、可能要走网络），这个窗口足够宽。
_CRAWL_LOCK = threading.Lock()

# 同时能跑几个爬虫。爬虫是重量级后台任务且**立刻返回**，因此 bridge 的并发槽位对它无效
# —— 不设上限的话连续几次 crawl.run 就会叠起多个 Spider 线程与 FetcherSession。
MAX_CONCURRENT_CRAWLS = 2

# 取消回调由 bridge 的读线程执行：stop/pause 可能等在途请求，不能把后续 cancel 帧
# 堵在它后面。这个引用在模块导入时捕获，测试注入 crawl.threading 不影响清理线程。
_CANCEL_THREAD_FACTORY = threading.Thread

# 登记表最多留几个已结束的爬虫条目。crawl.status 是唯一能读走结果的入口，所以条目不能一
# 结束就删；但全留着就是内存泄漏，所以留一个上限，按最旧的淘汰。
MAX_REMEMBERED_CRAWLS = 16

# 已结束条目的淘汰冷静期（秒）。crawl.status 是分页读的，读者可能在两次轮询之间
# 隔几十秒；太短仍会把读到一半的任务抽走，太长则历史会多留一段时间。
EVICT_IDLE_SECONDS = 300.0

# sidecar 收尾时给每只蜘蛛的等待预算（秒）。宿主那边的优雅关闭只有 sidecarGraceMs（默认
# 5s）那么久，超了就把进程杀掉；这里必须比它小，否则「等蜘蛛停」自己会变成关机卡住的原因。
SHUTDOWN_JOIN_SECONDS = 2.0

# 一次 crawl.status 回包的字节上界。Host 侧按 8 MiB 切帧，而一个快站点能在一个轮询间隔里
# 落下几十页；留一半余量，越过切帧线的那一帧会把整个 sidecar 拆掉。回不完的由 `more` 交接。
MAX_STATUS_BYTES = 4 * 1024 * 1024
# Host 的切帧器按 **UTF-16 字符数** 计，而 JSON 会把 NUL/控制字符扩成 `\u0000` 六字符。
# 只量 UTF-8 字节在 CJK 上会放过字符超限的帧，在控制字符上会反过来把字节数低估成字符数。
# 因此状态回包必须同时满足字节与字符两条线；这里与 Host 的 8 MiB 保持一半余量。
MAX_STATUS_CHARS = 4 * 1024 * 1024
# crawl.status 的外壳（id/ok/result）与 pages/rows 分隔符、notice/error/stats 都要算在
# 最终帧里，不能只给 page 数组本身留预算。先留一段余量，最后的 _fit_status 再做兜底。
STATUS_ENVELOPE_RESERVE = 64 * 1024

# 正则只做编译校验，但过长的 pattern 会让每一次链接匹配都变成可预期的 CPU 放大；
# 这里先收一个输入长度上限，避免把任意长的 pattern 直接交给 re。真正的超时能力
# 不在 Python re 里，复杂的 ReDoS 风险仍由调用方输入边界承担。
MAX_CRAWL_PATTERN_CHARS = 2048

# 一次爬虫的整体截止（毫秒）。页数上限管不了「一页等一分钟」：1000 页的慢站点能跑几个
# 小时，而爬虫跑在没人看的后台线程里，没有任何外部计时器会来叫停它。部署侧可按次调小。
DEFAULT_MAX_RUNTIME_MS = 1_800_000

# 爬虫的默认并发。与 Scrapling 的 Spider 默认值一致（spiders/spider.py 的
# ``concurrent_requests = 4``），写在这里是为了让「部署没表态」与「部署表态成 4」在
# 日志里不是同一件事。
DEFAULT_CONCURRENT_REQUESTS = 4

# 只投影这些统计字段：上游 to_dict() 还带 autothrottle / log_count / proxies 等
# 部署内部读数，模型用不上，也不该成为协议的一部分。
_STATS_KEYS = (
    "requests_count",
    "failed_requests_count",
    "blocked_requests_count",
    "offsite_requests_count",
    "robots_disallowed_count",
    "items_scraped",
    "items_dropped",
    "elapsed_seconds",
    "response_bytes",
    "response_status_count",
)


def _stats_projection(stats: Any, delivered: int = 0) -> dict[str, Any]:
    """把 ``CrawlStats`` 压成协议声明的子集。

    ``on_scraped_item`` 恒返回 ``None``，所以上游会把每一条都记成 ``items_dropped``；
    这个计数不能直接当成「被丢弃的数据」交给模型。插件实际已收进 state 的数量是
    ``delivered``，把它投影成 ``items_scraped``，两者的差额才是真正没有收下的条目。
    """
    data = stats.to_dict()
    projected = {key: data[key] for key in _STATS_KEYS if key in data}
    if "items_scraped" in projected:
        projected["items_scraped"] = delivered
    if "items_dropped" in projected:
        projected["items_dropped"] = max(0, int(data.get("items_dropped", 0)) - delivered)
    return projected


def _crawl_policy(args: dict[str, Any]) -> dict[str, Any]:
    """读部署命名空间里的爬虫策略旋钮。

    全是部署级（不进设置卡、模型入参到不了这里）：它们决定的是「这台机器怎么对待别人的
    站点」—— 遵不遵守 robots.txt、隔多久发一个请求、同时开几条连接 —— 那是部署方的表态，
    不是某次会话的偏好。取值一律**报错而不夹**：一个写错的 0 被悄悄抬成 1，读日志的人
    只会以为「配的就是这样」。Host schema 已经挡了一层类型，但协议层不能假设调用方一定
    经过 Host：直接起 sidecar 的测试、未来别的调用方都要拿到同一个错误。

    :param args: 协议参数
    :returns: 交给 Spider 类属性与构造器的那一份
    :raises adapters.AdapterError: 取值非法
    """
    import math

    from adapters import AdapterError, _positive_int

    deployment = args.get("deployment")
    if deployment is None:
        knobs: dict[str, Any] = {}
    elif isinstance(deployment, dict):
        knobs = deployment
    else:
        raise AdapterError("BAD_ARGS", "deployment must be an object or null")
    strategy = knobs.get("crawlStrategy", "bfs")
    if strategy not in ("bfs", "dfs"):
        raise AdapterError("BAD_ARGS", f"crawlStrategy must be 'bfs' or 'dfs', got {strategy!r}")
    delay_ms = knobs.get("crawlDownloadDelayMs", 0)
    if (
        isinstance(delay_ms, bool)
        or not isinstance(delay_ms, (int, float))
        or not math.isfinite(float(delay_ms))
        or delay_ms < 0
    ):
        raise AdapterError("BAD_ARGS", "crawlDownloadDelayMs must be a finite non-negative number")
    checkpoint_dir = knobs.get("crawlCheckpointDir")
    if checkpoint_dir is not None and not isinstance(checkpoint_dir, str):
        raise AdapterError("BAD_ARGS", "crawlCheckpointDir must be a string or null")
    obey_robots = knobs.get("crawlRespectRobots", False)
    if not isinstance(obey_robots, bool):
        raise AdapterError("BAD_ARGS", "crawlRespectRobots must be a boolean")
    autothrottle = knobs.get("crawlAutothrottle", False)
    if not isinstance(autothrottle, bool):
        raise AdapterError("BAD_ARGS", "crawlAutothrottle must be a boolean")
    concurrency = _positive_int(
        knobs.get("crawlConcurrentRequests"), "crawlConcurrentRequests", DEFAULT_CONCURRENT_REQUESTS
    )
    # 并发是重量级资源：不设上限时一个部署值 1_000_000_000 会让 Spider 一次排满请求。
    # 64 已经远高于 macOS arm64 上已验证的范围，同时保留一个明确的拒绝理由。
    if concurrency > 64:
        raise AdapterError("BAD_ARGS", "crawlConcurrentRequests must be at most 64")
    return {
        "strategy": strategy,
        "delay_seconds": float(delay_ms) / 1000.0,
        "concurrency": concurrency,
        "obey_robots": obey_robots,
        "autothrottle": autothrottle,
        "checkpoint_dir": checkpoint_dir if isinstance(checkpoint_dir, str) else "",
    }


def _clip_markdown(text: str, budget: int) -> str:
    """把单页正文封顶到 budget 字符。

    ``max_pages`` 限的是**页数**，页内正文长度是另一根轴。一页几 MB 的 HTML 会一路留在
    state 里，而 crawl.status 每次轮询都把它整份序列化回去。

    截断说明本身也必须算进 budget，否则 ``budget + len(suffix)`` 会重新越过上界；
    budget 小到装不下说明时，只回前缀，不再追加说明。

    :param text: 原始正文
    :param budget: 字符上限；<=0 表示不封顶（与既有调用约定一致）
    :returns: 封顶后的正文；被截断时带上省略说明
    """
    if budget <= 0 or len(text) <= budget:
        return text
    suffix = f"\n\n[truncated at {budget} chars]"
    if len(suffix) >= budget:
        return text[:budget]
    return text[: budget - len(suffix)] + suffix


def _emit_event(event: str, **fields: Any) -> None:
    """往 stdout 推一条没有 id 的事件帧。

    stdout 是与宿主的协议通道；事件帧与响应帧走同一条流，靠有没有 ``event`` 字段区分。
    桥接层晚于本模块导入，所以这里在函数体内 import，避免循环依赖。

    :param event: 事件名
    :param fields: 事件字段
    """
    import bridge

    bridge.emit({"event": event, **fields})


DEFAULT_PORTS = {"http": 80, "https": 443}


def _canonical_host(url: str) -> str | None:
    """取 URL 的规范化主机名：小写 + IDNA，IPv6 去括号。

    ``urlparse().hostname`` 对 Unicode 域名返回原字符串，而浏览器/链接队列里常见
    punycode；不统一成 IDNA 会让同一台主机在两种写法下判成两个域。解析失败（包括
    ``http://[::1`` 这种未闭合 IPv6）返回 None，由调用方报明确的 URL 错误。
    """
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower()
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        # 已经含非法标签的主机不在这里猜；保留原值让后续 URL 闸门拒绝。
        return host


def _source_port(url: str) -> int | None:
    """源 URL 的有效端口：显式端口，缺省时按 scheme 的默认端口。"""
    try:
        parsed = urlparse(url)
        if parsed.port is not None:
            return parsed.port
    except ValueError:
        return None
    return DEFAULT_PORTS.get(parsed.scheme.lower())


def _source_scheme(url: str) -> str | None:
    """源 URL 的 scheme；未闭合 IPv6 等解析失败返回 None。"""
    try:
        return urlparse(url).scheme.lower() or None
    except ValueError:
        return None


def _allowed_domains(url: str) -> set[str]:
    """从起始 URL 推出允许的域名集合，避免爬虫爬去站外。

    返回的是**主机名**集合（另加 netloc 以兼容 Scrapling 的 ``request.domain``），
    端口与 scheme 的严格同源判断由 :func:`_within_allowed_domains` 用 state 里的
    source_scheme/source_port 完成；这里先做 IDNA 与小写归一，避免 Unicode/punycode
    两种写法互相判错。
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return set()
    host = _canonical_host(url)
    if not host:
        return set()
    values = {host}
    try:
        port = parsed.port
    except ValueError:
        return values
    scheme = parsed.scheme.lower()
    effective = port if port is not None else DEFAULT_PORTS.get(scheme)
    if effective is not None and effective != DEFAULT_PORTS.get(scheme):
        values.add(f"[{host}]:{effective}" if ":" in host else f"{host}:{effective}")
    # Scrapling 的 Request.domain 用 netloc；IPv6 的 netloc 带方括号，补一份。
    if ":" in host:
        values.add(f"[{host}]")
    return values


def _within_allowed_domains(
    url: str,
    allowed: set[str],
    *,
    scheme: str | None = None,
    port: int | None = None,
) -> bool:
    """这个地址还在起始域里吗。

    口径是「同一 scheme、同一有效端口、主机相等或落在允许主机的子域下」。旧实现只比
    netloc 字符串：``example.com`` 与 ``example.com:443`` 互不相等，``http`` 源也能
    接受 ``https`` 链接，Unicode 与 punycode 同样对不上。这里把三件事分开判：
    scheme、端口、主机后缀。

    ``scheme``/``port`` 为空时保留旧的 host-only 口径，供直接调用与单元测试使用；
    :func:`_collect_page` 会传 state 里的真实源站值。

    :param url: 待判定的地址
    :param allowed: 允许的域集合
    :param scheme: 源站 scheme；None 表示不比较
    :param port: 源站有效端口；None 表示不比较
    :returns: 是否仍在起始域内
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    target_host = _canonical_host(url)
    if not target_host:
        return False
    if scheme is not None and parsed.scheme.lower() != scheme.lower():
        return False
    if port is not None:
        try:
            target_port = parsed.port if parsed.port is not None else DEFAULT_PORTS.get(parsed.scheme.lower())
        except ValueError:
            return False
        if target_port != port:
            return False
    # allowed 里可能同时有 host 与 host:port。host 项只放行该 scheme 的默认端口；
    # host:port 项只放行那一个端口。旧实现只看字符串前缀，``a.test`` 会把
    # ``a.test:9090`` 也放过去。source 的 scheme/port 在调用方已另判一层。
    try:
        target_port = parsed.port if parsed.port is not None else DEFAULT_PORTS.get(parsed.scheme.lower())
    except ValueError:
        return False
    for entry in allowed:
        entry_host = entry
        entry_port: int | None = None
        if entry_host.startswith("[") and "]" in entry_host:
            closing = entry_host.index("]")
            entry_port_text = entry_host[closing + 1 :]
            entry_host = entry_host[1:closing]
            if entry_port_text.startswith(":") and entry_port_text[1:].isdigit():
                entry_port = int(entry_port_text[1:])
        elif entry_host.count(":") == 1 and entry_host.rsplit(":", 1)[1].isdigit():
            entry_host, entry_port_text = entry_host.rsplit(":", 1)
            entry_port = int(entry_port_text)
        canonical_entry = (
            _canonical_host(f"http://[{entry_host}]/" if ":" in entry_host else f"http://{entry_host}/")
            if entry_host
            else None
        )
        if canonical_entry is None:
            continue
        entry_host = canonical_entry
        if not (target_host == entry_host or target_host.endswith(f".{entry_host}")):
            continue
        if entry_port is None:
            if target_port == DEFAULT_PORTS.get(parsed.scheme.lower()):
                return True
        elif target_port == entry_port:
            return True
    return False


def _crawl_patterns(value: Any, field: str) -> list[str]:
    """校验并编译 crawl 的 include/exclude 正则。"""
    from adapters import AdapterError

    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise AdapterError("BAD_ARGS", f"{field} must be an array of non-empty strings")
    for pattern in value:
        if len(pattern) > MAX_CRAWL_PATTERN_CHARS:
            raise AdapterError(
                "BAD_ARGS",
                f"invalid crawl pattern: longer than {MAX_CRAWL_PATTERN_CHARS} characters",
            )
        try:
            re.compile(pattern)
        except re.error as error:
            raise AdapterError("BAD_ARGS", f"invalid crawl pattern: {error}") from error
    return value


def _pause_spider(pause: Any, *, force: bool) -> None:
    """请求 Spider 暂停；``force`` 时再调一次走引擎的强制取消通道。

    Scrapling 的 ``pause()`` 第一次是优雅停止，第二次才 ``cancel_scope.cancel()``。
    这里把两次调用收在一处：用户 stop / 到点必须真的把在途请求也取消，不能只把
    标志写进 state；关机的第一拍仍先优雅停，等不到再强制。

    ``pause`` 可能在 Spider 的 ``_engine`` 还没建立时抛 ``RuntimeError``，那一段
    由 ``stop_requested`` 标志兜住，不能让异常从收页回调里冒出去。
    """
    with suppress(RuntimeError):
        pause()
    if force:
        with suppress(RuntimeError):
            pause()


def _mark_expired(state: dict[str, Any], crawl_id: str, url: str, pause: Any) -> None:
    """只记一次「预算到点」，并把 Spider 强制停掉。

    定时器和回调都可能先看到截止；谁先到谁落笔，另一条路径看到标记就不再重复发事件。
    """
    with _CRAWL_LOCK:
        if state.get("finished") is True or state.get("stop_requested") is True or state.get("expired") is True:
            return
        state["expired"] = True
        state["stop_requested"] = True
        state["stop_reason"] = "deadline"
    _emit_event(
        "crawlSkipped",
        crawlId=crawl_id,
        url=redact_url_secrets(url),
        text=f"crawl stopped: runtime budget of {state.get('budget_ms', DEFAULT_MAX_RUNTIME_MS)}ms reached",
    )
    _pause_spider(pause, force=True)


def _collect_page(
    item: dict[str, Any],
    *,
    state: dict[str, Any],
    limit: int,
    crawl_id: str,
    domains: set[str],
    pause: Any,
) -> None:
    """收一页：停止/截止/域内/清洗/封顶，与 content 模式同一条判据。"""
    pages: list[dict[str, Any]] = state["pages"]
    # 停止标志优先于任何 URL 过滤：用户已经 stop 或关机时，页面上是什么都不该再触发
    # 一次网络/过滤工作，更不该把用户主动停止误写成预算到期。
    with _CRAWL_LOCK:
        if state.get("stop_requested") is True:
            stop_reason = str(state.get("stop_reason") or "user")
            expired = state.get("expired") is True
        else:
            stop_reason = ""
            expired = False
        # 页数已满是一个正常的「不再收」状态，不该再触发截止事件；先判它，
        # 让直接调用 on_scraped_item 的单元测试与引擎里的上限分支同解。
        full = len(pages) >= limit
    if full:
        return
    if stop_reason:
        text = (
            f"crawl stopped: runtime budget of {state.get('budget_ms', DEFAULT_MAX_RUNTIME_MS)}ms reached"
            if expired
            else f"crawl stopped by {stop_reason}"
        )
        _emit_event(
            "crawlSkipped",
            crawlId=crawl_id,
            url=redact_url_secrets(str(item.get("url", ""))),
            text=text,
        )
        return
    page_url = str(item.get("url", ""))
    if time.monotonic() >= state["deadline"]:
        _mark_expired(state, crawl_id, page_url, pause)
        return
    allowed, reason = url_allowed(page_url)
    if allowed and not _within_allowed_domains(
        page_url,
        domains,
        scheme=state.get("source_scheme"),
        port=state.get("source_port"),
    ):
        allowed, reason = False, "left the start origin (redirect)"
    if not allowed:
        _emit_event(
            "crawlSkipped",
            crawlId=crawl_id,
            url=redact_url_secrets(page_url),
            text=f"skipped {redact_url_secrets(page_url)}: {reason}",
        )
        return
    markdown = str(item.get("markdown", ""))
    if state["strip_inline_images"]:
        from adapters import drop_data_uris

        markdown = drop_data_uris(markdown)
    page = {
        "url": redact_url_secrets(page_url),
        "title": redact_url_secrets(str(item.get("title", ""))),
        "markdown": _clip_markdown(markdown, state["max_content_chars"]),
    }
    with _CRAWL_LOCK:
        if state.get("stop_requested") is True:
            return
        if len(pages) >= limit:
            return
        pages.append(page)
        done = len(pages)
    _emit_event(
        "progress",
        crawlId=crawl_id,
        done=done,
        limit=limit,
        text=f"{done}/{limit} {redact_url_secrets(page_url)}",
    )
    if done >= limit:
        # 到页数上限就停止继续发现/排队，而不是只让回调以后 return：ContentSpider 的
        # 链接发现会在同一轮把当前页的全部链接排进队列，不主动停会多打请求。
        _pause_spider(pause, force=True)


def _collect_row(
    item: dict[str, Any],
    *,
    state: dict[str, Any],
    limit: int,
    crawl_id: str,
    pause: Any,
) -> None:
    """收一行结构化 feed 数据；行本身不再发请求，因此只受页数/时长约束。"""
    rows: list[dict[str, Any]] = state["rows"]
    with _CRAWL_LOCK:
        if state.get("stop_requested") is True:
            stop_reason = str(state.get("stop_reason") or "user")
            expired = state.get("expired") is True
        else:
            stop_reason = ""
            expired = False
        full = len(rows) >= limit
    if full:
        return
    if stop_reason:
        text = (
            f"crawl stopped: runtime budget of {state.get('budget_ms', DEFAULT_MAX_RUNTIME_MS)}ms reached"
            if expired
            else f"crawl stopped by {stop_reason}"
        )
        _emit_event("crawlSkipped", crawlId=crawl_id, url="", text=text)
        return
    if time.monotonic() >= state["deadline"]:
        _mark_expired(state, crawl_id, "", pause)
        return
    with _CRAWL_LOCK:
        if state.get("stop_requested") is True:
            return
        if len(rows) >= limit:
            return
        rows.append(copy.deepcopy(dict(item)))
        done = len(rows)
    _emit_event(
        "progress",
        crawlId=crawl_id,
        done=done,
        limit=limit,
        text=f"{done}/{limit} row",
    )
    if done >= limit:
        # Feed 的上游实现会在 on_scraped_item 之后继续遍历同一份文档；到量必须主动停，
        # 否则 maxItems 只封「入账」不封「遍历」。
        _pause_spider(pause, force=True)


_MAX_STATIC_REDIRECTS = 10


def _clone_async_logic(logic: Any) -> Any:
    """按现有 logic 的配置建一个未进入的同类 logic，供单次逻辑请求独占会话。

    curl_cffi 的异步会话把 ``curl_options`` 放在会话对象上，而 Spider 的所有并发
    请求共享同一个 ``_async_curl_session``；在那个字典上写逐跳 RESOLVE 会互相覆盖，
    所以每次逻辑请求克隆一份配置并自己 ``__aenter__`` 出独立会话（cookie 罐仍与
    原会话共用，登录态与 Set-Cookie 保持连续）。关闭由调用方负责。
    """
    from scrapling.engines.static import _ConfigurationLogic

    config = {
        key.removeprefix("_default_"): getattr(logic, key)
        for key in _ConfigurationLogic.__slots__
        if key.startswith("_default_")
    }
    config["stealthy_headers"] = logic._stealth
    config["selector_config"] = logic.selector_config
    config["proxy_rotator"] = logic._proxy_rotator
    return type(logic)(**config)


async def _pinned_async_request(request: Any, method: str, stealth: Any, **kwargs: Any) -> Any:
    """在 Spider 的每个请求上逐跳复核、剥跨源凭据并把判定地址钉给 curl。

    ``FetcherSession`` 的 ``follow_redirects="safe"`` 只拦私网跳转：它不复核
    ``ALLOWED_HOSTS``、不做 DNS 钉扎，也不会在跨源时收走自定义头/Cookie。这里把
    静态抓取已经采用的逐跳语义搬到 Spider：每一跳先 ``url_allowed``，跨源丢弃
    headers/cookies、清掉初始查询串；请求本身交给底层 ``FetcherSession`` 的
    ``_make_request``，但强制 ``follow_redirects=False``，重定向由本函数自己走。

    代理按当前 URL 每跳选：轮换模式传共享 ``proxy_rotator``，否则用
    ``proxies_for``（``{"all": ""}`` 压掉上一跳/环境代理）。
    地址钉扎读的是 ``url_allowed`` 同一次判定留下的同上下文记录（
    ``media.static_pin_options``），不重新解析。

    curl_cffi 0.17 的 ``AsyncSession.request`` 不收 ``curl_options``，RESOLVE 只能
    写在会话的 ``curl_options`` 字典上；共享会话不能逐跳改，所以绑定到真实 logic 的
    请求会为这一条逻辑请求克隆独占会话（cookie 罐共用）。测试里传入的无绑定函数
    仍走参数面（``curl_options`` 关键字），保持替身接口。

    :param request: 底层 ``_ASyncSessionLogic._make_request`` 的绑定方法
    :param method: HTTP 方法
    :param stealth: Scrapling 的 stealth 开关
    :param kwargs: 原请求参数
    :returns: 最终 ``Response``
    """
    import adapters
    import guard
    import media
    from curl_cffi.const import CurlOpt

    url = kwargs.pop("url", "")
    if not isinstance(url, str) or not url:
        return await request(method, stealth=stealth, **kwargs)

    headers = kwargs.get("headers")
    cookies = kwargs.get("cookies")
    kwargs.pop("follow_redirects", None)
    kwargs.pop("max_redirects", None)
    kwargs.pop("proxy", None)
    first_origin = adapters._static_origin(url)
    current_url = url
    current_method = method
    history: list[Any] = []

    owner = getattr(request, "__self__", None)
    shared = getattr(owner, "_async_curl_session", None) if owner is not None else None
    caller_curl_options = kwargs.get("curl_options")
    fresh: Any = None
    base_request = request
    if owner is not None and shared is not None and hasattr(shared, "curl_options"):
        fresh = _clone_async_logic(owner)
        await fresh.__aenter__()
        base_request = getattr(request, "__func__", request)
        if hasattr(shared, "_cookies"):
            fresh._async_curl_session._cookies = shared._cookies
        if isinstance(caller_curl_options, dict):
            fresh._async_curl_session.curl_options.update(caller_curl_options)

    try:
        for hop in range(_MAX_STATIC_REDIRECTS + 1):
            allowed, reason = guard.url_allowed(current_url)
            if not allowed:
                raise adapters._url_blocked_error(current_url, reason)
            pin = media.static_pin_options(current_url)
            request_kwargs = dict(kwargs)
            request_kwargs["url"] = current_url
            request_kwargs["follow_redirects"] = False
            request_kwargs["max_redirects"] = 0
            request_kwargs.pop("proxy_rotator", None)
            hop_rotator = guard.proxy_rotator_for(current_url)
            if hop_rotator is not None:
                # 轮换模式：上游拒绝同时出现 proxy_rotator 与会话级默认代理；显式传空
                # proxies 覆盖会话初始化时可能留下的 _default_proxies，同时让 rotator
                # 为本跳选出的代理生效。
                request_kwargs["proxies"] = {}
                request_kwargs["proxy_rotator"] = hop_rotator
            else:
                # 空表表示明确直连：不能留下会话初始化时按起始 URL 定下的代理。
                hop_proxies = guard.proxies_for(current_url)
                request_kwargs["proxies"] = hop_proxies if hop_proxies is not None else {}
            if headers is not None:
                request_kwargs["headers"] = headers
            else:
                request_kwargs.pop("headers", None)
            if cookies is not None:
                request_kwargs["cookies"] = cookies
            else:
                request_kwargs.pop("cookies", None)
            if fresh is not None:
                request_kwargs.pop("curl_options", None)
                curl_options = fresh._async_curl_session.curl_options
                had_resolve = CurlOpt.RESOLVE in curl_options
                previous = curl_options.get(CurlOpt.RESOLVE)
                if pin:
                    curl_options.update(pin)
                else:
                    curl_options.pop(CurlOpt.RESOLVE, None)
                try:
                    response = await base_request(fresh, current_method, stealth=stealth, **request_kwargs)
                finally:
                    if had_resolve:
                        curl_options[CurlOpt.RESOLVE] = previous
                    else:
                        curl_options.pop(CurlOpt.RESOLVE, None)
            else:
                resolved = dict(caller_curl_options) if isinstance(caller_curl_options, dict) else {}
                resolved.pop(CurlOpt.RESOLVE, None)
                if pin:
                    resolved.update(pin)
                if resolved:
                    request_kwargs["curl_options"] = resolved
                else:
                    request_kwargs.pop("curl_options", None)
                response = await request(current_method, stealth=stealth, **request_kwargs)
            status = int(getattr(response, "status", 0) or 0)
            location = media._header_value(getattr(response, "headers", None), "Location")
            if 300 <= status < 400 and location:
                if hop >= _MAX_STATIC_REDIRECTS:
                    raise adapters.AdapterError("FETCH_FAILED", f"crawl exceeded {_MAX_STATIC_REDIRECTS} redirects")
                next_url = urljoin(current_url, location)
                next_allowed, next_reason = guard.url_allowed(next_url)
                if not next_allowed:
                    raise adapters._url_blocked_error(next_url, next_reason)
                cross_origin = adapters._static_origin(next_url) != first_origin
                if cross_origin and current_method.upper() not in {"GET", "HEAD"} and status in {307, 308}:
                    raise adapters.AdapterError(
                        "FETCH_FAILED",
                        "refusing to forward a request body to another origin after a 307/308 redirect",
                    )
                if cross_origin:
                    # 跨源后不再转发调用方给的自定义凭据。
                    headers = None
                    cookies = None
                # 初始查询串只属于第一跳；后续 URL 自己带查询串。
                kwargs.pop("params", None)
                if status in {301, 302, 303} and current_method.upper() not in {"GET", "HEAD"}:
                    current_method = "GET"
                    for key in ("data", "json", "content", "files"):
                        kwargs.pop(key, None)
                    if headers is not None:
                        headers = {key: value for key, value in headers.items() if key.lower() != "content-type"}
                history.append(response)
                current_url = next_url
                continue
            if history:
                response.history = history
            return response
        return None  # pragma: no cover —— 循环每一支都 return/raise
    finally:
        if fresh is not None:
            await fresh.__aexit__(None, None, None)


def _session_config(manager: Any, url: str) -> None:
    """给爬虫换一份逐跳复核/钉扎 + 部署代理的静态会话。"""
    from scrapling.engines.static import _ASyncSessionLogic
    from scrapling.fetchers import FetcherSession

    class _PinnedAsyncSession(_ASyncSessionLogic):
        """把每个请求交给逐跳复核函数；不改上游 Spider 的调用面。"""

        async def _make_request(self, method: str, stealth: Any = None, **kwargs: Any) -> Any:
            return await _pinned_async_request(super()._make_request, method, stealth, **kwargs)

    class _PinnedFetcherSession(FetcherSession):
        """返回一个带逐跳复核的同步接口替身；生命周期仍由 FetcherSession 管。"""

        async def __aenter__(self) -> Any:
            if self._client is not None:
                raise RuntimeError("This FetcherSession instance already has an active asynchronous session.")
            config = {
                key.removeprefix("_default_"): getattr(self, key)
                for key in FetcherSession.__slots__
                if key.startswith("_default_")
            }
            config["stealthy_headers"] = self._stealth
            config["selector_config"] = self.selector_config
            config["proxy_rotator"] = self._proxy_rotator
            self._client = _PinnedAsyncSession(**config)
            try:
                result = await cast(Any, self._client).__aenter__()
            except Exception:
                self._client = None
                raise
            self._is_alive = True
            return result

    import guard

    session_kwargs: dict[str, Any] = {"follow_redirects": "safe"}
    # 轮换模式由 _pinned_async_request 按每一跳决定 proxy_rotator 或明确直连；会话级
    # 若同时留下 proxies，上游会在启用轮换的请求上以 ValueError 拒绝。
    if not guard.rotation_enabled():
        proxies = proxies_for(url)
        if proxies is not None:
            session_kwargs["proxies"] = proxies
    manager.add("default", _PinnedFetcherSession(**session_kwargs))


def _make_spider(
    url: str,
    limit: int,
    crawl_id: str,
    state: dict[str, Any],
    domains: set[str],
    policy: dict[str, Any],
    options: dict[str, Any] | None = None,
) -> Any:
    """动态造一个 spider 类。

    Spider 的 ``start_urls`` / ``allowed_domains`` / ``max_pages`` / ``output_dir``
    都是**类属性**而不是 ``__init__`` 参数 —— ``Spider.__init__`` 只收 crawldir 与
    interval，当构造参数传会直接 TypeError。所以只能在类体上写。待站策略（robots.txt、
    限速、并发、抓取顺序）同理，它们也是 Spider 的类属性。

    :param url: 起始 URL
    :param limit: 最多爬多少页（ContentSpider 的口径是「已转换的页」；达到上限时
        这里会强制 pause，但已经排进并发队列的请求仍可能完成，见上游 ContentSpider 文档）
    :param crawl_id: 爬虫 id，用于日志
    :param state: 结果槽；爬完写进它
    :param domains: 起始域集合，链接发现与收页复核共用同一份
    :param policy: ``_crawl_policy`` 读出的待站策略
    :returns: spider 实例
    """
    from scrapling.spiders import ContentSpider, CrawlRule, LinkExtractor

    settings = options or {}
    content_selector = settings.get("css_selector")
    content_body_only = settings.get("main_content_only", True)
    include_patterns = settings.get("include_patterns") or []
    exclude_patterns = settings.get("exclude_patterns") or []

    class Collector(ContentSpider):
        """把页面攒进 state 并向上报进度，不落盘。"""

        name = f"scrapling-{crawl_id}"
        start_urls = [url]
        allowed_domains = domains
        max_pages = limit
        output_dir = None
        css_selector = content_selector
        main_content_only = content_body_only
        # 待站策略。robots_txt_obey 打开后 0.5 的取数规则是：抓取异常或 5xx → 该域按
        # 全面禁止处理；站点没有 robots.txt（404）→ 视作允许全部。所以这一档要么别开，
        # 要么确认目标站点 robots.txt 取得回来。
        robots_txt_obey = policy["obey_robots"]
        download_delay = policy["delay_seconds"]
        concurrent_requests = policy["concurrency"]
        crawl_strategy = policy["strategy"]
        autothrottle_enabled = policy["autothrottle"]

        def rules(self) -> list[Any]:
            """按模型给的 allow/deny 收窄链接发现；没给就沿用默认。"""
            return [
                CrawlRule(
                    LinkExtractor(
                        allow=include_patterns or (),
                        deny=exclude_patterns or (),
                    )
                )
            ]

        def configure_sessions(self, manager: Any) -> None:
            """把爬虫的会话换成「只跟安全重定向、走配置里那份代理」的那一份。

            Spider 默认加的是不带参数的 ``FetcherSession()``，重定向按 curl_cffi 的默认走 —— 跳向私网
            不会被拦。Host 闸门只判起点 URL，重定向目标是它看不到的，所以这里必须自己拦：
            ``follow_redirects="safe"`` 让 curl_cffi 拒绝跳向私网的跳转。

            代理按起点 URL 定档（``allowed_domains`` 已经把爬虫锁在起点所在的域里，所以
            整场爬只有一个出口该选）。``proxies`` 为 None 表示用户没配任何代理相关设置，
            那就不传这个词，让 curl_cffi 照旧读环境 —— 与本包不介入时一致。

            :param manager: SessionManager
            """
            _session_config(manager, url)

        async def on_scraped_item(self, item: dict[str, Any]) -> dict[str, Any] | None:
            """收一页并报进度。

            返回 None 表示「不要把这条当成要写出的结果」—— 我们已经把结果收进
            state 了，再让 spider 落一次盘是白费 IO。

            **必须是 async**：基类是 async 方法，引擎会 await 它。写成同步方法的话
            `await None` 抛 TypeError，会把 parse() 这个生成器**在 yield 出后续链接请求
            之前**打断 —— 表现是「只爬到第一页就停」，而且不报任何错。

            :param item: spider 交来的页面
            :returns: 恒为 None
            """
            _collect_page(
                item,
                state=state,
                limit=limit,
                crawl_id=crawl_id,
                domains=domains,
                pause=self.pause,
            )
            return None

    return Collector(crawldir=policy["checkpoint_dir"] or None)


def _make_sitemap_spider(
    url: str,
    limit: int,
    crawl_id: str,
    state: dict[str, Any],
    domains: set[str],
    policy: dict[str, Any],
    options: dict[str, Any],
) -> Any:
    """SitemapSpider：只抓 sitemap 里的 loc，不跟随页面内链接。

    ``max_pages`` / ``css_selector`` / ``main_content_only`` 不是上游 SitemapSpider 声明的类
    属性（content 模式那一支才认这三个），引擎读不到它们；页数上限与正文范围由下面那个
    ``parse`` 自己取，别把它们当成引擎会执行的旋钮。
    """
    from scrapling.spiders import CrawlRule, LinkExtractor, SitemapSpider

    include = options["include_patterns"]
    exclude = options["exclude_patterns"]
    follow = options["sitemap_follow"]
    content_selector = options["css_selector"]
    body_only = options["main_content_only"]
    alternate_links = bool(options.get("sitemap_alternate_links", False))

    # 发现期的账：上游的 ``max_pages`` 只拦 ``parse()``（收页），发现期的 sitemap 请求是
    # 另一条路 —— 一个 sitemapindex 指向几百个子 sitemap 时，``maxPages=2`` 照样能打出
    # 几百次请求。这里给两个发现维度各设同一道上限。
    # 放在类外是必须的：类体里的名字不构成方法的闭包（方法里读不到）。
    discovery = {"sitemaps": 0, "urls": 0}

    def _cap_discovery() -> None:
        """记下「发现期被截断」这件事，让作业结果能说出为什么少。"""
        if not state.get("notice"):
            state["notice"] = (
                f"sitemap discovery stopped at maxPages={limit}: at most {limit} child sitemaps "
                f"and {limit} sitemap URLs are followed"
            )

    class Collector(SitemapSpider):
        name = f"scrapling-{crawl_id}"
        sitemap_urls = [options["sitemap_url"]]
        sitemap_follow = LinkExtractor(allow=follow) if follow else None
        sitemap_alternate_links = alternate_links
        allowed_domains = domains
        max_pages = limit
        css_selector = content_selector
        main_content_only = body_only
        robots_txt_obey = policy["obey_robots"]
        download_delay = policy["delay_seconds"]
        concurrent_requests = policy["concurrency"]
        crawl_strategy = policy["strategy"]
        autothrottle_enabled = policy["autothrottle"]

        def rules(self) -> list[Any]:
            if not include and not exclude:
                return []
            return [
                CrawlRule(
                    LinkExtractor(allow=include or (), deny=exclude or ()),
                    callback=self.parse,
                )
            ]

        def configure_sessions(self, manager: Any) -> None:
            # 代理必须按真正要打的 sitemap URL 选，不能按起点 url：两处不同主机时
            # 选出来的代理会与出站目标错配。
            _session_config(manager, options["sitemap_url"])

        async def _parse_sitemap(self, response: Any) -> Any:
            """把 SitemapSpider 的发现期请求也收进 maxPages 上限。

            判两类请求：回调仍是 ``_parse_sitemap`` 的是子 sitemap 文档，其余是要抓的页面
            URL；两类各自按 ``limit`` 封顶，超出的不再发出，并给作业结果留一条 notice。

            站外请求必须在**消耗额度之前**丢掉：否则一条 ``evil.example`` 会把本地合法
            URL 的额度吃掉，``maxPages=1`` 时一个合法页面都不会被请求。
            """
            async for request in super()._parse_sitemap(response):
                request_url = str(getattr(request, "url", ""))
                if not _within_allowed_domains(
                    request_url,
                    domains,
                    scheme=state.get("source_scheme"),
                    port=state.get("source_port"),
                ):
                    _cap_discovery()
                    continue
                if not url_allowed(request_url)[0]:
                    _cap_discovery()
                    continue
                is_child_sitemap = getattr(request, "callback", None) == self._parse_sitemap
                key = "sitemaps" if is_child_sitemap else "urls"
                if discovery[key] >= limit:
                    _cap_discovery()
                    continue
                discovery[key] += 1
                yield request

        async def parse(self, response: Any) -> Any:
            if self.max_pages and len(state["pages"]) >= self.max_pages:
                return
            yield {
                "url": response.url,
                "title": str(response.css("title::text").get() or "").strip(),
                "markdown": response.markdown(self.css_selector, self.main_content_only),
            }

        async def on_scraped_item(self, item: dict[str, Any]) -> dict[str, Any] | None:
            _collect_page(
                item,
                state=state,
                limit=limit,
                crawl_id=crawl_id,
                domains=domains,
                pause=self.pause,
            )
            return None

    return Collector(crawldir=policy["checkpoint_dir"] or None)


def _make_shopify_spider(
    url: str,
    limit: int,
    crawl_id: str,
    state: dict[str, Any],
    domains: set[str],
    policy: dict[str, Any],
    options: dict[str, Any],
) -> Any:
    """ShopifySpider：走 `/collections.json` 与每个集合的 `/products.json`，按变体出行。

    上游模板把三个 URL 写死成 `https://`，而本地夹具与内网镜像常常是 http；这里按起始
    URL（或 `sitemapUrl`）的 scheme 重写同一组模板，好让「同一个实现」既能打真店也能打夹具。
    """
    from urllib.parse import urlsplit

    from scrapling.spiders import ShopifySpider

    override = options.get("sitemap_url")
    if override is not None and (not isinstance(override, str) or not override):
        from adapters import AdapterError

        raise AdapterError("BAD_ARGS", "sitemapUrl must be a non-empty string or null")
    source = override or url
    parts = urlsplit(source)
    scheme = parts.scheme or "https"
    website = parts.netloc
    if not website:
        raise ValueError("shopify mode needs a host in url or sitemapUrl")

    class Collector(ShopifySpider):
        name = f"scrapling-{crawl_id}"
        target_website = website
        collections_url = f"{scheme}://{{website}}/collections.json?page={{page}}&limit=250"
        products_url = f"{scheme}://{{website}}/collections/{{handle}}/products.json?page={{page}}&limit=250"
        product_url = f"{scheme}://{{website}}/collections/{{handle}}/products/{{product_handle}}"
        allowed_domains = domains
        robots_txt_obey = policy["obey_robots"]
        download_delay = policy["delay_seconds"]
        concurrent_requests = policy["concurrency"]
        crawl_strategy = policy["strategy"]
        autothrottle_enabled = policy["autothrottle"]

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            # maxPages 在 shopify 上必须按「真正发出的 HTTP 请求」计数。上游模板按变体行
            # yield，没有 variants 的店铺一行都不出，行数上限永远不会触发；集合分页会
            # 一直请求下去。这个计数在 start_requests / parse / parse_collection 三处
            # 共同收口，初始 collections.json 也算一页请求。
            self._request_slots = 0
            self._request_lock = threading.Lock()

        def _admit_request(self) -> bool:
            """取得一次请求额度；用尽时留下可读 notice。"""
            with self._request_lock:
                if self._request_slots >= limit:
                    self._note(
                        f"shopify request budget reached at maxPages={limit}: "
                        f"stopped before issuing more collection/product pages"
                    )
                    return False
                self._request_slots += 1
                return True

        def configure_sessions(self, manager: Any) -> None:
            # 代理判定跟着**真正要打的主机**走：shopify 的 collections/products 是用
            # sitemapUrl（或 url）的 netloc 拼出来的，与 url 可能不是同一台。
            _session_config(manager, source)

        async def start_requests(self) -> Any:
            async for request in super().start_requests():
                if self._admit_request():
                    yield request

        async def parse(self, response: Any) -> Any:
            notice = self._not_a_store(response, "collections")
            if notice is not None:
                self._note(notice)
                return
            async for item in super().parse(response):
                if isinstance(item, dict) or (item is not None and self._admit_request()):
                    yield item

        async def parse_collection(self, response: Any) -> Any:
            notice = self._not_a_store(response, "products")
            if notice is not None:
                self._note(notice)
                return
            async for item in super().parse_collection(response):
                if isinstance(item, dict) or (item is not None and self._admit_request()):
                    yield item

        def _not_a_store(self, response: Any, expected: str) -> str | None:
            """判断这次响应是不是「不是 Shopify 店铺」；是则回一条人读的原因。

            上游模板对 ``response.json()["collections"]`` 直接下标：站点回 404 页或一张
            HTML 首页时，异常被引擎吞进日志，作业就这么「completed、0 行」，模型看不出
            是打错了站还是抓早了。这里把三种常见形态折成一句可断言的话。
            """
            status = getattr(response, "status", 200)
            where = str(getattr(response, "url", "") or source)
            if status != 200:
                return (
                    f"shopify source answered HTTP {status} for {where}; "
                    f"the response is not Shopify store JSON (expected {expected}.json)"
                )
            try:
                payload = response.json()
            except Exception:  # noqa: BLE001 —— 上游 json() 的异常类型随响应体变
                return (
                    f"shopify source returned a non-JSON body for {where}; "
                    f"the response is not Shopify store JSON (expected {expected}.json)"
                )
            if not isinstance(payload, dict) or not isinstance(payload.get(expected), list):
                return (
                    f"shopify source returned JSON without a {expected!r} list for {where}; "
                    f"the response is not Shopify store JSON (expected {expected}.json)"
                )
            return None

        def _note(self, notice: str) -> None:
            """只在第一条 notice 上落笔：同一份结果里留最先出现的那个原因。"""
            if not state.get("notice"):
                state["notice"] = notice

        async def on_scraped_item(self, item: dict[str, Any]) -> dict[str, Any] | None:
            _collect_row(item, state=state, limit=limit, crawl_id=crawl_id, pause=self.pause)
            return None

    return Collector(crawldir=policy["checkpoint_dir"] or None)


def _make_feed_spider(
    url: str,
    limit: int,
    crawl_id: str,
    state: dict[str, Any],
    domains: set[str],
    policy: dict[str, Any],
    options: dict[str, Any],
) -> Any:
    """XMLFeedSpider / CSVFeedSpider：按 fields 映射出行，不抓页面。

    上游 XMLFeedSpider 会在交给 parse_node 之前剥掉所有节点的 XML 命名空间，
    ``feedNamespaces`` 只用于解析 ``itertag`` 里的前缀映射，fields 的路径按本地名匹配。
    """
    from scrapling.spiders import CSVFeedSpider, XMLFeedSpider

    feed_type = options["feed_type"]
    fields = options["fields"]
    iter_tag = options["itertag"]
    namespace_pairs = options.get("feed_namespaces", ())
    base = CSVFeedSpider if feed_type == "csv" else XMLFeedSpider
    # 上游 feed 模板在 parse() 里一次性遍历整份文档，on_scraped_item 是在 yield 之后
    # 才被引擎消费的：只在 on_scraped_item 里到量 pause 时，parse_row 已经被调用完
    # 10 次（maxItems=2 也一样）。这条计数放在解析循环的入口，cap 的是「实际解析多少条」。
    emitted = {"n": 0}

    def _admit_item() -> bool:
        if emitted["n"] >= limit:
            return False
        emitted["n"] += 1
        return True

    class Collector(base):  # type: ignore[misc, valid-type]
        name = f"scrapling-{crawl_id}"
        start_urls = [options["feed_url"]]
        allowed_domains = domains
        max_pages = limit
        itertag = iter_tag
        namespaces = namespace_pairs
        robots_txt_obey = policy["obey_robots"]
        download_delay = policy["delay_seconds"]
        concurrent_requests = policy["concurrency"]
        crawl_strategy = policy["strategy"]
        autothrottle_enabled = policy["autothrottle"]

        def configure_sessions(self, manager: Any) -> None:
            # 代理按真正要打的 feedUrl 选；起点 url 只决定默认值。
            _session_config(manager, options["feed_url"])

        async def parse(self, response: Any) -> Any:
            """在解析循环的出口处停，而不是让基类把整份文档遍历完。

            ``parse_row`` / ``parse_node`` 返回空只能让单条不产出；基类的 ``for`` 仍会
            继续走到文档末尾，``maxItems`` 于是只封「入账」不封「遍历」。这里一拿到
            limit 条就停掉自身的生成器，基类不再拉到下一行。
            """
            async for item in super().parse(response):
                yield item
                if emitted["n"] >= limit:
                    break

        async def parse_node(self, response: Any, node: Any) -> Any:
            if not _admit_item():
                return
            yield {name: node.findtext(path) for name, path in fields.items()}

        async def parse_row(self, response: Any, row: dict[str, Any]) -> Any:
            if not _admit_item():
                return
            yield {name: row.get(path) for name, path in fields.items()}

        async def on_scraped_item(self, item: dict[str, Any]) -> dict[str, Any] | None:
            _collect_row(item, state=state, limit=limit, crawl_id=crawl_id, pause=self.pause)
            return None

    return Collector(crawldir=policy["checkpoint_dir"] or None)


def _shopify_sitemap_arg(mode: str, value: Any) -> Any:
    """shopify 的 sitemapUrl 只收非空字符串或 null（与 _make_shopify_spider 同一条判据）。

    提前到这里判，是因为后面的 url_allowed 复核要拿它当字符串处理：先判干净，才不会把
    类型错误翻成 CRAWL_SETUP_FAILED。拆成函数也顺手把 crawl_run 的分支数压回去。

    :param mode: 爬取模式
    :param value: 协议参数 sitemapUrl
    :returns: 原值
    """
    if mode == "shopify" and value is not None and (not isinstance(value, str) or not value):
        from adapters import AdapterError

        raise AdapterError("BAD_ARGS", "sitemapUrl must be a non-empty string or null")
    return value


def _owner_arg(args: dict[str, Any]) -> str:
    """读取可选的 crawl owner，非法值在查表之前就拒。

    owner 是 Host 每次 run 生成的随机串，用来把 ``crawl.status`` / ``crawl.stop``
    限定在同一会话。旧直接调用不带 owner，保持兼容；带了就必须是非空短字符串。
    """
    from adapters import AdapterError

    owner = args.get("owner")
    if owner is None:
        return ""
    if not isinstance(owner, str) or not owner or len(owner) > 256:
        raise AdapterError("BAD_ARGS", "owner must be a non-empty string of at most 256 characters")
    return owner


def _feed_namespaces(value: Any) -> tuple[tuple[str, str], ...]:
    """校验 feedNamespaces 的 JSON 对象形态并转成上游 namespaces 元组。"""
    from adapters import AdapterError

    if value is None:
        return ()
    if not isinstance(value, dict) or any(
        not isinstance(prefix, str) or not prefix or ":" in prefix or not isinstance(uri, str) or not uri
        for prefix, uri in value.items()
    ):
        raise AdapterError(
            "BAD_ARGS",
            "feedNamespaces must be a JSON object mapping non-empty prefixes (without ':') to non-empty URIs",
        )
    return tuple((prefix, uri) for prefix, uri in value.items())


def _validate_mode_options(
    mode: str,
    sitemap_url: Any,
    sitemap_follow: Any,
    feed_url: Any,
    feed_type: Any,
    itertag: Any,
    fields: Any,
    sitemap_alternate_links: Any = None,
    feed_namespaces: Any = None,
) -> tuple[tuple[str, str], ...]:
    """校验 sitemap / feed 模式专属参数，返回解析后的 feed 命名空间。"""
    from adapters import AdapterError

    if mode == "sitemap":
        if not isinstance(sitemap_url, str) or not sitemap_url:
            raise AdapterError("BAD_ARGS", "sitemap mode requires sitemapUrl")
        if sitemap_follow is not None:
            if not isinstance(sitemap_follow, str):
                raise AdapterError("BAD_ARGS", "sitemapFollow must be a string or null")
            if len(sitemap_follow) > MAX_CRAWL_PATTERN_CHARS:
                raise AdapterError(
                    "BAD_ARGS",
                    f"sitemapFollow must be at most {MAX_CRAWL_PATTERN_CHARS} characters",
                )
            try:
                re.compile(sitemap_follow)
            except re.error as error:
                raise AdapterError("BAD_ARGS", f"invalid sitemapFollow: {error}") from error
        if sitemap_alternate_links is not None and not isinstance(sitemap_alternate_links, bool):
            raise AdapterError("BAD_ARGS", "sitemapAlternateLinks must be a boolean")
    elif mode == "feed":
        if not isinstance(feed_url, str) or not feed_url:
            raise AdapterError("BAD_ARGS", "feed mode requires feedUrl")
        if feed_type not in ("xml", "csv"):
            raise AdapterError("BAD_ARGS", "feedType must be 'xml' or 'csv'")
        if not isinstance(itertag, str) or not itertag:
            raise AdapterError("BAD_ARGS", "itertag must be a non-empty string")
        if (
            not isinstance(fields, dict)
            or not fields
            or any(
                not isinstance(key, str) or not key or not isinstance(value, str) or not value
                for key, value in fields.items()
            )
        ):
            raise AdapterError("BAD_ARGS", "fields must be a non-empty {output: path} mapping of non-empty strings")
        namespaces = _feed_namespaces(feed_namespaces)
        if feed_type == "csv" and namespaces:
            raise AdapterError("BAD_ARGS", "feedNamespaces is only supported for XML feeds")
        prefix, separator, _ = itertag.rpartition(":")
        if separator and prefix not in dict(namespaces):
            raise AdapterError("BAD_ARGS", f"itertag prefix {prefix!r} is not defined in feedNamespaces")
        return namespaces
    return ()


def _discard_crawl(crawl_id: str, thread: Any = None) -> None:
    """把一条还没成功交付的爬虫从登记表里收掉，并尽力让已启动的线程退出。

    取消可能落在「占位已登记」到「crawl_run 返回 crawlId」之间的任何位置。宿主管不到
    没有返回的 id，所以这一条路径必须由 Python 自己把 thread 停掉、把登记摘掉；否则
    它会一直占着 MAX_CONCURRENT_CRAWLS 名额，直到进程退出或 deadline 到点。
    """
    with _CRAWL_LOCK:
        entry = _CRAWLS.get(crawl_id)
    if entry is not None:
        _request_stop(entry, reason="user")
    if thread is not None and thread.ident is not None:
        thread.join(0.05)
    with _CRAWL_LOCK:
        _CRAWLS.pop(crawl_id, None)


def crawl_run(args: dict[str, Any]) -> dict[str, Any]:  # noqa: C901 —— 启动窗口与清理顺序必须在一处读
    """起一个后台爬虫，立刻返回 crawl id。

    :param args: 协议参数
    :returns: {crawlId}
    :raises adapters.AdapterError: 参数非法、起点 URL 不安全或并发已满
    """
    from adapters import (
        DEFAULT_MAX_CONTENT_CHARS,
        AdapterError,
        _positive_int,
        _strip_inline_images,
        _url,
    )

    raise_if_cancelled()
    url = _url(args)
    max_pages = _positive_int(args.get("maxPages"), "maxPages", 20)
    max_content_chars = _positive_int(args.get("maxContentChars"), "maxContentChars", DEFAULT_MAX_CONTENT_CHARS)
    budget_ms = _positive_int(args.get("maxDurationMs"), "maxDurationMs", DEFAULT_MAX_RUNTIME_MS)
    strip_inline_images = _strip_inline_images(args)
    css_selector = args.get("cssSelector")
    if css_selector is not None and not isinstance(css_selector, str):
        raise AdapterError("BAD_ARGS", "cssSelector must be a string or null")
    main_content_only = args.get("mainContentOnly", True)
    if not isinstance(main_content_only, bool):
        raise AdapterError("BAD_ARGS", "mainContentOnly must be a boolean")
    include_patterns = _crawl_patterns(args.get("includePatterns"), "includePatterns")
    exclude_patterns = _crawl_patterns(args.get("excludePatterns"), "excludePatterns")
    mode = args.get("mode", "content")
    if mode not in ("content", "sitemap", "feed", "shopify"):
        raise AdapterError("BAD_ARGS", f"mode must be content, sitemap, feed or shopify, got {mode!r}")
    owner = _owner_arg(args)
    sitemap_url = args.get("sitemapUrl")
    sitemap_follow = args.get("sitemapFollow")
    feed_url = args.get("feedUrl")
    feed_type = args.get("feedType")
    itertag = args.get("itertag", "item")
    fields = args.get("fields")
    sitemap_alternate_links = args.get("sitemapAlternateLinks")
    feed_namespaces = _validate_mode_options(
        mode,
        sitemap_url,
        sitemap_follow,
        feed_url,
        feed_type,
        itertag,
        fields,
        sitemap_alternate_links,
        args.get("feedNamespaces"),
    )
    sitemap_url = _shopify_sitemap_arg(mode, sitemap_url)
    policy = _crawl_policy(args)
    crawl_id = uuid.uuid4().hex[:12]
    state: dict[str, Any] = {
        "error": None,
        "mode": mode,
        "pages": [],
        "rows": [],
        "stats": None,
        "max_content_chars": max_content_chars,
        "strip_inline_images": strip_inline_images,
        "budget_ms": budget_ms,
        "deadline": time.monotonic() + budget_ms / 1000,
        "notice": "",
        "stop_requested": False,
        "stop_reason": "",
        "expired": False,
        "finished": False,
        "deadline_timer": None,
        "owner": owner,
    }
    # shopify 模式真正抓的主机可以来自 sitemapUrl：_make_shopify_spider 用它的 netloc 拼
    # collections/products 两个 URL。而站内判定用的是 allowed_domains —— 两处取不同来源时
    # spider 发出的每个请求都会被判成站外，一页都收不到。所以主机以真正要打的那一个为准。
    domain_source = _domain_source_of(mode, url, sitemap_url, feed_url)
    domains = _allowed_domains(domain_source)
    state["source_scheme"] = _source_scheme(domain_source)
    state["source_port"] = _source_port(domain_source)
    state["last_read"] = time.monotonic()

    # Host 闸门判的是这条 URL，但协议层不该假设调用方一定判过：这道复核与浏览器路径上
    # 的 guard.url_allowed 是同一个实现，因此两侧同解。
    allowed, reason = url_allowed(url)
    if not allowed:
        raise AdapterError("URL_BLOCKED", f"{redact_url_secrets(url)}: {reason}")
    # sitemap / shopify 的 sitemapUrl、feed 的 feedUrl 都是 spider 会真去请求的地址，
    # 每一个都要在这里复判：只判起点的 url 等于给 sitemapUrl 留了一条不过闸的门。
    for target in (
        sitemap_url if mode in ("sitemap", "shopify") else None,
        feed_url if mode == "feed" else None,
    ):
        if target is None:
            continue
        allowed, reason = url_allowed(target)
        if not allowed:
            raise AdapterError("URL_BLOCKED", f"{redact_url_secrets(target)}: {reason}")

    with _CRAWL_LOCK:
        if _CLOSING.is_set():
            raise AdapterError("CRAWL_BUSY", "sidecar is shutting down; new crawls are not accepted")
        running = [entry for entry in _CRAWLS.values() if _is_running(entry)]
        if len(running) >= MAX_CONCURRENT_CRAWLS:
            raise AdapterError(
                "CRAWL_BUSY",
                f"already {len(running)} crawls running; the limit is {MAX_CONCURRENT_CRAWLS}",
            )
        # 淘汰只在「这次 run 已被接受」之后做：一次因 CRAWL_BUSY 被拒绝的调用不应该
        # 顺手删掉别人正在分页读取的已完成任务。
        _evict_finished_crawls()
        # 先占位再回去造 Spider。占位条目的 thread 是 None，_is_running 把它算作在跑 ——
        # 名额要在造 spider 的那几百毫秒里一直占着，否则并发调用会各自数到「还没满」。
        # stop_requested 也在占位时就位：那期间到来的叫停不能丢。
        _CRAWLS[crawl_id] = {
            "thread": None,
            "crawl_id": crawl_id,
            "state": state,
            "stop_requested": False,
        }

    def cancel_crawl() -> None:
        """取消回调：异步叫停占位条目；条目已成功收尾时不再改它的状态。"""

        def stop() -> None:
            with _CRAWL_LOCK:
                entry = _CRAWLS.get(crawl_id)
            if entry is not None and entry["state"].get("finished") is not True:
                _request_stop(entry, reason="user")

        _CANCEL_THREAD_FACTORY(target=stop, daemon=True, name=f"crawl-cancel-{crawl_id}").start()

    token = current_token()
    if token is not None:
        token.on_cancel(cancel_crawl)
    # 登记占位与登记回调之间仍有一小段窗口：如果取消恰好在里面落下，on_cancel
    # 会立刻执行上面的回调；这里再查一次，把「占位已登记但还没造 spider」的路径
    # 收干净，别让后面继续启动。
    try:
        raise_if_cancelled()
    except RequestCancelled:
        _discard_crawl(crawl_id)
        raise

    try:
        if mode == "sitemap":
            spider = _make_sitemap_spider(
                url,
                max_pages,
                crawl_id,
                state,
                domains,
                policy,
                {
                    "sitemap_url": sitemap_url,
                    "sitemap_follow": sitemap_follow,
                    "sitemap_alternate_links": bool(sitemap_alternate_links),
                    "css_selector": css_selector,
                    "main_content_only": main_content_only,
                    "include_patterns": include_patterns,
                    "exclude_patterns": exclude_patterns,
                },
            )
        elif mode == "shopify":
            spider = _make_shopify_spider(
                url,
                max_pages,
                crawl_id,
                state,
                domains,
                policy,
                {"sitemap_url": sitemap_url},
            )
        elif mode == "feed":
            spider = _make_feed_spider(
                url,
                max_pages,
                crawl_id,
                state,
                domains,
                policy,
                {
                    "feed_url": feed_url,
                    "feed_type": feed_type,
                    "itertag": itertag,
                    "fields": fields,
                    "feed_namespaces": feed_namespaces,
                },
            )
        else:
            spider = _make_spider(
                url,
                max_pages,
                crawl_id,
                state,
                domains,
                policy,
                {
                    "css_selector": css_selector,
                    "main_content_only": main_content_only,
                    "include_patterns": include_patterns,
                    "exclude_patterns": exclude_patterns,
                },
            )
    except RequestCancelled:
        _discard_crawl(crawl_id)
        raise
    except Exception as error:
        with _CRAWL_LOCK:
            _CRAWLS.pop(crawl_id, None)
        if isinstance(error, AdapterError):
            raise
        raise AdapterError("CRAWL_SETUP_FAILED", f"{type(error).__name__}: {error}") from error

    # spider 构造期间可能已经收到取消；此时还没建 thread、也没发 crawlStarted。
    # 在把任何可运行对象交出去之前收掉占位，避免刷新出的蜘蛛线程无人可叫。
    try:
        raise_if_cancelled()
    except RequestCancelled:
        _discard_crawl(crawl_id)
        raise

    def worker() -> None:
        """后台线程体：跑爬虫并把异常收进 state，不让它悄悄消失。"""
        with _CRAWL_LOCK:
            entry = _CRAWLS.get(crawl_id)
            # 关机清表后登记项可能已经不在了：这时一页都不抓。`entry` 缺失不是
            # 「没被叫停」，不能像旧代码那样用空字典的 .get 默认值继续跑。
            if entry is None or entry.get("stop_requested") is True or state.get("stop_requested") is True:
                state["finished"] = True
                timer = state.get("deadline_timer")
                if timer is not None:
                    timer.cancel()
                return
        try:
            result = spider.start()
            with _CRAWL_LOCK:
                state["stats"] = _stats_projection(
                    result.stats,
                    len(state["pages"]) + len(state["rows"]),
                )
                state["finished"] = True
                timer = state.get("deadline_timer")
                if timer is not None:
                    timer.cancel()
        except Exception as error:  # noqa: BLE001
            with _CRAWL_LOCK:
                state["error"] = f"{type(error).__name__}: {error}"
                state["finished"] = True
                timer = state.get("deadline_timer")
                if timer is not None:
                    timer.cancel()
            _emit_event("crawlError", crawlId=crawl_id, text=redact_urls_in_text(str(error)))

    thread = threading.Thread(target=worker, daemon=True, name=f"crawl-{crawl_id}")
    with _CRAWL_LOCK:
        # spider 也要登记：叫停时拿得到它，才调得动引擎的停机通道。
        _CRAWLS[crawl_id]["spider"] = spider
        _CRAWLS[crawl_id]["thread"] = thread
    # crawlStarted 必须在 start() **之前**发。反过来有两处会出错：一是快蜘蛛可能在这一帧落地
    # 之前就先推了 progress，宿主侧「第一条是 crawlStarted」的读法于是变成随缘；二是万一这一帧
    # 发不出去（stdout 断了、序列化炸了），异常抛给调用方时蜘蛛已经在跑 —— 调用方拿不到
    # crawlId，就叫不停它，那个名额要一直占到进程退出。撤占位与重抛在 _announce_crawl_started 里。
    try:
        raise_if_cancelled()
    except RequestCancelled:
        _discard_crawl(crawl_id)
        raise
    _announce_crawl_started(
        crawl_id,
        f"crawling {redact_url_secrets(url)} in {mode} mode (max {max_pages} items)",
    )
    try:
        thread.start()
    except RuntimeError:
        # 起不了线程（资源耗尽）：把占位摘掉，名额立刻还回去，别留一条永远不跑的登记。
        with _CRAWL_LOCK:
            _CRAWLS.pop(crawl_id, None)
        raise
    try:
        raise_if_cancelled()
    except RequestCancelled:
        # 线程已经起来，但 crawlId 还没返回给宿主：这是最后一个无人可叫的窗口，
        # 由 Python 自己叫停并摘登记。worker 起手会看 stop_requested 直接收尾。
        _discard_crawl(crawl_id, thread)
        raise

    # 截止不能只靠收页回调里的检查：一页都没回来时回调根本没机会跑，maxDurationMs 对
    # 「连不上/永远等」的任务等于没生效。Timer 是独立的强制停通道；它和回调里的检查
    # 共用 state 的 stop_requested/deadline，先到者落笔，后到者看到标记就退。
    def expire() -> None:
        with _CRAWL_LOCK:
            entry = _CRAWLS.get(crawl_id)
            if entry is None or state.get("finished") is True:
                return
        _mark_expired(state, crawl_id, url, spider.pause)

    timer = threading.Timer(budget_ms / 1000.0, expire)
    timer.daemon = True
    # 快爬虫可能在 Timer 构造完之前就结束：先登记再复查 finished，避免给一个已经
    # 完成的爬虫留一个睡满整个预算（默认 30 分钟）的 Timer。worker 之后那次 cancel
    # 即使早于 timer.start()，cancel 过的 Timer 再 start() 也不会执行回调。
    with _CRAWL_LOCK:
        state["deadline_timer"] = timer
        finished = state.get("finished") is True
    if finished:
        timer.cancel()
    else:
        timer.start()
    return {"crawlId": crawl_id}


def _announce_crawl_started(crawl_id: str, message: str) -> None:
    """发 crawlStarted 帧；发不出去就撤掉占位再抛。

    调用方此时已经登记了 spider 与 thread，但还没 start()。这一帧发不出去（stdout
    断了、序列化炸了）时异常要抛给调用方，登记也必须撤掉：调用方拿不到 crawlId
    就叫不停这条爬虫，留着的登记会被 _is_running 当成「正在跑」，名额一直占到
    进程退出。

    :param crawl_id: 爬虫登记键
    :param message: 帧正文
    """
    try:
        _emit_event("crawlStarted", crawlId=crawl_id, text=message)
    except BaseException:
        with _CRAWL_LOCK:
            _CRAWLS.pop(crawl_id, None)
        raise


def _is_running(entry: dict[str, Any]) -> bool:
    """这个登记条目算不算「正在跑」。

    ``thread`` 为 ``None`` 表示 spider 还在构造中：它已经占了并发名额，所以算在跑。
    ``thread.ident`` 为 ``None`` 是另一段窗口——线程对象已登记但还没 ``start()``。只按
    ``is_alive()`` 判会在这段窗口里把条目当成已结束：并发的 :func:`crawl_run` 少算一个名额
    （突破并发上限）、:func:`_evict_finished_crawls` 把它当历史淘汰（之后那次 ``start()``
    就跑在没有登记项的蜘蛛上，叫不停）、:func:`crawl_stop` 判成不在跑。

    :param entry: 登记条目
    :returns: 是否占用名额
    """
    thread = entry.get("thread")
    if thread is None:
        return True
    return thread.ident is None or thread.is_alive()


def _evict_finished_crawls() -> None:
    """把已结束且长时间没人读的爬虫条目从登记表里淘汰。

    爬虫跑在 daemon 线程里，没法优雅中断；但**跑完的**条目只是一份没人再读的历史，
    留久了就是纯内存占用。按插入顺序从最旧的开始丢。

    不能按「总条目数」硬淘汰：crawl.status 是分页读的，读者刚读完第一页、准备用
    ``since`` 继续时，另一次 crawl.run 把条目淘汰掉，下一页就只剩 NO_SUCH_CRAWL。
    这里只淘汰 ``last_read`` 已经超过 ``EVICT_IDLE_SECONDS`` 的条目；都还在读时宁可
    暂时超过 MAX_REMEMBERED_CRAWLS，也不把分页读到一半的任务抽走。

    :func:`_evict_finished_crawls` 只在 :func:`crawl_run` 持锁时被调用。
    """
    now = time.monotonic()
    finished = [
        key
        for key, entry in _CRAWLS.items()
        if not _is_running(entry) and now - float(entry["state"].get("last_read", 0.0)) > EVICT_IDLE_SECONDS
    ]
    overflow = len(_CRAWLS) - MAX_REMEMBERED_CRAWLS
    for key in finished[: max(0, overflow)]:
        del _CRAWLS[key]


def _get_crawl(crawl_id: Any) -> dict[str, Any]:
    """按 id 取爬虫登记条目。

    :param crawl_id: 爬虫 id
    :returns: 登记条目
    :raises adapters.AdapterError: id 缺失或不存在
    """
    from adapters import AdapterError

    if not isinstance(crawl_id, str) or not crawl_id:
        raise AdapterError("BAD_ARGS", "crawlId is required")
    entry = _CRAWLS.get(crawl_id)
    if entry is None:
        raise AdapterError("NO_SUCH_CRAWL", f"no such crawl: {crawl_id}")
    return entry


def _domain_source_of(
    mode: str,
    url: str,
    sitemap_url: str | None,
    feed_url: str | None,
) -> str:
    """真正被 spider 请求的那个地址：站内判定以它的主机为准。

    sitemap / shopify 抓的是 sitemapUrl，feed 抓的是 feedUrl；起点 url 只决定默认值。
    两处取不同来源时，spider 发出的每个请求都会被引擎判成站外。
    """
    if mode in ("shopify", "sitemap"):
        return sitemap_url or url
    if mode == "feed":
        return feed_url or url
    return url


def _assert_crawl_owner(state: dict[str, Any], crawl_id: str, args: dict[str, Any]) -> None:
    """带 owner 的登记必须由同一 owner 读取/叫停。

    没带 owner 的登记是直接起 sidecar 的旧路径（测试/本地脚本），保持兼容；Host 每次
    crawl.run 都带一个新生成的 owner，于是同一 sidecar 里的另一条会话即使猜到 12 位
    crawlId，也读不到也停不了。失败统一回 NO_SUCH_CRAWL，不泄露「这个 id 存在但你没权」。
    """
    from adapters import AdapterError

    expected = state.get("owner")
    if not expected:
        return
    if args.get("owner") != expected:
        raise AdapterError("NO_SUCH_CRAWL", f"no such crawl: {crawl_id}")


def crawl_status(args: dict[str, Any]) -> dict[str, Any]:
    """查一个爬虫的状态与已收结果。

    ``since`` 是本轮之前已经读走多少页（按下标，不是 URL）。带上它只回新增的那一段：
    整份 pages 每轮重发，流量是 O(n²)。但增量本身也可能很大 —— 一个快站点能在一个轮询
    间隔里落下几十页，每页又按 ``max_content_chars`` 封顶 —— 而 Host 侧是按 8 MiB 切帧的：
    超了就是一帧坏帧，整个 sidecar 连同正在跑的会话一起被拆掉。所以回包再按**字节**分片：
    回不完就置 ``more``，调用方拿新的 ``since`` 立刻接着取，一页都不丢。

    :param args: 协议参数
    :returns: {crawlId, running, pages, total, error, expired, more}
    """
    from adapters import AdapterError

    since = args.get("since", 0)
    if not isinstance(since, int) or isinstance(since, bool) or since < 0:
        raise AdapterError("BAD_ARGS", "since must be a non-negative integer")
    # owner 先于 crawlId 查表校验：否则「id 不存在」会让 owner 这条读取在探针里
    # 时有时无，也让一个畸形 owner 只有等到 id 存在时才被拒。
    _owner_arg(args)
    entry = _get_crawl(args.get("crawlId"))
    state: dict[str, Any] = entry["state"]
    _assert_crawl_owner(state, entry["crawl_id"], args)
    # pages/rows 是 spider 线程边跑边 append 的活列表；append 与 finished 标记都在同一把
    # _CRAWL_LOCK 下完成。这样最后一个 append 与「线程已结束」的读数不会交错：
    # 看到 running=False 时，快照一定已经包含退出前 append 的那一页。
    with _CRAWL_LOCK:
        feed_rows = state.get("mode") in ("feed", "shopify")
        source = list(state["rows"] if feed_rows else state["pages"])
        running = state.get("finished") is not True and _is_running(entry)
        # 读者刚刚来过：淘汰冷静期从这里重新计时，分页读到一半不会被另一条 crawl.run 抽走。
        state["last_read"] = time.monotonic()
        error = state["error"]
        notice = state.get("notice", "")
        expired = state.get("expired") is True
        stopped = state.get("stop_requested") is True
        stats = state.get("stats")
    total = len(source)
    # 给 RPC 外壳与 notice/error/stats 预留余量；_fit_status 还会按最终对象再兜一次。
    taken, more = _take_pages(
        source,
        since,
        budget=max(1, MAX_STATUS_BYTES - STATUS_ENVELOPE_RESERVE),
    )
    pages = [] if feed_rows else taken
    rows = taken if feed_rows else []
    status = {
        "crawlId": entry["crawl_id"],
        "mode": state.get("mode", "content"),
        # thread 为 None 表示 spider 还在构造中：没跑起来，但也没结束。
        "running": running,
        "pages": pages,
        "rows": redact_url_fields(rows),
        "total": total,
        "more": more,
        "error": redact_urls_in_text(error),
        # 作业自己知道的可读原因（sitemap 发现期被截断、shopify 源不是店铺 JSON 等）：
        # 缺了它，「0 条结果」与「站点不是那个形态」在模型眼里长得一样。
        "notice": redact_urls_in_text(notice),
        # 截止到点而停的爬虫带这个标记：模型能看出「为什么比 maxPages 少」。
        "expired": expired,
        # 用户主动 stop / 关机不是 expired；单独给出 stopped，避免把两种原因混成一种。
        "stopped": stopped,
        # 只有 spider.start() 返回之后才完整；运行中为 null，不把「还没量到」报成 0。
        "stats": stats,
    }
    return _fit_status(status)


def _measure_json(value: Any) -> tuple[int, int]:
    """返回 JSON 文本的 (UTF-16 代码单元数, UTF-8 字节数)。

    Host 的切帧上限按 JS 字符串 ``length`` 计（UTF-16 代码单元），bridge 的协议上限按
    UTF-8 字节计；两个单位都必须量，不能只拿 ``len(text)`` 代替 —— 一个 emoji 在 Python
    里是 1 个码点，在 Host 眼里是 2 个代码单元；NUL 控制字符又会被 JSON 扩成 ``\\u0000``
    六个字符。
    """
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    units = len(text.encode("utf-16-le", "surrogatepass")) // 2
    return units, len(text.encode("utf-8", "surrogatepass"))


def _fits_json(value: Any, budget: int) -> bool:
    """字符与字节都不超过 ``budget``。"""
    chars, size = _measure_json(value)
    return chars <= budget and size <= budget


def _longest_string_path(
    value: Any,
    path: tuple[Any, ...] = (),
    root: Any = None,
) -> tuple[Any, ...] | None:
    """找嵌套结构里最长的一个字符串叶子；行/页都可能带嵌套 JSON。

    ``root`` 用来从根上量长度；只在当前层取值会在嵌套字段上 KeyError。
    """
    if root is None:
        root = value
    if isinstance(value, str):
        return path
    if isinstance(value, dict):
        best: tuple[Any, ...] | None = None
        best_len = -1
        for key, item in value.items():
            found = _longest_string_path(item, (*path, key), root)
            if found is not None:
                length = len(_get_path(root, found))
                if length > best_len:
                    best, best_len = found, length
        return best
    if isinstance(value, list):
        best = None
        best_len = -1
        for index, item in enumerate(value):
            found = _longest_string_path(item, (*path, index), root)
            if found is not None:
                length = len(_get_path(root, found))
                if length > best_len:
                    best, best_len = found, length
        return best
    return None


def _get_path(value: Any, path: tuple[Any, ...]) -> str:
    """按路径取字符串；路径只由 _longest_string_path 生成。"""
    current = value
    for part in path:
        current = current[part]
    return cast(str, current)


def _set_path(value: Any, path: tuple[Any, ...], replacement: str) -> None:
    """按路径替换字符串。"""
    current = value
    for part in path[:-1]:
        current = current[part]
    current[path[-1]] = replacement


def _minimal_page(page: dict[str, Any]) -> dict[str, Any]:
    """最后兜底：连截断后的字段都装不下时，只留一个可识别的半页。"""
    url = str(page.get("url", ""))[:256]
    return {"url": url, "truncated": True}


def _shrink_page(page: dict[str, Any], budget: int) -> dict[str, Any]:
    """把单页/单行压到 ``budget`` 字符且 ``budget`` 字节以内。

    先复制再动，state 里保留全量。只反复截断最长的字符串叶子，避免把 title、url 之类
    的短字段无差别砍掉；``truncated`` 在第一次测量前就加上，不能等截完再覆盖原值。
    """
    shrunk = copy.deepcopy(page)
    shrunk["truncated"] = True
    for _ in range(64):
        if _fits_json(shrunk, budget):
            return shrunk
        path = _longest_string_path(shrunk)
        if path is None:
            break
        current = _get_path(shrunk, path)
        if len(current) <= 1:
            _set_path(shrunk, path, "")
            continue
        _set_path(shrunk, path, current[: max(0, len(current) // 2)])
    if "url" in page:
        return _minimal_page(page)
    return {"truncated": True}


def _take_pages(
    all_pages: list[dict[str, Any]],
    since: int,
    *,
    budget: int = MAX_STATUS_BYTES,
) -> tuple[list[dict[str, Any]], bool]:
    """从 ``since`` 起取一段页，按 ``budget`` 的字符/字节双上限封顶。

    回包条数与 ``since`` 的推进是同一件事：调用方按 ``len(pages)`` 推进 ``since``，所以
    这一轮回了哪几页，下一轮就必须从紧接着的下一页开始 —— 回包里的页得是**连续**的一段。
    早先碰到单页超预算就直接 ``return [_shrink_page(...)]``，把已经收下的前几页一起丢掉，
    而调用方只按回包条数推进一页，于是那些页下一轮被重复发出、更后面的页永远轮不到。

    现在：已经收下的页一起回，当前这页压到预算内再回；当前页若挤不进本轮余量就留给下一轮
    （下一轮的 ``since`` 正好落在它身上，且那一轮 ``taken`` 为空、只走截断分支），既不重复
    也不永久跳过。
    """
    if since >= len(all_pages):
        return [], False
    taken: list[dict[str, Any]] = []
    spent_chars = 0
    spent_bytes = 0
    for index in range(since, len(all_pages)):
        page = all_pages[index]
        chars, size = _measure_json(page)
        if chars > budget or size > budget:
            if taken:
                return taken, True
            shrunk = _shrink_page(page, budget)
            if not _fits_json(shrunk, budget):
                shrunk = _minimal_page(page) if "url" in page else {"truncated": True}
            return [shrunk], index + 1 < len(all_pages)
        if taken and (spent_chars + chars > budget or spent_bytes + size > budget):
            return taken, True
        taken.append(page)
        spent_chars += chars
        spent_bytes += size
    return taken, False


def _trim_text(text: str, limit: int = 4096) -> str:
    """把 notice/error 这类自由文本压到有界；保留截断说明。

    ``limit`` 小到装不下说明时只回前缀，不能把 suffix 本身撑出预算。
    """
    if len(text) <= limit:
        return text
    suffix = "…[truncated]"
    if limit <= len(suffix):
        return text[:limit]
    return text[: limit - len(suffix)] + suffix


def _fit_status(status: dict[str, Any]) -> dict[str, Any]:
    """把最终 status 回包压到 Host 的字符/字节双上限以内。

    ``_take_pages`` 只预算 pages/rows，不能覆盖 notice/error/stats 与 RPC 外壳；这里按
    实际 ``{"id","ok","result"}`` 外壳再量一次。真的超了就从尾部丢页并置 ``more``，
    让调用方用新的 ``since`` 接着取；不把一帧坏帧送给 Host 的切帧器。
    """
    result = dict(status)
    pages_key = "rows" if result.get("mode") in ("feed", "shopify") else "pages"
    for _ in range(64):
        chars, size = _measure_json({"id": "0" * 64, "ok": True, "result": result})
        if chars <= MAX_STATUS_CHARS and size <= MAX_STATUS_BYTES:
            return result
        # 先压缩自由文本，再丢数据页。notice/error 通常很小，只有被 URL/异常撑爆时才动。
        if isinstance(result.get("error"), str) and len(result["error"]) > 4096:
            result["error"] = _trim_text(result["error"])
            continue
        if isinstance(result.get("notice"), str) and len(result["notice"]) > 4096:
            result["notice"] = _trim_text(result["notice"])
            continue
        if is_stats_too_large(result.get("stats")):
            result["stats"] = {}
            continue
        pages = result.get(pages_key)
        if isinstance(pages, list) and pages:
            pages.pop()
            result["more"] = True
            continue
        # 已经没有可丢的页，仍超限时只保留协议必需字段。正常路径不会走到这里；
        # 走到时宁可承认结果被截断，也不把超帧写给 Host。
        for key in ("notice", "error"):
            if key in result:
                result[key] = ""
        result["stats"] = {}
        if _fits_json({"id": "0" * 64, "ok": True, "result": result}, MAX_STATUS_BYTES):
            return result
        return {
            "crawlId": result.get("crawlId", ""),
            "mode": result.get("mode", "content"),
            "running": False,
            "pages": [] if pages_key == "pages" else [],
            "rows": [] if pages_key == "rows" else [],
            "total": result.get("total", 0),
            "more": False,
            "error": "status response exceeded the frame budget",
            "notice": "",
            "expired": bool(result.get("expired", False)),
            "stopped": bool(result.get("stopped", False)),
            "stats": None,
        }
    return result


def is_stats_too_large(stats: Any) -> bool:
    """统计字段本身不应成为超帧来源；超过 64 KiB 时整块丢弃。"""
    return stats is not None and _measure_json(stats)[1] > 64 * 1024


def _request_stop(entry: dict[str, Any], *, reason: str = "user") -> bool:
    """叫停一个登记条目：在跑的让引擎收尾，还没开跑的置标志。

    用户 stop 与关机都要**当拍**生效：只把 ``deadline`` 提前，正在等的一个慢请求仍会
    跑完，而且收页回调看到截止只会写 ``expired``——用户主动停止会被误报成预算到期。
    这里先写一份明确的 stop_reason，再走两次 ``pause()``（第二次是引擎的强制取消）。

    :param entry: 登记条目
    :param reason: user / shutdown / deadline
    :returns: 是否真有一只蜘蛛在跑（因而被叫停）
    """
    state: dict[str, Any] = entry["state"]
    with _CRAWL_LOCK:
        # 截止提前到「现在」：构造中的蜘蛛、刚起线程还没抓到页的蜘蛛，都在收到第一页时停。
        state["deadline"] = time.monotonic()
        state["stop_requested"] = True
        state["stop_reason"] = reason
        spider = entry.get("spider")
        worker = entry.get("thread")
        # 线程对象已登记但还没 start()（ident 为 None）也算「还没跑起来」：这段窗口里
        # 只调 pause 对未启动的引擎无效，worker 起手仍会照常抓取。
        if spider is None or worker is None or worker.ident is None:
            entry["stop_requested"] = True
            running = False
        else:
            running = _is_running(entry)
    if spider is not None and running:
        _pause_spider(spider.pause, force=True)
        return True
    return False


def crawl_stop(args: dict[str, Any]) -> dict[str, Any]:
    """叫停一个爬虫。

    为什么必须有这条：宿主的作业取消只活在 Node 侧，Python 里的 Spider 跑在自己的线程上，
    看不见它。少了这一条，「作业显示已杀」之后爬虫还在后台跑，Python 进程也被一只没人管的
    蜘蛛占着。已经跑完的叫不停（引擎已拆），那不是错误：调用的意图是「别跑了」，已经停了。

    :param args: 协议参数
    :returns: {crawlId, stopping}
    :raises adapters.AdapterError: id 缺失或不存在
    """
    _owner_arg(args)
    entry = _get_crawl(args.get("crawlId"))
    _assert_crawl_owner(entry["state"], entry["crawl_id"], args)
    return {"crawlId": entry["crawl_id"], "stopping": _request_stop(entry)}


def close_all_crawls(timeout: float | None = None) -> None:
    """叫停全部爬虫，有界地等线程退出，再清登记表。

    sidecar 的各条收尾路径都走这里。等是**有界**的：bridge 会按宿主 ``sidecarGraceMs``
    给这一路分配一个不超过总预算的值，拖过它只会换来一次强杀，反而更看不清是谁停的。
    直接调用时用 ``SHUTDOWN_JOIN_SECONDS``（2s）这个保守默认。等不到的那几只记一行
    stderr —— stdout 是与 Host 的协议通道，那里不能写。

    :param timeout - 最长等待秒数；None 用 ``SHUTDOWN_JOIN_SECONDS``，负数按 0 处理
    """
    with _CRAWL_LOCK:
        _CLOSING.set()
        entries = list(_CRAWLS.values())
    threads: list[Any] = []
    try:
        for entry in entries:
            _request_stop(entry, reason="shutdown")
            timer = entry["state"].get("deadline_timer")
            if timer is not None:
                timer.cancel()
            worker = entry.get("thread")
            if worker is not None:
                threads.append(worker)
        wait = SHUTDOWN_JOIN_SECONDS if timeout is None else timeout
        deadline = time.monotonic() + max(0.0, wait)
        for worker in threads:
            # 还没 start() 的线程 join 会抛 RuntimeError；那一段窗口里本来就没有可等的东西。
            with suppress(RuntimeError):
                worker.join(timeout=max(0.0, deadline - time.monotonic()))
        stuck = sum(1 for worker in threads if worker.is_alive())
        if stuck:
            print(f"[crawl] {stuck} spider thread(s) still running at shutdown", file=sys.stderr)
    finally:
        # 清表在锁内完成；worker 起来时会先查自己的登记项，查不到就一页都不抓。
        with _CRAWL_LOCK:
            _CRAWLS.clear()
            _CLOSING.clear()


METHODS = {
    "crawl.run": crawl_run,
    "crawl.status": crawl_status,
    "crawl.stop": crawl_stop,
}
