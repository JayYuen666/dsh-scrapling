"""py/tests/test_adapters.py —— adapters 参数落地与错误码的回归用例。

为什么单独成文件却由 ``test_bridge.py`` 调用：本仓的 Python 测试入口只有
``py/tests/test_bridge.py`` 一个（``package.json`` 的 ``test:py`` 直接跑它）。另开一个
没人调用的文件等于让用例静默消失 —— 那些断言看起来在仓库里，实际一条都没跑。
``test_bridge.py`` 的 ``run_inprocess_adapters()`` 负责把它们接进同一条计算里。

这些用例都走**进程内替身**：不联网、不起浏览器、不依赖 sidecar 帧。它们钉的是
「参数怎么落到上游调用上」与「错误码/文案」，那正是这些用例钉住的判据面。
"""

from __future__ import annotations

import contextlib
import json
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

PY_DIR = Path(__file__).resolve().parent.parent


class _DirectWorker:
    """把属主线程的投递就地执行：手势路径的替身，不真起线程。"""

    def run(self, action: Any) -> Any:
        """直接调用投递进来的闭包。"""
        return action()


def _entry(kind: str, session: Any) -> dict[str, Any]:
    """造一条会话注册表条目（形状与 ``adapters.session_open`` 落下的那一份一致）。"""
    return {
        "sessionId": "fix",
        "type": kind,
        "session": session,
        "lock": threading.Lock(),
        "worker": _DirectWorker() if kind == "stealth" else None,
        "pending": False,
    }


class _Recorded:
    """记下一次上游调用：方法名与关键字参数。"""

    def __init__(self, method: str, url: str, params: dict[str, Any]) -> None:
        self.method = method
        self.url = url
        self.params = params


class _RecordingFetcher:
    """静态抓取的替身：只记账、回一份最小响应。"""

    calls: list[_Recorded] = []

    @classmethod
    def _respond(cls, method: str, url: str, params: dict[str, Any]) -> Any:
        from adapters import _fake_response

        cls.calls.append(_Recorded(method, url, dict(params)))
        return _fake_response(
            "<html><body><h1>unit</h1></body></html>",
            url,
            200,
            method=method,
        )

    @classmethod
    def get(cls, url: str, **params: Any) -> Any:
        """GET。"""
        return cls._respond("GET", url, params)

    @classmethod
    def post(cls, url: str, **params: Any) -> Any:
        """POST。"""
        return cls._respond("POST", url, params)

    @classmethod
    def put(cls, url: str, **params: Any) -> Any:
        """PUT。"""
        return cls._respond("PUT", url, params)

    @classmethod
    def delete(cls, url: str, **params: Any) -> Any:
        """DELETE。"""
        return cls._respond("DELETE", url, params)


class ImpersonateError(Exception):
    """``curl_cffi.requests.exceptions.ImpersonateError`` 的替身（只按类名分流）。"""


class _StaticSessionStub:
    """static 会话的替身：``get`` 记账并回一份最小响应。"""

    def __init__(self) -> None:
        self.calls: list[_Recorded] = []

    def get(self, url: str, **params: Any) -> Any:
        """GET。"""
        from adapters import _fake_response

        self.calls.append(_Recorded("GET", url, dict(params)))
        return _fake_response("<html><body><h1>unit</h1></body></html>", url, 200)


class _StateSessionStub:
    """浏览器会话的替身：``load_state`` 直接抛指定的错误。"""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    def save_state(self, path: str) -> None:
        """保存：本替身只服务 load 分支。"""
        del path

    def load_state(self, path: str) -> None:
        """载入：抛出预置的错误。"""
        del path
        raise self.error


class _BoomLocator:
    """一个动作必然失败的 locator。"""

    def click(self, **kwargs: Any) -> None:
        """按 Playwright 的失败形状抛。"""
        del kwargs
        raise RuntimeError("no such element")


class _BoomPage:
    """动作必然失败的假页：只实现 ``run_actions`` 碰得到的那几个方法。"""

    url = "http://unit.test/boom"

    def is_closed(self) -> bool:
        """页还开着。"""
        return False

    def locator(self, selector: str) -> _BoomLocator:
        """按选择器拿 locator。"""
        del selector
        return _BoomLocator()

    def title(self) -> str:
        """页标题。"""
        return "boom"


class _BoomInfo:
    """页池条目：page 永远可拿。"""

    def __init__(self) -> None:
        self.page = _BoomPage()
        self.ready = True

    def mark_ready(self) -> None:
        """把页标回就绪。"""
        self.ready = True


class _BoomPool:
    """页池替身：``pages`` 与 ``remove_page`` 是 ``_finish_page`` 要用的面。"""

    def __init__(self) -> None:
        self.info = _BoomInfo()
        self.pages = [self.info]

    def get_ready_page(self) -> Any:
        """给一个就绪页。"""
        return self.info

    def remove_page(self, info: Any) -> None:
        """移除页。"""
        del info


class _BoomSession:
    """持有页池的会话替身。"""

    def __init__(self) -> None:
        self.page_pool = _BoomPool()


def _expect(code: str, run: Any) -> Any:
    """跑一次必须失败的调用并断言错误码；返回那个错误对象（码对不上则给 None）。"""
    try:
        run()
    except Exception as error:  # noqa: BLE001 —— 断言的是错误码，不是异常类型
        actual = getattr(error, "code", None)
        return error if actual == code else None
    return None


def run_adapter_fixes(check: Any) -> None:
    """跑下面六组回归断言。

    :param check: ``test_bridge.check`` —— 唯一的断言收集器
    """
    if str(PY_DIR) not in sys.path:
        sys.path.insert(0, str(PY_DIR))
    import adapters
    import guard
    import session_page

    saved_url_allowed = guard.url_allowed
    saved_fetcher = adapters.Fetcher
    saved_writes = guard.ALLOW_WRITE_METHODS
    saved_actions = guard.ALLOW_BROWSER_ACTIONS
    guard.url_allowed = lambda url, **kwargs: (True, "")
    try:
        _run_p1(adapters, guard, check)
        _run_p2(adapters, guard, check)
        _run_p3(adapters, guard, session_page, check)
        _run_p4(check)
        _run_p5(adapters, check)
        _run_p6(adapters, check)
        _run_p7(adapters, check)
        _run_p8(check)
        _run_p9(check)
        _run_p10(adapters, guard, check)
        _run_p11(adapters, guard, check)
        saved_actions = guard.ALLOW_BROWSER_ACTIONS
        guard.ALLOW_BROWSER_ACTIONS = False
        try:
            try:
                adapters.session_act({})
            except adapters.AdapterError as error:
                check("动作门禁关闭时 session_act 硬拒", error.code == "ACTION_DISABLED", error.code)
            else:
                check("动作门禁关闭时 session_act 硬拒", False, "放行")
        finally:
            guard.ALLOW_BROWSER_ACTIONS = saved_actions
    finally:
        setattr(adapters, "Fetcher", saved_fetcher)  # noqa: B010
        guard.url_allowed = saved_url_allowed
        guard.ALLOW_WRITE_METHODS = saved_writes
        guard.ALLOW_BROWSER_ACTIONS = saved_actions
        adapters._SESSIONS.pop("fix", None)


def _run_p11(adapters: Any, guard: Any, check: Any) -> None:
    """代理轮换列表：优先级、共享 ProxyRotator、静态/浏览器参数与绕过清单。"""

    saved = (
        guard.PROXY_LIST,
        guard.PROXY_URL,
        guard._BYPASS_ENTRIES,
        guard._PROXY_ROTATOR,
        guard._BROWSER_PROXY_ROTATOR,
        guard._BROWSER_PROXY_ROTATOR_SOURCE,
    )
    saved_calls = list(_RecordingFetcher.calls)
    # 夹具里的空凭据，不是真实密码；用变量承接，避免把它写成硬编码密码。
    empty_text = ""
    try:
        guard.PROXY_LIST = ("http://a.proxy:1",)
        guard._PROXY_ROTATOR = None
        guard._BROWSER_PROXY_ROTATOR = None
        guard._BROWSER_PROXY_ROTATOR_SOURCE = ()
        check("proxyList 不足两项时不建轮换器", guard.proxy_rotator() is None)
        check("proxyList 不足两项时不建浏览器轮换器", guard.browser_proxy_rotator() is None)
        guard.PROXY_LIST = ("http://a.proxy:1", "http://b.proxy:2")
        guard.PROXY_URL = "http://single.proxy:9"
        guard._BYPASS_ENTRIES = ("internal.test",)
        guard._PROXY_ROTATOR = None
        guard._BROWSER_PROXY_ROTATOR = None
        guard._BROWSER_PROXY_ROTATOR_SOURCE = ()
        check("proxyList 至少两项时启用轮换", guard.rotation_enabled() is True)
        check("proxy_for 取第一项", guard.proxy_for("https://public.test/") == "http://a.proxy:1")
        check("default_proxy 取第一项", guard.default_proxy() == "http://a.proxy:1")
        check(
            "proxy_settings 报 settings 与第一项 server",
            guard.proxy_settings()
            == {
                "configured": True,
                "source": "settings",
                "server": "http://a.proxy:1",
            },
            repr(guard.proxy_settings()),
        )
        rotator = guard.proxy_rotator_for("https://public.test/")
        check("proxy_rotator_for 返回共享轮换器", rotator is not None and rotator is guard.proxy_rotator())
        check(
            "同共享轮换器按循环发代理",
            (guard.next_rotating_proxy("https://x.test/"), guard.next_rotating_proxy("https://y.test/"))
            == ("http://a.proxy:1", "http://b.proxy:2"),
        )
        check("绕过清单命中时不用轮换器", guard.proxy_rotator_for("https://internal.test/") is None)
        check("绕过清单命中时不用浏览器轮换器", guard.browser_proxy_rotator_for("https://internal.test/") is None)
        check("绕过清单命中时 proxy_for 为空", guard.proxy_for("https://internal.test/") == "")
        browser_rotator = guard.browser_proxy_rotator_for("https://public.test/")
        check(
            "browser_proxy_rotator_for 返回独立的浏览器轮换器",
            browser_rotator is not None
            and browser_rotator is guard.browser_proxy_rotator()
            and browser_rotator is not rotator,
        )
        check(
            "浏览器轮换器按循环发 Playwright 代理字典",
            browser_rotator.get_proxy() == {"server": "http://a.proxy:1", "username": "", "password": empty_text}
            and browser_rotator.get_proxy() == {"server": "http://b.proxy:2", "username": "", "password": empty_text},
        )
        static = adapters._static_params({}, "https://public.test/")
        check(
            "静态参数改传 proxy_rotator",
            static.get("proxy_rotator") is rotator and "proxies" not in static,
            repr(static)[:200],
        )
        bypass_static = adapters._static_params({}, "https://internal.test/")
        check(
            "静态参数绕过时传明确直连表",
            bypass_static.get("proxies") == {"all": ""} and "proxy_rotator" not in bypass_static,
            repr(bypass_static),
        )
        browser = adapters._browser_params({}, "https://public.test/")
        check(
            "浏览器参数改传浏览器轮换器",
            browser.get("proxy_rotator") is browser_rotator and "proxy" not in browser,
            repr(browser)[:200],
        )
        check("轮换代理同样强制 block_webrtc", browser.get("block_webrtc") is True)
        browser_fetch = adapters._browser_params({}, "https://public.test/", level="fetch")
        check(
            "fetch 层不发 proxy_rotator",
            "proxy_rotator" not in browser_fetch and "proxy" not in browser_fetch,
            repr(browser_fetch)[:200],
        )
        session_params = adapters._session_browser_params({})
        check("会话参数不发 proxy_rotator", "proxy_rotator" not in session_params, repr(session_params)[:200])
        _RecordingFetcher.calls.clear()
        adapters._static_follow("GET", "https://public.test/", static, client=_RecordingFetcher)
        recorded = _RecordingFetcher.calls[0]
        check(
            "静态逐跳把 proxy_rotator 交给 Fetcher",
            recorded.params.get("proxy_rotator") is rotator and "proxies" not in recorded.params,
            repr(recorded.params)[:200],
        )
        _RecordingFetcher.calls.clear()
        adapters._static_follow("GET", "https://internal.test/", static, client=_RecordingFetcher)
        recorded = _RecordingFetcher.calls[0]
        check(
            "静态逐跳绕过时传明确直连表",
            recorded.params.get("proxies") == {"all": ""} and "proxy_rotator" not in recorded.params,
            repr(recorded.params)[:200],
        )
        # socks5h 是 curl 的写法：curl 轮换器保留原串给 libcurl，浏览器轮换器折成 socks5 字典。
        guard.PROXY_LIST = ("socks5h://a.proxy:1080", "http://b.proxy:8080")
        guard._PROXY_ROTATOR = None
        guard._BROWSER_PROXY_ROTATOR = None
        guard._BROWSER_PROXY_ROTATOR_SOURCE = ()
        check(
            "socks5h 在 curl 轮换器中保留原串",
            tuple(guard.proxy_rotator().proxies) == guard.PROXY_LIST,
            repr(guard.proxy_rotator().proxies),
        )
        socks_browser_rotator = guard.browser_proxy_rotator_for("https://public.test/")
        check(
            "socks5h 在浏览器轮换器中折成 socks5 字典",
            socks_browser_rotator is not None
            and socks_browser_rotator.get_proxy()
            == {"server": "socks5://a.proxy:1080", "username": "", "password": empty_text},
            repr(socks_browser_rotator.get_proxy() if socks_browser_rotator is not None else None),
        )
        check(
            "浏览器轮换器缓存随列表变化重建",
            guard.browser_proxy_rotator() is socks_browser_rotator,
        )
        guard.PROXY_LIST = ("socks5h://c.proxy:1080", "http://d.proxy:8080")
        rebuilt_browser_rotator = guard.browser_proxy_rotator()
        check(
            "浏览器轮换器随 PROXY_LIST 变化重建",
            rebuilt_browser_rotator is not None and rebuilt_browser_rotator is not socks_browser_rotator,
        )
        guard.PROXY_LIST = ("not-a-proxy", "http://b.proxy:8080")
        guard._BROWSER_PROXY_ROTATOR = None
        guard._BROWSER_PROXY_ROTATOR_SOURCE = ()
        check("浏览器轮换器条目不足两项时返回 None", guard.browser_proxy_rotator() is None)
    finally:
        (
            guard.PROXY_LIST,
            guard.PROXY_URL,
            guard._BYPASS_ENTRIES,
            guard._PROXY_ROTATOR,
            guard._BROWSER_PROXY_ROTATOR,
            guard._BROWSER_PROXY_ROTATOR_SOURCE,
        ) = saved
        _RecordingFetcher.calls[:] = saved_calls


def _run_p1(adapters: Any, guard: Any, check: Any) -> None:
    """请求体推方法、显式 GET 带体、写方法门禁、浏览器路径拒绝请求体。"""
    guard.ALLOW_WRITE_METHODS = True
    setattr(adapters, "Fetcher", _RecordingFetcher)  # noqa: B010 —— 库级替身没有赋值面的类型
    for payload, field in (({"form": {"a": "1"}}, "data"), ({"json": {"a": "1"}}, "json"), ({"body": "raw"}, "data")):
        _RecordingFetcher.calls.clear()
        adapters.fetch({"url": "https://unit.test/", **payload})
        recorded = _RecordingFetcher.calls[0]
        check("缺 method 时请求体把方法推成 POST", recorded.method == "POST", recorded.method)
        check(f"{field} 落到上游同名参数上", field in recorded.params, repr(recorded.params)[:200])

    _RecordingFetcher.calls.clear()
    adapters.fetch({"url": "https://unit.test/"})
    check("不带请求体仍是 GET", _RecordingFetcher.calls[0].method == "GET", _RecordingFetcher.calls[0].method)

    _RecordingFetcher.calls.clear()
    post_metadata = adapters.fetch(
        {
            "url": "https://unit.test/post",
            "form": {"a": "1"},
            "includeMetadata": True,
        }
    )
    check(
        "静态 POST 的元数据读取 Response.method，不依赖为空的 request",
        post_metadata["metadata"]["method"] == "POST",
        repr(post_metadata.get("metadata")),
    )

    response_without_method = adapters._fake_response("<html></html>", "https://unit.test/", 200)
    response_without_method.method = None
    response_without_method.request = None
    check(
        "Response.method 与 request.method 都缺失时回退 GET",
        adapters._response_metadata(response_without_method, 0)["method"] == "GET",
        repr(adapters._response_metadata(response_without_method, 0)),
    )

    response_with_request_method = adapters._fake_response("<html></html>", "https://unit.test/", 200)
    response_with_request_method.method = None
    response_with_request_method.request = _Recorded("PUT", "https://unit.test/", {})
    check(
        "Response.method 缺失时仍可从请求对象取方法",
        adapters._response_metadata(response_with_request_method, 0)["method"] == "PUT",
        repr(adapters._response_metadata(response_with_request_method, 0)),
    )

    for payload in ({"form": {"a": "1"}}, {"json": {"a": "1"}}, {"body": "raw"}):
        error = _expect(
            "BAD_ARGS",
            lambda payload=payload: adapters.fetch({"url": "https://unit.test/", "method": "GET", **payload}),
        )
        check(
            "显式 GET + 请求体是 BAD_ARGS 且点名 GET 不能带体",
            error is not None and "GET cannot carry a request body" in str(error),
            repr(error),
        )

    error = _expect(
        "BAD_ARGS",
        lambda: adapters.fetch({"url": "https://unit.test/", "method": "PATCH"}),
    )
    check("未知方法仍是 BAD_ARGS", error is not None and "unsupported method" in str(error), repr(error))

    guard.ALLOW_WRITE_METHODS = False
    error = _expect("WRITE_DISABLED", lambda: adapters.fetch({"url": "https://unit.test/", "form": {"a": "1"}}))
    check("写方法关闭时请求体按写意图拒绝", error is not None and "allowWriteMethods" in str(error), repr(error))

    # 浏览器一次性路径（render / capture）**不**拒 form/json/body：JS 侧这两枚工具的参数
    # 面里根本没有这三个键（只有静态 fetch 在写方法开启时才带），留着守卫会先把满参数驱动
    # 拦掉，让协议对表把 render 后面该读的键整段记成「对端不读」，还制造「capture 读了
    # body 但本侧从不发」的死读。判据钉行为：带请求体的 render 照常走到抓取那一步。
    check("浏览器一次性路径不再带写体守卫", not hasattr(adapters, "_refuse_browser_write_body"))

    class _RenderProbe:
        """``StealthyFetcher`` 的替身：只证明 render 真的走到抓取这一步。"""

        calls: list[dict[str, Any]] = []

        @classmethod
        def fetch(cls, url: str, **kwargs: Any) -> Any:
            """记下抓取参数并回一份最小响应。"""
            cls.calls.append({"url": url, "params": dict(kwargs)})
            return adapters._fake_response("<html><body><h1>unit</h1></body></html>", url, 200)

    saved_browser_fetcher = adapters.StealthyFetcher
    setattr(adapters, "StealthyFetcher", _RenderProbe)  # noqa: B010 —— 库级替身没有赋值面的类型
    try:
        rendered = adapters.render({"url": "https://unit.test/", "json": {"a": 1}})
    finally:
        setattr(adapters, "StealthyFetcher", saved_browser_fetcher)  # noqa: B010
    check("render 带请求体不再被拦", isinstance(rendered, dict) and _RenderProbe.calls, repr(rendered)[:200])
    check(
        "请求体不进入浏览器参数面（忽略而不是静默改写方法）",
        not any(key in _RenderProbe.calls[0]["params"] for key in ("form", "json", "body")),
        repr(_RenderProbe.calls[0]["params"])[:300],
    )
    # 会话路径的既有文案不许被换掉。
    entry = adapters._SESSIONS.setdefault(
        "p1-probe",
        {
            "sessionId": "p1-probe",
            "type": "stealth",
            "session": object(),
            "lock": threading.Lock(),
            "worker": None,
            "pending": False,
        },
    )
    try:
        error = _expect(
            "BAD_ARGS",
            lambda: adapters.session_fetch({"sessionId": "p1-probe", "url": "https://unit.test/", "form": {"a": "1"}}),
        )
        check(
            "浏览器会话仍用既有拒绝表（点名 static session）",
            error is not None and "only applies to static sessions" in str(error),
            repr(error),
        )
    finally:
        adapters._SESSIONS.pop(entry["sessionId"], None)
        guard.ALLOW_WRITE_METHODS = False
    check(
        "浏览器路径不给请求体时照常算参数",
        "timeout" in adapters._browser_params({}, "https://unit.test/", level="fetch"),
        "",
    )


def _run_p2(adapters: Any, guard: Any, check: Any) -> None:
    """非法 impersonate 归一成 BAD_ARGS，且不透出上游原文。"""
    del guard

    class _BadImpersonateFetcher:
        """所有方法都抛 ``ImpersonateError`` 的替身。"""

        @classmethod
        def get(cls, url: str, **params: Any) -> Any:
            """抛出与 curl_cffi 同名的异常。"""
            del url, params
            raise ImpersonateError("Impersonating nope-not-a-browser is not supported")

    setattr(adapters, "Fetcher", _BadImpersonateFetcher)  # noqa: B010
    error = _expect(
        "BAD_ARGS",
        lambda: adapters.fetch({"url": "https://unit.test/", "impersonate": "nope-not-a-browser"}),
    )
    check("非法 impersonate 报 BAD_ARGS", error is not None, repr(error))
    message = str(error)
    check(
        "文案点名非法取值并指向 curl_cffi 支持列表",
        "impersonate 'nope-not-a-browser' is not supported by curl_cffi" in message
        and "supported browser presets" in message,
        message,
    )
    check("不透出上游原文", "Impersonating nope-not-a-browser" not in message, message)
    setattr(adapters, "Fetcher", _RecordingFetcher)  # noqa: B010 —— 库级替身没有赋值面的类型


def _run_p10(adapters: Any, guard: Any, check: Any) -> None:
    """带自定义头/Cookie 的静态重定向：手动逐跳、跨源剥凭据、方法降级与跳数上限。"""
    from unittest.mock import patch

    class _Response:
        def __init__(self, status: int, location: str | None = None) -> None:
            self.status_code = status
            self.headers = {} if location is None else {"Location": location}
            self.history: list[Any] = []

    class _Fetcher:
        responses: list[_Response] = []
        calls: list[tuple[str, str, dict[str, Any]]] = []

        class _CurlSession:
            def __init__(self) -> None:
                self.curl_options: dict[int, Any] = {}

        _curl_session = _CurlSession()
        last_curl_options: dict[int, Any] = {}

        @classmethod
        def _call(cls, method: str, url: str, **params: Any) -> _Response:
            cls.calls.append((method, url, dict(params)))
            cls.last_curl_options = dict(cls._curl_session.curl_options)
            return cls.responses.pop(0)

        @classmethod
        def get(cls, url: str, **params: Any) -> _Response:
            return cls._call("GET", url, **params)

        @classmethod
        def post(cls, url: str, **params: Any) -> _Response:
            return cls._call("POST", url, **params)

    saved = adapters.Fetcher
    adapters.Fetcher = _Fetcher
    try:
        _Fetcher.responses = [_Response(302, "https://other.test/final"), _Response(200)]
        _Fetcher.calls = []
        response = adapters._static_follow(
            "POST",
            "https://same.test/start",
            {"headers": {"X-Api-Key": "SECRET"}, "cookies": None, "data": {"a": 1}},
        )
        first, second = _Fetcher.calls
        check("静态重定向首跳按原方法发出", first[0] == "POST", repr(first))
        check("静态重定向首跳带自定义头", first[2].get("headers") == {"X-Api-Key": "SECRET"}, repr(first[2]))
        check("无 Cookie 时不伪造 cookies 键", "cookies" not in first[2], repr(first[2]))
        check("跨源后第二跳方法降为 GET", second[0] == "GET", repr(second))
        check(
            "跨源后自定义头与 Cookie 一并丢弃",
            "headers" not in second[2] and "cookies" not in second[2],
            repr(second[2]),
        )
        check("301/302/303 后请求体被移除", "data" not in second[2], repr(second[2]))
        check(
            "静态重定向保留 history",
            response.history and response.history[0].status_code == 302,
            repr(response.history),
        )

        _Fetcher.responses = [_Response(302, "https://other.test/final"), _Response(200)]
        _Fetcher.calls = []
        adapters._static_follow(
            "GET",
            "https://same.test/start",
            {"headers": None, "cookies": {"sid": "1"}},
        )
        check("无自定义头时不伪造 headers 键", "headers" not in _Fetcher.calls[0][2], repr(_Fetcher.calls[0][2]))
        check("有 Cookie 时首跳带上", _Fetcher.calls[0][2].get("cookies") == {"sid": "1"}, repr(_Fetcher.calls[0][2]))
        check("GET 重定向不改变方法", _Fetcher.calls[1][0] == "GET", repr(_Fetcher.calls[1]))

        _Fetcher.responses = [_Response(302, "/next?b=2"), _Response(200)]
        _Fetcher.calls = []
        adapters._static_follow(
            "GET",
            "https://same.test/start",
            {"headers": None, "params": {"a": "1"}},
        )
        check(
            "重定向后不再叠加初始查询串",
            _Fetcher.calls[1][1] == "https://same.test/next?b=2" and "params" not in _Fetcher.calls[1][2],
            repr(_Fetcher.calls[1]),
        )

        _Fetcher.responses = [_Response(200)]
        _Fetcher.calls = []
        with patch.object(guard, "proxies_for", return_value={"all": "http://proxy.test"}):
            adapters._static_follow("GET", "https://same.test/start", {"headers": {"X": "1"}})
        check(
            "静态逐跳按当前 URL 带代理",
            _Fetcher.calls[0][2].get("proxies") == {"all": "http://proxy.test"},
            repr(_Fetcher.calls[0]),
        )

        from curl_cffi.const import CurlOpt as _StaticCurlOpt

        _Fetcher.responses = [_Response(200)]
        _Fetcher.calls = []
        guard._LAST_ALLOWED.set(("same.test", ("203.0.113.7",)))  # 模拟 guard 刚判过的地址
        try:
            adapters._static_follow("GET", "https://same.test/start", {})
        finally:
            guard._LAST_ALLOWED.set(None)
        check(
            "静态逐跳把同批判定地址钉给 curl",
            _Fetcher.last_curl_options.get(_StaticCurlOpt.RESOLVE) == ["same.test:443:203.0.113.7"]
            and "curl_options" not in _Fetcher.calls[0][2],
            repr(_Fetcher.calls[0]),
        )
        check(
            "静态逐跳调用后恢复会话原有 RESOLVE 选项",
            _Fetcher._curl_session.curl_options == {},
            repr(_Fetcher._curl_session.curl_options),
        )

        try:
            with adapters._pinned_curl_session(object(), {_StaticCurlOpt.RESOLVE: ["same.test:443:203.0.113.7"]}):
                pass
        except adapters.AdapterError as error:
            check("缺少 curl 会话选项时拒绝静默丢钉扎", error.code == "FETCH_FAILED", repr(error))
        else:
            check("缺少 curl 会话选项时拒绝静默丢钉扎", False, "放行")

        _Fetcher._curl_session.curl_options[_StaticCurlOpt.RESOLVE] = ["old.test:443:203.0.113.9"]
        _Fetcher.responses = [_Response(200)]
        _Fetcher.calls = []
        guard._LAST_ALLOWED.set(("same.test", ("203.0.113.7",)))
        try:
            adapters._static_follow("GET", "https://same.test/start", {})
        finally:
            guard._LAST_ALLOWED.set(None)
        check(
            "静态逐跳钉扎覆盖旧 RESOLVE 且调用后还原",
            _Fetcher.last_curl_options.get(_StaticCurlOpt.RESOLVE) == ["same.test:443:203.0.113.7"]
            and _Fetcher._curl_session.curl_options.get(_StaticCurlOpt.RESOLVE) == ["old.test:443:203.0.113.9"],
            repr(_Fetcher.last_curl_options),
        )
        _Fetcher._curl_session.curl_options.clear()

        _Fetcher.responses = [_Response(307, "https://other.test/final"), _Response(200)]
        _Fetcher.calls = []
        try:
            adapters._static_follow(
                "POST",
                "https://same.test/start",
                {"headers": {"X": "1"}, "data": {"secret": "1"}},  # nosec B105 —— 测试正文不是口令
            )
        except Exception as error:  # noqa: BLE001
            check(
                "跨源 307/308 不转发请求体",
                getattr(error, "code", None) == "FETCH_FAILED" and "body" in str(error),
                repr(error),
            )
        else:
            check("跨源 307/308 不转发请求体", False, "放行")

        _Fetcher.responses = [_Response(302, "http://127.0.0.1/private")]
        _Fetcher.calls = []
        with patch.object(guard, "url_allowed", return_value=(False, "private address")):
            try:
                adapters._static_follow("GET", "https://same.test/start", {"headers": {"X": "1"}})
            except Exception as error:  # noqa: BLE001
                check("静态重定向到私网按 URL_BLOCKED 拒绝", getattr(error, "code", None) == "URL_BLOCKED", repr(error))
            else:
                check("静态重定向到私网按 URL_BLOCKED 拒绝", False, "放行")

        _Fetcher.responses = [_Response(302, "/loop") for _ in range(10)]
        _Fetcher.calls = []
        try:
            adapters._static_follow("GET", "https://same.test/start", {})
        except Exception as error:  # noqa: BLE001
            check("静态重定向超过 10 跳报 FETCH_FAILED", getattr(error, "code", None) == "FETCH_FAILED", repr(error))
        else:
            check("静态重定向超过 10 跳报 FETCH_FAILED", False, "放行")
    finally:
        adapters.Fetcher = saved


def _run_p3(adapters: Any, guard: Any, session_page: Any, check: Any) -> None:
    """未收到 timeoutMs 时内层等待仍是 30s；动作失败给 ACTION_FAILED 而不是挂到外层。"""
    check("默认内层超时是 30s", adapters.DEFAULT_TIMEOUT_MS == 30_000, str(adapters.DEFAULT_TIMEOUT_MS))
    check(
        "fetch 层缺省 timeout=30s",
        adapters._browser_params({}, "", level="fetch").get("timeout") == 30_000,
        "",
    )
    check("会话层缺省 timeout=30s", adapters._browser_params({}, "").get("timeout") == 30_000, "")
    check(
        "显式 timeoutMs 按值用",
        adapters._browser_params({"timeoutMs": 5_000}, "", level="fetch").get("timeout") == 5_000,
        "",
    )

    captured: dict[str, Any] = {}
    saved_run_actions = session_page.run_actions

    def _capture_actions(session: Any, *, actions: Any, slowly: bool, max_actions: int, timeout_ms: int) -> Any:
        """记下动作层收到的超时，并回一份最小结果。"""
        del session, actions, slowly, max_actions
        captured["timeout_ms"] = timeout_ms
        return {"completed": 1, "finalUrl": "http://unit.test/", "title": "unit"}

    guard.ALLOW_BROWSER_ACTIONS = True
    setattr(session_page, "run_actions", _capture_actions)  # noqa: B010
    adapters._SESSIONS["fix"] = _entry("stealth", object())
    try:
        adapters.session_act({"sessionId": "fix", "actions": [{"type": "click", "target": "#ok"}]})
        check("session_act 缺省把 30s 交给动作层", captured.get("timeout_ms") == 30_000, repr(captured))
        captured.clear()
        adapters.session_act({"sessionId": "fix", "actions": [{"type": "click", "target": "#ok"}], "timeoutMs": 7_000})
        check("session_act 显式 timeoutMs 按值用", captured.get("timeout_ms") == 7_000, repr(captured))
    finally:
        setattr(session_page, "run_actions", saved_run_actions)  # noqa: B010
        adapters._SESSIONS.pop("fix", None)

    error = _expect(
        "ACTION_FAILED",
        lambda: session_page.run_actions(
            _BoomSession(),
            actions=[{"type": "click", "target": "#nope"}],
            slowly=False,
            max_actions=5,
            timeout_ms=30_000,
        ),
    )
    check(
        "坏 selector 给 ACTION_FAILED 而不是等外层",
        error is not None and "action 1 (click)" in str(error),
        repr(error),
    )
    details = getattr(error, "details", None) or {}
    check("ACTION_FAILED 带 actionIndex", details.get("actionIndex") == 1, repr(details))


def _run_p5(adapters: Any, check: Any) -> None:
    """state 文件缺失 / 非法 JSON 报 STATE_FAILED，且不透出绝对路径。"""
    state_dir = tempfile.mkdtemp(prefix="dsh-fix-state-")
    # 0.5.4 起 save_state/load_state 只接受自己状态目录下的裸文件名：进程内用例换不了
    # scrapling 导入时定死的那个目录，于是把 adapters 读它的那一处钉到本次的 state_dir。
    saved_upstream_dir = adapters._upstream_state_dir
    adapters._upstream_state_dir = lambda: Path(state_dir).resolve()
    missing = FileNotFoundError(2, "No such file or directory", "/Users/secret-user/.dsh/state/fix-login.json")
    adapters._SESSIONS["fix"] = _entry("stealth", _StateSessionStub(missing))
    try:
        error = _expect(
            "STATE_FAILED",
            lambda: adapters._session_state(
                {"sessionId": "fix", "name": "login", "deployment": {"sessionStateDir": state_dir}},
                saving=False,
            ),
        )
    finally:
        adapters._SESSIONS.pop("fix", None)
    message = str(error)
    check(
        "缺文件报 STATE_FAILED 且点名缺哪个文件",
        error is not None and "state file does not exist: login.json" in message,
        message,
    )
    check(
        "缺文件不透出绝对路径",
        "/Users/secret-user" not in message and "No such file or directory" not in message,
        message,
    )
    check("缺文件不透出 FileNotFoundError", "FileNotFoundError" not in message, message)

    adapters._SESSIONS["fix"] = _entry("stealth", _StateSessionStub(json.JSONDecodeError("bad", "x", 0)))
    try:
        error = _expect(
            "STATE_FAILED",
            lambda: adapters._session_state(
                {"sessionId": "fix", "name": "login", "deployment": {"sessionStateDir": state_dir}},
                saving=False,
            ),
        )
    finally:
        adapters._SESSIONS.pop("fix", None)
    message = str(error)
    check(
        "非法 JSON 报 STATE_FAILED 并点名文件",
        error is not None and "state file is not valid JSON: login.json" in message,
        message,
    )
    check("非法 JSON 不透出绝对路径", "/Users/secret-user" not in message and state_dir not in message, message)
    adapters._upstream_state_dir = saved_upstream_dir


def _run_p6(adapters: Any, check: Any) -> None:
    """static 会话的 extraHeaders 真的合并进请求头。"""
    session = _StaticSessionStub()
    adapters._SESSIONS["fix"] = _entry("static", session)
    try:
        adapters.session_fetch(
            {
                "sessionId": "fix",
                "url": "https://unit.test/file",
                "headers": {"A": "b", "X-Static": "from-headers"},
                "extraHeaders": {"X-Static": "yes"},
            }
        )
    finally:
        adapters._SESSIONS.pop("fix", None)
    params = session.calls[0].params
    headers = params.get("headers") or {}
    check("static 会话的 extraHeaders 真发出去", headers.get("X-Static") == "yes", repr(headers))
    check("同名键以 extraHeaders 为准", headers.get("A") == "b", repr(headers))

    session = _StaticSessionStub()
    adapters._SESSIONS["fix"] = _entry("static", session)
    try:
        error = _expect(
            "BAD_ARGS",
            lambda: adapters.session_fetch(
                {"sessionId": "fix", "url": "https://unit.test/file", "extraHeaders": "not-an-object"}
            ),
        )
    finally:
        adapters._SESSIONS.pop("fix", None)
    check("extraHeaders 非对象被拒", error is not None and "extraHeaders" in str(error), repr(error))


def _run_p8_fail_closed(check: Any) -> None:
    """上游吞掉 page_setup 异常时，浏览器下载仍必须失败关闭。"""
    import adapters
    import media
    import scrapling.fetchers as fetchers

    # 没有 close 方法的页对象也要能安全走完失败关闭。
    media._close_browser_page(object())

    class _ClosedPageCdp:
        """页 setup 测试用的最小 CDP 会话：只接受 enable 与事件注册。"""

        def on(self, event: str, handler: Any) -> None:
            del event, handler

        def send(self, command: str, params: dict[str, Any]) -> None:
            del command, params

    class _ClosedPageContext:
        """给 ``_ClosedPage`` 提供 CDP，让测试聚焦 page_setup 而不是安装器。"""

        def new_cdp_session(self, page: Any) -> _ClosedPageCdp:
            del page
            return _ClosedPageCdp()

    class _ClosedPage:
        """带最小 CDP 的页；``close`` 后 goto 必须失败。"""

        def __init__(self) -> None:
            self.closed = False
            self.context = _ClosedPageContext()

        def close(self) -> None:
            """记下失败关闭。"""
            self.closed = True

        def goto(self, url: str) -> None:
            """关掉的页不能再导航。"""
            del url
            raise RuntimeError("Page.goto: Target page, context or browser has been closed")

    class _NoCdpPage:
        """没有 CDP 的页：用于验证一次性路径的拒绝发生在 setup 阶段。"""

        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            """记下失败关闭。"""
            self.closed = True

        def goto(self, url: str) -> None:
            """关掉的页不能再导航。"""
            del url
            raise RuntimeError("Page.goto: Target page, context or browser has been closed")

    class _SwallowFetcher:
        """忠实复现 Scrapling：page_setup 异常只记日志，然后照常返回。"""

        page: Any = None

        @classmethod
        def fetch(cls, url: str, **params: Any) -> Any:
            """吞掉 setup 异常后仍返回响应，证明调用方不会落盘。"""
            del url
            page = cls.page = _NoCdpPage()
            setup = params.get("page_setup")
            if callable(setup):
                with contextlib.suppress(Exception):
                    setup(page)
            return object()

    class _RaisingSwallowFetcher(_SwallowFetcher):
        """吞掉 setup 异常后像上游一样 navigation 失败。"""

        @classmethod
        def fetch(cls, url: str, **params: Any) -> Any:
            """先吞异常，再抛导航错误。"""
            super().fetch(url, **params)
            raise RuntimeError("Page.goto: Target page, context or browser has been closed")

    saved_fetch = fetchers.StealthyFetcher
    fetchers.StealthyFetcher = _SwallowFetcher  # type: ignore[misc,assignment]
    try:
        error = _expect(
            "BAD_ARGS",
            lambda: media._download_via_browser(
                "https://unit.test/file.pdf",
                name="unit.pdf",
                directory=Path(tempfile.mkdtemp(prefix="dsh-fix-browser-")),
                limit=64,
                timeout=1.0,
                headers={"X-Uni": "t"},
            ),
        )
    finally:
        fetchers.StealthyFetcher = saved_fetch  # type: ignore[misc]
    check("一次性路径无 CDP 时拒绝自定义头", error is not None and "CDP" in str(error), repr(error))
    check(
        "上游吞掉 page_setup 异常时页已被关闭，不发出请求",
        _SwallowFetcher.page is not None and _SwallowFetcher.page.closed,
        repr(_SwallowFetcher.page),
    )

    fetchers.StealthyFetcher = _RaisingSwallowFetcher  # type: ignore[misc,assignment]
    try:
        error = _expect(
            "BAD_ARGS",
            lambda: media._download_via_browser(
                "https://unit.test/file.pdf",
                name="unit.pdf",
                directory=Path(tempfile.mkdtemp(prefix="dsh-fix-browser-")),
                limit=64,
                timeout=1.0,
                headers={"X-Uni": "t"},
            ),
        )
    finally:
        fetchers.StealthyFetcher = saved_fetch  # type: ignore[misc]
    check("上游吞异常后导航失败仍报 BAD_ARGS", error is not None and "CDP" in str(error), repr(error))

    class _DirectErrorFetcher:
        """上游直接把带 code 的 AdapterError 抛出来。"""

        @classmethod
        def fetch(cls, url: str, **params: Any) -> Any:
            """原样抛 AdapterError，验证调用方不把它包成 DOWNLOAD_FAILED。"""
            del url, params
            raise adapters.AdapterError("BAD_ARGS", "direct adapter failure")

    fetchers.StealthyFetcher = _DirectErrorFetcher  # type: ignore[misc,assignment]
    try:
        error = _expect(
            "BAD_ARGS",
            lambda: media._download_via_browser(
                "https://unit.test/file.pdf",
                name="unit.pdf",
                directory=Path(tempfile.mkdtemp(prefix="dsh-fix-browser-")),
                limit=64,
                timeout=1.0,
                headers=None,
            ),
        )
    finally:
        fetchers.StealthyFetcher = saved_fetch  # type: ignore[misc]
    check("上游直接抛 AdapterError 时保留 code", error is not None, repr(error))

    class _SetupBoomFetcher(_SwallowFetcher):
        """page_setup 自身失败时上游仍会吞掉异常。"""

        @classmethod
        def fetch(cls, url: str, **params: Any) -> Any:
            """吞掉 page_setup 异常并返回响应。"""
            del url
            page = cls.page = _ClosedPage()
            setup = params.get("page_setup")
            if callable(setup):
                with contextlib.suppress(Exception):
                    setup(page)
            return object()

    saved_setup = adapters.page_setup
    adapters.page_setup = lambda page: (_ for _ in ()).throw(RuntimeError("guard install failed"))
    fetchers.StealthyFetcher = _SetupBoomFetcher  # type: ignore[misc,assignment]
    try:
        error = _expect(
            "DOWNLOAD_FAILED",
            lambda: media._download_via_browser(
                "https://unit.test/file.pdf",
                name="unit.pdf",
                directory=Path(tempfile.mkdtemp(prefix="dsh-fix-browser-")),
                limit=64,
                timeout=1.0,
                headers=None,
            ),
        )
    finally:
        fetchers.StealthyFetcher = saved_fetch  # type: ignore[misc]
        adapters.page_setup = saved_setup
    check(
        "page_setup 失败也关页并报 DOWNLOAD_FAILED",
        error is not None
        and "guard install failed" in str(error)
        and _SetupBoomFetcher.page is not None
        and _SetupBoomFetcher.page.closed,
        repr(error),
    )


def _run_p8(check: Any) -> None:
    """浏览器一次性下载真的把「先 CDP 头拦截、后守卫」的 page_setup 挂上去。"""
    import adapters
    import media
    import scrapling.fetchers as fetchers

    class _Session:
        """只记录 CDP 命令的会话替身。"""

        def __init__(self) -> None:
            self.handlers: dict[str, Any] = {}
            self.sent: list[str] = []
            self.fail_enable = False

        def on(self, event: str, handler: Any) -> None:
            """记下事件。"""
            self.handlers[event] = handler

        def send(self, command: str, params: dict[str, Any]) -> None:
            """记下命令；``fail_enable`` 覆盖启用失败分支。"""
            del params
            self.sent.append(command)
            if command == "Fetch.enable" and self.fail_enable:
                raise RuntimeError("cdp enable failed")

    class _Context:
        """只提供 ``new_cdp_session`` 的 context 替身。"""

        def __init__(self) -> None:
            self.session = _Session()

        def new_cdp_session(self, page: Any) -> _Session:
            """返回同一个会话。"""
            del page
            return self.session

    class _Page:
        """带 CDP context 的假页。"""

        def __init__(self) -> None:
            self.context = _Context()

    class _Response:
        """最小 200 响应。"""

        status = 200
        body = b"hello"
        headers: dict[str, str] = {}

    state: dict[str, Any] = {}

    class _Fetcher:
        """调一次 page_setup，证明一次性路径也装了 CDP 头拦截。"""

        @classmethod
        def fetch(cls, url: str, **params: Any) -> Any:
            """按 Scrapling 的顺序先建页、再挂 page_setup。"""
            del url
            page = _Page()
            state["page"] = page
            setup = params.get("page_setup")
            if callable(setup):
                setup(page)
            return _Response()

    saved_fetch = fetchers.StealthyFetcher
    saved_setup = adapters.page_setup
    fetchers.StealthyFetcher = _Fetcher  # type: ignore[misc,assignment]

    def _guard(page: Any) -> None:
        """记下守卫确实在 CDP 头拦截之后被调用。"""
        state["guard_page"] = page

    adapters.page_setup = _guard
    try:
        with tempfile.TemporaryDirectory(prefix="dsh-fix-browser-") as raw_dir:
            result = media._download_via_browser(
                "https://unit.test/file.pdf",
                name="unit.pdf",
                directory=Path(raw_dir),
                limit=64,
                timeout=1.0,
                headers={"X-Uni": "t"},
            )
    finally:
        fetchers.StealthyFetcher = saved_fetch  # type: ignore[misc]
        adapters.page_setup = saved_setup

    page = state.get("page")
    session = getattr(getattr(page, "context", None), "session", None)
    check(
        "一次性浏览器下载启用 CDP 头拦截",
        session is not None and "Fetch.enable" in session.sent,
        repr(getattr(session, "sent", None)),
    )
    check("一次性浏览器下载在头拦截之后挂守卫", state.get("guard_page") is page, repr(state))
    check("一次性浏览器下载照常落盘", result.get("bytes") == 5, repr(result))

    # 没有 CDP 能力的页安全失败关闭：返回 False，让调用方拒绝自定义头。
    check(
        "没有 CDP 的页拒绝自定义头",
        media._install_browser_header_guard(object(), "https://unit.test/file.pdf", {"X-Uni": "t"}) is False,
        "",
    )

    class _BoomContext:
        """``new_cdp_session`` 直接失败的 context。"""

        def new_cdp_session(self, page: Any) -> Any:
            """复现浏览器不支持 CDP。"""
            del page
            raise RuntimeError("no cdp")

    class _BoomPage:
        """带失败 context 的假页。"""

        context = _BoomContext()

    check(
        "CDP 会话创建失败时拒绝自定义头",
        media._install_browser_header_guard(_BoomPage(), "https://unit.test/file.pdf", {"X-Uni": "t"}) is False,
        "",
    )

    class _EnableBoom:
        """``Fetch.enable`` 失败的会话。"""

        def __init__(self) -> None:
            self.handlers: dict[str, Any] = {}

        def on(self, event: str, handler: Any) -> None:
            """记下事件。"""
            self.handlers[event] = handler

        def send(self, command: str, params: dict[str, Any]) -> None:
            """只让 enable 失败。"""
            del params
            if command == "Fetch.enable":
                raise RuntimeError("enable failed")

    class _EnableContext:
        """回 ``_EnableBoom`` 的 context。"""

        def new_cdp_session(self, page: Any) -> _EnableBoom:
            """返回失败会话。"""
            del page
            return _EnableBoom()

    class _EnablePage:
        """带失败会话的假页。"""

        context = _EnableContext()

    check(
        "CDP 启用失败时拒绝自定义头",
        media._install_browser_header_guard(_EnablePage(), "https://unit.test/file.pdf", {"X-Uni": "t"}) is False,
        "",
    )
    check(
        "没有自定义头也必须装 CDP",
        media._install_browser_header_guard(object(), "https://unit.test/file.pdf", None) is False,
        "",
    )

    _run_p8_fail_closed(check)

    class _BadAttachmentPage:
        """附件页的最小替身：没有 CDP context。"""

        def set_default_timeout(self, timeout: int) -> None:
            """页级超时。"""
            del timeout

    class _BadAttachmentSession:
        """附件会话替身：只交出一个没有 CDP 的页。"""

        def __init__(self, **kwargs: Any) -> None:
            del kwargs
            self.context = self

        def start(self) -> None:
            """起会话。"""

        def new_page(self) -> _BadAttachmentPage:
            """开页。"""
            return _BadAttachmentPage()

        def close(self) -> None:
            """关会话。"""

    saved_session = fetchers.StealthySession
    fetchers.StealthySession = _BadAttachmentSession  # type: ignore[misc,assignment]
    try:
        error = _expect(
            "BAD_ARGS",
            lambda: media._download_via_browser_attachment(
                "https://unit.test/file.pdf",
                name="unit.pdf",
                directory=Path(tempfile.mkdtemp(prefix="dsh-fix-browser-")),
                limit=64,
                timeout=1.0,
                headers={"X-Uni": "t"},
                cause=RuntimeError("download is starting"),
            ),
        )
    finally:
        fetchers.StealthySession = saved_session  # type: ignore[misc]
    check("附件路径无 CDP 时拒绝自定义头", error is not None and "CDP" in str(error), repr(error))


def _run_p7(adapters: Any, check: Any) -> None:
    """常见凭据响应头全部脱敏，普通响应头原样保留。"""
    headers = {
        "Content-Type": "application/json",
        "X-Request-Id": "request-1",
        "Set-Cookie": "sid=secret",
        "Cookie": "sid=secret",
        "Authorization": "Bearer secret",
        "Proxy-Authorization": "Basic secret",
        "X-API-Key": "secret",
        "Api-Key": "secret",
        "X-Auth-Token": "secret",
        "X-Access-Token": "secret",
        "X-Session-Id": "secret",
        "X-Session-Token": "secret",
        "X-CSRF-Token": "secret",
        "X-XSRF-Token": "secret",
        "X-Amz-Security-Token": "secret",
        "X-Goog-Api-Key": "secret",
    }
    safe = adapters._safe_headers(headers)
    check(
        "常见凭据响应头全部脱敏",
        safe == {"Content-Type": "application/json", "X-Request-Id": "request-1"},
        repr(safe),
    )
    check("普通响应头保留", safe.get("X-Request-Id") == "request-1", repr(safe))


def _run_p4(check: Any) -> None:
    """浏览器下载遇到附件响应时改等 ``download`` 事件落盘；两条路都失败时交两份原文。"""
    import adapters
    import media
    import scrapling.fetchers as fetchers

    payload = b"%PDF-1.4 unit payload"
    directory = Path(tempfile.mkdtemp(prefix="dsh-fix-download-"))
    source = directory / "source.bin"
    source.write_bytes(payload)
    state: dict[str, Any] = {}

    class _FakeDownload:
        """``download`` 事件对象的替身：``path()`` 指到真实夹具文件。"""

        def path(self) -> str:
            """回夹具路径。"""
            return str(source)

    class _Pending:
        """``expect_download`` 的上下文管理器替身。"""

        def __init__(self) -> None:
            self.value = _FakeDownload()

        def __enter__(self) -> _Pending:
            """进入。"""
            return self

        def __exit__(self, *_exc: Any) -> None:
            """不吞异常。"""
            return

    class _FakeCDPSession:
        """CDP 会话替身：记录 enable / continue / fail 三类命令。"""

        def __init__(self) -> None:
            self.handlers: dict[str, Any] = {}
            self.sent: list[tuple[str, dict[str, Any]]] = []
            self.fail_continue = False

        def on(self, event: str, handler: Any) -> None:
            """记下事件处理函数。"""
            self.handlers[event] = handler

        def send(self, command: str, params: dict[str, Any]) -> None:
            """记下命令；``fail_continue`` 用来覆盖失败关闭分支。"""
            self.sent.append((command, params))
            if command == "Fetch.continueRequest" and self.fail_continue:
                self.fail_continue = False
                raise RuntimeError("cdp continue failed")

    class _FakeCDPContext:
        """``page.context`` 的替身，只提供 ``new_cdp_session``。"""

        def __init__(self) -> None:
            self.session = _FakeCDPSession()

        def new_cdp_session(self, page: Any) -> _FakeCDPSession:
            """记下 CDP 先于守卫注册，并回同一个会话。"""
            del page
            state.setdefault("order", []).append("cdp")
            state["cdp_session"] = self.session
            return self.session

    class _FakePage:
        """够附件路径用的假页。"""

        def __init__(self) -> None:
            self.context = _FakeCDPContext()

        def set_default_timeout(self, timeout_ms: int) -> None:
            """记下页级超时。"""
            state["page_timeout_ms"] = timeout_ms

        def expect_download(self, timeout: int | None = None) -> _Pending:
            """记下下载等待窗口并回夹具。"""
            state["download_timeout_ms"] = timeout
            return _Pending()

        def goto(self, url: str, wait_until: str | None = None) -> None:
            """触发下载的导航在 Chromium 里必失败。"""
            del url, wait_until
            raise RuntimeError("Page.goto: Download is starting")

        def close(self) -> None:
            """关页。"""
            state["page_closed"] = True

    class _FakeContext:
        """``session.context`` 的替身。"""

        def __init__(self) -> None:
            self.page = _FakePage()

        def new_page(self) -> _FakePage:
            """开一页。"""
            return self.page

    class _FakeSession:
        """``StealthySession`` 的替身：只实现附件路径用到的面。"""

        last: _FakeSession | None = None

        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.context = _FakeContext()
            self.closed = False
            _FakeSession.last = self

        def start(self) -> None:
            """起会话。"""
            state["started"] = True

        def close(self) -> None:
            """关会话。"""
            self.closed = True

    class _FetcherBoom:
        """``StealthyFetcher`` 的替身：附件响应让 goto 失败。"""

        @classmethod
        def fetch(cls, url: str, **kwargs: Any) -> Any:
            """复现上游对附件响应的失败形态。"""
            del url, kwargs
            raise RuntimeError("Page.goto: Download is starting")

    saved_fetcher = fetchers.StealthyFetcher
    saved_session = fetchers.StealthySession
    saved_page_setup = adapters.page_setup
    setattr(fetchers, "StealthyFetcher", _FetcherBoom)  # noqa: B010
    setattr(fetchers, "StealthySession", _FakeSession)  # noqa: B010

    def _record_setup(page: Any) -> None:
        """记下 page_setup 真被调用，且拿到的是即将驱动的那一页。"""
        state.setdefault("order", []).append("guard")
        state["setup_page"] = page

    setattr(adapters, "page_setup", _record_setup)  # noqa: B010
    try:
        result = media._download_via_browser(
            "https://unit.test/file.pdf",
            name="unit.pdf",
            directory=directory,
            limit=1024,
            timeout=7.0,
            headers={"X-Uni": "t"},
        )
    finally:
        setattr(fetchers, "StealthyFetcher", saved_fetcher)  # noqa: B010
        setattr(fetchers, "StealthySession", saved_session)  # noqa: B010
        setattr(adapters, "page_setup", saved_page_setup)  # noqa: B010

    check("附件响应改走 download 事件且落盘成功", result.get("bytes") == len(payload), repr(result))
    written = Path(str(result.get("path", "")))
    check("落盘字节与附件一致", written.is_file() and written.read_bytes() == payload, str(written))
    sha = str(result.get("sha256", ""))
    check("返回 200 与 sha256", result.get("status") == 200 and len(sha) == 64, repr(result))
    check("页级超时按 timeout 换算成毫秒", state.get("page_timeout_ms") == 7_000, repr(state))
    check("下载等待窗口同为 timeout", state.get("download_timeout_ms") == 7_000, repr(state))
    last_session = _FakeSession.last
    check(
        "会话构造带毫秒超时",
        last_session is not None and last_session.kwargs.get("timeout") == 7_000,
        repr(last_session),
    )
    check("page_setup 在下载前挂上", state.get("setup_page") is not None, "")
    check("CDP 头拦截先于 page_setup 注册", state.get("order") == ["cdp", "guard"], repr(state.get("order")))
    session = state.get("cdp_session")
    check(
        "浏览器下载启用了 CDP Fetch 拦截",
        session is not None and any(command == "Fetch.enable" for command, _params in session.sent),
        repr(getattr(session, "sent", None)),
    )
    handler = session.handlers.get("Fetch.requestPaused") if session is not None else None
    check("CDP 注册了 Fetch.requestPaused", callable(handler), repr(state))
    if callable(handler) and session is not None:
        same_event = {
            "requestId": "same-1",
            "request": {"url": "https://unit.test/file.pdf", "headers": {"Accept": "*/*", "X-Uni": "t"}},
        }
        handler(same_event)
        same_headers = {
            item["name"]: item["value"]
            for command, params in session.sent
            if command == "Fetch.continueRequest" and params.get("requestId") == "same-1"
            for item in params.get("headers", [])
        }
        check("同源请求保留自定义头", same_headers.get("X-Uni") == "t", repr(same_headers))
        cross_event = {
            "requestId": "cross-1",
            "request": {
                "url": "https://other.test/file.pdf",
                "headers": {"Accept": "*/*", "X-Uni": "t", "Authorization": "Bearer test"},
            },
        }
        handler(cross_event)
        cross_headers = {
            item["name"]: item["value"]
            for command, params in session.sent
            if command == "Fetch.continueRequest" and params.get("requestId") == "cross-1"
            for item in params.get("headers", [])
        }
        check(
            "跨源请求收走自定义头且保留浏览器头",
            cross_headers == {"Accept": "*/*", "Authorization": "Bearer test"},
            repr(cross_headers),
        )
        session.fail_continue = True
        handler(cross_event)
        check(
            "CDP 改头失败时失败关闭",
            any(command == "Fetch.failRequest" for command, _params in session.sent),
            repr(session.sent),
        )
        import guard

        saved_allowed = guard.url_allowed
        guard.url_allowed = lambda url, **kwargs: (False, "blocked for test")
        try:
            handler(
                {
                    "requestId": "blocked-1",
                    "request": {"url": "http://127.0.0.1/secret", "headers": {"Accept": "*/*"}},
                }
            )
        finally:
            guard.url_allowed = saved_allowed
        check(
            "CDP 内也执行 SSRF 判定并失败关闭",
            any(
                command == "Fetch.failRequest" and params.get("requestId") == "blocked-1"
                for command, params in session.sent
            ),
            repr(session.sent),
        )
        guard.url_allowed = lambda url, **kwargs: (_ for _ in ()).throw(RuntimeError("guard crashed"))
        try:
            handler(
                {
                    "requestId": "guard-crash",
                    "request": {"url": "https://other.test/file.pdf", "headers": {"Accept": "*/*"}},
                }
            )
        finally:
            guard.url_allowed = saved_allowed
        check(
            "CDP 内 guard 自身失败时也失败关闭",
            any(
                command == "Fetch.failRequest" and params.get("requestId") == "guard-crash"
                for command, params in session.sent
            ),
            repr(session.sent),
        )
    check(
        "会话与页都被收掉",
        state.get("page_closed") is True and last_session is not None and last_session.closed,
        repr(state),
    )

    class _SessionBoom:
        """两次都失败的替身：构造后开页就炸。"""

        def __init__(self, **kwargs: Any) -> None:
            del kwargs
            self.context = self

        def start(self) -> None:
            """起会话。"""

        def close(self) -> None:
            """关会话。"""

        def new_page(self) -> Any:
            """开页失败。"""
            raise RuntimeError("no browser context")

    setattr(fetchers, "StealthyFetcher", _FetcherBoom)  # noqa: B010
    setattr(fetchers, "StealthySession", _SessionBoom)  # noqa: B010
    try:
        error = _expect(
            "DOWNLOAD_FAILED",
            lambda: media._download_via_browser(
                "https://unit.test/file.pdf",
                name="unit.pdf",
                directory=directory,
                limit=1024,
                timeout=3.0,
                headers=None,
            ),
        )
    finally:
        setattr(fetchers, "StealthySession", saved_session)  # noqa: B010
    message = str(error)
    check("两条路都失败时报 DOWNLOAD_FAILED", error is not None, message)
    check(
        "失败文案同时带两条路的原文",
        "Download is starting" in message and "attachment fallback: RuntimeError: no browser context" in message,
        message,
    )


def _run_p9(check: Any) -> None:  # noqa: C901 —— 媒体层与三条浏览器路径的 CDP/失败关闭分支按顺序平铺
    """浏览器 render / capture / session 的 CDP 头拦截与失败关闭。"""
    import adapters
    import media
    import scrapling.fetchers as fetchers
    from adapters import AdapterError, _fake_response

    class _CdpSession:
        """记录 CDP 命令与事件的会话替身。"""

        def __init__(self) -> None:
            self.handlers: dict[str, Any] = {}
            self.sent: list[tuple[str, dict[str, Any]]] = []

        def on(self, event: str, handler: Any) -> None:
            """记下事件处理函数。"""
            self.handlers[event] = handler

        def send(self, command: str, params: dict[str, Any]) -> None:
            """记下命令。"""
            self.sent.append((command, params))

    class _CdpContext:
        """给页提供 CDP 会话；记录新建次数。"""

        def __init__(self) -> None:
            self.session = _CdpSession()
            self.new_calls = 0

        def new_cdp_session(self, page: Any) -> _CdpSession:
            """返回同一个 CDP 会话并记数。"""
            del page
            self.new_calls += 1
            return self.session

    class _CdpPage:
        """带 CDP context 的假页。"""

        def __init__(self) -> None:
            self.context = _CdpContext()
            self.closed = False

        def close(self) -> None:
            """记下失败关闭。"""
            self.closed = True

    class _NoCdpPage:
        """没有 CDP 的假页。"""

        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            """记下失败关闭。"""
            self.closed = True

    def _continued(session: _CdpSession, request_id: str) -> dict[str, str]:
        """取某次 continueRequest 的头表。"""
        for command, params in session.sent:
            if command == "Fetch.continueRequest" and params.get("requestId") == request_id:
                return {item["name"]: item["value"] for item in params.get("headers", [])}
        return {}

    # 同一页复用：第二次没有自定义头时仍要复用 CDP 会话，并继续剥掉上一次的头名。
    reuse_page = _CdpPage()
    check(
        "媒体层首次安装头拦截",
        media._install_browser_header_guard(reuse_page, "http://a.test/start", {"X-Secret": "one"}) is True,
        "",
    )
    check(
        "媒体层复用页时更新头状态",
        media._install_browser_header_guard(reuse_page, "http://b.test/target", None) is True,
        "",
    )
    check("媒体层复用页不重复新建 CDP 会话", reuse_page.context.new_calls == 1, repr(reuse_page.context.new_calls))
    check(
        "媒体层复用页每次都重新启用 Fetch",
        sum(1 for command, _params in reuse_page.context.session.sent if command == "Fetch.enable") == 2,
        repr(reuse_page.context.session.sent),
    )
    handler = reuse_page.context.session.handlers.get("Fetch.requestPaused")
    check("媒体层复用页仍只有一个 handler", callable(handler), repr(handler))
    if callable(handler):
        handler(
            {
                "requestId": "reuse-cross",
                "request": {"url": "http://b.test/target", "headers": {"Accept": "*/*", "X-Secret": "one"}},
            }
        )
        headers = _continued(reuse_page.context.session, "reuse-cross")
        check("媒体层复用页剥掉上一次的自定义头", headers == {"Accept": "*/*"}, repr(headers))

    class _SlottedPage:
        """不可弱引用的页：覆盖状态登记失败时的退回路径。"""

        __slots__ = ("context",)

        def __init__(self) -> None:
            self.context = _CdpContext()

    slotted = _SlottedPage()
    check(
        "媒体层不可弱引用页仍可安装",
        media._install_browser_header_guard(slotted, "http://a.test/", {"X": "1"}) is True,
        "",
    )
    check("媒体层不可弱引用页不保留状态", media._guard_for_page(slotted) is None, "")

    # _browser_page_setup 的两个失败分支：无 CDP、守卫自身失败；AdapterError 原样保留。
    class _ClosePage:
        """只用于直接调用 page_setup 的假页。"""

        context: Any = None

        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            """记下失败关闭。"""
            self.closed = True

    failures: list[AdapterError] = []
    no_cdp = _ClosePage()
    setup = adapters._browser_page_setup("https://unit.test/", {"X": "1"}, failures, action="render")
    error = _expect("BAD_ARGS", lambda: setup(no_cdp))
    check("浏览器 page_setup 无 CDP 时拒绝自定义头", error is not None and no_cdp.closed, repr(error))
    check("浏览器 page_setup 无 CDP 时记录失败", failures and failures[0] is error, repr(failures))

    saved_setup = adapters.page_setup
    guard_page = _ClosePage()
    guard_page.context = _CdpContext()
    failures = []
    adapters.page_setup = lambda page: (_ for _ in ()).throw(RuntimeError("guard boom"))
    try:
        setup = adapters._browser_page_setup("https://unit.test/", None, failures, action="render")
        error = _expect("FETCH_FAILED", lambda: setup(guard_page))
    finally:
        adapters.page_setup = saved_setup
    check(
        "浏览器 page_setup 守卫失败时关页并报 FETCH_FAILED",
        error is not None and "guard boom" in str(error) and guard_page.closed,
        repr(error),
    )

    adapter_page = _ClosePage()
    adapter_page.context = _CdpContext()
    failures = []
    adapters.page_setup = lambda page: (_ for _ in ()).throw(AdapterError("BAD_ARGS", "adapter boom"))
    try:
        setup = adapters._browser_page_setup("https://unit.test/", None, failures, action="render")
        error = _expect("BAD_ARGS", lambda: setup(adapter_page))
    finally:
        adapters.page_setup = saved_setup
    check("浏览器 page_setup 的 AdapterError 原样保留", error is not None and "adapter boom" in str(error), repr(error))

    class _RenderFetcher:
        """render 的 StealthyFetcher 替身：按 mode 走成功/吞异常/抛错。"""

        mode = "ok"
        page: Any = None

        @classmethod
        def fetch(cls, url: str, **params: Any) -> Any:
            """建页、调 page_setup，再按 mode 交付结果。"""
            page: Any = _NoCdpPage() if cls.mode != "ok" else _CdpPage()
            cls.page = page
            setup = params.get("page_setup")
            if not callable(setup):
                raise TypeError("page_setup must be callable")
            if cls.mode == "swallow":
                with contextlib.suppress(Exception):
                    setup(page)
                return _fake_response("<html><body>swallowed</body></html>", url, 200)
            if cls.mode == "raise":
                with contextlib.suppress(Exception):
                    setup(page)
                raise RuntimeError("navigation failed")
            setup(page)
            return _fake_response("<html><body>rendered</body></html>", url, 200)

    saved_fetcher = fetchers.StealthyFetcher
    saved_render_fetcher = adapters.StealthyFetcher
    saved_setup = adapters.page_setup
    adapters.page_setup = lambda page: None
    fetchers.StealthyFetcher = _RenderFetcher  # type: ignore[misc,assignment]
    adapters.StealthyFetcher = _RenderFetcher  # type: ignore[misc,assignment]
    try:
        _RenderFetcher.mode = "ok"
        rendered = adapters.render(
            {
                "url": "http://a.test/start",
                "extraHeaders": {"X-Secret": "render"},
                "extractionType": "text",
            }
        )
        page = _RenderFetcher.page
        check("render 成功路径仍返回 200", rendered.get("status") == 200, repr(rendered)[:200])
        render_handler = page.context.session.handlers.get("Fetch.requestPaused")
        check("render 装上了 CDP handler", callable(render_handler), repr(render_handler))
        if callable(render_handler):
            render_handler(
                {
                    "requestId": "render-cross",
                    "request": {
                        "url": "http://b.test/target",
                        "headers": {"Accept": "*/*", "X-Secret": "render"},
                    },
                }
            )
            headers = _continued(page.context.session, "render-cross")
            check("render 跨源请求不带自定义头", headers == {"Accept": "*/*"}, repr(headers))

        for mode in ("swallow", "raise"):
            _RenderFetcher.mode = mode
            error = _expect(
                "BAD_ARGS",
                lambda: adapters.render(
                    {
                        "url": "http://a.test/start",
                        "extraHeaders": {"X-Secret": "render"},
                        "extractionType": "text",
                    }
                ),
            )
            check(
                f"render {mode} 时上游吞/抛异常都失败关闭",
                error is not None and _RenderFetcher.page.closed,
                repr(error),
            )
    finally:
        fetchers.StealthyFetcher = saved_fetcher  # type: ignore[misc]
        adapters.StealthyFetcher = saved_render_fetcher  # type: ignore[misc]
        adapters.page_setup = saved_setup
        _RenderFetcher.mode = "ok"

    class _NetworkStub:
        """空网络记录器。"""

        def search(self, **kwargs: Any) -> list[Any]:
            """没有历史。"""
            del kwargs
            return []

        def get(self, request_id: int) -> Any:
            """没有单条记录。"""
            del request_id
            return None

    class _SessionStub:
        """会话替身：fetch 时按 mode 调 page_setup 并交付响应。"""

        def __init__(self, page: Any, mode: str = "ok") -> None:
            self.page = page
            self.mode = mode
            self.network = _NetworkStub()
            self.closed = False
            self.fetch_calls = 0

        def fetch(self, url: str, **params: Any) -> Any:
            """模拟上游：page_setup 异常在 swallow/raise 模式下被吞掉。"""
            self.fetch_calls += 1
            setup = params.get("page_setup")
            if not callable(setup):
                raise TypeError("page_setup must be callable")
            if self.mode == "swallow":
                with contextlib.suppress(Exception):
                    setup(self.page)
                return _fake_response("<html><body>swallowed</body></html>", url, 200)
            if self.mode == "raise":
                with contextlib.suppress(Exception):
                    setup(self.page)
                raise RuntimeError("navigation failed")
            setup(self.page)
            return _fake_response("<html><body>session</body></html>", url, 200)

        def close(self) -> None:
            """记下关闭。"""
            self.closed = True

    def _install_session(stub: _SessionStub) -> None:
        """把替身挂到既有会话注册表。"""
        adapters._SESSIONS["fix"] = _entry("stealth", stub)

    saved_setup = adapters.page_setup
    adapters.page_setup = lambda page: None
    try:
        session_page = _CdpPage()
        session_stub = _SessionStub(session_page)
        _install_session(session_stub)
        first = adapters.session_fetch(
            {
                "sessionId": "fix",
                "url": "http://a.test/start",
                "extraHeaders": {"X-Secret": "session"},
                "extractionType": "text",
            }
        )
        check("session fetch 成功路径返回 200", first.get("status") == 200, repr(first)[:200])
        second = adapters.session_fetch(
            {
                "sessionId": "fix",
                "url": "http://b.test/target",
                "extractionType": "text",
            }
        )
        check("session fetch 第二次成功", second.get("status") == 200, repr(second)[:200])
        check(
            "session fetch 复用同一份 CDP 会话",
            session_page.context.new_calls == 1,
            repr(session_page.context.new_calls),
        )
        session_handler = session_page.context.session.handlers.get("Fetch.requestPaused")
        check("session fetch 装上 CDP handler", callable(session_handler), repr(session_handler))
        if callable(session_handler):
            session_handler(
                {
                    "requestId": "session-cross",
                    "request": {
                        "url": "http://b.test/target",
                        "headers": {"Accept": "*/*", "X-Secret": "session"},
                    },
                }
            )
            headers = _continued(session_page.context.session, "session-cross")
            check("session fetch 第二次不带旧自定义头", headers == {"Accept": "*/*"}, repr(headers))

        for mode in ("swallow", "raise"):
            failed_page = _NoCdpPage()
            _install_session(_SessionStub(failed_page, mode=mode))
            error = _expect(
                "BAD_ARGS",
                lambda: adapters.session_fetch(
                    {
                        "sessionId": "fix",
                        "url": "http://a.test/start",
                        "extraHeaders": {"X-Secret": "session"},
                        "extractionType": "text",
                    }
                ),
            )
            check(
                f"session fetch {mode} 时上游吞/抛异常都失败关闭",
                error is not None and failed_page.closed,
                repr(error),
            )
    finally:
        adapters.page_setup = saved_setup
        adapters._SESSIONS.pop("fix", None)

    class _CaptureSession(_SessionStub):
        """capture 使用的会话替身。"""

        last_page: Any = None

        def __init__(self, **kwargs: Any) -> None:
            del kwargs
            page = _CdpPage()
            type(self).last_page = page
            super().__init__(page)

        def start(self) -> None:
            """起会话。"""

    saved_session = fetchers.StealthySession
    saved_setup = adapters.page_setup
    adapters.page_setup = lambda page: None
    fetchers.StealthySession = _CaptureSession  # type: ignore[misc,assignment]
    try:
        query = adapters._network_read({})
        response, records = adapters._capture_once(
            {"url": "http://a.test/start", "extraHeaders": {"X-Secret": "capture"}},
            url="http://a.test/start",
            query=query,
        )
        check("capture 成功路径返回响应", response.status == 200 and records == [], repr(response))
        capture_page = _CaptureSession.last_page if hasattr(_CaptureSession, "last_page") else None
        check("capture 成功路径建了会话页", capture_page is not None, repr(capture_page))
    finally:
        fetchers.StealthySession = saved_session  # type: ignore[misc]
        adapters.page_setup = saved_setup

    class _CaptureSwallow(_CaptureSession):
        """capture 的吞异常替身。"""

        def __init__(self, **kwargs: Any) -> None:
            del kwargs
            super().__init__()
            self.mode = "swallow"
            self.page = _NoCdpPage()

    class _CaptureRaise(_CaptureSwallow):
        """capture 的抛错替身。"""

        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.mode = "raise"

    for capture_cls in (_CaptureSwallow, _CaptureRaise):
        fetchers.StealthySession = capture_cls  # type: ignore[misc,assignment]
        try:
            error = _expect(
                "BAD_ARGS",
                lambda: adapters._capture_once(
                    {"url": "http://a.test/start", "extraHeaders": {"X-Secret": "capture"}},
                    url="http://a.test/start",
                    query=query,
                ),
            )
            check(
                f"{capture_cls.__name__} 时 capture 失败关闭",
                error is not None,
                repr(error),
            )
        finally:
            fetchers.StealthySession = saved_session  # type: ignore[misc]

    class _CapturePlain(_CaptureSession):
        """capture 的普通异常替身：不触发 setup_failure，验证原异常继续上抛。"""

        def fetch(self, url: str, **params: Any) -> Any:
            """直接抛普通异常。"""
            del url, params
            raise RuntimeError("plain navigation failure")

    fetchers.StealthySession = _CapturePlain  # type: ignore[misc,assignment]
    try:
        plain_error = ""
        try:
            adapters._capture_once(
                {"url": "http://a.test/start", "extraHeaders": {"X-Secret": "capture"}},
                url="http://a.test/start",
                query=query,
            )
        except RuntimeError as error:
            plain_error = str(error)
        check("capture 无 setup_failure 时保留原异常", "plain navigation failure" in plain_error, plain_error)
    finally:
        fetchers.StealthySession = saved_session  # type: ignore[misc]
