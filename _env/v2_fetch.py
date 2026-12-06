"""V2: probe the plugin's ``scrapling`` web provider, not dsh's generic web fetch.

The target is deployment B — ``@jayyuen66/dsh-scrapling`` with provider id
``scrapling``:

* ``py/adapters.py``: ``fetch`` / ``render`` -> ``to_payload`` -> ``_sanitized_page``
  -> ``_markdown_page``.  That is the exact cleaning/conversion path the plugin
  returns to the host; it is not ``Response.markdown()`` and it is not a raw
  lxml text extraction.
* ``lib/fetch-strategy.ts``: ``static`` returns the static reply; ``auto``
  renders only when the static markdown is shorter than 200 JS characters and
  the sidecar reports ``browser: true``.

The provider's final ``lib/output.ts`` ``capText`` byte budget is a later layer;
this probe reports the sidecar payload that the strategy sees, not the host's
post-cap text.

Why this file was rewritten
---------------------------
The previous version compared a Scrapling ``Fetcher`` response with a hand-rolled
lxml ``itertext()`` path and called the latter "dsh's upper bound".  That was
wrong on three counts: dsh's web provider is a different implementation, the raw
lxml path drops tail text because ``remove()`` removes tails, and the plugin has
its own ``[hidden]`` / ``input[type=hidden]`` filter.  This probe therefore calls
the plugin's own functions instead of re-implementing cleaning.

States and exit codes
---------------------
One observation per line.  ``PASS`` / ``FAIL`` / ``BLOCKED`` / ``SKIP``; exit 0
when no FAIL/BLOCKED, 1 when any FAIL, 2 when BLOCKED but no FAIL.  A missing
dependency is BLOCKED, not FAIL.  Tracebacks are printed to stderr only with
``--verbose``; the default failure line is a single bounded line.

Local fixture testing
---------------------
The plugin's URL guard rejects ``file:`` and private addresses before transport.
Use ``--html-file`` for an extraction-only fixture (no network, no guard) or
``--self-test`` for the embedded cleaning/threshold fixtures.  ``--html-file``
does not start a browser; if ``auto`` would render, it reports SKIP.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import logging
import math
import os
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

ENV_ROOT = Path(__file__).resolve().parent
PLUGIN_ROOT = ENV_ROOT.parent
PY_ROOT = PLUGIN_ROOT / "py"
for _path in (str(ENV_ROOT), str(PY_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# V1 already owns the PASS/FAIL/BLOCKED/SKIP state machine.  Importing it has no
# side effects (its probe runs only under __main__), and reusing it keeps the two
# generations of probes reporting the same way.
from v1_offline import Probe  # noqa: E402

TARGET = "dsh-scrapling provider id=scrapling (py/adapters.py + lib/fetch-strategy.ts)"
AUTO_RENDER_MIN_CHARS = 200  # lib/fetch-strategy.ts:10
DEFAULT_MAX_CONTENT_CHARS = 200_000
DEFAULT_STATIC_TIMEOUT_SECONDS = 120.0
DEFAULT_BROWSER_TIMEOUT_MS = 30_000
DEFAULT_RETRIES = 3
DEFAULT_OVERALL_TIMEOUT_SECONDS = 180.0

# AdapterError codes that mean "this probe cannot run here", not "the page is bad".
BLOCKED_CODES = {
    "SCRAPLING_MISSING",
    "DEPENDENCY_MISSING",
    "URL_BLOCKED",
    "WRITE_DISABLED",
    "NO_SUCH_SESSION",
}


def one_line(value: object, limit: int = 240) -> str:
    """Collapse a value to one bounded line so stdout stays parseable."""
    text = str(value).replace("\r", "\\r").replace("\n", "\\n")
    return text if len(text) <= limit else f"{text[:limit]}…"


def error_detail(error: BaseException) -> str:
    """Type + AdapterError code + message, without a traceback."""
    code = getattr(error, "code", None)
    name = type(error).__name__
    if isinstance(code, str) and code:
        name = f"{name}[{code}]"
    return one_line(f"{name}: {error}")


class V2Probe(Probe):
    """V1's state machine plus a bounded PASS line and opt-in tracebacks."""

    def __init__(self, *, verbose: bool = False) -> None:
        super().__init__()
        self.verbose = verbose

    def ok(self, label: str, detail: object) -> None:
        self.passed += 1
        print(f"{label:<32}: PASS {one_line(detail, 200)}")

    def fail(self, label: str, error: BaseException | str) -> None:
        self.failed.append(label)
        if isinstance(error, BaseException):
            print(f"{label:<32}: FAIL {error_detail(error)}")
            if self.verbose:
                traceback.print_exception(type(error), error, error.__traceback__, file=sys.stderr)
        else:
            print(f"{label:<32}: FAIL {one_line(error)}")


def validate_url(raw: str) -> str:
    """Allow only credential-free http(s) URLs; the plugin guard re-checks later."""
    text = raw.strip()
    if not text:
        raise ValueError("URL is empty")
    parsed = urlparse(text)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"unsupported URL scheme: {parsed.scheme!r}; use http or https")
    try:
        host = parsed.hostname
    except ValueError as error:
        raise ValueError(f"invalid host: {error}") from error
    if not host:
        raise ValueError("URL has no host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain credentials")
    return text


def js_length(text: str) -> int:
    """Match JavaScript ``String.length`` (UTF-16 code units), not Python len."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def auto_decision(content: str, browser: bool) -> str:
    """Mirror lib/fetch-strategy.ts: auto -> render only for short static text."""
    if not browser:
        return "static"
    return "render" if js_length(content) < AUTO_RENDER_MIN_CHARS else "static"


def package_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except Exception:  # noqa: BLE001 — 版本只是诊断信息，不能反过来打断探针
        return "?"


def call(probe: V2Probe, label: str, fn: Callable[[], Any]) -> Any | None:
    """Run one probe step; return None only when the step already recorded a result."""
    try:
        return fn()
    except (ModuleNotFoundError, ImportError) as error:
        probe.block(label, f"dependency missing: {type(error).__name__}: {error}")
    except Exception as error:  # noqa: BLE001 — 探针必须接住任何一类意外
        code = getattr(error, "code", None)
        if isinstance(code, str) and code in BLOCKED_CODES:
            probe.block(label, f"{code}: {error}")
        else:
            probe.fail(label, error)
    return None


def load_adapters(probe: V2Probe) -> Any | None:
    """Import the plugin's py/adapters.py, distinguishing missing deps from bugs."""
    try:
        import adapters
    except Exception as error:  # noqa: BLE001 — 缺 lxml/scrapling 都落在这里
        probe.block("adapters import", f"{type(error).__name__}: {error}")
        return None
    if not getattr(adapters, "SCRAPLING_AVAILABLE", False):
        probe.block("scrapling", "adapters.SCRAPLING_AVAILABLE is False")
        return None
    # Scrapling's import calls setup_logger(), which resets the level to INFO.
    # Re-apply the quiet setting after the import, not only before it.
    logging.getLogger("scrapling").setLevel(logging.WARNING)
    logging.getLogger().setLevel(logging.WARNING)
    probe.ok(
        "adapters import",
        " ".join(
            (
                f"scrapling={package_version('scrapling')}",
                f"lxml={package_version('lxml')}",
                f"curl_cffi={package_version('curl_cffi')}",
                f"markdownify={package_version('markdownify')}",
            )
        ),
    )
    return adapters


def read_capabilities(probe: V2Probe, adapters: Any) -> dict[str, Any]:
    caps = call(probe, "capabilities", adapters.capabilities)
    if caps is None:
        return {}
    if not isinstance(caps, dict):
        probe.fail("capabilities shape", f"{type(caps).__name__}, expected dict")
        return {}
    probe.ok(
        "capabilities",
        " ".join(
            (
                f"static={caps.get('static')}",
                f"browser={caps.get('browser')}",
                f"version={caps.get('version')}",
                f"writeMethods={caps.get('writeMethods')}",
            )
        ),
    )
    return caps


def static_request(args: argparse.Namespace, url: str) -> dict[str, Any]:
    """The web-provider.ts static request shape, with explicit timeout/retry knobs."""
    return {
        "url": url,
        "extractionType": "markdown",
        "cssSelector": None,
        "mainContentOnly": True,
        "maxContentChars": args.max_content_chars,
        "timeoutSeconds": args.timeout_seconds,
        "retries": args.retries,
        "stealthyHeaders": True,
    }


def render_request(args: argparse.Namespace, url: str) -> dict[str, Any]:
    """The browser request shape; plugin leaves retries at the engine default."""
    return {
        "url": url,
        "extractionType": "markdown",
        "cssSelector": None,
        "mainContentOnly": True,
        "maxContentChars": args.max_content_chars,
        "timeoutMs": args.browser_timeout_ms,
        "headless": True,
    }


def report_payload(probe: V2Probe, label: str, payload: Any) -> str | None:
    """Validate the payload shape, print sizes, and return its markdown string."""
    if not isinstance(payload, dict):
        probe.fail(label, f"{type(payload).__name__}, expected dict")
        return None
    status = payload.get("status")
    if not isinstance(status, int) or isinstance(status, bool):
        probe.fail(f"{label} status", f"{type(status).__name__}: {status!r}")
        return None
    content = payload.get("content")
    if not isinstance(content, str):
        probe.fail(f"{label} content", f"{type(content).__name__}: {content!r}")
        return None
    probe.ok(
        label,
        " ".join(
            (
                f"status={status}",
                f"chars={len(content)}",
                f"js_len={js_length(content)}",
                f"utf8={len(content.encode('utf-8'))}",
                f"truncated={payload.get('truncated')}",
                f"redirects={payload.get('redirects')}",
            )
        ),
    )
    sample = " ".join(content.split())[:160]
    print(f"{'sample':<32}: {sample!r}")
    return content


def check_content(probe: V2Probe, label: str, content: str, *, require: bool) -> None:
    """An empty markdown is a SKIP by default; --require-content turns it into FAIL."""
    if content.strip():
        probe.ok(label, f"chars={len(content)}")
        return
    if require:
        probe.fail(label, "empty markdown")
    else:
        probe.skip(label, "empty markdown (use --require-content to fail)")


def probe_url(adapters: Any, probe: V2Probe, args: argparse.Namespace) -> None:
    try:
        url = validate_url(args.url)
    except ValueError as error:
        probe.fail("url", error)
        return
    probe.ok("url", url)

    if args.strategy == "browser":
        caps = read_capabilities(probe, adapters)
        if caps.get("browser") is not True:
            probe.block("browser render", "capabilities.browser is not true")
            return
        payload = call(probe, "browser render", lambda: adapters.render(render_request(args, url)))
        if payload is None:
            return
        content = report_payload(probe, "render payload", payload)
        if content is not None:
            check_content(probe, "render content", content, require=args.require_content)
        return

    payload = call(probe, "static fetch", lambda: adapters.fetch(static_request(args, url)))
    if payload is None:
        return
    content = report_payload(probe, "static payload", payload)
    if content is None:
        return

    if args.strategy == "static":
        probe.ok("strategy", "static")
        check_content(probe, "static content", content, require=args.require_content)
        return

    # auto: capabilities are needed only after the static leg succeeded.
    caps = read_capabilities(probe, adapters)
    browser = caps.get("browser") is True
    decision = auto_decision(content, browser)
    probe.ok("auto decision", f"{decision} (js_len={js_length(content)}, browser={browser})")
    if decision == "static":
        check_content(probe, "static content", content, require=args.require_content)
        return
    if args.no_browser:
        probe.skip("auto render", "not executed (--no-browser)")
        check_content(probe, "static content", content, require=args.require_content)
        return

    rendered = call(probe, "browser render", lambda: adapters.render(render_request(args, url)))
    if rendered is None:
        return
    rendered_content = report_payload(probe, "render payload", rendered)
    if rendered_content is not None:
        check_content(probe, "render content", rendered_content, require=args.require_content)


def probe_html_file(adapters: Any, probe: V2Probe, args: argparse.Namespace) -> None:
    path = Path(args.html_file).expanduser()
    if not path.is_file():
        probe.fail("html file", f"not a file: {path}")
        return
    try:
        html = path.read_text(encoding="utf-8")
    except Exception as error:  # noqa: BLE001 — 读取失败就是探针输入问题
        probe.fail("html read", error)
        return
    probe.ok("html file", f"{path.name} chars={len(html)}")

    try:
        from scrapling.engines.toolbelt.custom import Response
    except Exception as error:  # noqa: BLE001 — 缺 scrapling 时 adapters 通常先拦
        probe.block("Response import", f"{type(error).__name__}: {error}")
        return

    try:
        response = Response(
            url="https://fixture.invalid/",
            content=html,
            status=200,
            reason="OK",
            cookies={},
            headers={},
            request_headers={},
            _log=False,
        )
    except Exception as error:  # noqa: BLE001 — 构造 Response 失败是探针侧形状问题
        probe.fail("Response", error)
        return

    payload = call(
        probe,
        "extract",
        lambda: adapters.to_payload(
            response,
            extraction_type="markdown",
            css_selector=None,
            main_content_only=True,
            max_content_chars=args.max_content_chars,
            strip_inline_images=True,
            include_metadata=False,
        ),
    )
    if payload is None:
        return
    content = report_payload(probe, "extract payload", payload)
    if content is None:
        return

    if args.strategy == "auto":
        caps = read_capabilities(probe, adapters)
        decision = auto_decision(content, caps.get("browser") is True)
        probe.ok("auto decision", f"{decision} (js_len={js_length(content)})")
        if decision == "render":
            probe.skip("auto render", "html-file mode is extraction-only; no transport")
    else:
        probe.ok("strategy", "static")
    check_content(probe, "extract content", content, require=args.require_content)


TAIL_HTML = """
<html><body>
<p>BEFORE<script>var x=1;</script>AFTER</p>
<p>BEFORE2<style>.x{}</style>AFTER2</p>
<p>BEFORE3<template>T</template>AFTER3</p>
</body></html>
"""

HIDDEN_HTML = """
<html><head><title>TITLE-TEXT</title></head><body>
<div style="display:none">HIDDEN-STYLE</div>
<div aria-hidden="true">ARIA-HIDDEN</div>
<div hidden>HIDDEN-ATTR</div>
<input type="hidden" value="INPUT-HIDDEN">
<style>STYLE-TEXT</style>
<template>TEMPLATE-TEXT</template>
<svg><text>SVG-TEXT</text></svg>
<noscript>NOSCRIPT-TEXT</noscript>
<script>SCRIPT-TEXT</script>
<p>VISIBLE <a href="https://example.com/a" title="LINK-TITLE">link</a>
<img alt="ALT-TEXT"> <b>BODY-TEXT</b></p>
</body></html>
"""

EMPTY_HTML = "<html><body><script>SCRIPT-TEXT</script></body></html>"


def fixture_content(
    adapters: Any,
    probe: V2Probe,
    response_type: Any,
    name: str,
    html: str,
) -> str | None:
    try:
        response = response_type(
            url="https://fixture.invalid/",
            content=html,
            status=200,
            reason="OK",
            cookies={},
            headers={},
            request_headers={},
            _log=False,
        )
    except Exception as error:  # noqa: BLE001 — fixture 构造失败是探针侧问题
        probe.fail(f"fixture {name}", error)
        return None
    payload = call(
        probe,
        f"extract {name}",
        lambda: adapters.to_payload(
            response,
            extraction_type="markdown",
            css_selector=None,
            main_content_only=True,
            max_content_chars=DEFAULT_MAX_CONTENT_CHARS,
            strip_inline_images=True,
            include_metadata=False,
        ),
    )
    if payload is None:
        return None
    content = payload.get("content")
    if not isinstance(content, str):
        probe.fail(f"fixture {name} content", f"{type(content).__name__}: {content!r}")
        return None
    return content


def raises(error_type: type[BaseException], fn: Callable[[], Any]) -> bool:
    try:
        fn()
    except error_type:
        return True
    except Exception:  # noqa: BLE001 — 抛了别的类型也算没有按契约拒绝
        return False
    return False


def probe_self_test(adapters: Any, probe: V2Probe) -> None:
    """Offline regression fixtures for the plugin's exact cleaning contract."""
    try:
        from scrapling.engines.toolbelt.custom import Response
    except Exception as error:  # noqa: BLE001
        probe.block("Response import", f"{type(error).__name__}: {error}")
        return

    tail = fixture_content(adapters, probe, Response, "tail", TAIL_HTML)
    if tail is not None:
        probe.expect("tail: script tail", lambda: "BEFOREAFTER" in tail, True)
        probe.expect("tail: style tail", lambda: "BEFORE2AFTER2" in tail, True)
        probe.expect("tail: template tail", lambda: "BEFORE3AFTER3" in tail, True)

    hidden = fixture_content(adapters, probe, Response, "hidden", HIDDEN_HTML)
    if hidden is not None:
        for token in (
            "HIDDEN-STYLE",
            "ARIA-HIDDEN",
            "HIDDEN-ATTR",
            "INPUT-HIDDEN",
            "STYLE-TEXT",
            "TEMPLATE-TEXT",
            "SVG-TEXT",
            "NOSCRIPT-TEXT",
            "SCRIPT-TEXT",
            "TITLE-TEXT",
        ):
            probe.expect(f"hidden: {token}", lambda token=token: token not in hidden, True)
        for token in ("VISIBLE", "ALT-TEXT", "https://example.com/a", "LINK-TITLE", "BODY-TEXT"):
            probe.expect(f"markdown: {token}", lambda token=token: token in hidden, True)

    empty = fixture_content(adapters, probe, Response, "empty", EMPTY_HTML)
    if empty is not None:
        probe.expect("empty: script-only", lambda: empty.strip() == "", True)

    probe.expect("js_length: ascii 199", lambda: js_length("a" * 199), 199)
    probe.expect("js_length: ascii 200", lambda: js_length("a" * 200), 200)
    probe.expect("js_length: emoji is 2", lambda: js_length("😀"), 2)
    probe.expect(
        "auto: 199 + browser -> render",
        lambda: auto_decision("a" * 199, True) == "render",
        True,
    )
    probe.expect(
        "auto: 200 + browser -> static",
        lambda: auto_decision("a" * 200, True) == "static",
        True,
    )
    probe.expect(
        "auto: no browser -> static",
        lambda: auto_decision("a", False) == "static",
        True,
    )

    probe.expect(
        "url: https accepted",
        lambda: validate_url(" https://example.com/a ") == "https://example.com/a",
        True,
    )
    for bad in (
        "file:///etc/hosts",
        "ftp://example.com/a",
        "http://user:pass@example.com/",
        "http:///x",
        "",
    ):
        probe.expect(
            f"url: reject {bad!r}",
            lambda bad=bad: raises(ValueError, lambda: validate_url(bad)),
            True,
        )

    probe.expect("line: newline escaped", lambda: "\n" not in one_line(RuntimeError("a\nb")), True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Probe dsh-scrapling's provider id=scrapling: py/adapters.py "
            "_markdown_page plus lib/fetch-strategy.ts static/auto."
        )
    )
    parser.add_argument("url", nargs="?", help="http(s) URL for the plugin static/auto path")
    parser.add_argument(
        "--html-file",
        type=Path,
        help="extraction-only fixture; no network, no guard, no browser",
    )
    parser.add_argument("--self-test", action="store_true", help="run embedded offline fixtures")
    parser.add_argument(
        "--strategy",
        choices=("static", "auto", "browser"),
        default="auto",
        help="plugin webFetchStrategy (default: auto)",
    )
    parser.add_argument("--no-browser", action="store_true", help="auto: decide but do not render")
    parser.add_argument(
        "--require-content",
        action="store_true",
        help="turn an empty markdown result into FAIL instead of SKIP",
    )
    parser.add_argument("--max-content-chars", type=int, default=DEFAULT_MAX_CONTENT_CHARS)
    parser.add_argument("--timeout-seconds", type=float, default=DEFAULT_STATIC_TIMEOUT_SECONDS)
    parser.add_argument("--browser-timeout-ms", type=int, default=DEFAULT_BROWSER_TIMEOUT_MS)
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES)
    parser.add_argument(
        "--overall-timeout",
        type=float,
        default=DEFAULT_OVERALL_TIMEOUT_SECONDS,
        help="hard child-process timeout in seconds; 0 disables it",
    )
    parser.add_argument("--verbose", action="store_true", help="print tracebacks to stderr on FAIL")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    return parser


def validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.self_test:
        if args.url or args.html_file:
            parser.error("--self-test cannot be combined with a URL or --html-file")
    else:
        if args.url and args.html_file:
            parser.error("pass either a URL or --html-file, not both")
        if not args.url and not args.html_file:
            parser.error("pass a URL, --html-file, or --self-test")
    if args.html_file and args.strategy == "browser":
        parser.error("--html-file is extraction-only; --strategy browser needs a URL")
    if args.strategy == "browser" and args.no_browser:
        parser.error("--no-browser cannot be combined with --strategy browser")
    if args.max_content_chars <= 0:
        parser.error("--max-content-chars must be positive")
    if not math.isfinite(args.timeout_seconds) or args.timeout_seconds <= 0:
        parser.error("--timeout-seconds must be a positive finite number")
    if args.browser_timeout_ms <= 0:
        parser.error("--browser-timeout-ms must be positive")
    if not 1 <= args.retries <= 10:
        parser.error("--retries must be between 1 and 10")
    if not math.isfinite(args.overall_timeout) or args.overall_timeout < 0:
        parser.error("--overall-timeout must be a non-negative finite number")


def run_probe(args: argparse.Namespace) -> int:
    """The actual probe, run either in-process (timeout 0) or in a child worker."""
    if args.self_test:
        mode = "self-test (offline fixtures)"
    elif args.html_file:
        mode = f"html-file extraction-only: {args.html_file}"
    else:
        mode = f"url: {args.url} strategy={args.strategy}"

    probe = V2Probe(verbose=args.verbose)
    started = time.monotonic()
    # Scrapling logs every fetch at INFO on the root handler.  Keep stdout to one
    # observation per line; a caller that wants the engine log can raise this back.
    logging.getLogger("scrapling").setLevel(logging.WARNING)
    logging.getLogger().setLevel(logging.WARNING)
    print(f"### target : {TARGET}")
    print(f"### mode   : {mode}")
    print(f"### python : {sys.version.split()[0]}  {sys.executable}")
    print(
        "### deps   : "
        f"scrapling={package_version('scrapling')} "
        f"lxml={package_version('lxml')} "
        f"curl_cffi={package_version('curl_cffi')} "
        f"markdownify={package_version('markdownify')} "
        f"patchright={package_version('patchright')}"
    )
    print()

    def finish() -> int:
        probe.ok("elapsed", f"{time.monotonic() - started:.2f}s")
        return probe.report()

    try:
        adapters = load_adapters(probe)
        if adapters is None:
            return finish()
        # Start the timing after the adapter import: the old probe charged import
        # time to "fetch elapsed", which made a 1 ms request look like 130 ms.
        started = time.monotonic()
        if args.self_test:
            probe_self_test(adapters, probe)
        elif args.html_file:
            probe_html_file(adapters, probe, args)
        else:
            probe_url(adapters, probe, args)
        return finish()
    except Exception as error:  # noqa: BLE001 — 探针自身的意外也要落在 FAIL，不是裸栈
        probe.fail("probe", error)
        return finish()


def run_with_timeout(args: argparse.Namespace, argv: list[str] | None) -> int:
    """Run the probe in its own process so the timeout can kill a stuck C call."""
    raw = list(argv) if argv is not None else sys.argv[1:]
    command = [sys.executable, "-u", str(Path(__file__).resolve())]
    command.extend(item for item in raw if item != "--worker")
    command.append("--worker")

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    kwargs: dict[str, Any] = {"env": env}
    if os.name == "posix":
        kwargs["start_new_session"] = True
    try:
        process = subprocess.Popen(command, **kwargs)  # noqa: S603 — no shell; absolute script
    except Exception as error:  # noqa: BLE001 — 起不了子进程也要给出可用结论
        print(f"{'overall timeout':<32}: FAIL could not start worker: {error_detail(error)}")
        print(f"{'summary':<32}: PASS=0 FAIL=1 BLOCKED=0 SKIP=0")
        return 1

    try:
        return process.wait(timeout=args.overall_timeout)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "posix" and hasattr(os, "killpg"):
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
        process.wait()
        print(f"{'overall timeout':<32}: FAIL exceeded {args.overall_timeout:.2f}s (partial output above)")
        print(f"{'summary':<32}: PASS=? FAIL=1 BLOCKED=? SKIP=?")
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    validate_args(parser, args)
    if args.worker or args.overall_timeout <= 0:
        return run_probe(args)
    return run_with_timeout(args, argv)


if __name__ == "__main__":
    raise SystemExit(main())
