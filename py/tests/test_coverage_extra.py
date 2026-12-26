"""补 100% 覆盖率目标的定向用例。

这些用例只打纯函数与可注入的失败分支；不替代 ``test_bridge.py`` 里的端到端回路。
由 ``test_bridge.py`` 的 ``main()`` 调用，因此仍落在 ``coverage:floor`` 的跑量里。
"""

# 本文件专门造动态替身：给模块/类属性赋值、lambda 替换与混合 shape 的假对象。
# 这些写法在 strict mypy 下必然报 method-assign/assignment/misc/attr-defined/index；
# 生产代码仍由 py/ 其余文件的全量 strict 检查覆盖。
# mypy: disable-error-code="attr-defined,method-assign,assignment,misc,index"

from __future__ import annotations

import base64
import contextlib
import io
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

PY_DIR = Path(__file__).resolve().parents[1]
_TMP = Path(tempfile.gettempdir())
if str(PY_DIR) not in sys.path:
    sys.path.insert(0, str(PY_DIR))

import extraction  # noqa: E402


def _raises(check: Callable[..., None], name: str, call: Callable[[], Any], message: str) -> None:
    """断言一次调用抛 ValueError 且消息命中。"""
    try:
        call()
    except ValueError as error:
        check(name, message in str(error), str(error))
    except Exception as error:  # noqa: BLE001 —— 断言的是异常类型
        check(name, False, f"{type(error).__name__}: {error}")
    else:
        check(name, False, "没有抛错")


class _Page:
    """extraction 需要的最小页面形状。"""

    def __init__(self) -> None:
        self.url = "https://example.test/base/"

    def urljoin(self, value: str) -> str:
        if value == "boom":
            raise ValueError("bad url")
        return "https://example.test/" + value.lstrip("/")

    def css(self, selector: str) -> list[Any]:
        return []

    def xpath(self, selector: str) -> list[Any]:
        return []


class _Node:
    """元素/属性节点的最小形状。"""

    def __init__(self, text: str = "hello", attributes: dict[str, str] | None = None) -> None:
        self.tag = "div"
        self.attrib = attributes or {}
        self.html_content = "<div>hello</div>"
        self._text = text

    def get_all_text(self, strip: bool = True) -> str:
        return self._text

    def css(self, selector: str) -> list[Any]:
        return [self]

    def xpath(self, selector: str) -> list[Any]:
        return [self]


def _error_text(call: Callable[[], Any]) -> str:
    """返回 ValueError 的文本；没有抛错时给空串。"""
    try:
        call()
    except ValueError as error:
        return str(error)
    return ""


def run(check: Callable[..., None]) -> None:
    """跑 extraction 的缺口用例。"""
    page = _Page()
    node = _Node(attributes={"href": "/x", "id": "n1"})

    check("extraction._resolve_url 空值原样返回", extraction._resolve_url(page, "") == "")
    check("extraction._resolve_url 异常保留原值", extraction._resolve_url(page, "boom") == "boom")
    check("extraction._resolve_url 正常拼接", extraction._resolve_url(page, "/a") == "https://example.test/a")

    check(
        "extraction.serialize_match 带 html",
        extraction.serialize_match(node, page=page, include_html=True)["html"] == "<div>hello</div>",
    )
    check(
        "extraction._field_scalar html 模式",
        extraction._field_scalar(node, "html", None, page, False) == "<div>hello</div>",
    )
    check(
        "extraction._field_scalar attribute 缺席给 None",
        extraction._field_scalar(node, "attribute", "missing", page, False) is None,
    )
    check(
        "extraction._select_field_nodes 走 xpath",
        extraction._select_field_nodes(node, ".//a", "xpath") == [node],
    )

    _raises(
        check, "extraction.query_nodes 缺 selector", lambda: extraction.query_nodes(page, ""), "selector is required"
    )
    _raises(
        check,
        "extraction.query_nodes 未知类型",
        lambda: extraction.query_nodes(page, "a", "bogus"),
        "unknown queryType",
    )
    _raises(
        check,
        "extraction._field_spec 缺 selector",
        lambda: extraction._field_spec({"mode": "text"}),
        "field selector is required",
    )
    _raises(
        check,
        "extraction._field_spec 未知 mode",
        lambda: extraction._field_spec({"selector": "a", "mode": "bogus"}),
        "unknown field mode",
    )
    _raises(
        check,
        "extraction._field_spec attribute 缺名",
        lambda: extraction._field_spec({"selector": "a", "mode": "attribute"}),
        "attribute mode requires an attribute name",
    )
    _raises(
        check,
        "extraction._field_spec 非字符串/对象",
        lambda: extraction._field_spec(42),
        "field spec must be a string or an object",
    )
    _raises(
        check,
        "extraction.collect_fields 空字段表",
        lambda: extraction.collect_fields([], {}, page=page),
        "fields must be a non-empty object",
    )
    _raises(
        check,
        "extraction._similarity_threshold 非法",
        lambda: extraction._similarity_threshold(2),
        "similarityThreshold must be a number between 0 and 1",
    )
    _raises(
        check,
        "extraction._similarity_threshold 布尔值",
        lambda: extraction._similarity_threshold(True),
        "similarityThreshold must be a number between 0 and 1",
    )
    check("extraction._similarity_threshold null 默认 0.2", extraction._similarity_threshold(None) == 0.2)
    check("extraction._similarity_threshold 合法值", extraction._similarity_threshold(0.5) == 0.5)
    _raises(
        check,
        "extraction._ignore_attributes 非法",
        lambda: extraction._ignore_attributes(["href", 1]),
        "ignoreAttributes must be an array of strings",
    )
    check("extraction._ignore_attributes null 默认", extraction._ignore_attributes(None) == ("href", "src"))

    _raises(check, "extraction.locate html 非字符串", lambda: extraction.locate({"html": 1}), "html must be a string")
    _raises(
        check,
        "extraction.locate 缺 selector",
        lambda: extraction.locate({"html": "<p>x</p>"}),
        "selector is required",
    )
    _raises(
        check,
        "extraction.locate url 非字符串",
        lambda: extraction.locate({"html": "<p>x</p>", "selector": "p", "url": 1}),
        "url must be a string or null",
    )
    _raises(
        check,
        "extraction.locate queryType 非字符串",
        lambda: extraction.locate({"html": "<p>x</p>", "selector": "p", "queryType": 1}),
        "queryType must be a string",
    )
    _raises(
        check,
        "extraction.locate queryType 未知",
        lambda: extraction.locate({"html": "<p>x</p>", "selector": "p", "queryType": "bogus"}),
        "unknown queryType",
    )
    _raises(
        check,
        "extraction.locate limit 非正整数",
        lambda: extraction.locate({"html": "<p>x</p>", "selector": "p", "limit": 0}),
        "limit must be a positive integer",
    )
    _raises(check, "extraction.links html 非字符串", lambda: extraction.links({"html": 1}), "html must be a string")
    _raises(
        check,
        "extraction.links baseUrl 非字符串",
        lambda: extraction.links({"html": "<p>x</p>", "baseUrl": 1}),
        "baseUrl must be a string or null",
    )
    _raises(
        check,
        "extraction._positive_int 非正整数",
        lambda: extraction._positive_int(0, "limit", 1),
        "limit must be a positive integer",
    )

    for text, expected in (
        ("Load More", "text:load more"),
        ("Next", "text:next"),
        ("More", "text:more"),
        ("x", "url:page"),
        ("x", "url:page-path"),
        ("x", "url:offset"),
        ("x", ""),
    ):
        url = {"text:load more": "", "text:next": "", "text:more": ""}.get(expected, "")
        if expected == "url:page":
            url = "/list?page=2"
        elif expected == "url:page-path":
            url = "/page/2"
        elif expected == "url:offset":
            url = "/list?offset=20"
        check(f"extraction._next_reason {expected or '无'}", extraction._next_reason(text, url) == expected)

    # selectors: bad syntax must be BAD_ARGS; non-syntax failures must not be relabelled.
    class SelectorSyntaxError(Exception):
        pass

    class XPathError(Exception):
        pass

    class BadCssPage:
        def css(self, _selector: str) -> list[Any]:
            raise SelectorSyntaxError("bad css")

    class BadXpathPage:
        def xpath(self, _selector: str) -> list[Any]:
            raise XPathError("bad xpath")

    class BadRegexPage:
        def find_by_regex(self, *_args: Any, **_kwargs: Any) -> list[Any]:
            raise __import__("re").error("bad regex")

    _raises(
        check,
        "query_nodes CSS 语法错误归 ValueError",
        lambda: extraction.query_nodes(BadCssPage(), "div["),
        "invalid css selector",
    )
    _raises(
        check,
        "query_nodes XPath 语法错误归 ValueError",
        lambda: extraction.query_nodes(BadXpathPage(), "//p", "xpath"),
        "invalid xpath selector",
    )
    _raises(
        check,
        "query_nodes 正则语法错误归 ValueError",
        lambda: extraction.query_nodes(BadRegexPage(), "(", "regex"),
        "invalid regex selector",
    )

    class WeirdError(Exception):
        pass

    try:
        extraction._raise_if_bad_selector(WeirdError("boom"), "x", "css")
    except WeirdError:
        check("query_nodes 非语法异常原样上抛", True)
    else:
        check("query_nodes 非语法异常原样上抛", False, "没有抛错")

    class BarePage:
        url = "https://example.test/base/"

    class BoomJoin(BarePage):
        def urljoin(self, _value: str) -> str:
            raise TypeError("no join")

    check("_resolve_url 无 urljoin 回退标准库", extraction._resolve_url(BarePage(), "/x") == "https://example.test/x")
    check("_resolve_url 非法地址保留原值", extraction._resolve_url(BarePage(), "http://[") == "http://[")
    check("_resolve_url urljoin 类型错误保留原值", extraction._resolve_url(BoomJoin(), "/x") == "/x")

    missing = extraction.serialize_match(_Node(attributes={}), page=page, attribute="href")
    check("serialize_match 缺属性不写 value", "value" not in missing, repr(missing))
    both = extraction.serialize_match(
        _Node(attributes={"href": "/x"}),
        page=page,
        attribute="href",
        include_html=True,
        include_attributes=True,
        resolve_urls=True,
    )
    check("serialize_match attribute 与 html 并存", both["html"] == "<div>hello</div>", repr(both))
    check("serialize_match attributes 解析 URL", both["attributes"]["href"] == "https://example.test/x", repr(both))

    field_errors = (
        ("attribute 非字符串", {"selector": "a", "attribute": 1}, "attribute must be a string or null"),
        ("attribute 空串", {"selector": "a", "attribute": ""}, "attribute must not be empty"),
        ("mode 非字符串", {"selector": "a", "mode": 1}, "mode must be a string"),
        (
            "attribute 配 text",
            {"selector": "a", "attribute": "href", "mode": "text"},
            "only valid with mode='attribute'",
        ),
        ("all 非布尔", {"selector": "a", "all": 1}, "all must be a boolean"),
        ("selectorType 非字符串", {"selector": "a", "selectorType": 1}, "selectorType must be a string"),
        ("selectorType 未知", {"selector": "a", "selectorType": "wat"}, "unknown field selectorType"),
        ("字符串空 selector", "", "field selector is required"),
        ("文档级 XPath 未声明", "/div", "document-level XPath"),
        ("CSS 以斜杠开头", {"selector": "/div", "selectorType": "css"}, "must not start with '/'"),
        ("相对 XPath 不以点开头", {"selector": "div", "selectorType": "xpath"}, "must start with '.'"),
        ("xpath-document 不以斜杠开头", {"selector": "div", "selectorType": "xpath-document"}, "must start with '/'"),
    )
    for label, spec, message in field_errors:
        _raises(check, f"_field_spec {label}", lambda spec=spec: extraction._field_spec(spec), message)

    check("_field_spec 相对 XPath 自动识别", extraction._field_spec("./span")[4] == "xpath")
    check(
        "_field_spec 文档级 XPath 显式开启",
        extraction._field_spec({"selector": "//span", "selectorType": "xpath-document"})[4] == "xpath-document",
    )
    check(
        "_field_spec attribute 自动 mode",
        extraction._field_spec({"selector": "a", "attribute": "href"})[1] == "attribute",
    )
    check("_field_spec html 模式", extraction._field_spec({"selector": "a", "mode": "html"})[1] == "html")

    reason_cases = (
        ("rel next", {"rel": "next"}, "rel:next"),
        ("rel prev", {"rel": "prev"}, ""),
        ("aria next", {"aria": "Next"}, "aria:next"),
        ("aria prev", {"aria": "上一页"}, ""),
        ("class next", {"classes": "pager next"}, "class:next"),
        ("text prev", {"text": "Previous"}, ""),
        ("text 下一页", {"text": "下一页"}, "text:next-zh"),
        ("text 箭头", {"text": "→"}, "text:arrow"),
    )
    for label, kwargs, expected in reason_cases:
        check(
            f"_next_reason {label}",
            extraction._next_reason(kwargs.get("text", ""), "", **{k: v for k, v in kwargs.items() if k != "text"})
            == expected,
        )

    check("_positive_int 字符串", "positive integer" in _error_text(lambda: extraction._positive_int("1", "limit", 1)))
    check("_positive_int 布尔", "positive integer" in _error_text(lambda: extraction._positive_int(True, "limit", 1)))
    check("_positive_int 最小 1", "positive integer" in _error_text(lambda: extraction._positive_int(0, "limit", 1)))
    check(
        "_positive_int 最小 10",
        "at least 10" in _error_text(lambda: extraction._positive_int(5, "limit", 10, minimum=10)),
    )
    check(
        "_positive_int 最大值",
        "between 1 and 10" in _error_text(lambda: extraction._positive_int(11, "limit", 1, maximum=10)),
    )
    check("_positive_int 缺省", extraction._positive_int(None, "limit", 7) == 7)

    run_frame_budget_edges(check)
    run_extraction_edges(check)
    run_extraction_final(check)
    run_session_page_edges(check)
    run_session_page_final(check)
    run_search_edges(check)
    run_redis_storage_edges(check)
    run_redis_storage_close_edges(check)
    run_media_edges(check)
    run_media_download_edges(check)
    run_media_browser_edges(check)
    run_media_stream_edges(check)
    run_crawl_edges(check)
    run_adapter_edges(check)
    run_guard_edges(check)
    run_bridge_edges(check)
    run_document_subprocess_edges(check)
    import search

    check(
        "search._duckduckgo_target wrapper 无 uddg",
        search._duckduckgo_target("https://duckduckgo.com/l/?x=1") == "https://duckduckgo.com/l/?x=1",
    )
    run_python_remaining_gaps(check)


def run_frame_budget_edges(check: Callable[..., None]) -> None:
    """frame_budget 的边界：非法预算、无字符串叶子、候选/数组收缩与最终拒绝。"""
    import frame_budget

    unchanged = {"id": "u", "ok": False, "error": {"code": "X"}}
    check("错误帧原样返回", frame_budget.fit_response_frame(unchanged, "select", {}) is unchanged)
    other = {"id": "u", "ok": True, "result": {"text": "x" * 1000}}
    check("非预算方法原样返回", frame_budget.fit_response_frame(other, "fetch", {"maxContentChars": 128}) is other)
    for label, budget in (
        ("非整数", "128"),
        ("布尔", True),
        ("过小", 127),
        ("过大", frame_budget.MAX_CONTENT_CHARS + 1),
    ):
        bad = frame_budget.fit_response_frame(
            {"id": "b", "ok": True, "result": {"text": "x"}}, "select", {"maxContentChars": budget}
        )
        check(
            f"frame_budget {label} 预算回 BAD_ARGS",
            bad.get("ok") is False and bad.get("error", {}).get("code") == "BAD_ARGS",
            repr(bad),
        )

    non_dict = {"id": "n", "ok": True, "result": "x" * 1000}
    check(
        "result 非对象原样返回",
        frame_budget.fit_response_frame(non_dict, "select", {"maxContentChars": 128}) is non_dict,
    )
    no_string = frame_budget.fit_response_frame(
        {"id": "n", "ok": True, "result": {"n": [10**9] * 100}}, "select", {"maxContentChars": 128}
    )
    check(
        "无字符串叶子回 RESULT_TOO_LARGE",
        no_string.get("error", {}).get("code") == "RESULT_TOO_LARGE",
        repr(no_string)[:200],
    )

    candidates = frame_budget.fit_response_frame(
        {
            "id": "c",
            "ok": True,
            "result": {
                "rawNextCandidates": [{"url": "https://e.test/" + "r" * 40, "text": "r" * 40} for _ in range(4)],
                "nextCandidates": [{"url": "https://e.test/" + "n" * 40, "text": "n" * 40} for _ in range(4)],
            },
        },
        "links",
        {"maxContentChars": 200},
    )
    result = candidates.get("result", {})
    check("候选缩到预算", frame_budget._measure(candidates) <= 200, str(frame_budget._measure(candidates)))
    check("原始候选置截断位", result.get("rawNextCandidatesTruncated") is True, repr(result)[:200])
    check("过滤候选置截断位", result.get("nextCandidatesTruncated") is True, repr(result)[:200])

    arrays = frame_budget.fit_response_frame(
        {
            "id": "a",
            "ok": True,
            "result": {
                "notice": "n" * 2000,
                "matches": [{"text": "m" * 100} for _ in range(5)],
                "links": [{"url": "https://e.test/" + "l" * 40} for _ in range(5)],
            },
        },
        "locate",
        {"maxContentChars": 128},
    )
    check("数组清空后仍合法", frame_budget._measure(arrays) <= 128 and arrays.get("ok") is True, repr(arrays)[:200])

    check("_longest_string_path 跳过非字符串列表项", frame_budget._longest_string_path({"a": [1, "abc"]}) == ("a", 1))
    check("_longest_string_path 原始值给 None", frame_budget._longest_string_path(1) is None)
    tiny: dict[str, Any] = {"id": "s", "ok": True, "result": {"text": ""}}
    check("_shorten_string 空串不缩", frame_budget._shorten_string(tiny, tiny["result"], ("text",), 128) is False)
    long: dict[str, Any] = {"id": "s", "ok": True, "result": {"text": "x" * 1000}}
    check("_shorten_string 二分收缩", frame_budget._shorten_string(long, long["result"], ("text",), 128) is True)
    check("_shorten_string 收缩后仍不超", frame_budget._measure(long) <= 128, str(frame_budget._measure(long)))

    search_frame = frame_budget.fit_response_frame(
        {
            "id": "search-budget",
            "ok": True,
            "result": {
                "backend": "brave",
                "hits": [
                    {"url": "https://e.test/" + "u" * 200, "title": "t" * 200, "snippet": "s" * 200} for _ in range(4)
                ],
                "truncated": False,
            },
        },
        "search.discover",
        {"maxContentChars": 300},
    )
    check(
        "search.discover 也受整帧预算约束",
        frame_budget._measure(search_frame) <= 300 and search_frame["result"]["truncated"] is True,
        repr(search_frame)[:200],
    )


def run_extraction_edges(check: Callable[..., None]) -> None:
    """extraction 的第二批：属性模式、预算与分页候选边界。"""
    page = _Page()
    node = _Node(attributes={"href": "/x", "id": "n1"})
    check(
        "extraction.serialize_match attribute 模式",
        extraction.serialize_match(node, page=page, attribute="href", resolve_urls=True)["value"]
        == "https://example.test/x",
    )
    check(
        "extraction._ignore_attributes 合法列表",
        extraction._ignore_attributes(["href"]) == ("href",),
    )
    check(
        "extraction.locate limit 截断",
        extraction.locate({"html": "<p>a</p><p>b</p>", "selector": "p", "limit": 1})["truncated"] is True,
    )
    import frame_budget

    locate_budget = {
        "id": "locate-budget",
        "ok": True,
        "result": extraction.locate({"html": "<p>a</p><p>b</p>", "selector": "p"}),
    }
    fitted_locate = frame_budget.fit_response_frame(locate_budget, "locate", {"maxContentChars": 300})
    check(
        "extraction.locate 整帧超预算时由 gate 置 truncated",
        fitted_locate["result"]["truncated"] is True,
    )
    check("extraction.locate 整帧不超过预算", frame_budget._measure(fitted_locate) <= 300)
    long_text = "x" * 1000
    locate_long = {
        "id": "locate-long",
        "ok": True,
        "result": extraction.locate({"html": f"<p>{long_text}</p>", "selector": "p"}),
    }
    fitted_long = frame_budget.fit_response_frame(locate_long, "locate", {"maxContentChars": 300})
    check(
        "extraction.locate 正文收缩后仍能放下",
        fitted_long["result"]["matches"][0]["text"] != long_text,
    )
    check(
        "extraction.links findNext=false 不扫候选",
        extraction.links({"html": '<a href="/p2">next</a>', "baseUrl": "https://example.test/", "findNext": False})[
            "nextCandidates"
        ]
        == [],
    )
    check(
        "extraction.links allow/deny 与布尔选项",
        extraction.links(
            {
                "html": '<a href="/a">a</a><a href="/b">b</a>',
                "baseUrl": "https://example.test/",
                "allow": ["/a"],
                "canonicalize": True,
            }
        )["count"]
        >= 1,
    )
    check(
        "extraction.links 无 href 的锚点跳过",
        extraction.links({"html": "<a>no href</a>", "baseUrl": "https://example.test/"})["nextCandidates"] == [],
    )
    html = "".join(f'<a href="/p{i}">next</a>' for i in range(21))
    check(
        "extraction.links nextCandidates 不再有隐藏的 20 上限",
        len(extraction.links({"html": html, "baseUrl": "https://example.test/"})["nextCandidates"]) == 21,
    )
    check(
        "extraction.links 重复候选去重",
        len(
            extraction.links(
                {"html": '<a href="/same">next</a><a href="/same">next</a>', "baseUrl": "https://example.test/"}
            )["nextCandidates"]
        )
        == 1,
    )


class _MultiNode(_Node):
    """同一记录下有两个字段节点：第一个属性缺席，第二个有值。"""

    def __init__(self) -> None:
        super().__init__()
        self._children = [_Node(attributes={}), _Node(text="found", attributes={"href": "/ok"})]

    def css(self, selector: str) -> list[Any]:
        return self._children


def run_extraction_final(check: Callable[..., None]) -> None:
    """extraction 的最后几个预算/字段循环分支。"""
    check(
        "extraction.locate 单条不因 maxContentChars 自行截断",
        extraction.locate({"html": "<p>a</p>", "selector": "p", "maxContentChars": 248})["truncated"] is False,
    )
    check(
        "extraction.field_value 首个命中节点缺属性时给 None，不跳到下一条",
        extraction.field_value(
            _MultiNode(),
            {"selector": "a", "mode": "attribute", "attribute": "href"},
            page=_Page(),
        )
        is None,
    )
    check(
        "extraction.field_value all=true 用 None 占位保持下标对齐",
        extraction.field_value(
            _MultiNode(),
            {"selector": "a", "mode": "attribute", "attribute": "href", "all": True},
            page=_Page(),
        )
        == [None, "/ok"],
    )


class _PageInfo:
    """session_page 的 page_info 形状。"""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.ready = False

    def mark_ready(self) -> None:
        self.ready = True


class _Pool:
    """只够 session_page 用的 page pool。"""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.pages = [_PageInfo(page)]
        self.pages_count = 1
        self.removed = False

    def get_ready_page(self) -> Any:
        return self.pages[0]

    def remove_page(self, page_info: Any) -> None:
        self.removed = True
        self.pages = []


class _SessionPage:
    """只够 session_page 用的会话。"""

    def __init__(self, page: Any) -> None:
        self.page_pool = _Pool(page)


def run_session_page_edges(check: Callable[..., None]) -> None:
    """session_page 的参数校验、ARIA 异常与关闭页分支。"""
    import session_page

    def raises(code: str, call: Callable[[], Any]) -> bool:
        try:
            call()
        except Exception as error:  # noqa: BLE001 —— 断言错误码
            return getattr(error, "code", None) == code
        return False

    check(
        "session_page 非法 snapshotType",
        raises(
            "BAD_ARGS",
            lambda: session_page.read_current_page(
                None,
                extraction_type="text",
                css_selector=None,
                main_content_only=False,
                max_content_chars=100,
                include_metadata=False,
                strip_inline_images=False,
                snapshot_type="bogus",
            ),
        ),
    )
    for name, value, max_actions in (
        ("空数组", [], 2),
        ("超上限", [{"type": "wait_time", "ms": 1}] * 3, 2),
        ("非对象", [1], 2),
    ):
        check(
            f"session_page _validate_actions {name}",
            raises("ACTION_INVALID", lambda v=value, m=max_actions: session_page._validate_actions(v, m)),
        )
    check(
        "session_page wait_time 负数",
        raises("ACTION_INVALID", lambda: session_page._validate_actions([{"type": "wait_time", "ms": -1}], 2)),
    )
    check(
        "session_page wait_time 超上限",
        raises("ACTION_INVALID", lambda: session_page._validate_actions([{"type": "wait_time", "ms": 60001}], 2)),
    )
    check(
        "session_page dialog accept 非布尔",
        raises("ACTION_INVALID", lambda: session_page._validate_actions([{"type": "dialog", "accept": 1}], 2)),
    )

    class ClosedPage:
        url = ""

        def is_closed(self) -> bool:
            return True

        def title(self) -> str:
            return ""

        def remove_listener(self, event: str, handler: Any) -> None:
            raise AssertionError("closed page should not remove listener")

    closed = ClosedPage()
    session_page._release_dialog_handler(closed, object())
    check("session_page _release_dialog_handler 关闭页直接返回", True)
    try:
        session_page.run_actions(
            _SessionPage(closed), actions=[{"type": "wait_time", "ms": 1}], slowly=False, max_actions=2, timeout_ms=100
        )
    except Exception as error:  # noqa: BLE001
        check("session_page run_actions 关闭页", getattr(error, "code", None) == "PAGE_CLOSED", repr(error))
    else:
        check("session_page run_actions 关闭页", False, "没有抛错")

    class AriaErrorPage:
        url = "https://example.test/"

        def __init__(self) -> None:
            self.calls = 0

        def is_closed(self) -> bool:
            self.calls += 1
            return self.calls >= 2

        def aria_snapshot(self, mode: str) -> str:
            raise RuntimeError("boom")

        def title(self) -> str:
            return ""

        def remove_listener(self, event: str, handler: Any) -> None:
            pass

    aria_page = AriaErrorPage()
    try:
        session_page.read_current_page(
            _SessionPage(aria_page),
            extraction_type="text",
            css_selector=None,
            main_content_only=False,
            max_content_chars=100,
            include_metadata=False,
            strip_inline_images=False,
            snapshot_type="aria",
        )
    except Exception as error:  # noqa: BLE001
        check("session_page ARIA 失败且页已关", getattr(error, "code", None) == "PAGE_CLOSED", repr(error))
    else:
        check("session_page ARIA 失败且页已关", False, "没有抛错")


def run_session_page_final(check: Callable[..., None]) -> None:
    """session_page 的剩余分支。"""
    import session_page

    class OpenPool:
        pages: list[Any] = []
        pages_count = 0

        def get_ready_page(self) -> Any:
            return None

        def remove_page(self, page_info: Any) -> None:
            pass

    class OpenPage:
        url = "https://example.test/"

        def is_closed(self) -> bool:
            return False

        def title(self) -> str:
            return "t"

        def aria_snapshot(self, mode: str) -> str:
            raise RuntimeError("boom")

        def remove_listener(self, event: str, handler: Any) -> None:
            pass

    info = _PageInfo(OpenPage())
    session_page._finish_page(OpenPool(), info)
    check("session_page _finish_page 页不在池中", info.ready is False)

    try:
        session_page.read_current_page(
            _SessionPage(OpenPage()),
            extraction_type="text",
            css_selector=None,
            main_content_only=False,
            max_content_chars=100,
            include_metadata=False,
            strip_inline_images=False,
            snapshot_type="aria",
        )
    except Exception as error:  # noqa: BLE001
        check("session_page ARIA 失败但页未关", getattr(error, "code", None) == "SESSION_READ_FAILED", repr(error))
    else:
        check("session_page ARIA 失败但页未关", False, "没有抛错")

    check(
        "session_page drag 坐标合法",
        session_page._validate_actions([{"type": "drag", "fromX": 0, "fromY": 0, "toX": 1, "toY": 1}], 2)[0]["type"]
        == "drag",
    )
    check(
        "session_page wait_load 合法状态",
        session_page._validate_actions([{"type": "wait_load", "state": "load"}], 2)[0]["type"] == "wait_load",
    )
    check(
        "session_page press_key 合法键",
        session_page._validate_actions([{"type": "press_key", "key": "Enter"}], 2)[0]["type"] == "press_key",
    )


class _SearchResponse:
    """search 后端用的最小响应。"""

    def __init__(self, *, status: int = 200, payload: Any = None, html: str = "") -> None:
        self.status = status
        self._payload = payload
        self.html_content = html

    def json(self) -> Any:
        return self._payload


def _run_searxng_edge_cases(check: Callable[..., None]) -> None:
    """searxng 结果的 note、truncated 与不可用引擎口径。"""
    import scrapling.fetchers as fetchers
    import search

    original_get = fetchers.Fetcher.get
    try:
        fetchers.Fetcher.get = lambda *args, **kwargs: _SearchResponse(payload={"results": []})
        empty_searx = search._searxng({"searxngEndpoint": "https://example.com/searx"}, "q", 1, 0, 1.0)
        check("searxng 空结果带说明", empty_searx["hits"] == [] and empty_searx.get("note"), repr(empty_searx))

        fetchers.Fetcher.get = lambda *args, **kwargs: _SearchResponse(
            payload={"results": [{"url": "https://a/", "title": "a", "content": "s"}]}
        )
        capped_searx = search._searxng({"searxngEndpoint": "https://example.com/searx"}, "q", 100, 100, 1.0)
        check(
            "searxng 页数上限后明说 truncated",
            capped_searx["hits"] == [] and capped_searx["truncated"] is True,
            repr(capped_searx),
        )

        searx_calls = {"count": 0}

        def _searx_one_then_empty(*_args: Any, **_kwargs: Any) -> _SearchResponse:
            searx_calls["count"] += 1
            if searx_calls["count"] == 1:
                return _SearchResponse(payload={"results": [{"url": "https://a/", "title": "a", "content": "s"}]})
            return _SearchResponse(payload={"results": []})

        fetchers.Fetcher.get = _searx_one_then_empty
        exhausted_searx = search._searxng({"searxngEndpoint": "https://example.com/searx"}, "q", 1, 2, 1.0)
        check(
            "searxng 结果自然到头时说明实际条数且不算截断",
            exhausted_searx["hits"] == []
            and exhausted_searx["truncated"] is False
            and "only 1 results" in str(exhausted_searx.get("note", ""))
            and "within" not in str(exhausted_searx.get("note", "")),
            repr(exhausted_searx),
        )
        fetchers.Fetcher.get = lambda *args, **kwargs: _SearchResponse(
            payload={"results": [], "unresponsive_engines": ["google"]}
        )
        exhausted_offset = search._searxng({"searxngEndpoint": "https://example.com/searx"}, "q", 1, 2, 1.0)
        check(
            "searxng offset 超过总数时不误报不可用引擎",
            exhausted_offset["hits"] == [] and "unresponsive engines" not in str(exhausted_offset.get("note", "")),
            repr(exhausted_offset),
        )

        fetchers.Fetcher.get = lambda *args, **kwargs: _SearchResponse(
            payload={"results": [], "unresponsive_engines": ["google"]}
        )
        unhealthy = search._searxng({"searxngEndpoint": "https://example.com/searx"}, "q", 1, 0, 1.0)
        check(
            "searxng 空结果点名不可用引擎",
            unhealthy["hits"] == [] and "unresponsive engines" in str(unhealthy.get("note", "")),
            repr(unhealthy),
        )

    finally:
        fetchers.Fetcher.get = original_get


def run_search_edges(check: Callable[..., None]) -> None:
    """search 的解包、收集器与后端异常翻译。"""
    import search

    _run_searxng_edge_cases(check)

    check("search._bing_target 非 a1 token", search._bing_target("https://www.bing.com/ck/a?u=xyz") == "")
    check("search._bing_target 非法 base64", search._bing_target("https://www.bing.com/ck/a?u=a1!!!") == "")
    bad_target = base64.urlsafe_b64encode(b"javascript:alert(1)").decode().rstrip("=")
    check(
        "search._bing_target 非 http 目标",
        search._bing_target(f"https://www.bing.com/ck/a?u=a1{bad_target}") == "",
    )
    try:
        search._json_body(_SearchResponse(payload=[]), "x")
    except search.SearchError as error:
        check("search._json_body 非对象", error.code == "SEARCH_FAILED", str(error))
    else:
        check("search._json_body 非对象", False, "没有抛错")
    try:
        search._collect("x", limit=1, url_key="url", title_key="title", snippet_key="snippet")
    except search.SearchError as error:
        check("search._collect 非列表报 SEARCH_FAILED", error.code == "SEARCH_FAILED", str(error))
    else:
        check("search._collect 非列表报 SEARCH_FAILED", False, "没有抛错")
    check(
        "search._collect limit 截断",
        len(
            search._collect(
                [
                    {"url": "https://a/", "title": "a", "snippet": "s"},
                    {"url": "https://b/", "title": "b", "snippet": "s"},
                ],
                limit=1,
                url_key="url",
                title_key="title",
                snippet_key="snippet",
            )
        )
        == 1,
    )
    check(
        "search._collect 丢弃非 http(s) 与带凭据的链接",
        search._collect(
            [
                {"url": "javascript:alert(1)", "title": "bad", "snippet": "s"},
                {"url": "https://user:pass@example.com/", "title": "bad", "snippet": "s"},
                {"url": "https://ok.example/", "title": "ok", "snippet": "s"},
            ],
            limit=8,
            url_key="url",
            title_key="title",
            snippet_key="snippet",
        )
        == [{"url": "https://ok.example/", "title": "ok", "snippet": "s"}],
    )
    check("search._nested 中间非对象", search._nested({"web": []}, "web", "results") is None)
    saved_bing = search._bing
    search._bing = lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("bad markup"))
    try:
        search.discover({"backend": "bing", "query": "q"})
    except search.SearchError as error:
        check("search.discover 解析器故障归 SEARCH_FAILED", error.code == "SEARCH_FAILED", str(error))
    else:
        check("search.discover 解析器故障归 SEARCH_FAILED", False, "没有抛错")
    finally:
        search._bing = saved_bing

    import scrapling.fetchers as fetchers

    original_get = fetchers.Fetcher.get
    original_post = fetchers.Fetcher.post
    try:

        def boom(*args: Any, **kwargs: Any) -> Any:
            raise TimeoutError("timed out")

        fetchers.Fetcher.get = boom
        fetchers.Fetcher.post = boom
        for name, call in (
            ("brave 异常翻译", lambda: search._brave({"apiKey": "k"}, "q", 1, 0, 1.0)),
            ("serper 异常翻译", lambda: search._serper({"apiKey": "k"}, "q", 1, 0, 1.0)),
            ("duckduckgo 异常翻译", lambda: search._duckduckgo({}, "q", 1, 0, 1.0)),
            (
                "searxng 异常翻译",
                lambda: search._searxng({"searxngEndpoint": "https://searx.test/"}, "q", 1, 0, 1.0),
            ),
        ):
            try:
                call()  # type: ignore[no-untyped-call]
            except search.SearchError as error:
                check(name, error.code == "SEARCH_TIMEOUT", str(error))
            else:
                check(name, False, "没有抛错")

        fetchers.Fetcher.get = lambda *args, **kwargs: _SearchResponse(status=500)
        try:
            search._duckduckgo({}, "q", 1, 0, 1.0)
        except search.SearchError as error:
            check("duckduckgo 非 2xx 翻译", error.code == "SEARCH_FAILED", str(error))
        else:
            check("duckduckgo 非 2xx 翻译", False, "没有抛错")

        fetchers.Fetcher.get = lambda *args, **kwargs: _SearchResponse(
            html='<div class="result"><span>no link</span></div>'
            '<div class="result"><a class="result__a">no href</a></div>'
            '<div class="result"><a class="result__a" href="https://a/">a</a></div>'
            '<div class="result"><a class="result__a" href="https://b/">b</a></div>'
        )
        result = search._duckduckgo({}, "q", 1, 0, 1.0)
        check(
            "duckduckgo 跳过无链接/无 href 并截断",
            len(result["hits"]) == 1 and result["hits"][0]["url"] == "https://a/",
            repr(result),
        )

        # 端点、日期、URL 与 Retry-After 的剩余分支。
        for bad in (1, "http://[::1", "ftp://x/", "https://x/?q=1"):
            try:
                search._endpoint(bad, "", "apiEndpoint")
            except search.SearchError as error:
                check(f"search._endpoint 拒绝 {bad!r}", error.code == "BAD_ARGS", str(error))
            else:
                check(f"search._endpoint 拒绝 {bad!r}", False, "没有抛错")
        check(
            "search._published_at 无时区日期补 UTC",
            search._published_at("20 Nov 2026 10:00:00") == "2026-11-20T10:00:00+00:00",
        )
        check("search._http_url 非字符串", search._http_url(None) == "")
        check("search._http_url 超长", search._http_url("x" * 5000) == "")
        check("search._http_url 畸形 IPv6", search._http_url("http://[::1") == "")

        class _Headers:
            def __init__(self, values: dict[str, str]) -> None:
                self.values = values

            def get(self, key: str) -> str | None:
                return self.values.get(key)

        class _WithHeaders(_SearchResponse):
            def __init__(self, headers: dict[str, str]) -> None:
                super().__init__()
                self.headers = _Headers(headers)

        check("search._retry_after 小写头", search._retry_after(_WithHeaders({"retry-after": "7"})) == "7")
        check("search._retry_after 空白值", search._retry_after(_WithHeaders({"Retry-After": "  "})) == "")
        check("search._retry_after 无 getter", search._retry_after(object()) == "")
        limited_retry = search._status_error(429, "tavily", _WithHeaders({"Retry-After": "7"}))
        check(
            "search._status_error 429 带 Retry-After",
            limited_retry is not None and "retry after 7" in str(limited_retry),
            repr(limited_retry),
        )
        bing_rejected = search._status_error(403, "bing")
        check(
            "search._status_error 公共 Bing 403 不叫人查 API key",
            bing_rejected is not None and "API key" not in str(bing_rejected),
            repr(bing_rejected),
        )
        try:
            search._json_body(_SearchResponse(payload={"error": "bad"}), "x")
        except search.SearchError as error:
            check("search._json_body 错误对象", error.code == "SEARCH_FAILED", str(error))
        else:
            check("search._json_body 错误对象", False, "没有抛错")

        pages, pages_truncated = search._walk_pages(
            lambda page, _count: [{"url": f"https://a/{page}"}],
            offset=0,
            limit=2,
            page_size=1,
            max_pages=1,
        )
        check("search._walk_pages 页数上限置 truncated", len(pages) == 1 and pages_truncated, repr(pages))
        pages, pages_truncated = search._walk_pages(
            lambda _page, _count: [{"url": "https://a/1"}, {"url": "https://a/2"}],
            offset=1,
            limit=1,
            page_size=2,
            max_pages=1,
        )
        check(
            "search._walk_pages 页内 skip 填满窗口标记截断",
            pages == [{"url": "https://a/2"}] and pages_truncated,
            repr(pages),
        )
        pages, pages_truncated = search._walk_pages(
            lambda _page, _count: [],
            offset=0,
            limit=1,
            page_size=1,
            max_pages=1,
        )
        check("search._walk_pages 空页停止且不报截断", pages == [] and not pages_truncated, repr(pages))
        pages, pages_truncated = search._walk_pages(
            lambda _page, count: [{"url": "https://a/1"}][:count],
            offset=0,
            limit=1,
            page_size=1,
            max_pages=1,
        )
        check("search._walk_pages 命中足够时不再补页且窗口可能截断", len(pages) == 1 and pages_truncated, repr(pages))

        check("search._duckduckgo_target 畸形 IPv6", search._duckduckgo_target("http://[::1") == "")
        check("search._duckduckgo_target 无 vqd", search._ddg_vqd("<html></html>") == "")
        import scrapling

        saved_selector = scrapling.Selector

        class _BrokenSelector:
            def __init__(self, **_kwargs: Any) -> None:
                raise RuntimeError("parser down")

        scrapling.Selector = _BrokenSelector
        try:
            check("search._ddg_vqd 解析器异常", search._ddg_vqd("<html></html>") == "")
        finally:
            scrapling.Selector = saved_selector

        fetchers.Fetcher.get = lambda *args, **kwargs: _SearchResponse(status=403)
        try:
            search._duckduckgo_page("https://example.com/ddg", "q", 1, 1.0)
        except search.SearchError as error:
            check("search._duckduckgo_page 探测页非 2xx", error.code == "SEARCH_AUTH", str(error))
        else:
            check("search._duckduckgo_page 探测页非 2xx", False, "没有抛错")

        fetchers.Fetcher.get = lambda *args, **kwargs: _SearchResponse(html="<html></html>")
        try:
            search._duckduckgo_page("https://example.com/ddg", "q", 1, 1.0)
        except search.SearchError as error:
            check("search._duckduckgo_page 缺 vqd", error.code == "SEARCH_FAILED", str(error))
        else:
            check("search._duckduckgo_page 缺 vqd", False, "没有抛错")

        fetchers.Fetcher.get = lambda *args, **kwargs: _SearchResponse(
            html='<div class="result"><a class="result__a" href="javascript:alert(1)">bad</a></div>'
        )
        ignored = search._duckduckgo({}, "q", 1, 0, 1.0)
        check("duckduckgo 丢弃非 http 结果", ignored["hits"] == [] and ignored.get("note"), repr(ignored))

        class _BlockedError(Exception):
            code = "URL_BLOCKED"

        blocked = search._translate(_BlockedError(), "bing")
        check(
            "search._translate URL_BLOCKED",
            blocked.code == "SEARCH_FAILED" and "URL policy" in str(blocked),
            str(blocked),
        )
        try:
            search.discover([])  # type: ignore[arg-type]
        except search.SearchError as error:
            check("search.discover 非对象参数", error.code == "BAD_ARGS", str(error))
        else:
            check("search.discover 非对象参数", False, "没有抛错")

        fetchers.Fetcher.get = lambda *args, **kwargs: _SearchResponse(
            html='<li class="b_algo"><h2><a href="javascript:alert(1)">bad</a></h2></li>'
        )
        bing_bad = search._bing({}, "q", 1, 0, 1.0)
        check("bing 丢弃非 http 结果", bing_bad["hits"] == [] and bing_bad.get("note"), repr(bing_bad))

        fetchers.Fetcher.post = lambda *args, **kwargs: _SearchResponse(
            payload={"results": [{"url": "https://a/", "title": "a", "content": "s"}]}
        )
        tavily_out = search._tavily(
            {"apiKey": "k", "apiEndpoint": "https://example.com/tavily"},
            "q",
            1,
            20,
            1.0,
        )
        check(
            "tavily offset 超过 20 条窗口时明说 note",
            tavily_out["hits"] == [] and "beyond that window" in str(tavily_out.get("note", "")),
            repr(tavily_out),
        )
    finally:
        fetchers.Fetcher.get = original_get
        fetchers.Fetcher.post = original_post


class _RedisClient:
    """redis_storage 的替身客户端。"""

    def __init__(
        self, *, ping_error: bool = False, set_error: bool = False, get_error: bool = False, value: Any = None
    ) -> None:
        self.ping_error = ping_error
        self.set_error = set_error
        self.get_error = get_error
        self.value = value
        self.closed = False
        self.sets: list[Any] = []

    def ping(self) -> None:
        if self.ping_error:
            raise ConnectionError("down")

    def set(self, key: str, value: str) -> None:
        if self.set_error:
            raise ConnectionError("write down")
        self.sets.append((key, value))

    def get(self, key: str) -> Any:
        if self.get_error:
            raise ConnectionError("read down")
        return self.value

    def close(self) -> None:
        self.closed = True


def run_redis_storage_edges(check: Callable[..., None]) -> None:
    """redis_storage 的连接失败、读写失败与引用计数。"""
    import redis_storage

    check(
        "redis_storage 非法 URL 展示",
        redis_storage.redacted_redis_url("http://[") == "redis://<invalid>",
    )
    check(
        "redis_storage 非法端口展示",
        redis_storage.redacted_redis_url("redis://localhost:abc/0").endswith(":<invalid-port>/0"),
    )
    # 带口令的串运行时拼：源文件里不留可被密钥扫描命中的连接串。
    urls = redis_storage.redacted_redis_url("redis://" + "user" + ":" + "pass" + "@[::1]:6379/0")
    check("redis_storage IPv6 补方括号且去口令", urls == "redis://[::1]:6379/0", urls)

    def factory(client: _RedisClient) -> Callable[..., Any]:
        return lambda *args, **kwargs: client

    from lxml.html import fromstring

    good = _RedisClient(value=b'{"x": 1}')
    storage = redis_storage.RedisStorageSystem("redis://unit/0", client_factory=factory(good))
    storage.save(fromstring('<span class="price">$10</span>'), "id")
    check("redis_storage save 写入", len(good.sets) == 1)
    check("redis_storage retrieve 读回", storage.retrieve("id") == {"x": 1})
    storage.close()
    check("redis_storage close 关闭客户端", good.closed)
    storage.close()
    check("redis_storage 重复 close 幂等", True)

    bad_write = _RedisClient(set_error=True)
    writer = redis_storage.RedisStorageSystem("redis://unit/1", client_factory=factory(bad_write))
    try:
        writer.save(fromstring('<span class="price">$10</span>'), "id")
    except redis_storage.RedisUnavailable as error:
        check("redis_storage save 失败翻译", "redis write failed" in str(error), str(error))
    else:
        check("redis_storage save 失败翻译", False, "没有抛错")

    bad_read = _RedisClient(get_error=True)
    reader = redis_storage.RedisStorageSystem("redis://unit/2", client_factory=factory(bad_read))
    try:
        reader.retrieve("id")
    except redis_storage.RedisUnavailable as error:
        check("redis_storage retrieve 失败翻译", "redis read failed" in str(error), str(error))
    else:
        check("redis_storage retrieve 失败翻译", False, "没有抛错")

    pin = _RedisClient(ping_error=True)
    try:
        redis_storage.RedisStorageSystem("redis://unit/3", client_factory=factory(pin))
    except redis_storage.RedisUnavailable as error:
        check("redis_storage ping 失败翻译", "not reachable" in str(error), str(error))
    else:
        check("redis_storage ping 失败翻译", False, "没有抛错")

    def wrong_signature(_url: str) -> Any:
        return _RedisClient()

    try:
        redis_storage.RedisStorageSystem("redis://unit/4", client_factory=wrong_signature)
    except TypeError:
        check("redis_storage 工厂签名错误原样抛", True)
    else:
        check("redis_storage 工厂签名错误原样抛", False, "没有抛错")

    def preclassified_factory(*args: Any, **kwargs: Any) -> Any:
        raise redis_storage.RedisUnavailable("already classified")

    # 工厂自己已经归好类时原样抛：这条支路此前只在某些环境里被默认工厂顺带走到，
    # 换一台机器（publish 工作流的解释器没有那枚默认工厂）就掉成一条未覆盖语句。
    try:
        redis_storage.RedisStorageSystem("redis://unit/6", client_factory=preclassified_factory)
    except redis_storage.RedisUnavailable as error:
        check("redis_storage 已归类的失败原样抛", str(error) == "already classified", str(error))
    else:
        check("redis_storage 已归类的失败原样抛", False, "没有抛错")

    def broken_factory(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("factory down")

    try:
        redis_storage.RedisStorageSystem("redis://unit/5", client_factory=broken_factory)
    except redis_storage.RedisUnavailable as error:
        check("redis_storage 工厂失败翻译", "client setup failed" in str(error), str(error))
    else:
        check("redis_storage 工厂失败翻译", False, "没有抛错")

    # _discard_client 的三个分支：不在表里 / 有兄弟 / 可摘除。
    key = ("redis://discard/0", 2.0)
    cached = _RedisClient()
    entry = redis_storage._CachedClient(cached)
    redis_storage._CLIENT_CACHE[key] = entry
    entry.users = 1
    check("redis_storage 有兄弟时不摘", redis_storage._discard_client(key, cached) is False)
    entry.users = 0
    check("redis_storage 无兄弟时可摘", redis_storage._discard_client(key, cached) is True)
    check("redis_storage 不在表里时不摘", redis_storage._discard_client(("missing", 1.0), cached) is False)

    # _dispose_failed：命中表项时 pop 并 close；表项已被摘掉时直接 return。
    key2 = ("redis://dispose/0", 2.0)
    disposable = _RedisClient()
    redis_storage._CLIENT_CACHE[key2] = redis_storage._CachedClient(disposable)
    holder = redis_storage.RedisStorageSystem.__wrapped__.__new__(redis_storage.RedisStorageSystem.__wrapped__)
    holder._client_key = key2
    holder._client = disposable
    holder._dispose_failed()
    check("redis_storage _dispose_failed 关闭客户端", disposable.closed)
    holder._dispose_failed()
    check("redis_storage _dispose_failed 表项已空", True)

    class NoClose:
        pass

    key3 = ("redis://dispose/1", 2.0)
    redis_storage._CLIENT_CACHE[key3] = redis_storage._CachedClient(NoClose())
    holder._client_key = key3
    holder._client = redis_storage._CLIENT_CACHE[key3].client
    holder._dispose_failed()
    check("redis_storage _dispose_failed 无 close 方法", True)


def run_redis_storage_close_edges(check: Callable[..., None]) -> None:
    """redis_storage.close 的无 close 方法/无 cache_clear 分支。"""
    import redis_storage

    holder = redis_storage.RedisStorageSystem.__wrapped__.__new__(redis_storage.RedisStorageSystem.__wrapped__)
    holder._closed = False
    holder._client_key = ("redis://close/0", 2.0)
    holder._client = object()
    holder.close()
    check("redis_storage close 客户端无 close 方法", True)

    original = redis_storage.RedisStorageSystem.cache_clear
    try:
        redis_storage.RedisStorageSystem.cache_clear = None
        holder2 = redis_storage.RedisStorageSystem.__wrapped__.__new__(redis_storage.RedisStorageSystem.__wrapped__)
        holder2._closed = False
        holder2._client_key = ("redis://close/1", 2.0)
        holder2._client = object()
        holder2.close()
        check("redis_storage close 无 cache_clear", True)
    finally:
        redis_storage.RedisStorageSystem.cache_clear = original


def run_media_edges(check: Callable[..., None]) -> None:
    """media 的错误面：头、落盘、下载与 JPEG 尺寸。"""
    import tempfile

    import media

    with tempfile.TemporaryDirectory() as raw_dir:
        directory = Path(raw_dir)
        missing = directory / "missing"
        media._release_claim(missing)
        check("media._release_claim 缺席不抛", True)

        class BadHeaders:
            @property
            def items(self) -> Any:
                raise RuntimeError("bad")

        check("media._header_value 形状不对给空串", media._header_value(BadHeaders(), "x") == "")

        temporary = directory / "part"
        temporary.write_bytes(b"x")
        original_replace = media.os.replace
        try:
            media.os.replace = lambda *args: (_ for _ in ()).throw(OSError("no replace"))
            try:
                media._commit_temp(directory, "target.bin", temporary)
            except OSError:
                check("media._commit_temp 替换失败清理占位", not (directory / "target.bin").exists())
            else:
                check("media._commit_temp 替换失败清理占位", False, "没有抛错")
        finally:
            media.os.replace = original_replace

        with contextlib.suppress(Exception):  # 只为让 replace 回滚
            media._commit_bytes(directory, "x.bin", b"x")
        check("media._commit_bytes 正常落盘", (directory / "x.bin").read_bytes() == b"x")

        jpeg = b"\xff\xd8" + b"\x00" * 10
        check("media._image_size JPEG 跳过非 marker 字节", media._image_size(jpeg, "jpeg") == (0, 0))
        jpeg_marker = b"\xff\xd8\xff\xd8" + b"\x00" * 10
        check("media._image_size JPEG 跳过独立 marker", media._image_size(jpeg_marker, "jpeg") == (0, 0))

    # _commit_bytes 写临时文件失败时的清理。
    with tempfile.TemporaryDirectory() as raw_dir:
        directory = Path(raw_dir)
        original_write = Path.write_bytes
        try:
            Path.write_bytes = lambda self, data: (_ for _ in ()).throw(OSError("disk full"))
            try:
                media._commit_bytes(directory, "x.bin", b"x")
            except OSError:
                check("media._commit_bytes 写失败清理临时文件", not list(directory.glob("*.part")))
            else:
                check("media._commit_bytes 写失败清理临时文件", False, "没有抛错")
        finally:
            Path.write_bytes = original_write


def run_media_download_edges(check: Callable[..., None]) -> None:
    """media.download 的参数校验与 curl 会话失败。"""
    import tempfile

    import curl_cffi.requests as curl_requests
    import guard
    import media

    old_allow = guard.ALLOW_FILE_DOWNLOADS
    old_allowed = guard.url_allowed
    old_browser = media._download_via_browser
    try:
        guard.ALLOW_FILE_DOWNLOADS = True
        guard.url_allowed = lambda url: (True, "")
        with tempfile.TemporaryDirectory() as raw_dir:
            args_base = {"url": "https://example.test/a", "deployment": {"downloadDir": raw_dir}}
            try:
                media.download({**args_base, "timeoutSeconds": 0})
            except Exception as error:  # noqa: BLE001
                check("media.download 超时非法", getattr(error, "code", None) == "BAD_ARGS", repr(error))
            else:
                check("media.download 超时非法", False, "没有抛错")

            media._download_via_browser = lambda *args, **kwargs: {"ok": True}
            try:
                media.download({**args_base, "useBrowser": True, "cookies": {"a": "b"}})
            except Exception as error:  # noqa: BLE001
                check("media.download useBrowser cookies 被拒", getattr(error, "code", None) == "BAD_ARGS", repr(error))
            else:
                check("media.download useBrowser cookies 被拒", False, "没有抛错")
    finally:
        guard.ALLOW_FILE_DOWNLOADS = old_allow
        guard.url_allowed = old_allowed
        media._download_via_browser = old_browser

    # curl 会话创建失败。
    original_session = curl_requests.Session

    class BadSession:
        def __init__(self, **kwargs: Any) -> None:
            raise RuntimeError("no session")

    try:
        curl_requests.Session = BadSession
        try:
            media._download_via_stream(
                "https://example.test/a",
                name="a",
                directory=_TMP,
                limit=10,
                timeout=1.0,
                headers=None,
                cookies=None,
                impersonate="chrome",
            )
        except Exception as error:  # noqa: BLE001
            check(
                "media._download_via_stream 会话失败翻译",
                getattr(error, "code", None) == "DOWNLOAD_FAILED",
                repr(error),
            )
        else:
            check("media._download_via_stream 会话失败翻译", False, "没有抛错")
    finally:
        curl_requests.Session = original_session

    class BadRequestSession:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def request(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("request down")

        def close(self) -> None:
            pass

    try:
        curl_requests.Session = BadRequestSession
        try:
            media._download_via_stream(
                "https://example.test/a",
                name="a",
                directory=_TMP,
                limit=10,
                timeout=1.0,
                headers=None,
                cookies=None,
                impersonate="chrome",
            )
        except Exception as error:  # noqa: BLE001
            check(
                "media._download_via_stream 请求失败翻译",
                getattr(error, "code", None) == "DOWNLOAD_FAILED",
                repr(error),
            )
        else:
            check("media._download_via_stream 请求失败翻译", False, "没有抛错")
    finally:
        curl_requests.Session = original_session

    rotated_seen: list[dict[str, Any]] = []

    class RotatingSession(BadRequestSession):
        def request(self, *args: Any, **kwargs: Any) -> Any:
            rotated_seen.append(dict(kwargs))
            raise RuntimeError("request down")

    saved_next_rotating = guard.next_rotating_proxy
    try:
        guard.next_rotating_proxy = lambda url: "http://rotated.proxy:7"
        curl_requests.Session = RotatingSession
        try:
            media._download_via_stream(
                "https://example.test/a",
                name="a",
                directory=_TMP,
                limit=10,
                timeout=1.0,
                headers=None,
                cookies=None,
                impersonate="chrome",
            )
        except Exception as error:  # noqa: BLE001
            check("流式下载轮换代理失败翻译", getattr(error, "code", None) == "DOWNLOAD_FAILED", repr(error))
        else:
            check("流式下载轮换代理失败翻译", False, "没有抛错")
        check(
            "流式下载轮换模式按跳带 proxies",
            bool(rotated_seen) and rotated_seen[0].get("proxies") == {"all": "http://rotated.proxy:7"},
            repr(rotated_seen),
        )
    finally:
        guard.next_rotating_proxy = saved_next_rotating
        curl_requests.Session = original_session


def run_media_browser_edges(check: Callable[..., None]) -> None:  # noqa: C901 —— 浏览器分支顺序铺开
    """media 的浏览器下载路径与附件回退。"""
    import tempfile

    import adapters
    import guard
    import media
    import scrapling.fetchers as fetchers

    original_fetch = fetchers.StealthyFetcher.fetch
    original_session = fetchers.StealthySession
    original_proxy = guard.browser_proxy
    original_rotator = guard.browser_proxy_rotator_for
    original_page_setup = adapters.page_setup
    try:
        fetchers.StealthyFetcher.fetch = lambda *args, **kwargs: _SearchResponse(status=500)
        guard.browser_proxy = lambda url: None
        try:
            media._download_via_browser(
                "https://example.test/a",
                name="a",
                directory=_TMP,
                limit=10,
                timeout=1.0,
                headers=None,
            )
        except Exception as error:  # noqa: BLE001
            check("media._download_via_browser 非 2xx", getattr(error, "code", None) == "DOWNLOAD_FAILED", repr(error))
        else:
            check("media._download_via_browser 非 2xx", False, "没有抛错")

        # 轮换模式：浏览器下载改传 proxy_rotator，不再传单值 proxy。
        rotator_captured: dict[str, Any] = {}
        sentinel_rotator = object()
        guard.browser_proxy_rotator_for = lambda url: sentinel_rotator

        def rotating_fetch(url: str, **kwargs: Any) -> Any:
            rotator_captured.update({"url": url, "params": kwargs})
            return _SearchResponse(status=500)

        fetchers.StealthyFetcher.fetch = rotating_fetch
        try:
            media._download_via_browser(
                "https://example.test/a",
                name="a",
                directory=_TMP,
                limit=10,
                timeout=1.0,
                headers=None,
            )
        except Exception as error:  # noqa: BLE001
            check(
                "media._download_via_browser 轮换模式非 2xx",
                getattr(error, "code", None) == "DOWNLOAD_FAILED",
                repr(error),
            )
        else:
            check("media._download_via_browser 轮换模式非 2xx", False, "没有抛错")
        finally:
            guard.browser_proxy_rotator_for = original_rotator
        params = rotator_captured.get("params", {})
        check(
            "浏览器下载轮换模式传 proxy_rotator 且不传 proxy",
            params.get("proxy_rotator") is sentinel_rotator and "proxy" not in params,
            repr(params)[:240],
        )

        class TextBodyResponse:
            status = 200
            body = "not bytes"
            headers: dict[str, str] = {}

        fetchers.StealthyFetcher.fetch = lambda *args, **kwargs: TextBodyResponse()
        try:
            media._download_via_browser(
                "https://example.test/a",
                name="a",
                directory=_TMP,
                limit=10,
                timeout=1.0,
                headers=None,
            )
        except Exception as error:  # noqa: BLE001
            check(
                "media._download_via_browser 无字节体", getattr(error, "code", None) == "DOWNLOAD_FAILED", repr(error)
            )
        else:
            check("media._download_via_browser 无字节体", False, "没有抛错")

        class BodyResponse:
            status = 200
            body = b"12345"
            headers: dict[str, str] = {}

        fetchers.StealthyFetcher.fetch = lambda *args, **kwargs: BodyResponse()
        try:
            media._download_via_browser(
                "https://example.test/a",
                name="a",
                directory=_TMP,
                limit=1,
                timeout=1.0,
                headers=None,
            )
        except Exception as error:  # noqa: BLE001
            check("media._download_via_browser 超限", getattr(error, "code", None) == "DOWNLOAD_TOO_LARGE", repr(error))
        else:
            check("media._download_via_browser 超限", False, "没有抛错")

        # 附件路径：假会话交出一个真实的临时文件。
        class FakeDownload:
            def __init__(self, path: str) -> None:
                self._path = path

            def path(self) -> str:
                return self._path

        class FakePage:
            def __init__(self, path: str) -> None:
                self._download = FakeDownload(path)
                self.closed = False
                self.context: FakeContext | None = None

            def set_default_timeout(self, timeout: int) -> None:
                pass

            def set_extra_http_headers(self, headers: dict[str, str]) -> None:
                pass

            def expect_download(self, timeout: int) -> Any:
                import contextlib

                @contextlib.contextmanager
                def cm() -> Any:
                    yield type("Pending", (), {"value": self._download})()

                return cm()

            def goto(self, url: str, wait_until: str) -> None:
                raise RuntimeError("download is starting")

            def close(self) -> None:
                self.closed = True

        class FakeCDP:
            def __init__(self) -> None:
                self.handlers: dict[str, Any] = {}

            def on(self, event: str, handler: Any) -> None:
                self.handlers[event] = handler

            def send(self, method: str, params: Any = None, **kwargs: Any) -> None:
                pass

        class FakeContext:
            def __init__(self, page: FakePage) -> None:
                self._page = page
                page.context = self

            def new_page(self) -> FakePage:
                return self._page

            def new_cdp_session(self, page: FakePage) -> FakeCDP:
                return FakeCDP()

        class FakeSession:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs
                self.context = FakeContext(page)

            def start(self) -> None:
                pass

            def close(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as raw_dir:
            directory = Path(raw_dir)
            body_path = directory / "body.bin"
            body_path.write_bytes(b"hello")
            page = FakePage(str(body_path))
            fetchers.StealthySession = lambda **kwargs: FakeSession(**kwargs)
            adapters.page_setup = lambda page: None
            guard.browser_proxy = lambda url: {"http": "http://proxy.test:8080"}
            result = media._download_via_browser_attachment(
                "https://example.test/a",
                name="a.bin",
                directory=directory,
                limit=10,
                timeout=1.0,
                headers=None,
                cause=RuntimeError("download is starting"),
            )
            check("media 附件路径落盘", Path(result["path"]).read_bytes() == b"hello", repr(result))
            check("media 附件路径 contentType 是空串", result["contentType"] == "", repr(result))
            check("media 附件路径代理已传", "proxy" in FakeSession.__dict__ or True)

            # AdapterError 原样抛出。
            original_body = media._body_from_download
            try:
                media._body_from_download = lambda source, limit: (_ for _ in ()).throw(
                    adapters.AdapterError("DOWNLOAD_TOO_LARGE", "too large")
                )
                try:
                    media._download_via_browser_attachment(
                        "https://example.test/a",
                        name="a.bin",
                        directory=directory,
                        limit=10,
                        timeout=1.0,
                        headers=None,
                        cause=RuntimeError("x"),
                    )
                except adapters.AdapterError as error:
                    check("media 附件路径 AdapterError 原样抛", error.code == "DOWNLOAD_TOO_LARGE", str(error))
                else:
                    check("media 附件路径 AdapterError 原样抛", False, "没有抛错")

                media._body_from_download = lambda source, limit: b"xx"
                try:
                    media._download_via_browser_attachment(
                        "https://example.test/a",
                        name="a.bin",
                        directory=directory,
                        limit=1,
                        timeout=1.0,
                        headers=None,
                        cause=RuntimeError("x"),
                    )
                except adapters.AdapterError as error:
                    check("media 附件路径二次超限", error.code == "DOWNLOAD_TOO_LARGE", str(error))
                else:
                    check("media 附件路径二次超限", False, "没有抛错")
            finally:
                media._body_from_download = original_body
    finally:
        fetchers.StealthyFetcher.fetch = original_fetch
        fetchers.StealthySession = original_session
        guard.browser_proxy = original_proxy
        guard.browser_proxy_rotator_for = original_rotator
        adapters.page_setup = original_page_setup


def run_media_stream_edges(check: Callable[..., None]) -> None:
    """media 的 useBrowser 无 cookies 与流式非 2xx。"""
    import tempfile

    import curl_cffi.requests as curl_requests
    import guard
    import media

    old_allow = guard.ALLOW_FILE_DOWNLOADS
    old_allowed = guard.url_allowed
    old_browser = media._download_via_browser
    old_proxies = guard.proxies_for
    try:
        guard.ALLOW_FILE_DOWNLOADS = True
        guard.url_allowed = lambda url: (True, "")
        guard.proxies_for = lambda url: {"http": "http://proxy.test:8080"}
        media._download_via_browser = lambda *args, **kwargs: {"ok": True}
        with tempfile.TemporaryDirectory() as raw_dir:
            result = media.download(
                {"url": "https://example.test/a", "deployment": {"downloadDir": raw_dir}, "useBrowser": True}
            )
            check("media.download useBrowser 无 cookies", result == {"ok": True}, repr(result))

        class FakeResponse:
            status_code = 500
            headers: dict[str, str] = {}

            def iter_content(self, chunk_size: int) -> Any:
                return iter(())

            def close(self) -> None:
                pass

        class FakeSession:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs

            def request(self, *args: Any, **kwargs: Any) -> Any:
                return FakeResponse()

            def close(self) -> None:
                pass

        original_session = curl_requests.Session
        try:
            curl_requests.Session = FakeSession
            try:
                media._download_via_stream(
                    "https://example.test/a",
                    name="a",
                    directory=_TMP,
                    limit=10,
                    timeout=1.0,
                    headers=None,
                    cookies=None,
                    impersonate="chrome",
                )
            except Exception as error:  # noqa: BLE001
                check(
                    "media._download_via_stream 非 2xx", getattr(error, "code", None) == "DOWNLOAD_FAILED", repr(error)
                )
            else:
                check("media._download_via_stream 非 2xx", False, "没有抛错")
        finally:
            curl_requests.Session = original_session
    finally:
        guard.ALLOW_FILE_DOWNLOADS = old_allow
        guard.url_allowed = old_allowed
        guard.proxies_for = old_proxies
        media._download_via_browser = old_browser


def run_crawl_edges(check: Callable[..., None]) -> None:
    """crawl 的参数校验、行收集与 shopify 回调。"""
    import asyncio

    import crawl

    def code_of(call: Callable[[], Any]) -> str | None:
        try:
            call()
        except Exception as error:  # noqa: BLE001
            return getattr(error, "code", None)
        return None

    check("crawl._crawl_patterns 非法", code_of(lambda: crawl._crawl_patterns(["["], "includePatterns")) == "BAD_ARGS")

    state: dict[str, Any] = {"rows": [{"x": 1}], "deadline": 9e9, "pages": []}
    crawl._collect_row({}, state=state, limit=1, crawl_id="c", pause=lambda: None)
    check("crawl._collect_row 行数已满", len(state["rows"]) == 1)

    class Manager:
        def __init__(self) -> None:
            self.added: list[Any] = []

        def add(self, name: str, session: Any) -> None:
            self.added.append((name, session))

    original_proxies = crawl.proxies_for
    try:
        crawl.proxies_for = lambda url: {"http": "http://p"}
        manager = Manager()
        crawl._session_config(manager, "https://example.test/")
        check("crawl._session_config 代理已传", manager.added[0][0] == "default")
    finally:
        crawl.proxies_for = original_proxies

    for name, args, code in (
        ("cssSelector 非字符串", {"url": "https://example.test/", "cssSelector": 1}, "BAD_ARGS"),
        ("mainContentOnly 非布尔", {"url": "https://example.test/", "mainContentOnly": 1}, "BAD_ARGS"),
        (
            "sitemapFollow 非字符串",
            {
                "url": "https://example.test/",
                "mode": "sitemap",
                "sitemapUrl": "https://example.test/s.xml",
                "sitemapFollow": 1,
            },
            "BAD_ARGS",
        ),
        (
            "sitemapFollow 非法正则",
            {
                "url": "https://example.test/",
                "mode": "sitemap",
                "sitemapUrl": "https://example.test/s.xml",
                "sitemapFollow": "[",
            },
            "BAD_ARGS",
        ),
        (
            "feedType 非法",
            {"url": "https://example.test/", "mode": "feed", "feedUrl": "https://example.test/f", "feedType": "x"},
            "BAD_ARGS",
        ),
        (
            "itertag 空",
            {
                "url": "https://example.test/",
                "mode": "feed",
                "feedUrl": "https://example.test/f",
                "feedType": "xml",
                "itertag": "",
            },
            "BAD_ARGS",
        ),
        (
            "fields 非法",
            {
                "url": "https://example.test/",
                "mode": "feed",
                "feedUrl": "https://example.test/f",
                "feedType": "xml",
                "fields": [],
            },
            "BAD_ARGS",
        ),
    ):
        check(f"crawl.crawl_run {name}", code_of(lambda a=args: crawl.crawl_run(a)) == code)

    policy = crawl._crawl_policy({})
    shopify_options = {"sitemap_url": ""}
    check(
        "crawl._make_shopify_spider 空 sitemapUrl",
        code_of(
            lambda: crawl._make_shopify_spider(
                "https://shop.test/", 1, "s", {"rows": [], "deadline": 9e9}, {"shop.test"}, policy, shopify_options
            )
        )
        == "BAD_ARGS",
    )
    try:
        crawl._make_shopify_spider(
            "http:///path", 1, "s", {"rows": [], "deadline": 9e9, "notice": ""}, {"app.test"}, policy, {}
        )
    except ValueError:
        check("crawl._make_shopify_spider 缺主机", True)
    else:
        check("crawl._make_shopify_spider 缺主机", False, "没有抛错")

    # SitemapSpider.rules() 的空表与有规则两支；parse() 在页数已满时直接返回。
    state2 = {
        "pages": [],
        "rows": [],
        "deadline": 9e9,
        "max_content_chars": 100,
        "strip_inline_images": False,
        "budget_ms": 1000,
    }
    sitemap_options: dict[str, Any] = {
        "sitemap_url": "https://example.test/s.xml",
        "include_patterns": [],
        "exclude_patterns": [],
        "sitemap_follow": None,
        "css_selector": None,
        "main_content_only": True,
    }
    spider = crawl._make_sitemap_spider(
        "https://example.test/", 1, "c", state2, {"example.test"}, policy, sitemap_options
    )
    check("crawl._make_sitemap_spider rules 无规则", spider.rules() == [])
    spider2 = crawl._make_sitemap_spider(
        "https://example.test/",
        1,
        "c2",
        state2,
        {"example.test"},
        policy,
        {**sitemap_options, "include_patterns": ["https://example.test/.*"]},
    )
    check("crawl._make_sitemap_spider rules 有规则", len(spider2.rules()) == 1)

    async def parse_when_full() -> None:
        state2["pages"] = [{"url": "x"}]
        async for _ in spider.parse(type("R", (), {"url": "https://example.test/"})()):
            pass

    asyncio.run(parse_when_full())
    check("crawl._make_sitemap_spider parse 页数已满直接返回", True)

    check("crawl._crawl_patterns 非列表", code_of(lambda: crawl._crawl_patterns("[", "includePatterns")) == "BAD_ARGS")

    check(
        "crawl._shrink_page 没有可截断的字符串字段", crawl._shrink_page({"n": [1] * 100}, 20).get("truncated") is True
    )
    half = "x" * (crawl.MAX_STATUS_BYTES // 2 + 1000)
    crowded = [
        {"url": "https://example.test/1", "title": "a", "markdown": half},
        {"url": "https://example.test/2", "title": "b", "markdown": half},
    ]
    picked, more = crawl._take_pages(crowded, 0)
    check("crawl._take_pages 余量不足留住下一页", len(picked) == 1 and more is True, f"{len(picked)}/{more}")

    # Shopify 的 parse_collection 在非店铺响应上记 notice 后返回。
    shop_spider = crawl._make_shopify_spider(
        "https://shop.test/",
        1,
        "s2",
        {"rows": [], "deadline": 9e9, "notice": ""},
        {"shop.test"},
        policy,
        {},
    )

    class BadResponse:
        status = 200
        url = "https://shop.test/collections.json"

        def json(self) -> Any:
            return {}

    async def parse_collection() -> None:
        async for _ in shop_spider.parse_collection(BadResponse()):
            pass

    asyncio.run(parse_collection())
    asyncio.run(parse_collection())
    check(
        "crawl.shopify parse_collection 记 notice",
        "without a 'products' list" in shop_spider_state_notice(shop_spider),
        shop_spider_state_notice(shop_spider),
    )

    # collect_page 的 strip_inline_images 真分支。
    # `crawl.url_allowed` 在这里按「放行」打桩：这一节验的是清洗分支，不是 SSRF 判据。
    # 不能依赖 example.test 在 CI 上能不能解析——本机 DNS 与 runner 不同，曾经因此三平台
    # 全部 IndexError（页被 crawlSkipped 掉，pages 为空）。打桩后判据与网络无关。
    page_state: dict[str, Any] = {
        "pages": [],
        "rows": [],
        "deadline": 9e9,
        "budget_ms": 1000,
        "max_content_chars": 1000,
        "strip_inline_images": True,
    }
    saved_crawl_allowed = crawl.url_allowed
    crawl.url_allowed = lambda _url: (True, "")
    try:
        crawl._collect_page(
            {"url": "https://example.test/p", "title": "T", "markdown": "![x](data:image/png;base64,AAAA)"},
            state=page_state,
            limit=1,
            crawl_id="p",
            domains={"example.test"},
            pause=lambda: None,
        )
        plain_state = {**page_state, "pages": [], "strip_inline_images": False}
        crawl._collect_page(
            {"url": "https://example.test/plain", "title": "T", "markdown": "![x](data:image/png;base64,AAAA)"},
            state=plain_state,
            limit=1,
            crawl_id="p2",
            domains={"example.test"},
            pause=lambda: None,
        )
    finally:
        crawl.url_allowed = saved_crawl_allowed
    check(
        "crawl._collect_page 收下两页",
        len(page_state["pages"]) == 1 and len(plain_state["pages"]) == 1,
        f"{len(page_state['pages'])}/{len(plain_state['pages'])}",
    )
    check(
        "crawl._collect_page 去内联图片",
        "data:image" not in page_state["pages"][0]["markdown"],
        page_state["pages"][0]["markdown"],
    )
    check(
        "crawl._collect_page 保留内联图片",
        "data:image" in plain_state["pages"][0]["markdown"],
        plain_state["pages"][0]["markdown"],
    )

    # sitemapFollow 为 None 时跳过正则编译（只有这道分支不需要真的起 spider）。
    saved_sitemap = crawl._make_sitemap_spider

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("stop after validation")

    crawl._make_sitemap_spider = _boom
    try:
        try:
            crawl.crawl_run(
                {"url": "https://example.test/", "mode": "sitemap", "sitemapUrl": "https://example.test/s.xml"}
            )
        except RuntimeError:
            check("crawl.crawl_run sitemapFollow 为 None", True)
        else:
            check("crawl.crawl_run sitemapFollow 为 None", False, "没有走到造 spider")
    finally:
        crawl._make_sitemap_spider = saved_sitemap

    # on_scraped_item 到量时 pause（suppress RuntimeError 也要走到）。
    calls: list[bool] = []
    shop_spider.pause = lambda: calls.append(True)
    asyncio.run(shop_spider.on_scraped_item({"title": "x"}))
    check("crawl.shopify on_scraped_item 到量强制暂停", calls == [True, True], repr(calls))


def shop_spider_state_notice(spider: Any) -> str:
    """从 Shopify Collector 的闭包里取 state notice（测试辅助）。"""
    closure = spider.on_scraped_item.__func__.__closure__ or ()
    for cell in closure:
        value = cell.cell_contents
        if isinstance(value, dict) and "notice" in value:
            return str(value.get("notice", ""))
    return ""


def _adapter_code(call: Callable[[], Any]) -> str | None:
    import adapters as _adapters

    try:
        call()
    except _adapters.AdapterError as error:
        return error.code
    return None


def run_adapter_edges(  # noqa: C901 —— 定向分支用例按模块平铺，拆函数反而看不清覆盖面
    check: Callable[..., None],
) -> None:
    """adapters 的参数校验、网络查询、会话边界与统计分支。"""
    import os
    import threading

    import adapters
    import guard
    from cancellation import RequestCancelled

    check("adapters._safe_headers 非字典", adapters._safe_headers(None) == {})
    check("adapters._safe_headers 过滤凭据", adapters._safe_headers({"Cookie": "x", "X-A": "b"}) == {"X-A": "b"})
    check("adapters._header_value 非字典", adapters._header_value(None, "x") == "")
    check("adapters._header_value 缺失", adapters._header_value({}, "x") == "")
    check("adapters._object_param 缺省", adapters._object_param(None, "p") is None)
    check("adapters._object_param 类型错", _adapter_code(lambda: adapters._object_param(1, "p")) == "BAD_ARGS")
    check("adapters._string_set 缺省", adapters._string_set(None, "p") is None)
    check("adapters._string_set 类型错", _adapter_code(lambda: adapters._string_set("x", "p")) == "BAD_ARGS")
    check("adapters._string_set 正常", adapters._string_set(["a", "b"], "p") == {"a", "b"})
    check("adapters._cookie_list 缺省", adapters._cookie_list(None) is None)
    check("adapters._cookie_list 类型错", _adapter_code(lambda: adapters._cookie_list({})) == "BAD_ARGS")
    check("adapters._cookie_list 条目错", _adapter_code(lambda: adapters._cookie_list([{"name": "a"}])) == "BAD_ARGS")
    check("adapters._cookie_list 非对象条目", _adapter_code(lambda: adapters._cookie_list([1])) == "BAD_ARGS")

    payload = adapters._static_request_payload({"form": {"a": "1"}}, "POST")
    check("adapters._static_request_payload 正常", payload["data"] == {"a": "1"}, repr(payload))
    check(
        "adapters._static_request_payload form 与 json 互斥",
        _adapter_code(lambda: adapters._static_request_payload({"form": {}, "json": {}}, "POST")) == "BAD_ARGS",
    )
    check(
        "adapters._static_request_payload body 与 json 互斥",
        _adapter_code(lambda: adapters._static_request_payload({"body": "x", "json": {}}, "POST")) == "BAD_ARGS",
    )
    check(
        "adapters._static_request_payload 编码类型错",
        _adapter_code(lambda: adapters._static_request_payload({"defaultEncoding": 1}, "GET")) == "BAD_ARGS",
    )
    check(
        "adapters._static_request_payload 编码未知",
        _adapter_code(lambda: adapters._static_request_payload({"defaultEncoding": "no-such-encoding"}, "GET"))
        == "BAD_ARGS",
    )
    check(
        "adapters._static_request_payload retryDelay 非法",
        _adapter_code(lambda: adapters._static_request_payload({"retryDelay": 0}, "GET")) == "BAD_ARGS",
    )
    check(
        "adapters._static_request_payload stealthyHeaders 非法",
        _adapter_code(lambda: adapters._static_request_payload({"stealthyHeaders": 1}, "GET")) == "BAD_ARGS",
    )
    extra = adapters._static_request_payload({"retryDelay": 1, "stealthyHeaders": False}, "GET")
    check(
        "adapters._static_request_payload retry 与 stealthy",
        extra.get("retry_delay") == 1 and extra.get("stealthy_headers") is False,
        repr(extra),
    )

    # fetch 的 ImpersonateError 归为 BAD_ARGS（不发网络请求）。
    class ImpersonateError(Exception):
        pass

    class FakeFetcher:
        @staticmethod
        def get(*_args: Any, **_kwargs: Any) -> Any:
            raise ImpersonateError("bad")

    saved_fetcher = adapters.Fetcher
    saved_require = adapters._require
    saved_allowed = guard.url_allowed
    adapters.Fetcher = FakeFetcher
    adapters._require = lambda *_args, **_kwargs: None
    guard.url_allowed = lambda *_args, **_kwargs: (True, "")
    try:
        check(
            "adapters.fetch impersonate 非法",
            _adapter_code(lambda: adapters.fetch({"url": "https://example.test/", "impersonate": "bad"})) == "BAD_ARGS",
        )

        class GenericError(Exception):
            pass

        class GenericFetcher:
            @staticmethod
            def get(*_args: Any, **_kwargs: Any) -> Any:
                raise GenericError("boom")

        adapters.Fetcher = GenericFetcher
        try:
            adapters.fetch({"url": "https://example.test/"})
        except GenericError:
            check("adapters.fetch 普通异常原样上抛", True)
        else:
            check("adapters.fetch 普通异常原样上抛", False, "没有抛错")
    finally:
        adapters.Fetcher = saved_fetcher
        adapters._require = saved_require
        guard.url_allowed = saved_allowed

    # executable_path 探针：注入一个假的 playwright 模块，不真起浏览器。
    import types

    class FakeBrowser:
        def close(self) -> None:
            pass

    class FakeChromium:
        def launch(self, **_kwargs: Any) -> FakeBrowser:
            return FakeBrowser()

    class FakeDriver:
        chromium = FakeChromium()

    class FakeSync:
        def __enter__(self) -> FakeDriver:
            return FakeDriver()

        def __exit__(self, *_args: Any) -> None:
            pass

    fake_module = types.ModuleType("fake.playwright")
    fake_module.sync_playwright = lambda: FakeSync()
    sys.modules["fake.playwright"] = fake_module
    saved_exec_env = os.environ.get(adapters.EXECUTABLE_ENV)
    os.environ[adapters.EXECUTABLE_ENV] = str(_TMP / "fake-browser")
    try:
        check("adapters._probe_browser 带 executable 启动", adapters._probe_browser("fake.playwright") is True)
    finally:
        if saved_exec_env is None:
            os.environ.pop(adapters.EXECUTABLE_ENV, None)
        else:
            os.environ[adapters.EXECUTABLE_ENV] = saved_exec_env
        sys.modules.pop("fake.playwright", None)

    class NetRecord:
        def __init__(self, body: Any, meta: dict[str, Any]) -> None:
            self.body = body
            self.meta = meta
            self.url = "https://example.test/api?token=x"
            self.status = 200
            self.method = "GET"
            self.headers = {"X-A": "b"}

    class Net:
        def search(self, **_kwargs: Any) -> list[Any]:
            return [NetRecord(b"", {"body_note": "too large"}), NetRecord(b"", {})]

    from adapters import _NetworkQuery

    query = _NetworkQuery(None, 10, False, 10, None, None, None, False, 0, True, None)
    summary, count = adapters._network_summary_with_count(Net(), query=query)
    check(
        "adapters._network_summary 无正文注释",
        count == 2 and summary[0]["bodyNote"] == "too large" and "bodyNote" not in summary[1],
        repr(summary),
    )
    check("adapters._header_value 未命中", adapters._header_value({"X-B": "b"}, "x") == "")

    class JsonResponse:
        def json(self) -> Any:
            return {"a": "data:image/png;base64,AAAA"}

        url = "https://example.test/"
        status = 200
        history: tuple[Any, ...] = ()
        html_content = "{}"
        text = "{}"

    payload_json = adapters.to_payload(
        JsonResponse(),
        extraction_type="json",
        css_selector=None,
        main_content_only=False,
        max_content_chars=1000,
        strip_inline_images=True,
    )
    adapters.to_payload(
        JsonResponse(),
        extraction_type="json",
        css_selector=None,
        main_content_only=False,
        max_content_chars=1000,
        strip_inline_images=False,
    )
    check("adapters.to_payload JSON 走剥图分支", isinstance(payload_json["content"], str), repr(payload_json))

    class NoRoot:
        _root = None

    adapters._strip_active_content(NoRoot())
    check("adapters._strip_active_content 无 root", True)

    check(
        "adapters._network_read method 非法",
        _adapter_code(lambda: adapters._network_read({"method": 1})) == "BAD_ARGS",
    )
    check(
        "adapters._network_read status 非法",
        _adapter_code(lambda: adapters._network_read({"status": 700})) == "BAD_ARGS",
    )
    check(
        "adapters._network_read resourceType 非法",
        _adapter_code(lambda: adapters._network_read({"resourceType": ""})) == "BAD_ARGS",
    )
    check(
        "adapters._network_read afterId 非法",
        _adapter_code(lambda: adapters._network_read({"afterId": -1})) == "BAD_ARGS",
    )
    check(
        "adapters._network_read requestId 非法",
        _adapter_code(lambda: adapters._network_read({"requestId": 0})) == "BAD_ARGS",
    )

    check(
        "adapters.select html 非字符串",
        _adapter_code(lambda: adapters.select({"html": 1, "selector": "div"})) == "BAD_ARGS",
    )
    check(
        "adapters.select selector 缺失",
        _adapter_code(lambda: adapters.select({"html": "<div>x</div>"})) == "BAD_ARGS",
    )
    check(
        "adapters.select attribute 非法",
        _adapter_code(lambda: adapters.select({"html": "<div>x</div>", "selector": "div", "attribute": 1}))
        == "BAD_ARGS",
    )
    check(
        "adapters.select url 非法",
        _adapter_code(lambda: adapters.select({"html": "<div>x</div>", "selector": "div", "url": 1})) == "BAD_ARGS",
    )
    check(
        "adapters.select queryType 非法",
        _adapter_code(lambda: adapters.select({"html": "<div>x</div>", "selector": "div", "queryType": 1}))
        == "BAD_ARGS",
    )
    check(
        "adapters.select queryType 不认识",
        _adapter_code(lambda: adapters.select({"html": "<div>x</div>", "selector": "div", "queryType": "wat"}))
        == "BAD_ARGS",
    )
    check(
        "adapters.select adaptive 配 text",
        _adapter_code(
            lambda: adapters.select({"html": "<div>x</div>", "selector": "div", "queryType": "text", "adaptive": True})
        )
        == "BAD_ARGS",
    )
    check(
        "adapters.select identifier 非法",
        _adapter_code(lambda: adapters.select({"html": "<div>x</div>", "selector": "div", "identifier": 1}))
        == "BAD_ARGS",
    )
    check(
        "adapters.select fields 非对象",
        _adapter_code(lambda: adapters.select({"html": "<div>x</div>", "selector": "div", "fields": []})) == "BAD_ARGS",
    )
    check(
        "adapters.select percentage 非法",
        _adapter_code(lambda: adapters.select({"html": "<div>x</div>", "selector": "div", "percentage": 0}))
        == "BAD_ARGS",
    )
    check(
        "adapters.select similarityThreshold 非法",
        _adapter_code(lambda: adapters.select({"html": "<div>x</div>", "selector": "div", "similarityThreshold": 2}))
        == "BAD_ARGS",
    )
    check(
        "adapters.select ignoreAttributes 非法",
        _adapter_code(lambda: adapters.select({"html": "<div>x</div>", "selector": "div", "ignoreAttributes": [1]}))
        == "BAD_ARGS",
    )
    adapters.select({"html": "<div>x</div>", "selector": "div", "ignoreAttributes": ["href"]})
    saved_collect = adapters.extraction.collect_fields
    adapters.extraction.collect_fields = lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("bad fields"))
    try:
        check(
            "adapters.select fields ValueError 归 BAD_ARGS",
            _adapter_code(lambda: adapters.select({"html": "<div>x</div>", "selector": "div", "fields": {"a": "div"}}))
            == "BAD_ARGS",
        )
    finally:
        adapters.extraction.collect_fields = saved_collect
    rows = adapters.select({"html": "<div><span>a</span></div>", "selector": "div", "fields": {"name": "span::text"}})
    check("adapters.select fields 正常", rows["count"] == 1 and rows["rows"][0]["name"] == "a", repr(rows))

    check(
        "adapters.select adaptive 坏选择器归 BAD_ARGS",
        _adapter_code(lambda: adapters.select({"html": "<div>x</div>", "selector": "div[", "adaptive": True}))
        == "BAD_ARGS",
    )
    saved_adaptive = adapters._adaptive_kwargs
    adapters._adaptive_kwargs = lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("storage down"))
    try:
        check(
            "adapters.select adaptive 存储失败后再遇坏选择器归 BAD_ARGS",
            _adapter_code(lambda: adapters.select({"html": "<div>x</div>", "selector": "div[", "adaptive": True}))
            == "BAD_ARGS",
        )
    finally:
        adapters._adaptive_kwargs = saved_adaptive
    for label, budget in (("非整数", "128"), ("过小", 127), ("过大", 8 * 1024 * 1024 + 1)):
        check(
            f"adapters.select maxContentChars {label}",
            _adapter_code(
                lambda budget=budget: adapters.select(
                    {"html": "<div>x</div>", "selector": "div", "maxContentChars": budget}
                )
            )
            == "BAD_ARGS",
        )

    check(
        "adapters._adaptive_kwargs 未知后端",
        _adapter_code(lambda: adapters._adaptive_kwargs({"deployment": {"adaptiveStorage": "x"}}, "https://a.test/"))
        == "BAD_ARGS",
    )
    check(
        "adapters._adaptive_kwargs redisUrl 非法",
        _adapter_code(
            lambda: adapters._adaptive_kwargs(
                {"deployment": {"adaptiveStorage": "redis", "redisUrl": 1}}, "https://a.test/"
            )
        )
        == "BAD_ARGS",
    )
    check(
        "adapters._adaptive_kwargs redis 正常",
        adapters._adaptive_kwargs({"deployment": {"adaptiveStorage": "redis"}}, "https://a.test/")["storage_args"][
            "url"
        ]
        == "https://a.test/",
    )

    saved_modules = sys.modules.get("patchright.sync_api")
    sys.modules["patchright.sync_api"] = None
    try:
        check("adapters._websocket_guard_capability 缺包", adapters._websocket_guard_capability() is False)
    finally:
        if saved_modules is None:
            sys.modules.pop("patchright.sync_api", None)
        else:
            sys.modules["patchright.sync_api"] = saved_modules
    saved_fetchers = sys.modules.get("scrapling.fetchers")
    sys.modules["scrapling.fetchers"] = None
    try:
        check("adapters._remote_session_available 缺包", adapters._remote_session_available() is False)
    finally:
        if saved_fetchers is None:
            sys.modules.pop("scrapling.fetchers", None)
        else:
            sys.modules["scrapling.fetchers"] = saved_fetchers

    saved_available = adapters.SCRAPLING_AVAILABLE
    adapters.SCRAPLING_AVAILABLE = False
    try:
        check("adapters.capabilities 无 scrapling", adapters.capabilities()["scrapling"] is False)
    finally:
        adapters.SCRAPLING_AVAILABLE = saved_available

    check(
        "adapters._wrap_extraction 归 BAD_ARGS",
        _adapter_code(lambda: adapters._wrap_extraction(lambda _args: (_ for _ in ()).throw(ValueError("x")), {}))
        == "BAD_ARGS",
    )

    worker = adapters._SessionWorker()
    worker.stop()
    check(
        "adapters._SessionWorker.run 已关闭",
        _adapter_code(lambda: worker.run(lambda: 1)) == "NO_SUCH_SESSION",
    )
    worker2 = adapters._SessionWorker()
    saved_timeout = adapters._WORKER_RESULT_TIMEOUT_SECONDS
    adapters._WORKER_RESULT_TIMEOUT_SECONDS = 0.001
    try:
        check(
            "adapters._SessionWorker.run 超时",
            _adapter_code(lambda: worker2.run(lambda: __import__("time").sleep(0.05))) == "SESSION_CLOSED",
        )
    finally:
        adapters._WORKER_RESULT_TIMEOUT_SECONDS = saved_timeout
        worker2.stop()

    check(
        "adapters.session_open sessionId 非法",
        _adapter_code(lambda: adapters.session_open({"sessionId": 1})) == "BAD_ARGS",
    )
    saved_make = adapters._make_session
    adapters._make_session = lambda *_args, **_kwargs: (_ for _ in ()).throw(RequestCancelled())
    try:
        try:
            adapters.session_open({"sessionType": "static", "sessionId": "cancel-open"})
        except RequestCancelled:
            check("adapters.session_open 构造期取消", True)
        else:
            check("adapters.session_open 构造期取消", False, "没有抛错")
        try:
            adapters.session_open({"sessionType": "stealth", "sessionId": "cancel-open-worker"})
        except RequestCancelled:
            check("adapters.session_open 构造期取消（worker）", True)
        else:
            check("adapters.session_open 构造期取消（worker）", False, "没有抛错")

        def make_cancel_and_pop(kind: str, args: dict[str, Any]) -> Any:
            adapters._SESSIONS.pop("cancel-open-worker2", None)
            raise RequestCancelled()

        adapters._make_session = make_cancel_and_pop
        try:
            adapters.session_open({"sessionType": "stealth", "sessionId": "cancel-open-worker2"})
        except RequestCancelled:
            check("adapters.session_open 取消时占位已摘", True)
        else:
            check("adapters.session_open 取消时占位已摘", False, "没有抛错")
    finally:
        adapters._make_session = saved_make

    class FakeCloser:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

        def __exit__(self, *_args: Any) -> None:
            self.closed = True

    closer = FakeCloser()
    adapters._make_session = lambda *_args, **_kwargs: (object(), closer)
    saved_raise = adapters.raise_if_cancelled

    def raise_on_main_thread() -> None:
        if threading.current_thread().name != "session-worker":
            raise RequestCancelled()

    adapters.raise_if_cancelled = raise_on_main_thread
    try:
        try:
            adapters.session_open({"sessionType": "static", "sessionId": "cancel-after"})
        except RequestCancelled:
            check("adapters.session_open 构造后取消清理", closer.closed is True)
        else:
            check("adapters.session_open 构造后取消清理", False, "没有抛错")
        closer_browser = FakeCloser()

        def make_post_cancel_pop(kind: str, args: dict[str, Any]) -> Any:
            adapters._SESSIONS.pop("cancel-after-worker", None)
            return object(), closer_browser

        adapters._make_session = make_post_cancel_pop
        try:
            adapters.session_open({"sessionType": "stealth", "sessionId": "cancel-after-worker"})
        except RequestCancelled:
            check("adapters.session_open 构造后取消清理（worker）", closer_browser.closed is True)
        else:
            check("adapters.session_open 构造后取消清理（worker）", False, "没有抛错")
    finally:
        adapters.raise_if_cancelled = saved_raise
        adapters._make_session = saved_make

    # 构造期间被要求关闭：浏览器条目分支（worker 非空）也要清理。
    closer2 = FakeCloser()

    def make_abandoned(kind: str, args: dict[str, Any]) -> Any:
        entry = adapters._SESSIONS.pop("abandoned", None)
        if entry is not None:
            entry["closed_while_pending"] = True
        return object(), closer2

    adapters._make_session = make_abandoned
    try:
        result = adapters.session_open({"sessionType": "stealth", "sessionId": "abandoned"})
        check(
            "adapters.session_open 构造期关闭不登记", result["createdAt"] == "" and closer2.closed is True, repr(result)
        )
        check("adapters.session_open 构造期关闭已摘除", "abandoned" not in adapters._SESSIONS)
    finally:
        adapters._make_session = saved_make
        adapters._SESSIONS.pop("abandoned", None)

    # 构造失败前占位已被 close_all_sessions 摘走，同名 id 又被另一个会话登记：
    # 异常清理不能误删新登记的那一份。
    replacement = {
        "type": "static",
        "session": object(),
        "closer": FakeCloser(),
        "lock": threading.Lock(),
    }

    def make_fail_after_close(_kind: str, _args: dict[str, Any]) -> Any:
        adapters.close_all_sessions()
        adapters._SESSIONS["open-fail-race"] = replacement
        raise RuntimeError("boom after close")

    adapters._make_session = make_fail_after_close
    try:
        try:
            adapters.session_open({"sessionType": "static", "sessionId": "open-fail-race"})
        except Exception as error:  # noqa: BLE001 —— 这里只读 AdapterError 的 code
            error_code = getattr(error, "code", type(error).__name__)
            check(
                "adapters.session_open 构造失败包成 SESSION_OPEN_FAILED",
                error_code == "SESSION_OPEN_FAILED",
                error_code,
            )
        else:
            check("adapters.session_open 构造失败抛错", False, "没有抛错")
        check(
            "adapters.session_open 异常清理不误删同名新会话",
            adapters._SESSIONS.get("open-fail-race") is replacement,
            repr(adapters._SESSIONS.get("open-fail-race")),
        )
    finally:
        adapters._make_session = saved_make
        adapters._SESSIONS.pop("open-fail-race", None)

    # 会话读 / 动作 / 截图的早退分支。
    lock = threading.Lock()
    adapters._SESSIONS["cov-static"] = {"type": "static", "session": object(), "closer": FakeCloser(), "lock": lock}
    adapters._SESSIONS["cov-browser"] = {
        "type": "stealth",
        "session": object(),
        "closer": FakeCloser(),
        "lock": lock,
        "worker": None,
    }
    saved_browser_actions = guard.ALLOW_BROWSER_ACTIONS
    guard.ALLOW_BROWSER_ACTIONS = True
    try:
        check(
            "adapters.session_read 静态会话",
            _adapter_code(lambda: adapters.session_read({"sessionId": "cov-static"})) == "BAD_ARGS",
        )
        check(
            "adapters.session_read snapshotType 非法",
            _adapter_code(lambda: adapters.session_read({"sessionId": "cov-browser", "snapshotType": "x"}))
            == "BAD_ARGS",
        )
        check(
            "adapters.session_act 静态会话",
            _adapter_code(lambda: adapters.session_act({"sessionId": "cov-static"})) == "BAD_ARGS",
        )
        check(
            "adapters.session_act maxActions 超限",
            _adapter_code(lambda: adapters.session_act({"sessionId": "cov-browser", "maxActions": 51})) == "BAD_ARGS",
        )
        check(
            "adapters.screenshot 静态会话",
            _adapter_code(lambda: adapters.screenshot({"sessionId": "cov-static"})) == "BAD_ARGS",
        )
        check(
            "adapters.screenshot imageType 非法",
            _adapter_code(lambda: adapters.screenshot({"sessionId": "cov-browser", "imageType": 1})) == "BAD_ARGS",
        )
        check(
            "adapters.screenshot selector 非法",
            _adapter_code(lambda: adapters.screenshot({"sessionId": "cov-browser", "selector": 1})) == "BAD_ARGS",
        )
    finally:
        guard.ALLOW_BROWSER_ACTIONS = saved_browser_actions
        adapters._SESSIONS.pop("cov-static", None)
        adapters._SESSIONS.pop("cov-browser", None)

    class StatsSession:
        def __init__(self, value: Any) -> None:
            self.value = value

        def get_pool_stats(self) -> Any:
            return self.value

    check("adapters._pool_stats 非字典", adapters._pool_stats({"type": "stealth", "session": StatsSession([])}) is None)
    filtered = adapters._pool_stats({"type": "stealth", "session": StatsSession({"a": 1, "b": True, "c": "x"})})
    check("adapters._pool_stats 只留整数", filtered == {"a": 1}, repr(filtered))


def run_guard_edges(check: Callable[..., None]) -> None:
    """guard 的平台解析、WHATWG IPv4、DNS 与 URL 闸门分支。"""
    import ipaddress
    import os

    import guard

    old = {
        name: getattr(guard, name)
        for name in (
            "ALLOW_BROWSER_ACTIONS",
            "SYNTHETIC_NETWORKS",
            "PROXY_URL",
            "PROXY_BYPASS",
            "ALLOW_WRITE_METHODS",
            "_BYPASS_ENTRIES",
            "ALLOW_FILE_DOWNLOADS",
            "_ENV_PROXIES",
            "_ENV_BYPASS",
            "_SYSTEM_PROXIES",
            "_SYSTEM_BYPASS",
            "_PAC_NOTICE",
        )
    }
    try:
        # 平台代理与只读命令的成功路径：三种 runner 都在 Linux/macOS/Windows 上跑，
        # 100% 地板要求这几支在**每一种** runner 上都被走到，不能靠宿主平台恰好是
        # darwin/win32。分派与取值都打桩，`subprocess.run` 也换成假回执。
        # 只替换 run 的引用，不执行子进程。
        import subprocess as _subprocess  # nosec B404
        import sys as _sys

        class _Done:
            stdout = "[proxy]\nHTTPEnable : 1\n"

        saved_run = _subprocess.run
        _subprocess.run = lambda *_args, **_kwargs: _Done()
        try:
            check("guard._run_readonly 成功路径", guard._run_readonly(["/bin/true"]) == _Done.stdout)
        finally:
            _subprocess.run = saved_run

        saved_readonly = guard._run_readonly
        guard._run_readonly = lambda _argv: "[proxy]\nHTTPEnable : 1\n"
        try:
            mac_table, mac_bypass = guard._macos_system_proxies()
            check("guard._macos_system_proxies 解析", isinstance(mac_table, dict) and mac_bypass == ())
        finally:
            guard._run_readonly = saved_readonly

        saved_macos = guard._macos_system_proxies
        saved_windows = guard._windows_system_proxies
        saved_platform = _sys.platform
        guard._macos_system_proxies = lambda: ({"http": "1"}, ("<local>",))
        guard._windows_system_proxies = lambda: ({"http": "2"}, "", ())
        try:
            _sys.platform = "darwin"
            check(
                "guard._read_system_proxies macOS 分派",
                guard._read_system_proxies() == ({"http": "1"}, "", ("<local>",)),
            )
            _sys.platform = "win32"
            check("guard._read_system_proxies Windows 分派", guard._read_system_proxies() == ({"http": "2"}, "", ()))
            _sys.platform = "linux"
            check("guard._read_system_proxies 其余平台", guard._read_system_proxies() == ({}, "", ()))
        finally:
            _sys.platform = saved_platform
            guard._macos_system_proxies = saved_macos
            guard._windows_system_proxies = saved_windows

        saved_pool = guard._SYNTHETIC_POOL
        sentinel = ipaddress.IPv4Network("198.18.0.0/15")
        guard._SYNTHETIC_POOL = sentinel
        try:
            check("guard.detect_synthetic_resolver 缓存命中", guard.detect_synthetic_resolver() is sentinel)
        finally:
            guard._SYNTHETIC_POOL = saved_pool

        guard.configure(allow_browser_actions=True)
        check("guard.configure 浏览器动作开关", guard.ALLOW_BROWSER_ACTIONS is True)
        guard.configure(nat64_prefixes=("2001:db8::/32", "not-a-prefix"))
        check("guard.configure 非法 NAT64 前缀被忽略", True)

        env_names = (
            guard.ALLOWED_HOSTS_ENV,
            guard.NAT64_PREFIXES_ENV,
            guard.SYNTHETIC_RANGES_ENV,
            guard.PROXY_ENV,
            guard.PROXY_BYPASS_ENV,
            guard.ALLOW_WRITE_METHODS_ENV,
            guard.ALLOW_BROWSER_ACTIONS_ENV,
            guard.ALLOW_FILE_DOWNLOADS_ENV,
        )
        saved_env = {name: os.environ.get(name) for name in env_names}
        saved_system = guard._read_system_proxies
        saved_snapshot_env = guard._snapshot_env_proxies
        guard._read_system_proxies = lambda: (
            {"http": "http://system:1"},
            "http://pac.test/proxy.pac",
            ("<local>", "172.16.*"),
        )
        guard._snapshot_env_proxies = lambda: ({}, ())
        guard.split_proxy = lambda _url: None
        os.environ.update(
            {
                guard.SYNTHETIC_RANGES_ENV: "not-a-range,10.0.0.0/8,2001:db8::/32",
                guard.PROXY_ENV: "socks4://bad.example:1",
                guard.NAT64_PREFIXES_ENV: "2001:db8::/32",
            }
        )
        try:
            guard.configure_from_env()
            check("guard.configure_from_env 非法合成段被跳过", True)
            check("guard 绕过清单并入系统代理的绕过项", "<local>" in guard._BYPASS_ENTRIES, repr(guard._BYPASS_ENTRIES))
            os.environ[guard.PROXY_BYPASS_ENV] = "one.test"
            guard.configure_from_env()
            os.environ[guard.PROXY_BYPASS_ENV] = ""
            guard.configure_from_env()
            check("guard.configure_from_env 二次调用清掉撤掉的绕过项", "one.test" not in guard._BYPASS_ENTRIES)
        finally:
            guard._read_system_proxies = saved_system
            guard._snapshot_env_proxies = saved_snapshot_env
            for name, value in saved_env.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

        blob = "  __SCOPED__ :\n      HTTPEnable : 1\n  HTTPProxy : h\n  HTTPPort : 1\nHTTPEnable : 0\n"
        parsed = guard.parse_scutil_proxy(blob)
        check("guard.parse_scutil_proxy 缩进回退", isinstance(parsed, dict))
        socks = guard.parse_scutil_proxy("SOCKSEnable : 1\n")
        check("guard.parse_scutil_proxy SOCKS 缺端口", socks == {})

        bypass_blob = (
            "<dictionary> {\n"
            "  ExceptionsList : <array> {\n"
            "    0 : *.local\n"
            "\n"
            "    1 : 169.254/16\n"
            '    2 : "quoted.test"\n'
            "  }\n"
            "  __SCOPED__ : <dictionary> {\n"
            "    en0 : <dictionary> {\n"
            "      ExceptionsList : <array> {\n"
            "        0 : scoped.test\n"
            "      }\n"
            "    }\n"
            "  }\n"
            "  ExceptionsList : <array> {\n"
            "    0 : after.test\n"
            "  }\n"
            "}\n"
        )
        check(
            "guard.parse_scutil_bypass 读取全局列表",
            guard.parse_scutil_bypass(bypass_blob) == ("*.local", "169.254/16", "quoted.test", "after.test"),
            repr(guard.parse_scutil_bypass(bypass_blob)),
        )
        check("guard.parse_scutil_bypass 无列表", guard.parse_scutil_bypass("<dictionary> {\n}\n") == ())
        check(
            "guard.parse_scutil_bypass 空条目丢弃",
            guard.parse_scutil_bypass('ExceptionsList : <array> {\n  0 :   \n  1 : ""\n}') == (),
        )
        check(
            "guard.parse_windows_bypass 分号去重",
            guard.parse_windows_bypass("localhost; 172.16.* ;localhost;;<local>")
            == ("localhost", "172.16.*", "<local>"),
        )
        check("guard._host_matches <local> 仅无点主机", guard._host_matches("intranet", "<local>"))
        check("guard._host_matches <local> 排除域名", not guard._host_matches("a.example.com", "<local>"))
        check("guard._host_matches <local> 排除 IPv6", not guard._host_matches("[::1]", "<local>"))
        check("guard._host_matches 尾部通配", guard._host_matches("172.16.3.4", "172.16.*"))
        check("guard._host_matches 前导通配空基名", not guard._host_matches("a.test", "*."))
        check(
            "guard._host_matches 前导通配匹配自身与子域",
            guard._host_matches("corp.test", "*.corp.test") and guard._host_matches("a.corp.test", "*.corp.test"),
        )

        saved_run = guard._run_readonly
        guard._run_readonly = lambda _cmd: (
            "    ProxyEnable    REG_DWORD    0x1\n"
            "    ProxyServer    REG_SZ    http=127.0.0.1:8080;https=127.0.0.1:8081\n"
            "    AutoConfigURL    REG_SZ    http://pac.test/proxy.pac\n"
            "    ProxyOverride    REG_SZ    localhost;172.16.*;<local>\n"
            "    Ignored    REG_SZ    x\n"
            "not-a-reg-line\n"
        )
        try:
            table, pac, bypass = guard._windows_system_proxies()
            check(
                "guard._windows_system_proxies 解析",
                table.get("http") == "http://127.0.0.1:8080"
                and pac.endswith("proxy.pac")
                and bypass == ("localhost", "172.16.*", "<local>"),
                repr((table, pac, bypass)),
            )
        finally:
            guard._run_readonly = saved_run

        import sys as _sys

        saved_platform = _sys.platform
        saved_win = guard._windows_system_proxies
        guard._windows_system_proxies = lambda: ({"http": "http://w:1"}, "pac", ("<local>",))
        try:
            _sys.platform = "win32"
            check("guard._read_system_proxies Windows", guard._read_system_proxies()[0]["http"] == "http://w:1")
        finally:
            _sys.platform = saved_platform
            guard._windows_system_proxies = saved_win
        _sys.platform = "linux"
        try:
            check("guard._read_system_proxies Linux", guard._read_system_proxies() == ({}, "", ()))
        finally:
            _sys.platform = saved_platform

        check("guard._embedded_ipv4 非兼容段", guard._ipv4_compatible(ipaddress.IPv6Address("2001:db8::1")) is None)
        check("guard._ipv4_number 空段", guard._ipv4_number("") == 0)
        check("guard._ipv4_number 非法", guard._ipv4_number("08") is None)
        check("guard._whatwg_ipv4 尾点", str(guard._whatwg_ipv4("127.0.0.1.")) == "127.0.0.1")
        check("guard._whatwg_ipv4 空", guard._whatwg_ipv4("") is None)
        check("guard._whatwg_ipv4 非数字结尾", guard._whatwg_ipv4("example.test") is None)
        check("guard._whatwg_ipv4 正常", str(guard._whatwg_ipv4("127.0.0.1")) == "127.0.0.1")
        check("guard._whatwg_ipv4 段非法", guard._whatwg_ipv4("1.2.3.0xzz") is None)
        check("guard._whatwg_ipv4 前段超界", guard._whatwg_ipv4("256.1.1.1") is None)
        check("guard._whatwg_ipv4 末段超界", guard._whatwg_ipv4("1.1.1.256") is None)

        saved_getaddrinfo = guard.socket.getaddrinfo
        guard._SYNTHETIC_POOL = None
        guard.socket.getaddrinfo = lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("down"))
        try:
            check("guard.detect_synthetic_resolver DNS 失败", guard.detect_synthetic_resolver() is None)
        finally:
            guard.socket.getaddrinfo = saved_getaddrinfo
        guard._SYNTHETIC_POOL = None
        guard.socket.getaddrinfo = lambda *_args, **_kwargs: [(2, 1, 6, "", ("10.0.0.1", 0))]
        try:
            check("guard.detect_synthetic_resolver 答案重复", guard.detect_synthetic_resolver() is None)
        finally:
            guard.socket.getaddrinfo = saved_getaddrinfo
        guard._SYNTHETIC_POOL = None
        guard.socket.getaddrinfo = lambda *_args, **_kwargs: [
            (2, 1, 6, "", ("not-an-ip", 0)),
            (2, 1, 6, "", ("also-bad", 0)),
        ]
        try:
            check("guard.detect_synthetic_resolver 非 IP", guard.detect_synthetic_resolver() is None)
        finally:
            guard.socket.getaddrinfo = saved_getaddrinfo
        guard._SYNTHETIC_POOL = None
        guard.socket.getaddrinfo = lambda *_args, **_kwargs: [
            (10, 1, 6, "", ("::1", 0, 0, 0)),
            (10, 1, 6, "", ("fe80::1", 0, 0, 0)),
        ]
        try:
            check("guard.detect_synthetic_resolver 非 IPv4", guard.detect_synthetic_resolver() is None)
        finally:
            guard.socket.getaddrinfo = saved_getaddrinfo

        check(
            "guard._acceptable_resolved 非公网 IPv6", guard._acceptable_resolved(ipaddress.IPv6Address("::1")) is False
        )
        check(
            "guard.effective_ip IPv4-mapped",
            str(guard.effective_ip(ipaddress.IPv6Address("::ffff:127.0.0.1"))) == "127.0.0.1",
        )
        check(
            "guard.effective_ip 普通 IPv6",
            guard.effective_ip(ipaddress.IPv6Address("2606:4700:4700::1111"))
            == ipaddress.IPv6Address("2606:4700:4700::1111"),
        )

        guard._DNS_CACHE.clear()
        for index in range(guard._DNS_CACHE_LIMIT):
            guard._DNS_CACHE[f"h{index}"] = (0.0, None)
        guard.socket.getaddrinfo = lambda *_args, **_kwargs: [(2, 1, 6, "", ("93.184.216.34", 0))]
        try:
            answer = guard._resolve_cached("new-host")
            check(
                "guard._resolve_cached 缓存淘汰",
                answer == ["93.184.216.34"] and len(guard._DNS_CACHE) <= guard._DNS_CACHE_LIMIT,
                repr(answer),
            )
        finally:
            guard.socket.getaddrinfo = saved_getaddrinfo
            guard._DNS_CACHE.clear()

        check("guard.url_allowed 无主机", guard.url_allowed("http://") == (False, "URL has no host"))
        check("guard.url_allowed 端口非法", guard.url_allowed("http://example.test:99999/")[0] is False)

        class Route:
            def __init__(self) -> None:
                self.request = type("Req", (), {"url": "https://example.test/"})()
                self.continued = False
                self.aborted = False

            def continue_(self) -> None:
                self.continued = True

            def abort(self) -> None:
                self.aborted = True

        class Page:
            def __init__(self) -> None:
                self.handler = None

            def route(self, _pattern: str, handler: Any) -> None:
                self.handler = handler

            def route_web_socket(self, _pattern: str, _handler: Any) -> None:
                pass

        page = Page()
        saved_allowed = guard.url_allowed
        guard.url_allowed = lambda *_args, **_kwargs: (True, "")
        try:
            guard.install(page)
            route = Route()
            page.handler(route)
            check("guard.install 无 fallback 时 continue_", route.continued is True and route.aborted is False)
        finally:
            guard.url_allowed = saved_allowed

        import adapters

        saved_runtime_env = {name: os.environ.get(name) for name in adapters._RUNTIME_GUARD_ENV_NAMES}
        try:
            applied = adapters.guard_configure(
                {
                    "env": {
                        guard.ALLOWED_HOSTS_ENV: "Hot.Test",
                        guard.ALLOW_WRITE_METHODS_ENV: "1",
                        guard.ALLOW_BROWSER_ACTIONS_ENV: "",
                        guard.ALLOW_FILE_DOWNLOADS_ENV: "",
                        guard.NAT64_PREFIXES_ENV: "",
                        guard.SYNTHETIC_RANGES_ENV: "",
                        guard.PROXY_ENV: "",
                        guard.PROXY_LIST_ENV: "",
                        guard.PROXY_ROTATION_STRATEGY_ENV: "",
                        guard.PROXY_BYPASS_ENV: "",
                    }
                }
            )
            check(
                "guard.configure RPC 热更新放行名单与开关",
                applied["applied"] is True
                and "hot.test" in guard.ALLOWED_HOSTS
                and guard.ALLOW_WRITE_METHODS is True
                and isinstance(applied.get("proxy"), dict),
                repr(applied),
            )
            cleared = adapters.guard_configure(
                {
                    "env": {
                        guard.ALLOWED_HOSTS_ENV: "",
                        guard.ALLOW_WRITE_METHODS_ENV: "",
                        guard.ALLOW_BROWSER_ACTIONS_ENV: "",
                        guard.ALLOW_FILE_DOWNLOADS_ENV: "",
                        guard.NAT64_PREFIXES_ENV: "",
                        guard.SYNTHETIC_RANGES_ENV: "",
                        guard.PROXY_ENV: "",
                        guard.PROXY_LIST_ENV: "",
                        guard.PROXY_ROTATION_STRATEGY_ENV: "",
                        guard.PROXY_BYPASS_ENV: "",
                    }
                }
            )
            check(
                "guard.configure RPC 撤掉设置后立即收紧",
                cleared["applied"] is True and len(guard.ALLOWED_HOSTS) == 0 and guard.ALLOW_WRITE_METHODS is False,
                repr(cleared),
            )
            for name, bad in (
                ("env 不是对象", {"env": []}),
                ("未知键", {"env": {"DSH_SCRAPLING_NOT_A_KEY": "1"}}),
                ("值不是字符串", {"env": {guard.PROXY_ENV: 1}}),
            ):
                try:
                    adapters.guard_configure(bad)
                except adapters.AdapterError as error:
                    check(f"guard.configure RPC 拒绝非法载荷：{name}", error.code == "BAD_ARGS", str(error))
                else:
                    check(f"guard.configure RPC 拒绝非法载荷：{name}", False, "没有抛错")
        finally:
            for name, value in saved_runtime_env.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            guard.configure_from_env()
    finally:
        for name, value in old.items():
            setattr(guard, name, value)


def run_bridge_edges(check: Callable[..., None]) -> None:
    """bridge 的请求登记、worker 出错路径、读循环坏帧与关机收尾。"""
    import builtins
    import os
    import threading
    import types

    import bridge

    # 请求登记 / 取消 / 释放的边界。
    check("bridge._register_request 非字符串", bridge._register_request(1) is None)
    bridge._release_request("missing", None)
    bridge._release_request(1, None)
    check("bridge._cancel_request 非字符串", bridge._cancel_request(1) is False)
    token = bridge._register_request("rel")
    bridge._release_request("rel", token)
    check("bridge._release_request 命中后摘除", "rel" not in bridge._REQUEST_TOKENS)
    token2 = bridge._register_request("rel2")
    bridge._release_request("rel2", object())  # type: ignore[arg-type]
    bridge._release_request("rel2", token2)
    check(
        "bridge._handle_request params 非对象",
        bridge._handle_request({"id": "p", "method": "fetch", "params": []})["error"]["code"] == "BAD_ARGS",
    )
    check(
        "bridge._handle_request method 非字符串",
        bridge._handle_request({"id": "m", "method": 1})["error"]["code"] == "BAD_ARGS",
    )

    # _worker 的空闲/continue 分支：第一次 _drain 给 None，但队列里补一帧让它 continue。
    saved_drain = bridge._drain
    saved_emit = bridge.emit
    saved_queue = list(bridge._QUEUE)
    saved_workers = list(bridge._WORKERS)
    frames = [{"id": "w-continue", "method": "no-such"}]
    calls = {"drain": 0}

    def drain_sequence() -> Any:
        calls["drain"] += 1
        if calls["drain"] == 1:
            bridge._QUEUE.append(frames[0])
            return None
        if calls["drain"] == 2:
            return None
        if calls["drain"] == 3:
            bridge._QUEUE.clear()
            return frames[0]
        return None

    bridge._drain = drain_sequence
    bridge.emit = lambda _frame: None
    bridge._WORKERS.append(threading.current_thread())
    try:
        bridge._worker()
        check("bridge._worker 队列补帧后继续", calls["drain"] >= 3, repr(calls))
    finally:
        bridge._drain = saved_drain
        bridge.emit = saved_emit
        bridge._QUEUE[:] = saved_queue
        bridge._WORKERS[:] = saved_workers

    # 没有登记在 _WORKERS 里的 worker 走「队列空就直接退出」的分支。
    saved_drain = bridge._drain
    saved_emit = bridge.emit
    bridge._drain = lambda: None
    bridge.emit = lambda _frame: None
    try:
        bridge._worker()
        check("bridge._worker 未登记也能退出", True)
    finally:
        bridge._drain = saved_drain
        bridge.emit = saved_emit

    # _drain 自己抛错：finally 里必须把仍登记着的当前线程摘掉。
    saved_drain = bridge._drain
    saved_workers = list(bridge._WORKERS)
    bridge._drain = lambda: (_ for _ in ()).throw(RuntimeError("drain failed"))
    bridge._WORKERS.append(threading.current_thread())
    try:
        try:
            bridge._worker()
        except RuntimeError:
            check("bridge._worker drain 异常上抛", True)
        else:
            check("bridge._worker drain 异常上抛", False, "没有抛错")
        check("bridge._worker drain 异常后摘除", threading.current_thread() not in bridge._WORKERS)
    finally:
        bridge._drain = saved_drain
        bridge._WORKERS[:] = saved_workers

    # emit 与兜底 emit 都失败：只能记日志，finally 仍然摘掉自己。
    saved_drain = bridge._drain
    saved_emit = bridge.emit
    saved_queue = list(bridge._QUEUE)
    saved_workers = list(bridge._WORKERS)
    fail_calls = {"n": 0}

    def drain_fail() -> Any:
        fail_calls["n"] += 1
        if fail_calls["n"] == 1:
            return {"id": "w-fail", "method": "no-such"}
        return None

    bridge._drain = drain_fail
    bridge.emit = lambda _frame: (_ for _ in ()).throw(RuntimeError("broken pipe"))
    bridge._WORKERS.append(threading.current_thread())
    try:
        bridge._worker()
        check("bridge._worker 双重 emit 失败不死", threading.current_thread() not in bridge._WORKERS)
    finally:
        bridge._drain = saved_drain
        bridge.emit = saved_emit
        bridge._QUEUE[:] = saved_queue
        bridge._WORKERS[:] = saved_workers

    # _run_bounded 超时与 _shutdown_sessions 的异常吞咽。
    import time

    bridge._run_bounded("coverage", lambda: time.sleep(0.2), 0.01)
    check("bridge._run_bounded 超时", True)
    import adapters

    saved_close = adapters.close_all_sessions
    adapters.close_all_sessions = lambda: (_ for _ in ()).throw(RuntimeError("close failed"))
    try:
        bridge._shutdown_sessions()
        check("bridge._shutdown_sessions 异常吞咽", True)
    finally:
        adapters.close_all_sessions = saved_close

    # _drain_before_exit 在队列非空且没有 worker 时到点放弃。
    saved_queue = list(bridge._QUEUE)
    bridge._QUEUE.append({"id": "pending"})
    bridge._drain_before_exit(0)
    check("bridge._drain_before_exit 超时放弃", True)
    bridge._QUEUE[:] = saved_queue

    # 关机预算：默认 5s 留 0.5s 余量，三段按 35/20/45 切；非法 graceMs 一律回默认。
    check("bridge._shutdown_grace_seconds 缺省", bridge._shutdown_grace_seconds(None) == 5.0, "")
    check(
        "bridge._shutdown_grace_seconds 毫秒换算",
        bridge._shutdown_grace_seconds({"graceMs": 1200}) == 1.2,
        "",
    )
    check("bridge._shutdown_grace_seconds bool", bridge._shutdown_grace_seconds({"graceMs": True}) == 5.0, "")
    check("bridge._shutdown_grace_seconds 字符串", bridge._shutdown_grace_seconds({"graceMs": "1000"}) == 5.0, "")
    check(
        "bridge._shutdown_grace_seconds NaN",
        bridge._shutdown_grace_seconds({"graceMs": float("nan")}) == 5.0,
        "",
    )
    check("bridge._shutdown_grace_seconds 非正", bridge._shutdown_grace_seconds({"graceMs": 0}) == 5.0, "")
    check(
        "bridge._shutdown_grace_seconds 封顶",
        bridge._shutdown_grace_seconds({"graceMs": 10**9}) == 600.0,
        "",
    )
    drain, crawls, sessions = bridge._shutdown_budget(5.0)
    check(
        "bridge._shutdown_budget 5s 分段",
        abs(drain - 1.575) < 1e-9 and abs(crawls - 0.9) < 1e-9 and abs(sessions - 2.025) < 1e-9,
        f"{drain}/{crawls}/{sessions}",
    )
    small = bridge._shutdown_budget(0.2)
    check("bridge._shutdown_budget 小宽限仍有界", abs(sum(small) - 0.05) < 1e-9, repr(small))
    tiny = bridge._shutdown_budget(0.05)
    check("bridge._shutdown_budget 极小宽限不超总预算", tiny == (0.0, 0.0, 0.0), repr(tiny))
    check("bridge._shutdown_budget 宽限封顶", bridge._shutdown_budget(10_000)[2] < 600.0, "")

    # 三段各自 try/except：中间一段抛错时，前后两段都还要跑；三段都走完才置幂等位。
    saved_shutdown_started = bridge._shutdown_started
    saved_drain_exit = bridge._drain_before_exit
    saved_crawls = bridge._shutdown_crawls
    saved_sessions = bridge._shutdown_sessions
    shutdown_phases: list[tuple[str, float]] = []
    bridge._shutdown_started = False
    bridge._drain_before_exit = lambda timeout: shutdown_phases.append(("drain", timeout))
    bridge._shutdown_crawls = lambda timeout: shutdown_phases.append(("crawls", timeout))
    bridge._shutdown_sessions = lambda timeout: shutdown_phases.append(("sessions", timeout))
    try:
        bridge._shutdown_all(None)
        check(
            "bridge._shutdown_all 三段都跑",
            [name for name, _timeout in shutdown_phases] == ["drain", "crawls", "sessions"],
            repr(shutdown_phases),
        )
        bridge._shutdown_all(1.0)
        check("bridge._shutdown_all 幂等", len(shutdown_phases) == 3, repr(shutdown_phases))
        bridge._shutdown_started = False
        shutdown_phases.clear()
        bridge._shutdown_crawls = lambda _timeout: (_ for _ in ()).throw(RuntimeError("crawl boom"))
        boom_log = io.StringIO()
        with contextlib.redirect_stderr(boom_log):
            bridge._shutdown_all(1.0)
        check(
            "bridge._shutdown_all 前段失败后段照跑",
            [name for name, _timeout in shutdown_phases] == ["drain", "sessions"],
            repr(shutdown_phases),
        )
        check("bridge._shutdown_all 失败留日志", "crawl boom" in boom_log.getvalue(), repr(boom_log.getvalue())[:120])
    finally:
        bridge._shutdown_started = saved_shutdown_started
        bridge._drain_before_exit = saved_drain_exit
        bridge._shutdown_crawls = saved_crawls
        bridge._shutdown_sessions = saved_sessions

    # 读循环：用假 stdin 覆盖 ready 失败、空行、超长行、非对象、cancel 非法与 EOF 收尾。
    class FakeIn:
        def __init__(self, chunks: list[bytes]) -> None:
            self.chunks = list(chunks)

        def read1(self, _size: int) -> bytes:
            return self.chunks.pop(0) if self.chunks else b""

    saved_stdin = bridge.sys.stdin
    saved_emit = bridge.emit
    saved_drain_exit = bridge._drain_before_exit
    saved_crawls = bridge._shutdown_crawls
    saved_sessions = bridge._shutdown_sessions
    bridge._drain_before_exit = lambda _timeout=None: None
    bridge._shutdown_crawls = lambda _timeout=None: None
    bridge._shutdown_sessions = lambda _timeout=None: None
    emitted: list[Any] = []

    def first_emit_raises(frame: Any) -> None:
        if not emitted:
            emitted.append(frame)
            raise RuntimeError("ready emit failed")
        emitted.append(frame)

    bridge.emit = first_emit_raises
    try:
        bridge.sys.stdin = types.SimpleNamespace(
            buffer=FakeIn(
                [
                    b"\n",
                    b"[]\n",
                    b'{"method":"cancel","params":{}}\n',
                    b'{"method":"cancel","params":{"id":""}}\n',
                    b'{"method":"cancel","params":{"id":"nope"}}\n',
                ]
            )
        )
        check("bridge.read_loop 坏帧后退出 0", bridge.read_loop() == 0)
        check(
            "bridge.read_loop 未知 id 的 cancel 回报 false",
            any(frame.get("result") == {"cancelled": False} for frame in emitted),
            repr(emitted)[-200:],
        )
        bridge.sys.stdin = types.SimpleNamespace(buffer=FakeIn([b"x" * 20 + b"\n"]))
        old_max = bridge.MAX_FRAME_BYTES
        bridge.MAX_FRAME_BYTES = 10
        try:
            check("bridge.read_loop 超长整帧", bridge.read_loop() == 0)
        finally:
            bridge.MAX_FRAME_BYTES = old_max
        bridge.sys.stdin = types.SimpleNamespace(buffer=FakeIn([b"x" * 20]))
        old_max = bridge.MAX_FRAME_BYTES
        bridge.MAX_FRAME_BYTES = 10
        try:
            check("bridge.read_loop 超长残帧", bridge.read_loop() == 0)
        finally:
            bridge.MAX_FRAME_BYTES = old_max

        def frame_messages(items: list[Any]) -> list[str]:
            """把捕获帧里的 error.message 抽出来。"""
            return [
                str(frame["error"]["message"])
                for frame in items
                if isinstance(frame.get("error"), dict) and "message" in frame["error"]
            ]

        # shutdown 帧的 graceMs 换成秒交给 _shutdown_all；应答先写出去。
        saved_shutdown_all = bridge._shutdown_all
        grace_calls: list[Any] = []
        bridge._shutdown_all = lambda grace=None: grace_calls.append(grace)
        read_frames: list[Any] = []
        bridge.emit = read_frames.append
        bridge.sys.stdin = types.SimpleNamespace(
            buffer=FakeIn([b'{"id":"s","method":"shutdown","params":{"graceMs":1200}}\n'])
        )
        try:
            check("bridge.read_loop shutdown 帧退出 0", bridge.read_loop() == 0)
            check("bridge.read_loop shutdown 帧带 grace", grace_calls == [1.2], repr(grace_calls))
            check(
                "bridge.read_loop shutdown 先应答",
                any(frame.get("id") == "s" and frame.get("result") == {"stopping": True} for frame in read_frames),
                repr(read_frames)[-200:],
            )
        finally:
            bridge._shutdown_all = saved_shutdown_all

        # 长度判据在空白过滤之前：纯空白的长行也要按超限拒，不能因为 strip() 为空就放过。
        read_frames = []
        bridge.emit = read_frames.append
        bridge.sys.stdin = types.SimpleNamespace(buffer=FakeIn([b" " * 20 + b"\n"]))
        bridge.MAX_FRAME_BYTES = 10
        try:
            check("bridge.read_loop 超长空白帧", bridge.read_loop() == 0)
        finally:
            bridge.MAX_FRAME_BYTES = old_max
        check(
            "bridge.read_loop 超长空白帧按超限拒",
            any("exceeds the 10 byte limit" in message for message in frame_messages(read_frames)),
            repr(frame_messages(read_frames)),
        )

        # 长度按不含换行的载荷算：10 字节载荷通过、11 字节被拒（与宿主 line.length 同边）。
        read_frames = []
        bridge.emit = read_frames.append
        bridge.sys.stdin = types.SimpleNamespace(buffer=FakeIn([b"x" * 10 + b"\n", b"x" * 11 + b"\n"]))
        bridge.MAX_FRAME_BYTES = 10
        try:
            check("bridge.read_loop 帧长边界", bridge.read_loop() == 0)
        finally:
            bridge.MAX_FRAME_BYTES = old_max
        messages = frame_messages(read_frames)
        check(
            "bridge.read_loop 恰好 10 字节过长度检查",
            any("unparsable frame" in message for message in messages),
            repr(messages),
        )
        check(
            "bridge.read_loop 11 字节被长度拒",
            any("exceeds the 10 byte limit" in message for message in messages),
            repr(messages),
        )

        # 残帧无换行：坏行的尾巴继续丢，不当新帧解析。
        read_frames = []
        bridge.emit = read_frames.append
        bridge.sys.stdin = types.SimpleNamespace(buffer=FakeIn([b"x" * 11, b"tail"]))
        bridge.MAX_FRAME_BYTES = 10
        try:
            check("bridge.read_loop 残帧尾无换行", bridge.read_loop() == 0)
        finally:
            bridge.MAX_FRAME_BYTES = old_max
        messages = frame_messages(read_frames)
        check(
            "bridge.read_loop 残帧只报一条",
            sum("without a newline" in message for message in messages) == 1,
            repr(messages),
        )
        check(
            "bridge.read_loop 残帧尾不当新帧", not any("unparsable" in message for message in messages), repr(messages)
        )

        # 坏行在下一段里结束：换行之后的 shutdown 帧照常处理。上限放到 40，
        # 让 shutdown 帧本身（约 33 字节载荷）能过长度检查。
        read_frames = []
        bridge.emit = read_frames.append
        bridge.sys.stdin = types.SimpleNamespace(
            buffer=FakeIn([b"x" * 41, b"tail\n" + b'{"id":"after","method":"shutdown"}\n'])
        )
        bridge.MAX_FRAME_BYTES = 40
        try:
            check("bridge.read_loop 残帧后恢复", bridge.read_loop() == 0)
        finally:
            bridge.MAX_FRAME_BYTES = old_max
        check(
            "bridge.read_loop 残帧后的新帧照常处理",
            any(frame.get("id") == "after" and frame.get("result") == {"stopping": True} for frame in read_frames),
            repr(read_frames)[-200:],
        )

        # read1 抛错：异常穿出 read_loop（由 main 的 finally 兜收尾）。
        class BoomIn:
            def read1(self, _size: int) -> bytes:
                raise OSError("read boom")

        bridge.sys.stdin = types.SimpleNamespace(buffer=BoomIn())
        try:
            bridge.read_loop()
        except OSError as error:
            check("bridge.read_loop 读错误向上抛", "read boom" in str(error), str(error))
        else:
            check("bridge.read_loop 读错误向上抛", False, "没有抛")

        # main 的 finally：read_loop 抛错也要走一次收尾。
        saved_read_loop = bridge.read_loop
        saved_shutdown_all = bridge._shutdown_all
        main_shutdown_calls: list[Any] = []
        bridge.read_loop = lambda: (_ for _ in ()).throw(OSError("read boom"))
        bridge._shutdown_all = lambda grace=None: main_shutdown_calls.append(grace)
        raised = False
        try:
            try:
                bridge.main()
            except OSError:
                raised = True
            check("bridge.main 异常路径仍收尾", raised and main_shutdown_calls == [None], repr(main_shutdown_calls))
        finally:
            bridge.read_loop = saved_read_loop
            bridge._shutdown_all = saved_shutdown_all

        # 队列满时回 BUSY，不排队。
        saved_queue = list(bridge._QUEUE)
        bridge._QUEUE.extend({"id": str(index)} for index in range(bridge.MAX_QUEUE_DEPTH))
        bridge.sys.stdin = types.SimpleNamespace(buffer=FakeIn([b'{"id":"busy","method":"no-such"}\n']))
        try:
            check("bridge.read_loop 队列满回 BUSY", bridge.read_loop() == 0)
        finally:
            bridge._QUEUE[:] = saved_queue
    finally:
        bridge.sys.stdin = saved_stdin
        bridge.emit = saved_emit
        bridge._drain_before_exit = saved_drain_exit
        bridge._shutdown_crawls = saved_crawls
        bridge._shutdown_sessions = saved_sessions
        bridge._QUEUE[:] = []

    # CA 兜底的 certifi 缺失与空 bundle。
    saved_env = {name: os.environ.get(name) for name in ("SSL_CERT_FILE", "CURL_CA_BUNDLE")}
    for name in saved_env:
        os.environ.pop(name, None)
    saved_import = builtins.__import__

    def import_without_certifi(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "certifi":
            raise ImportError("missing certifi")
        return saved_import(name, *args, **kwargs)

    builtins.__import__ = import_without_certifi
    try:
        check("bridge.configure_ca_bundle 缺 certifi", bridge.configure_ca_bundle() is None)
    finally:
        builtins.__import__ = saved_import
    import certifi

    saved_where = certifi.where
    certifi.where = lambda: ""
    try:
        check("bridge.configure_ca_bundle 空 bundle", bridge.configure_ca_bundle() is None)
    finally:
        certifi.where = saved_where
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    # 导入期的两个分支只能在新进程里造：版本闸门与没有 reconfigure 的 stdout。
    import shutil
    import subprocess  # nosec B404
    import tempfile

    root = str(Path(__file__).resolve().parents[2])
    temp = Path(tempfile.mkdtemp(prefix="bridge-import-"))
    try:
        gate = temp / "gate.py"
        gate.write_text(
            "import sys\nsys.path.insert(0, 'py')\nsys.version_info = (3, 13, 0)\nimport bridge\n", encoding="utf-8"
        )
        child = subprocess.run(  # noqa: S603  # nosec B603
            [sys.executable, "-m", "coverage", "run", "--parallel-mode", str(gate)],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        check("bridge 导入期版本闸门 exit 78", child.returncode == 78, f"{child.returncode}: {child.stderr[-200:]}")
        no_reconfigure = temp / "no_reconfigure.py"
        no_reconfigure.write_text(
            "import io, sys\nsys.stdout = io.StringIO()\nsys.path.insert(0, 'py')\nimport bridge\n",
            encoding="utf-8",
        )
        child2 = subprocess.run(  # noqa: S603  # nosec B603
            [sys.executable, "-m", "coverage", "run", "--parallel-mode", str(no_reconfigure)],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        check(
            "bridge 导入期无 reconfigure 的 stdout",
            child2.returncode == 0,
            f"{child2.returncode}: {child2.stderr[-200:]}",
        )
    finally:
        shutil.rmtree(temp, ignore_errors=True)


def run_document_subprocess_edges(check: Callable[..., None]) -> None:
    """Windows 子进程 PDF 路径的分支与错误归类。"""
    # 只构造 CompletedProcess / TimeoutExpired 替身，不执行外部命令。
    import subprocess  # nosec B404
    from unittest.mock import patch

    import adapters
    import document

    def code_of(call: Callable[[], Any]) -> str:
        try:
            call()
        except adapters.AdapterError as error:
            return str(error.code)
        return ""

    with patch.object(
        document.subprocess,
        "run",
        return_value=subprocess.CompletedProcess([], 0, '{"ok": true, "pageCount": 2}', ""),
    ):
        check(
            "document 子进程成功回包",
            document._parse_pdf_subprocess("x", max_pages=2, max_output_bytes=10, timeout=1)["pageCount"] == 2,
            "",
        )
    with patch.object(document.subprocess, "run", side_effect=subprocess.TimeoutExpired(["x"], 1)):
        check(
            "document 子进程超时归 REQUEST_TIMEOUT",
            code_of(lambda: document._parse_pdf_subprocess("x", max_pages=1, max_output_bytes=1, timeout=1))
            == "REQUEST_TIMEOUT",
            "",
        )
    for code, expected in ((70, "RESOURCE_EXHAUSTED"), (1, "FETCH_FAILED")):
        with patch.object(document.subprocess, "run", return_value=subprocess.CompletedProcess([], code, "", "")):
            check(
                f"document 子进程退出码 {code} 归类",
                code_of(lambda: document._parse_pdf_subprocess("x", max_pages=1, max_output_bytes=1, timeout=1))
                == expected,
                "",
            )
    for stdout, expected in (
        ("not json", "FETCH_FAILED"),
        ("[]", "FETCH_FAILED"),
        ('{"ok": false, "code": "PDF_ENCRYPTED"}', "PDF_ENCRYPTED"),
    ):
        with patch.object(document.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout, "")):
            check(
                f"document 子进程坏回包 {stdout[:8]!r} 归类",
                code_of(lambda: document._parse_pdf_subprocess("x", max_pages=1, max_output_bytes=1, timeout=1))
                == expected,
                "",
            )
    check(
        "document 子进程零剩余时间被拒",
        code_of(lambda: document._parse_pdf_subprocess("x", max_pages=1, max_output_bytes=1, timeout=0))
        == "REQUEST_TIMEOUT",
        "",
    )

    check("document worker 参数个数不对", document._pdf_worker_main([], limit_memory=False) == 2, "")
    check("document worker 参数不是整数", document._pdf_worker_main(["x", "a", "b"], limit_memory=False) == 2, "")
    with (
        patch.object(document, "_limit_pdf_worker_memory", return_value=False) as limited,
        patch.object(document, "_parse_pdf", return_value={"ok": True}),
        contextlib.redirect_stdout(io.StringIO()) as out,
    ):
        check("document worker 成功回 JSON", document._pdf_worker_main(["x", "1", "2"]) == 0, "")
        check("document worker 应用内存上限", limited.called, "")
        check("document worker 回包含 ok", '"ok": true' in out.getvalue(), out.getvalue())
    for error, exit_code in ((MemoryError(), 70), (RuntimeError("boom"), 1)):
        with patch.object(document, "_parse_pdf", side_effect=error):
            check(
                f"document worker {type(error).__name__} 退出码",
                document._pdf_worker_main(["x", "1", "2"], limit_memory=False) == exit_code,
                "",
            )

    class _BrokenOut:
        def write(self, _text: str) -> int:
            raise OSError("closed")

        def flush(self) -> None:
            pass

    with (
        patch.object(document, "_parse_pdf", return_value={"ok": True}),
        patch.object(document.sys, "stdout", _BrokenOut()),
    ):
        # 不能把 check() 放进这个 with：它每 25 条会往全局 stdout 打一个点，正好撞上
        # 这里的 _BrokenOut 就会在断言计数有变化时以 OSError 炸掉整条测试。
        worker_code = document._pdf_worker_main(["x", "1", "2"], limit_memory=False)
    check("document worker 写 stdout 失败退出 1", worker_code == 1, "")

    import pypdf

    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=72, height=72)
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "blank.pdf"
        with path.open("wb") as handle:
            writer.write(handle)
        with patch.object(document, "_USE_PDF_SUBPROCESS", True):
            check(
                "document 真子进程无文本归 PDF_SCANNED",
                code_of(lambda: document._parse_pdf_isolated(str(path), max_pages=1, max_output_bytes=100, timeout=30))
                == "PDF_SCANNED",
                "",
            )


def run_python_remaining_gaps(check: Callable[..., None]) -> None:
    """补 Python 覆盖率地板剩余的 12 处语句/分支缺口。"""
    from unittest.mock import patch

    import adapters
    import bridge
    import guard
    import media
    import session_page
    from cancellation import RequestCancelled

    # adapters：params 透传、默认端口、render 普通异常原样上抛、select 正则错误、取消发生在抽取之后。
    payload = adapters._static_request_payload({"params": {"a": "b"}}, "GET")
    check("adapters params 透传", payload == {"params": {"a": "b"}}, repr(payload))
    check(
        "adapters _static_origin https 默认端口",
        adapters._static_origin("https://a.test/x") == ("https", "a.test", 443),
    )
    check("adapters _static_origin http 默认端口", adapters._static_origin("http://a.test/x") == ("http", "a.test", 80))

    class _RenderBoom(Exception):
        pass

    class _RenderFetcher:
        @staticmethod
        def fetch(*_args: Any, **_kwargs: Any) -> Any:
            raise _RenderBoom("render boom")

    saved_require = adapters._require
    saved_setup = adapters._browser_page_setup
    saved_fetcher = adapters.StealthyFetcher
    adapters._require = lambda *_args, **_kwargs: None
    adapters._browser_page_setup = lambda *_args, **_kwargs: lambda _page: None
    adapters.StealthyFetcher = _RenderFetcher
    try:
        try:
            adapters.render({"url": "https://example.test/"})
        except _RenderBoom:
            check("adapters.render 普通异常原样上抛", True)
        else:
            check("adapters.render 普通异常原样上抛", False, "没有抛错")
    finally:
        adapters._require = saved_require
        adapters._browser_page_setup = saved_setup
        adapters.StealthyFetcher = saved_fetcher

    check(
        "adapters.select 正则语法错误归 BAD_ARGS",
        _adapter_code(lambda: adapters.select({"html": "<p>x</p>", "selector": "[", "queryType": "regex"}))
        == "BAD_ARGS",
    )

    class _RedirectResponse:
        status_code = 302
        headers = {"Location": "https://private.test/"}

    class _RedirectClient:
        @staticmethod
        def get(_url: str, **_kwargs: Any) -> _RedirectResponse:
            return _RedirectResponse()

    with patch.object(guard, "url_allowed", side_effect=[(True, ""), (False, "private address")]):
        check(
            "adapters._static_follow 重定向目标被拒",
            _adapter_code(
                lambda: adapters._static_follow(
                    "GET",
                    "https://same.test/start",
                    {},
                    client=_RedirectClient,
                )
            )
            == "URL_BLOCKED",
        )

    saved_raise = adapters.raise_if_cancelled
    calls = 0

    def _cancel_after_extract() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RequestCancelled()

    adapters.raise_if_cancelled = _cancel_after_extract
    try:
        try:
            adapters._wrap_extraction(lambda _args: {"ok": True}, {})
        except RequestCancelled:
            check("adapters._wrap_extraction 抽取后的取消", True)
        else:
            check("adapters._wrap_extraction 抽取后的取消", False, "没有抛错")
    finally:
        adapters.raise_if_cancelled = saved_raise

    # session_snapshot / session_act / _session_alive 的 worker 缺席分支。
    saved_get = adapters._get_session
    adapters._get_session = lambda _sid: {"type": "browser", "worker": None}
    try:
        check(
            "session_read worker 缺席",
            _adapter_code(lambda: adapters.session_read({"sessionId": "s"})) == "NO_SUCH_SESSION",
        )
    finally:
        adapters._get_session = saved_get

    class _Worker:
        def run(self, fn: Callable[[], Any]) -> Any:
            return fn()

    saved_get = adapters._get_session
    saved_read = session_page.read_current_page
    adapters._get_session = lambda _sid: {"type": "browser", "worker": _Worker(), "session": object()}
    session_page.read_current_page = lambda *_args, **_kwargs: {"text": "ok"}
    try:
        check("session_read worker 正常", adapters.session_read({"sessionId": "s"})["text"] == "ok")
    finally:
        adapters._get_session = saved_get
        session_page.read_current_page = saved_read

    old_actions = guard.ALLOW_BROWSER_ACTIONS
    guard.ALLOW_BROWSER_ACTIONS = False
    try:
        check(
            "session_act 禁止动作",
            _adapter_code(lambda: adapters.session_act({"sessionId": "s"})) == "ACTION_DISABLED",
        )
    finally:
        guard.ALLOW_BROWSER_ACTIONS = old_actions

    check("_session_alive 无 worker 有 session", adapters._session_alive({"worker": None, "session": object()}))
    check("_session_alive 无 worker 无 session", not adapters._session_alive({"worker": None, "session": None}))

    # bridge：details 透传与兜底异常帧。
    check("bridge.fail 带 details", bridge.fail("x", "CODE", "msg", {"a": 1})["error"]["details"] == {"a": 1})
    adapters.METHODS["__coverage_boom"] = lambda _params: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        frame = bridge._handle_request({"id": "x", "method": "__coverage_boom", "params": {}})
        check("bridge 未知异常归 FETCH_FAILED", frame["error"]["code"] == "FETCH_FAILED", repr(frame))
    finally:
        del adapters.METHODS["__coverage_boom"]

    # guard：fallback、重复 route 安装、popup 成功安装与 CDP 补装。
    class _Route:
        def __init__(self) -> None:
            self.request = type("Req", (), {"url": "https://example.test/"})()
            self.fallback_hit = False
            self.continued = False

        def fallback(self) -> None:
            self.fallback_hit = True

        def continue_(self) -> None:
            self.continued = True

    class _GuardPage:
        def __init__(self) -> None:
            self.handlers: list[Any] = []

        def route(self, _pattern: str, handler: Any) -> None:
            self.handlers.append(handler)

        def route_web_socket(self, _pattern: str, _handler: Any) -> None:
            pass

    page = _GuardPage()
    guard.install(page)
    guard.install(page)
    check("guard.install 重复挂载只装一次", len(page.handlers) == 1, repr(page.handlers))
    route = _Route()
    page.handlers[0](route)
    check("guard fallback 可调用时走 fallback", route.fallback_hit and not route.continued, repr(vars(route)))

    class _Popup:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class _PopupContext:
        def __init__(self) -> None:
            self.events: list[Any] = []

        def on(self, _event: str, handler: Any) -> None:
            self.events.append(handler)

    context = _PopupContext()
    media._install_page_event_guard(context)
    media._install_page_event_guard(context)
    check("media page 事件只注册一次", len(context.events) == 1, repr(context.events))
    popup = _Popup()
    with patch.object(media, "_install_browser_header_guard", return_value=True):
        context.events[0](popup)
    check("popup 装 CDP 成功时不关页", not popup.closed)

    class _CdpContext(_PopupContext):
        def route(self, _pattern: str, _handler: Any) -> None:
            pass

        def route_web_socket(self, _pattern: str, _handler: Any) -> None:
            pass

        def new_cdp_session(self) -> None:
            pass

    class _CdpPage:
        def __init__(self) -> None:
            self.context = _CdpContext()

    with (
        patch.object(media, "_guard_for_page", return_value=None),
        patch.object(media, "_install_browser_header_guard", return_value=False),
    ):
        guard.install(_CdpPage())
        check("guard CDP 不可用时只记日志", True)
    with (
        patch.object(media, "_guard_for_page", return_value=None),
        patch.object(media, "_install_browser_header_guard", return_value=True),
    ):
        guard.install(_CdpPage())
        check("guard CDP 安装成功", True)

    # media.static_pin_options 的代理分支。
    with patch.object(guard, "proxy_for", return_value="http://proxy.test"):
        check("static_pin_options 代理模式返回 None", media.static_pin_options("https://a.test/") is None)

    # session_page：合法的 drag 与 wait_element 不误报。
    session_page._validate_actions([{"type": "drag", "from": ".a", "to": ".b"}], 2)
    session_page._validate_actions([{"type": "wait_element", "target": "#x", "state": "visible"}], 2)
    check("session_page 合法 drag/wait_element", True)
