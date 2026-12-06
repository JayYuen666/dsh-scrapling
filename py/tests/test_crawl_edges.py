"""crawl / bridge 内部边界的定向回归。

这些用例直接打私有函数，目的是把「错误输入走哪条拒绝路径」「预算压不下去时退到什么形状」
这类分支钉住；真实站点与 sidecar 回路在 test_bridge.py 里另有覆盖。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

PY_DIR = Path(__file__).resolve().parent.parent


def _expect_error(check: Any, adapters: Any, label: str, code: str, call: Any) -> None:
    """调用必须抛指定 code 的 AdapterError。"""
    try:
        call()
    except adapters.AdapterError as error:
        check(label, error.code == code, error.code)
    else:
        check(label, False, "没有抛错")


class _CaptureEvents:
    """把事件帧收进列表，避免测试往 stdout 写协议行。"""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def __call__(self, event: str, **fields: Any) -> None:
        self.items.append({"event": event, **fields})


class _LockHook:
    """在第二次进入临界区时改 state，模拟「拿到锁之前状态已变」的竞态。"""

    def __init__(self, hook: Any) -> None:
        self.hook = hook
        self.entries = 0

    def __enter__(self) -> "_LockHook":
        self.entries += 1
        if self.entries == 2:
            self.hook()
        return self

    def __exit__(self, *_exc: Any) -> Literal[False]:
        return False


def run_crawl_edges(check: Any) -> None:
    """跑 crawl.py 的私有边界。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
        import crawl
        import guard
    finally:
        sys.path.remove(str(PY_DIR))

    print("\n== crawl 内部边界（错误输入 / 预算兜底 / 竞态窗口）==")
    saved_hosts = set(guard.ALLOWED_HOSTS)
    guard.configure(allowed_hosts=frozenset({"a.test", "b.test"}))
    try:
        _run_crawl_edges_inner(check, adapters, crawl)
    finally:
        guard.configure(allowed_hosts=frozenset(saved_hosts))


def _run_crawl_edges_inner(check: Any, adapters: Any, crawl: Any) -> None:
    """run_crawl_edges 的主体；外层负责恢复 guard 的允许主机。"""
    # _crawl_policy：每一档非法取值都必须报 BAD_ARGS，不能静默夹。
    for label, deployment in (
        ("deployment 不是对象", []),
        ("checkpointDir 不是字符串", {"crawlCheckpointDir": 1}),
        ("respectRobots 不是布尔", {"crawlRespectRobots": "yes"}),
        ("autothrottle 不是布尔", {"crawlAutothrottle": "yes"}),
        ("并发超过 64", {"crawlConcurrentRequests": 65}),
        ("delay 是 NaN", {"crawlDownloadDelayMs": float("nan")}),
        ("delay 是无穷", {"crawlDownloadDelayMs": float("inf")}),
        ("delay 是布尔", {"crawlDownloadDelayMs": True}),
    ):
        _expect_error(
            check,
            adapters,
            f"_crawl_policy：{label} 被拒",
            "BAD_ARGS",
            lambda deployment=deployment: crawl._crawl_policy({"deployment": deployment}),
        )

    check(
        "_clip_markdown：预算装不下截断说明时只回前缀",
        crawl._clip_markdown("abcdef", 5) == "abcde",
        crawl._clip_markdown("abcdef", 5),
    )

    # URL 解析/IDNA 的失败路径。
    check("_canonical_host：未闭合 IPv6 返回 None", crawl._canonical_host("http://[::1") is None, "")
    check(
        "_canonical_host：IDNA 非法时保留原主机",
        crawl._canonical_host("http://\ud800/") == "\ud800",
        repr(crawl._canonical_host("http://\ud800/")),
    )
    check("_source_port：未闭合 IPv6 返回 None", crawl._source_port("http://[::1") is None, "")
    check("_source_scheme：未闭合 IPv6 返回 None", crawl._source_scheme("http://[::1") is None, "")
    check("_allowed_domains：未闭合 IPv6 返回空集合", crawl._allowed_domains("http://[::1") == set(), "")
    check(
        "_allowed_domains：坏端口保留主机而不是抛",
        crawl._allowed_domains("http://a.test:bad/") == {"a.test"},
        repr(crawl._allowed_domains("http://a.test:bad/")),
    )
    check("_allowed_domains：没有主机的 URL 返回空集合", crawl._allowed_domains("http:///x") == set(), "")

    class _BareStats:
        def to_dict(self) -> dict[str, Any]:
            return {"requests": 1}

    check(
        "_stats_projection：来源没有 items 字段时不硬造",
        crawl._stats_projection(_BareStats()) == {},
        repr(crawl._stats_projection(_BareStats())),
    )
    pause_calls_one: list[int] = []
    crawl._pause_spider(lambda: pause_calls_one.append(1), force=False)
    check("_pause_spider：优雅停只调一次", pause_calls_one == [1], repr(pause_calls_one))

    # _within_allowed_domains 的解析失败与 IPv6/端口分支。
    check(
        "_within_allowed_domains：目标 URL 解析失败返回 False",
        crawl._within_allowed_domains("http://[::1", {"a.test"}) is False,
        "",
    )
    check(
        "_within_allowed_domains：显式源端口 + 坏目标端口返回 False",
        crawl._within_allowed_domains("http://a.test:bad/", {"a.test"}, scheme="http", port=80) is False,
        "",
    )
    check(
        "_within_allowed_domains：无源端口时坏目标端口也返回 False",
        crawl._within_allowed_domains("http://a.test:bad/", {"a.test"}) is False,
        "",
    )
    ipv6_allowed = crawl._allowed_domains("http://[::1]:8080/")
    check(
        "_allowed_domains：IPv6 带显式端口归一为 [host]:port",
        "[::1]:8080" in ipv6_allowed,
        repr(ipv6_allowed),
    )
    check(
        "_within_allowed_domains：IPv6 显式端口放行",
        crawl._within_allowed_domains("http://[::1]:8080/", ipv6_allowed) is True,
        repr(ipv6_allowed),
    )
    check(
        "_within_allowed_domains：无法规范化的 allowed 项跳过",
        crawl._within_allowed_domains("http://a.test/", {"["}) is False,
        "",
    )
    check(
        "_within_allowed_domains：IPv6 无端口项走不进端口分支",
        crawl._within_allowed_domains("http://[::1]/", {"[::1]"}) is True,
        "",
    )

    _expect_error(
        check,
        adapters,
        "_crawl_patterns：超过 2048 字符被拒",
        "BAD_ARGS",
        lambda: crawl._crawl_patterns(["x" * (crawl.MAX_CRAWL_PATTERN_CHARS + 1)], "includePatterns"),
    )
    _expect_error(
        check,
        adapters,
        "_crawl_patterns：非法正则被拒",
        "BAD_ARGS",
        lambda: crawl._crawl_patterns(["("], "includePatterns"),
    )

    # _mark_expired：已经结束的条目不再落笔。
    finished: dict[str, Any] = {"finished": True, "expired": False}
    crawl._mark_expired(finished, "finished", "http://a.test/", lambda: None)
    check("_mark_expired：finished 不再改状态", finished["expired"] is False, repr(finished))

    # _collect_page / _collect_row 的停止原因与竞态窗口。
    events = _CaptureEvents()
    saved_emit = crawl._emit_event
    crawl._emit_event = events
    saved_lock = crawl._CRAWL_LOCK
    try:
        stopped_page: dict[str, Any] = {
            "pages": [],
            "stop_requested": True,
            "stop_reason": "user",
            "expired": False,
            "deadline": 1e18,
            "budget_ms": 1000,
            "strip_inline_images": False,
            "max_content_chars": 100,
        }
        crawl._collect_page(
            {"url": "http://a.test/p", "title": "t", "markdown": "m"},
            state=stopped_page,
            limit=2,
            crawl_id="stopped-page",
            domains={"a.test"},
            pause=lambda: None,
        )
        check("_collect_page：用户停止不再收页", stopped_page["pages"] == [], repr(stopped_page))
        check(
            "_collect_page：用户停止发 crawlSkipped 且原因不是 deadline",
            events.items[-1]["event"] == "crawlSkipped" and "by user" in events.items[-1]["text"],
            repr(events.items[-1]),
        )

        expired_page: dict[str, Any] = {
            "pages": [],
            "stop_requested": True,
            "stop_reason": "deadline",
            "expired": True,
            "deadline": 1e18,
            "budget_ms": 321,
            "strip_inline_images": False,
            "max_content_chars": 100,
        }
        crawl._collect_page(
            {"url": "http://a.test/p2", "title": "t", "markdown": "m"},
            state=expired_page,
            limit=2,
            crawl_id="expired-page",
            domains={"a.test"},
            pause=lambda: None,
        )
        check(
            "_collect_page：deadline 停止文本带预算",
            "321ms" in events.items[-1]["text"],
            repr(events.items[-1]),
        )

        deadline_state: dict[str, Any] = {
            "pages": [],
            "stop_requested": False,
            "stop_reason": "",
            "expired": False,
            "deadline": 0.0,
            "budget_ms": 10,
            "strip_inline_images": False,
            "max_content_chars": 100,
        }
        deadline_pauses: list[str] = []
        crawl._collect_page(
            {"url": "http://a.test/p3", "title": "t", "markdown": "m"},
            state=deadline_state,
            limit=2,
            crawl_id="deadline-page",
            domains={"a.test"},
            pause=lambda: deadline_pauses.append("p"),
        )
        check("_collect_page：到点强制 pause", deadline_pauses == ["p", "p"], repr(deadline_pauses))
        check("_collect_page：到点置 expired", deadline_state["expired"] is True, repr(deadline_state))

        # 第二次进入临界区前状态被改：stop 与 full 两条竞态分支。
        race_state: dict[str, Any] = {
            "pages": [],
            "stop_requested": False,
            "stop_reason": "",
            "expired": False,
            "deadline": 1e18,
            "budget_ms": 10,
            "strip_inline_images": False,
            "max_content_chars": 100,
        }
        crawl._CRAWL_LOCK = _LockHook(lambda: race_state.__setitem__("stop_requested", True))
        crawl._collect_page(
            {"url": "http://a.test/race", "title": "t", "markdown": "m"},
            state=race_state,
            limit=2,
            crawl_id="race-stop",
            domains={"a.test"},
            pause=lambda: None,
        )
        check("_collect_page：锁内 stop 竞态不 append", race_state["pages"] == [], repr(race_state))

        race_full: dict[str, Any] = {
            "pages": [],
            "stop_requested": False,
            "stop_reason": "",
            "expired": False,
            "deadline": 1e18,
            "budget_ms": 10,
            "strip_inline_images": False,
            "max_content_chars": 100,
        }
        crawl._CRAWL_LOCK = _LockHook(lambda: race_full["pages"].append({"url": "race"}))
        crawl._collect_page(
            {"url": "http://a.test/race2", "title": "t", "markdown": "m"},
            state=race_full,
            limit=1,
            crawl_id="race-full",
            domains={"a.test"},
            pause=lambda: None,
        )
        check("_collect_page：锁内 full 竞态不 append", len(race_full["pages"]) == 1, repr(race_full))

        stopped_row: dict[str, Any] = {
            "rows": [],
            "stop_requested": True,
            "stop_reason": "user",
            "expired": False,
            "deadline": 1e18,
            "budget_ms": 1000,
        }
        crawl._collect_row({"a": 1}, state=stopped_row, limit=2, crawl_id="stopped-row", pause=lambda: None)
        check("_collect_row：用户停止不再收行", stopped_row["rows"] == [], repr(stopped_row))
        check(
            "_collect_row：用户停止发 crawlSkipped",
            events.items[-1]["event"] == "crawlSkipped" and "by user" in events.items[-1]["text"],
            repr(events.items[-1]),
        )

        race_row: dict[str, Any] = {
            "rows": [],
            "stop_requested": False,
            "stop_reason": "",
            "expired": False,
            "deadline": 1e18,
            "budget_ms": 10,
        }
        crawl._CRAWL_LOCK = _LockHook(lambda: race_row.__setitem__("stop_requested", True))
        crawl._collect_row({"a": 1}, state=race_row, limit=2, crawl_id="race-row", pause=lambda: None)
        check("_collect_row：锁内 stop 竞态不 append", race_row["rows"] == [], repr(race_row))

        race_row_full: dict[str, Any] = {
            "rows": [],
            "stop_requested": False,
            "stop_reason": "",
            "expired": False,
            "deadline": 1e18,
            "budget_ms": 10,
        }
        crawl._CRAWL_LOCK = _LockHook(lambda: race_row_full["rows"].append({"race": 1}))
        crawl._collect_row({"a": 1}, state=race_row_full, limit=1, crawl_id="race-row-full", pause=lambda: None)
        check("_collect_row：锁内 full 竞态不 append", len(race_row_full["rows"]) == 1, repr(race_row_full))
    finally:
        crawl._CRAWL_LOCK = saved_lock
        crawl._emit_event = saved_emit

    # _shrink_page / _take_pages / _fit_status 的兜底。
    check(
        "_longest_string_path：list 里挑最长字符串",
        crawl._longest_string_path(["a", "bbb"]) == (1,),
        repr(crawl._longest_string_path(["a", "bbb"])),
    )
    check(
        "_longest_string_path：list 里先长后短仍保留最长",
        crawl._longest_string_path(["bbb", "a"]) == (0,),
        repr(crawl._longest_string_path(["bbb", "a"])),
    )
    nested = {"a": {"b": "x"}}
    crawl._set_path(nested, ("a", "b"), "y")
    check("_set_path：嵌套路径可写", nested["a"]["b"] == "y", repr(nested))
    check(
        "_minimal_page：只留 url 与 truncated",
        crawl._minimal_page({"url": "u", "x": 1}) == {"url": "u", "truncated": True},
        "",
    )
    shrunk = crawl._shrink_page({"url": "http://a.test/" + "x" * 1000, "n": 10**100}, 100)
    check("_shrink_page：压不下去时退成半页", shrunk.get("truncated") is True and "url" in shrunk, repr(shrunk)[:120])
    no_url = crawl._shrink_page({"x": "y" * 1000}, 1)
    check("_shrink_page：没有 url 时退成 truncated 标记", no_url == {"truncated": True}, repr(no_url))
    tiny, more = crawl._take_pages([{"x": "y" * 1000}], 0, budget=1)
    check("_take_pages：无 url 且压不下时回 truncated", tiny == [{"truncated": True}], repr(tiny))
    check("_take_pages：单页越界不置 more", more is False, repr(more))
    check("_trim_text：短文本原样", crawl._trim_text("abc", 5) == "abc", "")
    long_text = crawl._trim_text("x" * 20, 10)
    check("_trim_text：小预算只回前缀", long_text == "x" * 10, long_text)
    suffixed = crawl._trim_text("x" * 30, 20)
    check("_trim_text：装得下说明时带上截断标记", suffixed.endswith("…[truncated]") and len(suffixed) == 20, suffixed)

    stats_status = {
        "crawlId": "stats",
        "mode": "content",
        "pages": [{"url": "u", "markdown": "x" * 1000}] * 5000,
        "stats": {"x": "y" * 70000},
        "notice": "",
        "error": "",
    }
    fitted_stats = crawl._fit_status(stats_status)
    check("_fit_status：超 64KiB 的 stats 被整块丢弃", fitted_stats["stats"] == {}, repr(fitted_stats)[:120])

    huge_id: dict[str, Any] = {
        "crawlId": "x" * 5_000_000,
        "mode": "content",
        "pages": [],
        "stats": None,
        "notice": "",
        "error": "",
        "total": 0,
        "running": False,
        "expired": False,
        "stopped": False,
        "more": False,
    }
    fallback = crawl._fit_status(huge_id)
    check(
        "_fit_status：没有可丢页时退成最小协议对象",
        fallback.get("error") == "status response exceeded the frame budget" and fallback.get("pages") == [],
        repr(fallback)[:160],
    )
    # 只带 error（没有 notice 键）且预算只比「清空自由文本后」略小：
    # 走完 for 的缺键分支后，清空即可放下，返回结果而不是最小对象。
    base_error_status: dict[str, Any] = {
        "crawlId": "s",
        "mode": "content",
        "pages": [],
        "stats": None,
        "running": False,
        "expired": False,
        "stopped": False,
        "more": False,
        "error": "x" * 40,
    }
    base_chars, base_size = crawl._measure_json(
        {"id": "0" * 64, "ok": True, "result": {**base_error_status, "error": ""}}
    )
    saved_chars, saved_bytes = crawl.MAX_STATUS_CHARS, crawl.MAX_STATUS_BYTES
    crawl.MAX_STATUS_CHARS = base_chars + 20
    crawl.MAX_STATUS_BYTES = base_size + 20
    try:
        cleared = crawl._fit_status(base_error_status)
        check(
            "_fit_status：清空自由文本后放得下就原样返回",
            cleared.get("error") == "" and cleared.get("crawlId") == "s",
            repr(cleared)[:160],
        )
    finally:
        crawl.MAX_STATUS_CHARS, crawl.MAX_STATUS_BYTES = saved_chars, saved_bytes
    check("is_stats_too_large：小 stats 不丢", crawl.is_stats_too_large({"a": 1}) is False, "")
    check("is_stats_too_large：超 64KiB 判丢", crawl.is_stats_too_large({"a": "x" * 70000}) is True, "")

    # _owner_arg / 模式参数 / 关机窗口。
    _expect_error(check, adapters, "_owner_arg：空串被拒", "BAD_ARGS", lambda: crawl._owner_arg({"owner": ""}))
    _expect_error(check, adapters, "_owner_arg：非字符串被拒", "BAD_ARGS", lambda: crawl._owner_arg({"owner": 5}))
    _expect_error(check, adapters, "_owner_arg：超长被拒", "BAD_ARGS", lambda: crawl._owner_arg({"owner": "x" * 257}))
    check("_owner_arg：缺省给空串", crawl._owner_arg({}) == "", "")
    _expect_error(
        check,
        adapters,
        "_validate_mode_options：sitemapFollow 超长被拒",
        "BAD_ARGS",
        lambda: crawl._validate_mode_options("sitemap", "u", "x" * 2049, None, None, None, None),
    )
    _expect_error(
        check,
        adapters,
        "_validate_mode_options：sitemapFollow 非法正则被拒",
        "BAD_ARGS",
        lambda: crawl._validate_mode_options("sitemap", "u", "(", None, None, None, None),
    )
    saved_closing = crawl._CLOSING
    crawl._CLOSING = SimpleNamespace(is_set=lambda: True, set=lambda: None, clear=lambda: None)
    try:
        _expect_error(
            check,
            adapters,
            "crawl_run：关机窗口拒绝新任务",
            "CRAWL_BUSY",
            lambda: crawl.crawl_run({"url": "http://a.test/"}),
        )
    finally:
        crawl._CLOSING = saved_closing

    # sitemap 发现期的三类截断。
    import scrapling.spiders as spiders

    policy = crawl._crawl_policy({})
    state: dict[str, Any] = {
        "pages": [],
        "deadline": 1e18,
        "source_scheme": "http",
        "source_port": 80,
        "notice": "",
    }
    spider = crawl._make_sitemap_spider(
        "http://a.test/",
        1,
        "edge-sitemap",
        state,
        {"a.test", "b.test"},
        policy,
        {
            "sitemap_url": "http://a.test/sitemap.xml",
            "sitemap_follow": None,
            "css_selector": None,
            "main_content_only": True,
            "include_patterns": [],
            "exclude_patterns": [],
        },
    )
    saved_parse = spiders.SitemapSpider._parse_sitemap

    class _Req:
        def __init__(self, url: str, callback: Any) -> None:
            self.url = url
            self.callback = callback

    async def _fake_parse(self: Any, response: Any) -> Any:
        yield _Req("http://evil.test/x", self._parse_sitemap)
        yield _Req("http://b.test/x", self._parse_sitemap)
        yield _Req("http://a.test/s1", self._parse_sitemap)
        yield _Req("http://a.test/s2", self._parse_sitemap)
        yield _Req("http://a.test/p1", None)
        yield _Req("http://a.test/p2", None)

    spiders.SitemapSpider._parse_sitemap = _fake_parse  # type: ignore[method-assign]
    try:

        async def _collect() -> list[Any]:
            return [item async for item in spider._parse_sitemap(None)]

        got = asyncio.run(_collect())
        check("sitemap 发现：站外/未过闸/超额都截断", len(got) == 2, repr(got))
        check("sitemap 发现：notice 说明截断", "sitemap discovery stopped" in state["notice"], state["notice"])
    finally:
        spiders.SitemapSpider._parse_sitemap = saved_parse  # type: ignore[method-assign]

    # 同一主机但地址闸门判拒（私网/回环）时，也不能消耗发现额度。
    local_state: dict[str, Any] = {
        "pages": [],
        "deadline": 1e18,
        "source_scheme": "http",
        "source_port": 80,
        "notice": "",
    }
    local_spider = crawl._make_sitemap_spider(
        "http://127.0.0.1/",
        1,
        "edge-sitemap-local",
        local_state,
        {"127.0.0.1"},
        policy,
        {
            "sitemap_url": "http://127.0.0.1/sitemap.xml",
            "sitemap_follow": None,
            "css_selector": None,
            "main_content_only": True,
            "include_patterns": [],
            "exclude_patterns": [],
        },
    )

    async def _fake_local_parse(self: Any, response: Any) -> Any:
        yield _Req("http://127.0.0.1/s1", self._parse_sitemap)

    spiders.SitemapSpider._parse_sitemap = _fake_local_parse  # type: ignore[method-assign]
    try:

        async def _collect_local() -> list[Any]:
            return [item async for item in local_spider._parse_sitemap(None)]

        got_local = asyncio.run(_collect_local())
        check("sitemap 发现：地址闸门判拒时不发请求", got_local == [], repr(got_local))
        check("sitemap 发现：地址闸门判拒也写截断说明", "stopped at maxPages" in local_state["notice"], "")
    finally:
        spiders.SitemapSpider._parse_sitemap = saved_parse  # type: ignore[method-assign]

    # Shopify 非店铺响应与 feed 解析循环的出口。
    shopify = crawl._make_shopify_spider(
        "http://a.test/",
        2,
        "edge-shopify",
        {"rows": [], "deadline": 1e18, "notice": ""},
        {"a.test"},
        policy,
        {"sitemap_url": None},
    )

    class _JsonResponse:
        def __init__(self, status: int, payload: Any, url: str = "http://a.test/collections.json") -> None:
            self.status = status
            self.payload = payload
            self.url = url

        def json(self) -> Any:
            if isinstance(self.payload, Exception):
                raise self.payload
            return self.payload

    check(
        "shopify：非 200 回可读 notice",
        "HTTP 404" in str(shopify._not_a_store(_JsonResponse(404, {}), "collections")),
        "",
    )
    check(
        "shopify：非 JSON 回可读 notice",
        "non-JSON" in str(shopify._not_a_store(_JsonResponse(200, ValueError("bad")), "collections")),
        "",
    )
    check(
        "shopify：JSON 缺目标数组回可读 notice",
        "without a 'collections' list" in str(shopify._not_a_store(_JsonResponse(200, {}), "collections")),
        "",
    )
    check(
        "shopify：合法 JSON 不报 notice",
        shopify._not_a_store(_JsonResponse(200, {"collections": []}), "collections") is None,
        "",
    )

    # 请求预算：第三次直接判 false；start_requests / parse / parse_collection
    # 在额度用尽后都必须继续走完循环而不是产出。
    shopify._request_slots = 2
    check("shopify：请求额度用尽时拒发", shopify._admit_request() is False, "")
    shopify._request_slots = 2

    async def _shopify_requests(self: Any) -> Any:
        yield object()
        yield object()

    async def _shopify_items(self: Any, response: Any) -> Any:
        yield object()
        yield object()

    saved_shop_requests = spiders.ShopifySpider.start_requests
    saved_shop_parse = spiders.ShopifySpider.parse
    saved_shop_collection = spiders.ShopifySpider.parse_collection
    spiders.ShopifySpider.start_requests = _shopify_requests  # type: ignore[method-assign]
    spiders.ShopifySpider.parse = _shopify_items  # type: ignore[method-assign]
    spiders.ShopifySpider.parse_collection = _shopify_items  # type: ignore[method-assign]
    try:

        async def _collect_shop_requests() -> list[Any]:
            return [item async for item in shopify.start_requests()]

        async def _collect_shop_parse() -> list[Any]:
            return [item async for item in shopify.parse(_JsonResponse(200, {"collections": []}))]

        async def _collect_shop_collection() -> list[Any]:
            return [item async for item in shopify.parse_collection(_JsonResponse(200, {"products": []}))]

        check("shopify：额度用尽后 start_requests 不产出", asyncio.run(_collect_shop_requests()) == [], "")
        check("shopify：额度用尽后 parse 不产出", asyncio.run(_collect_shop_parse()) == [], "")
        check(
            "shopify：额度用尽后 parse_collection 不产出",
            asyncio.run(_collect_shop_collection()) == [],
            "",
        )
    finally:
        spiders.ShopifySpider.start_requests = saved_shop_requests  # type: ignore[method-assign]
        spiders.ShopifySpider.parse = saved_shop_parse  # type: ignore[method-assign]
        spiders.ShopifySpider.parse_collection = saved_shop_collection  # type: ignore[method-assign]

    feed = crawl._make_feed_spider(
        "http://a.test/feed.csv",
        2,
        "edge-feed",
        {"rows": [], "deadline": 1e18},
        {"a.test"},
        policy,
        {"feed_url": "http://a.test/feed.csv", "feed_type": "csv", "itertag": "item", "fields": {"a": "a"}},
    )
    saved_feed_parse = spiders.CSVFeedSpider.parse

    async def _feed_parse(self: Any, response: Any) -> Any:
        for index in range(5):
            async for item in self.parse_row(response, {"a": index}):
                yield item

    spiders.CSVFeedSpider.parse = _feed_parse  # type: ignore[method-assign]
    try:

        async def _collect_feed() -> list[Any]:
            return [item async for item in feed.parse(None)]

        feed_items = asyncio.run(_collect_feed())
        check("feed：达到 limit 后停止遍历", len(feed_items) == 2, repr(feed_items))
    finally:
        spiders.CSVFeedSpider.parse = saved_feed_parse  # type: ignore[method-assign]

    async def _drain(gen: Any) -> list[Any]:
        return [item async for item in gen]

    check("feed：parse_row 额度用尽后不产出", asyncio.run(_drain(feed.parse_row(None, {"a": "extra"}))) == [], "")
    check(
        "feed：parse_node 额度用尽后不产出",
        asyncio.run(_drain(feed.parse_node(None, SimpleNamespace(findtext=lambda _path: "v")))) == [],
        "",
    )

    _run_crawl_worker_edges(check, crawl)


def _run_crawl_worker_edges(check: Any, crawl: Any) -> None:
    """crawl_run 的 worker / deadline timer 生命周期边界。

    用假 Thread/Timer 把两条真实时序钉住：worker 在 timer 登记之后才启动时，
    以及 worker 完成/异常时 timer 已经登记。这样不依赖 sleep，也不会留下真线程。
    """
    import threading

    real_thread = threading.Thread
    real_timer = threading.Timer
    saved_make = crawl._make_spider
    saved_allowed = crawl.url_allowed
    saved_emit = crawl._emit_event

    events: list[dict[str, Any]] = []
    holder: dict[str, Any] = {}

    class _Stats:
        def to_dict(self) -> dict[str, Any]:
            return {}

    class _Result:
        stats = _Stats()

    class _Spider:
        def __init__(self, error: BaseException | None = None) -> None:
            self.error = error
            self.pause_calls = 0

        def start(self) -> Any:
            if self.error is not None:
                raise self.error
            return _Result()

        def pause(self) -> None:
            self.pause_calls += 1

    def _make(*args: Any, **_kwargs: Any) -> Any:
        holder["id"] = args[2]
        holder["state"] = args[3]
        return _Spider(holder.get("error"))

    crawl._make_spider = _make
    crawl.url_allowed = lambda _url: (True, "")
    crawl._emit_event = lambda event, **fields: events.append({"event": event, **fields})

    class _RecordingTimer:
        def __init__(self, delay: float, callback: Any) -> None:
            self.delay = delay
            self.callback = callback
            self.daemon = False
            self.cancelled = False
            self.started = False

        def cancel(self) -> None:
            self.cancelled = True

        def start(self) -> None:
            self.started = True

    try:
        # 1) worker 在 timer 构造前完成：timer 登记时看到 finished，直接 cancel。
        class _SyncThread:
            def __init__(self, target: Any = None, **kwargs: Any) -> None:
                self.target = target

            def start(self) -> None:
                self.target()

        crawl.threading.Thread = _SyncThread
        crawl.threading.Timer = _RecordingTimer
        crawl._CRAWLS.clear()
        holder.clear()
        crawl.crawl_run({"url": "http://a.test/"})
        sync_state = holder["state"]
        sync_timer = sync_state["deadline_timer"]
        check("worker：同步完成置 finished", sync_state["finished"] is True, repr(sync_state)[:120])
        check("worker：完成时 timer 已登记则 cancel", sync_timer.cancelled is True, "")

        # 2) worker 在 timer 登记后才启动，但登记项已被清掉：不跑 spider，并取消 timer。
        release = threading.Event()
        finished = threading.Event()

        class _DelayedThread:
            def __init__(self, target: Any = None, **kwargs: Any) -> None:
                self.target = target

            def start(self) -> None:
                def _run() -> None:
                    release.wait(5)
                    self.target()
                    finished.set()

                real_thread(target=_run, daemon=True).start()

        class _PopTimer(_RecordingTimer):
            def start(self) -> None:
                self.started = True
                crawl._CRAWLS.pop(holder["id"], None)
                release.set()
                finished.wait(5)

        crawl.threading.Thread = _DelayedThread
        crawl.threading.Timer = _PopTimer
        crawl._CRAWLS.clear()
        holder.clear()
        crawl.crawl_run({"url": "http://a.test/"})
        missing_state = holder["state"]
        check("worker：登记项缺失时置 finished", missing_state["finished"] is True, repr(missing_state)[:120])
        check("worker：登记项缺失时取消 timer", missing_state["deadline_timer"].cancelled is True, "")

        # 3) worker 抛异常且 timer 已登记：错误进 state，timer 取消，事件发出。
        release = threading.Event()
        finished = threading.Event()

        class _ReleaseTimer(_RecordingTimer):
            def start(self) -> None:
                self.started = True
                release.set()
                finished.wait(5)

        class _DelayedErrorThread:
            def __init__(self, target: Any = None, **kwargs: Any) -> None:
                self.target = target

            def start(self) -> None:
                def _run() -> None:
                    release.wait(5)
                    self.target()
                    finished.set()

                real_thread(target=_run, daemon=True).start()

        crawl.threading.Thread = _DelayedErrorThread
        crawl.threading.Timer = _ReleaseTimer
        crawl._CRAWLS.clear()
        holder.clear()
        holder["error"] = RuntimeError("worker boom")
        events.clear()
        crawl.crawl_run({"url": "http://a.test/"})
        error_state = holder["state"]
        check("worker：异常写进 state", "worker boom" in str(error_state["error"]), repr(error_state)[:120])
        check("worker：异常时取消 timer", error_state["deadline_timer"].cancelled is True, "")
        check(
            "worker：异常发 crawlError",
            any(item["event"] == "crawlError" for item in events),
            repr(events),
        )

        # 4) deadline timer 的正常到期路径：登记项还在、worker 未完成时落 expired。
        class _NoopThread:
            def __init__(self, target: Any = None, **kwargs: Any) -> None:
                pass

            def start(self) -> None:
                pass

        class _ExpireTimer(_RecordingTimer):
            def start(self) -> None:
                self.started = True
                self.callback()
                # 第二次到期时登记项已不在：expire 的早退分支也必须走到。
                crawl._CRAWLS.pop(holder["id"], None)
                self.callback()

        crawl.threading.Thread = _NoopThread
        crawl.threading.Timer = _ExpireTimer
        crawl._CRAWLS.clear()
        holder.clear()
        crawl.crawl_run({"url": "http://a.test/", "maxDurationMs": 1})
        expired_state = holder["state"]
        check("deadline：到期置 expired", expired_state["expired"] is True, repr(expired_state)[:160])
        check("deadline：到期原因写 deadline", expired_state["stop_reason"] == "deadline", "")
        check("deadline：到期强制停 spider", holder.get("state", {}).get("expired") is True, "")
    finally:
        crawl._make_spider = saved_make
        crawl.url_allowed = saved_allowed
        crawl._emit_event = saved_emit
        crawl.threading.Thread = real_thread
        crawl.threading.Timer = real_timer
        crawl._CRAWLS.clear()


def run_bridge_edges(check: Any) -> None:
    """跑 bridge.py 的帧预算兜底。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import bridge
    finally:
        sys.path.remove(str(PY_DIR))

    print("\n== bridge 帧预算兜底（压不下去时退成小帧）==")
    # 全是非字符串叶子时没有可截断的路径：必须走 fallback，不能把超帧写出去。
    bulk = [0] * 5_000_000
    event_line = bridge._fit_frame({"event": "crawlStarted", "crawlId": "c1", "text": bulk})
    event_frame = __import__("json").loads(event_line)
    check(
        "事件帧压不下去时保留 event/crawlId 并声明截断",
        event_frame.get("event") == "crawlStarted"
        and event_frame.get("crawlId") == "c1"
        and "budget" in str(event_frame.get("text")),
        event_line[:160],
    )
    response_line = bridge._fit_frame({"id": "x" * 200, "ok": True, "result": bulk})
    response_frame = __import__("json").loads(response_line)
    check(
        "响应帧压不下去时退成 FRAME_TOO_LARGE",
        response_frame.get("ok") is False
        and response_frame.get("error", {}).get("code") == "FRAME_TOO_LARGE"
        and len(response_frame.get("id", "")) == 128,
        response_line[:200],
    )
    huge_string_line = bridge._fit_frame({"id": "huge", "ok": True, "result": {"text": "a" * (9 * 1024 * 1024)}})
    huge_string_frame = __import__("json").loads(huge_string_line)
    check(
        "成功响应超协议上限：拒绝静默砍字符串",
        huge_string_frame.get("ok") is False and huge_string_frame.get("error", {}).get("code") == "FRAME_TOO_LARGE",
        huge_string_line[:160],
    )
    short_id_line = bridge._fit_frame({"id": "short", "ok": True, "result": bulk})
    short_id_frame = __import__("json").loads(short_id_line)
    check(
        "响应帧兜底：短 id 原样保留",
        short_id_frame.get("id") == "short" and short_id_frame.get("ok") is False,
        short_id_line[:160],
    )

    # 没有字符串叶子可截的帧（纯数字数组）也必须落兜底，而不是原样写出去。
    saved_chars, saved_bytes = bridge.MAX_FRAME_CHARS, bridge.MAX_FRAME_BYTES
    bridge.MAX_FRAME_CHARS = bridge.MAX_FRAME_BYTES = 50
    try:
        numeric_line = bridge._fit_frame({"ok": True, "result": [1] * 100})
        numeric_frame = __import__("json").loads(numeric_line)
        check(
            "无字符串叶子的超帧走兜底",
            numeric_frame.get("ok") is False and numeric_frame.get("error", {}).get("code") == "FRAME_TOO_LARGE",
            numeric_line[:160],
        )
    finally:
        bridge.MAX_FRAME_CHARS, bridge.MAX_FRAME_BYTES = saved_chars, saved_bytes

    # 事件帧里没有字符串叶子：路径为 None，必须直接落兜底小帧。
    saved_chars, saved_bytes = bridge.MAX_FRAME_CHARS, bridge.MAX_FRAME_BYTES
    bridge.MAX_FRAME_CHARS = bridge.MAX_FRAME_BYTES = 50
    try:
        no_string_line = bridge._fit_frame({"event": "evt", "crawlId": "c", "data": [1] * 100})
        no_string_frame = __import__("json").loads(no_string_line)
        check(
            "事件帧无字符串叶子时落兜底",
            no_string_frame.get("event") == "evt" and "budget" in str(no_string_frame.get("text")),
            no_string_line[:160],
        )
        nested_line = bridge._fit_frame({"event": "evt", "crawlId": "c", "data": {"x": "y" * 100}})
        nested_frame = __import__("json").loads(nested_line)
        check(
            "事件帧非 text 字段过长时落兜底",
            nested_frame.get("event") == "evt" and "budget" in str(nested_frame.get("text")),
            nested_line[:160],
        )
    finally:
        bridge.MAX_FRAME_CHARS, bridge.MAX_FRAME_BYTES = saved_chars, saved_bytes

    # 小预算下让截断标记本身把帧顶出去：必须落兜底，不能返回一条超限的 line。
    saved_chars, saved_bytes = bridge.MAX_FRAME_CHARS, bridge.MAX_FRAME_BYTES
    bridge.MAX_FRAME_CHARS = bridge.MAX_FRAME_BYTES = 50
    try:
        marker_line = bridge._fit_frame({"event": "evt", "crawlId": "c", "text": "x" * 40})
        marker_frame = __import__("json").loads(marker_line)
        check(
            "事件帧：截断标记自身超预算时落兜底",
            marker_frame.get("event") == "evt" and "budget" in str(marker_frame.get("text")),
            marker_line[:160],
        )
        check("事件帧兜底没有被标记行顶回", "budget" in marker_line, f"{len(marker_line)} chars")
    finally:
        bridge.MAX_FRAME_CHARS, bridge.MAX_FRAME_BYTES = saved_chars, saved_bytes
