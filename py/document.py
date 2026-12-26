"""PDF 文本读取：流式下载到临时文件，再用隔离的 pypdf 进程逐页抽取。

pypdf 的解析是同步 C/Python 混合路径：单个畸形文件可以让 ``extract_text()`` 长时间
不返回，而 bridge 只有 4 个 worker。解析放在独立进程里，父进程用同一个
``requestTimeoutSeconds`` 做硬超时并支持取消时直接 kill —— 卡住的解析不会把 worker
永久占住。子进程只回结构化结果，不把异常堆栈或临时路径带回宿主。

对外契约：``pagesRead`` 是真正抽取过的页数（页数上限或输出预算先到时会小于
``pageCount``），``truncated`` 为真表示还有页或正文没放进 ``content``；输出按 UTF-8
字节封顶。只有空用户密码的加密 PDF 会自动 ``decrypt("")``；需要密码的仍报
``PDF_ENCRYPTED``；解析失败或输入不是 PDF 报 ``PDF_INVALID``。下载与解析共用调用方给的
``timeoutSeconds``。
"""

from __future__ import annotations

import contextlib
import importlib
import json
import multiprocessing
import os
import queue

# Windows PDF worker 只启动本仓自己的解释器入口；参数表全由常量组成。
import subprocess  # nosec B404
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, TypedDict, cast

from cancellation import raise_if_cancelled
from redact import redact_url_secrets

DEFAULT_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_MAX_PAGES = 200
# 输出预算按 UTF-8 字节计；参数名 maxOutputChars / documentMaxOutputChars 是历史契约，
# 保留是为了不破坏宿主与模型的既有调用，语义在 Python 与 Host 两侧都按字节兑现。
DEFAULT_MAX_OUTPUT_BYTES = 200_000
# 解析子进程的地址空间上限：POSIX 上尽力设置，Windows 没有 resource 模块时退回
# pypdf 自己的内部上限。1 GiB 高于正常 PDF 的解析峰值，低于把 sidecar 整机拖垮的量级。
PDF_WORKER_MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024
# Windows 的 spawn 会重新 import 主模块；sidecar 的主模块是 bridge.py，从工作线程
# 启动时会在子进程 import 阶段挂住（实测 60s 内不回帧）。改用本模块自己的子进程入口，
# 既不再 import bridge，也保留硬超时与内存上限。
_USE_PDF_SUBPROCESS = os.name == "nt"
_PDF_ERROR_CHARS = 500
_MISSING_PYPDF = "pypdf is not installed; run dsh-scrapling setup --feature documents --apply"


class PdfParseResult(TypedDict, total=False):
    """解析子进程回包：成功与失败共用一份可选的字段表。

    ``ok`` 是判别位；失败回包没有 ``content`` 等字段。用 ``total=False`` 而不是
    两个只差字段的 TypedDict，是因为这份值跨进程经 ``multiprocessing.Queue``
    回传，读侧本来就要先看 ``ok`` 再取字段。
    """

    ok: bool
    code: str
    message: str
    content: str
    pageCount: int
    pagesRead: int
    truncated: bool


class DocumentReadResult(TypedDict):
    """``document.read`` 对宿主返回的公开结果。"""

    url: str
    bytes: int
    pageCount: int
    pagesRead: int
    content: str
    truncated: bool


__all__ = ["available", "read", "DocumentReadResult"]


def available() -> bool:
    """pypdf 是否可导入；缺包不影响 sidecar 启动。"""
    try:
        from pypdf import PdfReader
    except ImportError:
        return False
    return callable(PdfReader)


def _error(code: str, message: str) -> Exception:
    from adapters import AdapterError

    return AdapterError(code, message)


def _positive(value: Any, field: str, default: int) -> int:
    from adapters import _positive_int

    return _positive_int(value, field, default)


def _limits(args: dict[str, Any]) -> tuple[int, int, int]:
    """模型上限只能向下收，部署缺省值就是各参数声明的三档默认值。

    输出预算的入参名仍是 ``maxOutputChars``（历史契约），语义按 UTF-8 字节兑现；
    宿主与设置卡用同一个名字，不存在第二个未接线的别名。
    """
    deployment = args.get("deployment")
    if deployment is None:
        deployment = {}
    if not isinstance(deployment, dict):
        raise _error("BAD_ARGS", "deployment must be an object")
    byte_ceiling = _positive(deployment.get("documentMaxBytes"), "deployment.documentMaxBytes", DEFAULT_MAX_BYTES)
    page_ceiling = _positive(deployment.get("documentMaxPages"), "deployment.documentMaxPages", DEFAULT_MAX_PAGES)
    output_ceiling = _positive(
        deployment.get("documentMaxOutputChars"),
        "deployment.documentMaxOutputChars",
        DEFAULT_MAX_OUTPUT_BYTES,
    )
    requested_bytes = _positive(args.get("maxBytes"), "maxBytes", byte_ceiling)
    requested_pages = _positive(args.get("maxPages"), "maxPages", page_ceiling)
    requested_output = _positive(args.get("maxOutputChars"), "maxOutputChars", output_ceiling)
    return (
        min(requested_bytes, byte_ceiling),
        min(requested_pages, page_ceiling),
        min(requested_output, output_ceiling),
    )


def _clip_utf8(text: str, limit: int) -> tuple[str, bool]:
    """按 UTF-8 字节截断，返回 ``(文本, 是否截断)``。

    截在多字节字符中间时丢弃残片，避免把半个 UTF-8 序列交给宿主。``limit`` 为 0
    只在内部预算刚好用尽时出现，返回空串而不是越界。
    """
    if limit <= 0:
        return "", bool(text)
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text, False
    return encoded[:limit].decode("utf-8", "ignore"), True


def _page_block(index: int, text: str) -> str:
    """把一页压成结果里的固定分隔格式。"""
    return f"--- Page {index + 1} ---\n{text.strip()}"


def _limit_pdf_worker_memory() -> bool:
    """给解析子进程设一个 POSIX 地址空间上限，失败时保持 pypdf 的内部上限。

    这是纵深防御：父进程仍有硬超时，超时会直接 ``kill``；但压缩炸弹可能在超时前
    先把内存吃光。``resource`` 与 ``RLIMIT_AS`` 都不是跨平台的（Windows 没有），
    所以只有真正设上才返回 True，其余情况安静退回。
    """
    try:
        # Windows 的 typeshed 里没有 RLIMIT_*，静态 import 会让 Windows 的 mypy 直接判错；
        # 运行期确实要靠 ImportError 退回，所以这里按模块名动态取，类型面保持 Any。
        resource = importlib.import_module("resource")
    except ImportError:
        return False
    try:
        limit = PDF_WORKER_MEMORY_LIMIT_BYTES
        _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, int(hard))
        resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    except AttributeError, OSError, ValueError:
        return False
    return True


def _clean_pdf_error(error: BaseException, path: str) -> str:
    """错误文本去掉临时路径，并封顶长度。"""
    message = f"{type(error).__name__}: {error}"
    for needle in (path, str(Path(path).parent)):
        if needle:
            message = message.replace(needle, "<temporary PDF>")
    return message[:_PDF_ERROR_CHARS]


def _parse_pdf(path: str, max_pages: int, max_output_bytes: int) -> PdfParseResult:
    """纯解析函数：输入临时文件，返回结构化结果或结构化错误。

    这个函数在子进程里执行，但也能被单元测试直接调用 —— 把 pypdf 的全部行为
    收在这里，子进程包装层只负责「跑它、回传、异常时定退出码」。
    """
    from pypdf.errors import LimitReachedError

    try:
        from pypdf import PdfReader

        reader = PdfReader(path)
        if reader.is_encrypted and reader.decrypt("") == 0:
            return {
                "ok": False,
                "code": "PDF_ENCRYPTED",
                "message": "encrypted PDFs need a password; provide an unencrypted copy",
            }
        page_count = len(reader.pages)
        pages_read = min(page_count, max_pages)
        parts: list[str] = []
        used = 0
        has_text = False
        truncated = False
        for index in range(pages_read):
            text = reader.pages[index].extract_text() or ""
            if text.strip():
                has_text = True
            block = _page_block(index, text)
            separator = "\n\n" if parts else ""
            candidate = separator + block
            encoded_len = len(candidate.encode("utf-8"))
            if used + encoded_len > max_output_bytes:
                remaining = max_output_bytes - used
                # 分隔符本身放不下时宁可结束在上一页，不要把 "---" 截成半行。
                if parts and remaining <= len(separator.encode("utf-8")):
                    pages_read = index
                    truncated = True
                    break
                parts.append(_clip_utf8(candidate, remaining)[0])
                pages_read = index + 1
                truncated = True
                break
            parts.append(candidate)
            used += encoded_len
        else:
            if page_count > pages_read:
                truncated = True
        content = "".join(parts)
        if not has_text:
            if truncated:
                # 只读了前几页（页数上限或输出预算先到）且它们都是空白页时，后面可能还有
                # 文本；返回截断的成功结果，不能误报整份 PDF 是扫描件。
                return {
                    "ok": True,
                    "content": content,
                    "pageCount": page_count,
                    "pagesRead": pages_read,
                    "truncated": True,
                }
            return {
                "ok": False,
                "code": "PDF_SCANNED",
                "message": "PDF has no extractable text; scanned pages need OCR",
            }
        return {
            "ok": True,
            "content": content,
            "pageCount": page_count,
            "pagesRead": pages_read,
            "truncated": truncated,
        }
    except LimitReachedError as error:
        return {"ok": False, "code": "PDF_TOO_LARGE", "message": _clean_pdf_error(error, path)}
    except MemoryError:
        raise
    except Exception as error:  # noqa: BLE001 —— 子进程边界只回结构化错误
        return {
            "ok": False,
            "code": "PDF_INVALID",
            "message": f"not a readable PDF: {_clean_pdf_error(error, path)}",
        }


def _parse_pdf_worker(path: str, max_pages: int, max_output_bytes: int, result_queue: Any) -> None:  # pragma: no cover
    """子进程包装层：解析结果走队列，内存耗尽用退出码 70 告诉父进程。

    子进程继承了 sidecar 的 stdout，而 stdout 是唯一的协议帧通道；pypdf 的警告
    或第三方库的 print 一旦落进去就会破坏帧。解析期间把两条标准流都接到 devnull。
    """
    _limit_pdf_worker_memory()
    try:
        with (
            open(os.devnull, "w", encoding="utf-8") as sink,
            contextlib.redirect_stdout(sink),
            contextlib.redirect_stderr(sink),
        ):
            payload = _parse_pdf(path, max_pages, max_output_bytes)
    except MemoryError:
        os._exit(70)
    except BaseException:  # noqa: BLE001 —— 子进程边界只定退出码
        os._exit(1)
    try:
        result_queue.put(payload)
    except Exception:  # noqa: BLE001 —— 队列写不进去只定退出码
        os._exit(1)


def _parse_pdf_subprocess(
    path: str,
    *,
    max_pages: int,
    max_output_bytes: int,
    timeout: float,
) -> PdfParseResult:
    """Windows 用的独立解释器路径：不经过 multiprocessing 的 spawn 主模块导入。

    :param path: 已下载到临时目录的 PDF 路径
    :param max_pages: 最多读取的页数
    :param max_output_bytes: 输出 UTF-8 字节上限
    :param timeout: 墙钟上限，秒
    :returns: 子进程回传的结构化结果
    """
    if timeout <= 0:
        raise _error("REQUEST_TIMEOUT", "PDF parsing has no time left in requestTimeoutSeconds")
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--pdf-worker",
        path,
        str(max_pages),
        str(max_output_bytes),
    ]
    try:
        # 参数表全由本模块常量与临时 PDF 路径组成，没有 shell。
        completed = subprocess.run(  # noqa: S603  # nosec B603
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as error:
        raise _error(
            "REQUEST_TIMEOUT",
            f"PDF parsing exceeded requestTimeoutSeconds ({timeout:g}s)",
        ) from error
    if completed.returncode == 70:
        raise _error("RESOURCE_EXHAUSTED", "PDF parser ran out of memory")
    if completed.returncode != 0:
        raise _error("FETCH_FAILED", f"PDF parser exited with code {completed.returncode}")
    try:
        payload = json.loads(completed.stdout)
    except (TypeError, ValueError) as error:
        raise _error("FETCH_FAILED", "PDF parser returned invalid JSON") from error
    if not isinstance(payload, dict):
        raise _error("FETCH_FAILED", "PDF parser returned a non-object payload")
    typed = cast(PdfParseResult, payload)
    if typed.get("ok") is not True:
        raise _error(str(typed.get("code") or "FETCH_FAILED"), str(typed.get("message") or "PDF parse failed"))
    return typed


def _pdf_worker_main(argv: list[str], *, limit_memory: bool = True) -> int:
    """本模块以 ``--pdf-worker`` 启动时的入口。

    与 :func:`_parse_pdf_worker` 的职责相同，但回包走 stdout 的 JSON，而不是
    ``multiprocessing.Queue``；父进程用 subprocess 的墙钟超时直接 kill。

    :param argv: ``[path, max_pages, max_output_bytes]``
    :param limit_memory: 是否给当前进程设置地址空间上限；测试在同一进程里直调本函数
        时必须传 ``False``，否则上限会留在测试进程上，后续再 spawn 子进程会 ENOMEM
    :returns: 退出码；70 表示内存耗尽，1 表示解析边界失败，2 表示参数不对
    """
    if len(argv) != 3:
        return 2
    path, raw_pages, raw_bytes = argv
    try:
        max_pages = int(raw_pages)
        max_output_bytes = int(raw_bytes)
    except ValueError:
        return 2
    if limit_memory:
        _limit_pdf_worker_memory()
    try:
        with contextlib.redirect_stdout(sys.stderr):
            payload = _parse_pdf(path, max_pages, max_output_bytes)
    except MemoryError:
        return 70
    except BaseException:  # noqa: BLE001 —— 子进程边界只定退出码
        return 1
    try:
        sys.stdout.write(json.dumps(payload, ensure_ascii=True))
        sys.stdout.flush()
    except OSError:
        return 1
    return 0


def _parse_pdf_isolated(
    path: str,
    *,
    max_pages: int,
    max_output_bytes: int,
    timeout: float,
) -> PdfParseResult:
    """在独立进程里解析 PDF；超时或取消直接 kill，不等待 pypdf 自己返回。"""
    if timeout <= 0:
        raise _error("REQUEST_TIMEOUT", "PDF parsing has no time left in requestTimeoutSeconds")
    if _USE_PDF_SUBPROCESS:
        return _parse_pdf_subprocess(
            path,
            max_pages=max_pages,
            max_output_bytes=max_output_bytes,
            timeout=timeout,
        )
    # spawn 子进程按父进程的 sys.path 重新 import；测试与嵌入场景常把 py/ 从 path
    # 临时移走，只留下已导入的模块对象。把本模块目录放到最前并去掉旧项，重复调用不会
    # 无限堆叠 sys.path 条目。
    module_dir = str(Path(__file__).resolve().parent)
    sys.path[:] = [module_dir, *(entry for entry in sys.path if entry != module_dir)]
    context = multiprocessing.get_context("spawn")
    result_queue = context.Queue(maxsize=1)
    process = context.Process(
        target=_parse_pdf_worker,
        args=(path, max_pages, max_output_bytes, result_queue),
        daemon=True,
    )
    try:
        process.start()
    except BaseException:
        result_queue.cancel_join_thread()
        result_queue.close()
        raise
    deadline = time.monotonic() + timeout
    payload: PdfParseResult | None = None
    try:
        while True:
            try:
                payload = result_queue.get(timeout=0.05)
                break
            except queue.Empty:
                pass
            raise_if_cancelled()
            if process.exitcode is not None:
                # 子进程退出前 Queue 的 feeder 线程会把结果刷进管道；先 join 到进程真正
                # 收尾，再取结果，避免「put 已完成、进程先退出」时 0.2s 等待内拿不到。
                process.join(timeout=1.0)
                try:
                    payload = result_queue.get(timeout=0.2)
                except queue.Empty:
                    payload = None
                break
            if time.monotonic() >= deadline:
                process.kill()
                process.join(1)
                raise _error(
                    "REQUEST_TIMEOUT",
                    f"PDF parsing exceeded requestTimeoutSeconds ({timeout:g}s)",
                )
        if payload is None:
            code = "RESOURCE_EXHAUSTED" if process.exitcode == 70 else "FETCH_FAILED"
            raise _error(code, f"PDF parser exited with code {process.exitcode}")
        if payload.get("ok") is not True:
            raise _error(str(payload.get("code") or "FETCH_FAILED"), str(payload.get("message") or "PDF parse failed"))
        return cast(PdfParseResult, payload)
    finally:
        if process.is_alive():
            process.kill()
        process.join(1)
        result_queue.cancel_join_thread()
        result_queue.close()


def read(args: dict[str, Any]) -> DocumentReadResult:
    """读一个 HTTP(S) PDF，返回页数、文本与截断标记。"""
    import guard
    import media
    from adapters import _cookie_map, _header_map, _positive_number, _url, _url_blocked_error

    if not available():
        raise _error("DEPENDENCY_MISSING", _MISSING_PYPDF)
    url = _url(args)
    allowed, reason = guard.url_allowed(url)
    if not allowed:
        raise _url_blocked_error(url, reason)
    max_bytes, max_pages, max_output_bytes = _limits(args)
    headers = _header_map(args.get("headers"), "headers")
    cookies = _cookie_map(args.get("cookies"), "cookies")
    timeout = _positive_number(args.get("timeoutSeconds"), "timeoutSeconds", 120.0)
    impersonate = args.get("impersonate")
    if not isinstance(impersonate, str) or not impersonate:
        impersonate = "chrome"

    started = time.monotonic()
    # TemporaryDirectory 包住整个读取过程：头部预检、流式超限、解析失败与加密/扫描
    # 分支都走同一个 finally，不把远端 PDF 留在用户目录或系统临时目录里。
    with tempfile.TemporaryDirectory(prefix="dsh-scrapling-document-") as temporary:
        downloaded = media._download_via_stream(
            url,
            name="document.pdf",
            directory=Path(temporary),
            limit=max_bytes,
            timeout=timeout,
            headers=headers,
            cookies=cookies,
            impersonate=impersonate,
            too_large_code="PDF_TOO_LARGE",
        )
        # 父进程保留一次 import：既覆盖「available 之后包被卸掉」的竞态，也不让
        # pypdf 只在子进程里出现；真正解析仍由子进程完成。
        try:
            import pypdf
        except ImportError as error:
            raise _error("DEPENDENCY_MISSING", _MISSING_PYPDF) from error
        if not hasattr(pypdf, "PdfReader"):
            raise _error("DEPENDENCY_MISSING", _MISSING_PYPDF)
        remaining = timeout - (time.monotonic() - started)
        parsed = _parse_pdf_isolated(
            downloaded["path"],
            max_pages=max_pages,
            max_output_bytes=max_output_bytes,
            timeout=remaining,
        )
        raise_if_cancelled()
        return {
            "url": redact_url_secrets(url),
            "bytes": downloaded["bytes"],
            "pageCount": parsed["pageCount"],
            "pagesRead": parsed["pagesRead"],
            "content": parsed["content"],
            "truncated": parsed["truncated"],
        }


if __name__ == "__main__":  # pragma: no cover —— 只有被 _parse_pdf_subprocess 拉起时才走
    sys.exit(_pdf_worker_main(sys.argv[2:]))
