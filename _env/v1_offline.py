"""V1: offline verification — pure parser capability, zero network/browser.

Every observation is one labelled line with an explicit state:

  * PASS     — the call ran and its assertion held.
  * FAIL     — the call raised, or its value did not match the contract.
  * BLOCKED  — a required dependency is missing; dependent checks did not run.
  * SKIP     — an optional check was not applicable.

Exit codes: 0 all required checks passed; 1 at least one FAIL; 2 BLOCKED only.
Importing this module must not print or exit: the probe runs only under
``if __name__ == "__main__"``.

The probe imports ``scrapling.parser`` and reads ``Response.markdown`` from its
private module path. It sends no request and starts no browser.

Cleaning contract, scoped to what Scrapling 0.5.x actually implements:

  * ``_strip_noise_tags`` removes ``script`` / ``style`` / ``noscript`` / ``svg``.
  * ``_sanitize_for_ai`` removes inline-style-hidden elements, ``aria-hidden``,
    ``slot[hidden]``, ``template``, and zero-width characters.
  * The plain ``hidden`` attribute and class-based CSS hiding are **not**
    covered by Scrapling's ``_HIDDEN_XPATH``; this probe does not claim they are.
    It is a sample contract, not a security boundary.
  * Comments are removed by the parser (``keep_comments=False``); markdownify
    also never emits them. The probe asserts the parse-level behavior, not a
    sanitizer comment path.

``main_content_only=True`` means the ``<body>`` element in Scrapling 0.5.x, not
a ``<main>`` / ``#main`` heuristic. The fixture gives ``<head>`` its own title
so the probe proves the body narrowing; ``NO_BODY_HTML`` covers the ``or self``
fallback.

The probe verifies Scrapling's parser selection and ``Response.markdown``
contract. Each mode uses a fresh ``Response`` so a mutation/cache in one call
cannot explain a failure in another. The full and CSS calls pass
``main_content_only`` explicitly, matching the plugin's call shape; the no-arg
default is not a plugin call shape. It passes ``str`` content, as the original
fixture did; the fetch path's bytes/encoding handling is not exercised. It does
not exercise the plugin's ``py/adapters.py`` (clip, drop_data_uris,
html/text/json paths); those need a separate integration probe.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

BASE_URL = "http://example.com/dir/page"

HTML = """
<html><head><title>HEAD ONLY</title></head><body>
  <nav>Site Nav</nav>
  <div id="main">
    <h1 class="title">Hello</h1>
    <ul class="list">
      <li class="item" data-id="1">Alpha</li>
      <li class="item" data-id="2">Beta</li>
      <li class="item" data-id="3">Gamma</li>
    </ul>
    <a href="/rel">rel link</a>
    <p id="zw">ZERO\u200bWIDTH</p>
  </div>
  <!-- a comment -->
  <script>var x=1;</script>
  <style>.x{content:"STYLE PAYLOAD"}</style>
  <noscript>NOSCRIPT PAYLOAD</noscript>
  <svg><text>SVG PAYLOAD</text></svg>
  <div style="display:none">HIDDEN INJECTION PAYLOAD</div>
  <div aria-hidden="true">ARIA HIDDEN PAYLOAD</div>
  <slot hidden>SLOT PAYLOAD</slot>
  <template>TEMPLATE PAYLOAD</template>
  <footer>Footer</footer>
</body></html>
"""

CSS_HTML = """
<html><body>
  <div class="list">
    <p>Alpha</p><p>Beta</p><p>Gamma</p>
    <p style="display:none">HIDDEN IN LIST</p>
  </div>
  <p>Hello</p>
</body></html>
"""

NO_BODY_HTML = "<div><p>NO BODY</p></div>"

PAYLOADS = {
    "hidden": "HIDDEN INJECTION PAYLOAD",
    "aria": "ARIA HIDDEN PAYLOAD",
    "script": "var x=1",
    "style": "STYLE PAYLOAD",
    "noscript": "NOSCRIPT PAYLOAD",
    "svg": "SVG PAYLOAD",
    "slot": "SLOT PAYLOAD",
    "template": "TEMPLATE PAYLOAD",
}

_MISSING = object()


@dataclass
class Probe:
    """Collect one-line results; never let one failure stop later sections."""

    passed: int = 0
    failed: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    def fail(self, label: str, error: BaseException | str) -> None:
        self.failed.append(label)
        detail = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
        print(f"{label:<32}: FAIL {detail[:240]!r}")

    def block(self, label: str, reason: str) -> None:
        self.blocked.append(label)
        print(f"{label:<32}: BLOCKED {reason[:240]!r}")

    def skip(self, label: str, reason: str) -> None:
        self.skipped.append(label)
        print(f"{label:<32}: SKIP {reason[:240]!r}")

    def run(self, label: str, fn: Callable[[], object]) -> tuple[bool, object | None]:
        """Return ``(ok, value)``; ``ok=False`` already recorded the failure.

        This is the root fix for the old None ambiguity: a successful call that
        returns ``None`` is ``(True, None)`` and still reaches the type/empty
        assertions, while a raised call is ``(False, None)`` and is recorded.
        """
        try:
            return True, fn()
        except Exception as error:  # noqa: BLE001 — 探针要报任何一类意外
            self.fail(label, error)
            return False, None

    def observe(self, label: str, fn: Callable[[], object]) -> object | None:
        ok, value = self.run(label, fn)
        if ok:
            self.passed += 1
            print(f"{label:<32}: PASS {describe(value)}")
        return value

    def expect(self, label: str, fn: Callable[[], object], wanted: object) -> None:
        ok, value = self.run(label, fn)
        if not ok:
            return
        try:
            matched = value == wanted
        except Exception as error:  # noqa: BLE001 — 比较本身也可能抛
            self.fail(label, error)
            return
        if matched:
            self.passed += 1
            print(f"{label:<32}: PASS {describe(value)}")
        else:
            self.failed.append(label)
            print(f"{label:<32}: FAIL expected {describe(wanted, show_text=True)}, got {describe(value)}")

    def report(self) -> int:
        print()
        print(
            f"{'summary':<32}: PASS={self.passed} FAIL={len(self.failed)} "
            f"BLOCKED={len(self.blocked)} SKIP={len(self.skipped)}"
        )
        if self.failed:
            print(f"{'failed':<32}: {', '.join(self.failed)}")
        if self.blocked:
            print(f"{'blocked':<32}: {', '.join(self.blocked)}")
        if self.skipped:
            print(f"{'skipped':<32}: {', '.join(self.skipped)}")
        if self.failed:
            return 1
        if self.blocked:
            return 2
        return 0


def describe(value: object, *, show_text: bool = False, limit: int = 120) -> str:
    """One-line, bounded description; page text is hidden unless explicitly asked.

    Actual values are described by type/length only. ``show_text=True`` is used
    for the expected literals, which are fixture constants, never page content.
    """
    try:
        if value is None:
            return "None"
        if isinstance(value, (bool, int, float)):
            return repr(value)
        if isinstance(value, str):
            if show_text and len(value) <= limit and "\n" not in value:
                return repr(value)
            return f"str(len={len(value)})"
        if isinstance(value, (list, tuple)):
            items = list(value)
            if not show_text:
                return f"{type(value).__name__}[{len(items)}]"
            head = ", ".join(describe(item, show_text=True, limit=40) for item in items[:4])
            more = ", …" if len(items) > 4 else ""
            return f"{type(value).__name__}[{len(items)}]({head}{more})"
        if isinstance(value, (set, frozenset)):
            items = sorted(value, key=repr)
            if not show_text:
                return f"{type(value).__name__}[{len(items)}]"
            head = ", ".join(describe(item, show_text=True, limit=40) for item in items[:4])
            more = ", …" if len(items) > 4 else ""
            return f"{type(value).__name__}{{{head}{more}}}"
        tag = getattr(value, "tag", _MISSING)
        if isinstance(tag, str):
            attrib = getattr(value, "attrib", None)
            keys = list(attrib.keys())[:4] if attrib is not None and hasattr(attrib, "keys") else []
            return f"<{tag} attrib={keys}>"
        return f"{type(value).__name__}"
    except Exception:  # noqa: BLE001 — 描述失败不能反过来打断探针
        return f"<unprintable {type(value).__name__}>"


def norm(text: str) -> str:
    """Collapse whitespace before matching, so markdown reflow is not a miss."""
    return re.sub(r"\s+", " ", text)


def one(adaptors: object, what: str) -> object:
    """Take ``.first``, distinguishing a missing attribute from no match."""
    first = getattr(adaptors, "first", _MISSING)
    if first is _MISSING:
        raise LookupError(f"{what}: .first 属性不存在")
    if first is None:
        raise LookupError(f"{what}: 没有匹配（.first 是 None）")
    return first


def parent_of(node: object, what: str) -> object:
    """Take ``.parent``, distinguishing a missing attribute from a root node."""
    parent = getattr(node, "parent", _MISSING)
    if parent is _MISSING:
        raise LookupError(f"{what}: .parent 属性不存在")
    if parent is None:
        raise LookupError(f"{what}: 已经在上层为根（parent 是 None）")
    return parent


def _has_markdownify() -> bool:
    try:
        return importlib.util.find_spec("markdownify") is not None
    except Exception:  # noqa: BLE001 — 坏掉的安装按“没有”处理，由 markdown 段报 BLOCKED
        return False


def checked_response(probe: Probe, label: str, ok: bool, response: object | None) -> object | None:
    """A failed construction stays failed; a successful ``None`` is a failure too."""
    if not ok:
        return None
    if response is None:
        probe.fail(label, "returned None")
        return None
    return response


def check_text(probe: Probe, label: str, text: object, *, full: bool) -> None:
    """Assert the visible contract of one markdown mode.

    ``full`` is explicit ``main_content_only=False``, matching the call shape in
    ``py/adapters.py:499``; ``False`` is ``main_content_only=True`` (body). A
    non-str value fails immediately and skips the string assertions instead of
    cascading into TypeErrors.
    """
    if not isinstance(text, str):
        probe.fail(f"{label} is str", f"expected str, got {type(text).__name__}")
        probe.skip(f"{label} content", "value is not str")
        return

    probe.observe(f"{label} length", lambda: len(text))
    probe.expect(f"{label} non-empty", lambda: bool(text.strip()), True)
    for name, token in PAYLOADS.items():
        probe.expect(f"{label} no {name}", lambda token=token: token in norm(text), False)
    probe.expect(f"{label} has Hello", lambda: "Hello" in norm(text), True)
    for item in ("Alpha", "Beta", "Gamma"):
        probe.expect(f"{label} has {item}", lambda item=item: item in norm(text), True)
    probe.expect(f"{label} has nav", lambda: "Site Nav" in norm(text), True)
    probe.expect(f"{label} has footer", lambda: "Footer" in norm(text), True)
    probe.expect(f"{label} has link text", lambda: "rel link" in norm(text), True)
    probe.expect(f"{label} no zero-width", lambda: "\u200b" in text, False)
    probe.expect(f"{label} has ZEROWIDTH", lambda: "ZEROWIDTH" in norm(text), True)
    if full:
        probe.expect(f"{label} has HEAD ONLY", lambda: "HEAD ONLY" in norm(text), True)
    else:
        probe.expect(f"{label} no HEAD ONLY", lambda: "HEAD ONLY" in norm(text), False)


def check_css(probe: Probe, text: object) -> None:
    if not isinstance(text, str):
        probe.fail("css markdown is str", f"expected str, got {type(text).__name__}")
        return
    probe.observe("css markdown length", lambda: len(text))
    probe.expect("css markdown non-empty", lambda: bool(text.strip()), True)
    for item in ("Alpha", "Beta", "Gamma"):
        probe.expect(f"css has {item}", lambda item=item: item in norm(text), True)
    probe.expect("css excludes Hello", lambda: "Hello" in norm(text), False)
    probe.expect("css excludes hidden list item", lambda: "HIDDEN IN LIST" in norm(text), False)


def check_no_body(probe: Probe, text: object) -> None:
    if not isinstance(text, str):
        probe.fail("no-body markdown is str", f"expected str, got {type(text).__name__}")
        return
    probe.expect("no-body fallback has text", lambda: "NO BODY" in norm(text), True)


def section_parser(probe: Probe, parser_module: Any) -> Any | None:
    """Selection capabilities. Returns the Selector class for the API census."""
    Selector = getattr(parser_module, "Selector", _MISSING)
    if Selector is _MISSING:
        probe.fail("scrapling.parser.Selector", "export missing")
        return None

    Selectors = getattr(parser_module, "Selectors", _MISSING)
    # Informational only: the probe uses the behaviour of p.css(), not this name.
    # A missing export must not fail the run; p.css()/one() below will catch a
    # real loss of the .first capability.
    probe.observe("scrapling.parser.Selectors export", lambda: Selectors is not _MISSING)

    ok, p = probe.run("Selector(HTML)", lambda: Selector(HTML, url=BASE_URL))
    if not ok:
        return Selector
    if p is None:
        probe.fail("Selector(HTML)", "returned None")
        return Selector

    ok_items, items = probe.run('css("li")', lambda: p.css("li"))
    ok_lists, lists = probe.run('css("ul")', lambda: p.css("ul"))
    if ok_items and items is None:
        probe.fail('css("li")', "returned None")
    if ok_lists and lists is None:
        probe.fail('css("ul")', "returned None")

    probe.expect("css h1.text", lambda: p.css("h1.title::text").get(), "Hello")
    probe.expect("css all items", lambda: p.css(".item::text").getall(), ["Alpha", "Beta", "Gamma"])
    probe.expect("xpath count", lambda: len(p.xpath("//li[@class='item']")), 3)
    probe.expect("attrib data-id", lambda: p.css(".item::attr(data-id)").getall(), ["1", "2", "3"])
    probe.expect("re_first selectors leaf", lambda: p.css("h1").re_first(r"Hello"), "Hello")
    probe.expect("re_first selector leaf", lambda: one(p.css("h1"), 'css("h1")').re_first(r"Hello"), "Hello")
    # `re_first` searches the node's text, not serialised HTML; this miss is the
    # negative half. The positive half is the leaf-text assertion above.
    probe.expect("re_first html attrs miss", lambda: p.re_first(r'data-id="(\d+)"'), None)
    probe.expect(
        "get_all_text has Hello",
        lambda: "Hello" in p.get_all_text(strip=True, ignore_tags=("script", "style", "noscript", "svg", "iframe")),
        True,
    )
    probe.expect(
        "scoped get_all_text has Alpha",
        lambda: (
            "Alpha"
            in one(p.css(".list"), 'css(".list")').get_all_text(
                strip=True,
                ignore_tags=("script", "style", "noscript", "svg", "iframe"),
            )
        ),
        True,
    )

    if ok_lists and lists is not None:
        probe.expect("has_class", lambda: one(lists, 'css("ul")').has_class("list"), True)
    if ok_items and items is not None:
        probe.expect(
            "parent chain",
            lambda: parent_of(one(items, 'css("li")'), 'css("li")').attrib.get("class"),
            "list",
        )
        probe.expect(
            "similar ids",
            lambda: {
                node.attrib.get("data-id")
                for node in one(items, 'css("li")').find_similar(
                    similarity_threshold=0.5,
                    ignore_attributes=["href", "src"],
                    match_text=False,
                )
            },
            {"2", "3"},
        )

    probe.expect("urljoin rel", lambda: p.urljoin("rel"), "http://example.com/dir/rel")
    probe.expect("urljoin abs", lambda: p.urljoin("/abs"), "http://example.com/abs")
    return Selector


def section_markdown(probe: Probe, html: str, css_html: str, no_body_html: str) -> None:
    """Response.markdown contract: full, body, CSS selector, no-body fallback."""
    if not _has_markdownify():
        probe.block("Response.markdown", "markdownify 未安装（需要 scrapling[rag]）")
        return
    try:
        from scrapling.engines.toolbelt.custom import Response
    except Exception as error:  # noqa: BLE001 — 私有路径移动要记成一条失败
        probe.fail("Response import", error)
        return

    def make(source: str) -> object:
        return Response(
            url=BASE_URL,
            content=source,
            status=200,
            reason="OK",
            cookies={},
            headers={},
            request_headers={},
            _log=False,
        )

    ok_full, full_response = probe.run("Response(HTML, full)", lambda: make(html))
    full_response = checked_response(probe, "Response(HTML, full)", ok_full, full_response)
    if full_response is not None:
        # Comments are removed by the parser (keep_comments=False), not by markdown.
        probe.expect("comment stripped at parse", lambda: "a comment" in full_response.html_content, False)
        ok_md, md = probe.run(
            "markdown(main_content_only=False)",
            lambda: full_response.markdown(main_content_only=False),
        )
        if ok_md:
            check_text(probe, "full markdown", md, full=True)

    # A fresh Response for the body mode: if markdown() mutated or cached state,
    # sharing the instance would misattribute the failure to the mode itself.
    ok_body, body_response = probe.run("Response(HTML, body)", lambda: make(html))
    body_response = checked_response(probe, "Response(HTML, body)", ok_body, body_response)
    if body_response is not None:
        ok_body_md, md_body = probe.run(
            "markdown(main_content_only=True)",
            lambda: body_response.markdown(main_content_only=True),
        )
        if ok_body_md:
            check_text(probe, "body markdown", md_body, full=False)

    ok_css_response, css_response = probe.run("Response(CSS_HTML)", lambda: make(css_html))
    css_response = checked_response(probe, "Response(CSS_HTML)", ok_css_response, css_response)
    if css_response is not None:
        ok_css, css_md = probe.run(
            'markdown(css_selector=".list", main_content_only=True)',
            lambda: css_response.markdown(css_selector=".list", main_content_only=True),
        )
        if ok_css:
            check_css(probe, css_md)

    # _scoped_pages' contract: zero matches is empty content, never a fallback
    # to the whole page. A fresh Response keeps this independent of .list.
    ok_css_empty_response, css_empty_response = probe.run("Response(CSS_HTML, no-match)", lambda: make(css_html))
    css_empty_response = checked_response(
        probe, "Response(CSS_HTML, no-match)", ok_css_empty_response, css_empty_response
    )
    if css_empty_response is not None:
        ok_css_empty, css_empty = probe.run(
            'markdown(css_selector=".missing", main_content_only=True)',
            lambda: css_empty_response.markdown(css_selector=".missing", main_content_only=True),
        )
        if ok_css_empty:
            probe.expect("css no-match is empty", lambda: css_empty, "")

    ok_no_body, no_body_response = probe.run("Response(NO_BODY_HTML)", lambda: make(no_body_html))
    no_body_response = checked_response(probe, "Response(NO_BODY_HTML)", ok_no_body, no_body_response)
    if no_body_response is not None:
        ok_fallback, fallback_md = probe.run(
            "markdown(no body)",
            lambda: no_body_response.markdown(main_content_only=True),
        )
        if ok_fallback:
            check_no_body(probe, fallback_md)


def section_public_api(probe: Probe, Selector: Any) -> None:
    """Census plus the members this probe actually calls; count is not a contract."""
    ok, members = probe.run(
        "dir(Selector)",
        lambda: sorted(name for name in dir(Selector) if not name.startswith("_")),
    )
    if not ok:
        return
    if not isinstance(members, list):
        probe.fail("dir(Selector)", f"expected list, got {type(members).__name__}")
        return

    probe.observe("public member count", lambda: len(members))
    for name in (
        "attrib",
        "css",
        "find_similar",
        "get",
        "get_all_text",
        "getall",
        "has_class",
        "parent",
        "re_first",
        "tag",
        "urljoin",
        "xpath",
    ):
        probe.expect(f"public member {name}", lambda name=name: name in members, True)


def probe() -> int:
    p = Probe()
    try:
        import scrapling
        import scrapling.parser as parser_module
    except Exception as error:  # noqa: BLE001 — 缺包/传递依赖失败都记 BLOCKED
        p.block("scrapling import", f"{type(error).__name__}: {error}")
        return p.report()

    print(
        f"{'probe':<32}: python={sys.version.split()[0]} "
        f"scrapling={getattr(scrapling, '__version__', '?')} "
        f"markdownify={'yes' if _has_markdownify() else 'no'}"
    )
    print(
        f"{'note':<32}: 'hidden' attr / class-based CSS hiding are not covered "
        "by Scrapling's _HIDDEN_XPATH; not asserted"
    )

    selector = section_parser(p, parser_module)
    section_markdown(p, HTML, CSS_HTML, NO_BODY_HTML)
    if selector is not None:
        section_public_api(p, selector)
    return p.report()


if __name__ == "__main__":
    raise SystemExit(probe())
