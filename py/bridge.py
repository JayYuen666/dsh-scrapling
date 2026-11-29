"""py/bridge.py —— 常驻 Python 进程的入口：JSON-lines 请求/响应服务。

为什么是常驻进程而不是每次拉起：Scrapling 最有价值的三块能力（浏览器会话、adaptive
选择器的 SQLite 指纹库、Spider 的断点）全都跨请求有状态。每次新进程会把 cookie、
指纹库和浏览器实例全部丢掉，等于只用了 Scrapling 的静态部分。

协议（Host -> Python，每行一个 JSON 对象）::

    {"id": "7", "method": "fetch", "params": {...}}
    {"id": "cancel-7", "method": "cancel", "params": {"id": "7"}}

取消只设置请求 token；适配器在抓取、读取与动作的安全边界检查，不强行中断阻塞调用。

响应（Python -> Host，同样一行一个）::

    {"id": "7", "ok": true,  "result": {...}}
    {"id": "7", "ok": false, "error": {"code": "BAD_ARGS", "message": "..."}}

启动时先主动发一条**没有 id** 的事件帧，Host 侧据此做能力协商::

    {"event": "ready", "protocol": 1, "capabilities": {...}}

四条硬约束，写错了会静默坏掉：

1. **stdout 只能是协议帧。** 任何 ``print`` 或第三方库的进度输出都会把 JSON-lines
   流打坏，所以本文件与 adapters 的一切日志都走 stderr。
2. **一行一帧且不能交错。** 并发请求各自回帧时要串行化，否则两个响应会被拼在同一行。
3. **读 stdin 要按字节自行切行。** 逐帧读取既不能等 ``read(n)`` 读满（管道上会一直
   空等），也不能让 ``readline()`` 把整行先吃进内存（超长残帧会先占住无界缓冲）；
   因此按块取字节、在自建的缓冲区里切行并增量判长。
4. **worker 数与并发上限一致。** 浏览器抓取很吃内存（每个 Chromium 实例数百 MB），
   无上限会让几个并行的工具调用把机器拖垮。

用法（``-u`` 关缓冲、``-I`` 隔离，避免用户 site-packages 里的同名模块把 scrapling 顶掉）::

    python -u -I bridge.py
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
import traceback
from io import BufferedReader
from typing import TYPE_CHECKING, Any, Callable, cast

if TYPE_CHECKING:
    from cancellation import CancellationToken

# 协议帧与日志一律 UTF-8：宿主按 UTF-8 解码本进程的 stdout/stderr，而两者都是管道。
# 管道在 Windows 上默认走本地 ANSI 代码页；`LC_ALL=C` 配上 `PYTHONUTF8=0` 这类环境
# 也会让它们退成 ascii —— 那时 emit 里的非 ASCII 正文会抛 UnicodeEncodeError，而
# worker 把它当请求异常吞掉，调用方拿不到任何响应，只能等到超时。
# backslashreplace 处理另一个方向：json.loads 能把 "\ud800" 解成孤立代理项，严格编码
# 会让整帧写不出去，替换成转义文本至少留下可读的痕迹。
# 用 getattr 取 reconfigure：被重定向成 io.StringIO 的流没有这个方法（测试与嵌宿主都可能
# 这么做），缺了它不该让整个 sidecar 起不来。
# newline="\n"：协议帧以 LF 分帧，而 Windows 的文本模式会把 "\n" 翻成 "\r\n"；宿主侧虽然
# 容忍行尾的 \r，但那是容忍，不该由协议来依赖。
for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if callable(_reconfigure):
        _reconfigure(encoding="utf-8", errors="backslashreplace", newline="\n")

MIN_PYTHON = (3, 14)


def check_python(version_info: tuple[int, ...] = tuple(sys.version_info[:3])) -> str | None:
    """低于 Python 3.14 这个下限时返回给用户的消息，达标返回 None。

    :param version_info: 要判定的版本；默认当前解释器的前三段，调用方可注入。
    """
    if (version_info[0], version_info[1]) >= MIN_PYTHON:
        return None
    current = ".".join(str(part) for part in version_info[:3])
    return (
        f"dsh-scrapling 需要 Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+，当前 {current}。"
        "插件用的是 PATH 上的 python3（设置页留空即该解释器），请升级它，或在设置里填 3.14+ 的绝对路径。"
    )


_gate_message = check_python()
if _gate_message is not None:
    # 走 stderr：stdout 是协议帧通道，往它写一行散文会把整条 JSON-lines 流打坏。
    print(_gate_message, file=sys.stderr)
    raise SystemExit(78)


# 让 py/ 目录里的 guard 能被 adapters 用 `from guard import install` 找到。
# 必须走 os.path：宿主传进来的 bridgePath 是 path.join(import.meta.dirname, "py", "bridge.py")
# 的产物，Windows 上是反斜杠分隔，按 "/" 切会得到整个文件路径，于是 adapters/guard 全都
# import 不到、ready 握手永远等不到。`-I` 又关掉了脚本目录自动进 sys.path，所以这一步不能省。
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)


def configure_ca_bundle() -> str | None:
    """环境里没有指定 CA 包时，用 certifi 的那份兜底，返回实际用上的路径。

    为什么需要这一步：托管 CPython（``runtime/python/<版本>/``）编译时没有自己的
    OpenSSL 配置，``ssl.get_default_verify_paths()`` 在 macOS 上会落到系统库
    ``/private/etc/ssl/cert.pem``。那份库缺若干公开根 —— 实测 example.com 走
    SSL.com 链，系统库里验不过（``openssl s_client`` 报 ``verify error:num=20``，
    同一张证书链用 certifi 的 bundle 验则 ``Verify return code: 0``）。症状在插件这一层
    是 ``scrapling_fetch`` 一律 ``FETCH_FAILED ... unable to get local issuer certificate``，
    而 curl_cffi 与 urllib 的报错都只说「找不到签发者」，看不出是信任源选错了。

    两枚变量都要设，因为它们喂的是两条不同的链：``SSL_CERT_FILE`` 给 Python 的 ``ssl``
    （urllib、httpx、playwright 一侧），``CURL_CA_BUNDLE`` 给 libcurl（curl_cffi 的
    impersonate 路径）。

    只在两枚变量都没被设过时才动手（**空值按没设处理**）：用户显式指定的 CA 包
    （企业 MITM 代理、自签根）必须压过这里的兜底，否则那些环境反而全坏。

    :returns: 兜底用上的 bundle 路径；certifi 不可用、或两枚变量都已有非空取值时返回 None
    """
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("CURL_CA_BUNDLE"):
        return None
    try:
        import certifi
    except ImportError:
        # certifi 是 runtime-requirements 里钉版的传递依赖，真装不上时不该把 sidecar
        # 拖死：退回系统库只是少几个根，能连的主机照连。
        return None
    bundle = certifi.where()
    if not bundle:
        return None
    # 早退那一支已经确认两枚都为空，所以这里直接赋值（而不是 setdefault）：
    # 直接赋值与「空值算没设」同口径，空值环境也会真的被兜底路径填上。
    os.environ["SSL_CERT_FILE"] = bundle
    os.environ["CURL_CA_BUNDLE"] = bundle
    return bundle


CA_BUNDLE = configure_ca_bundle()

PROTOCOL_VERSION = 1

# 并发上限：与工作线程数一致，多了也只是排队。
MAX_INFLIGHT = 4

# 单帧字节上限。切出整行后先判长度再解析：解析本身就要把这行再展开一份。
# 读侧按块累积，一旦缓冲超过上限就弃帧报 BAD_FRAME，不会为一个不带换行的写入
# 继续累积。宿主侧对每个工具的输出另有封顶，这条防的是「入参本身很大」。
MAX_FRAME_BYTES = 8 * 1024 * 1024

# 待处理队列的深度上限。队列只在 worker 全部占满时增长，而 worker 数是 MAX_INFLIGHT，
# 所以正常情况下的深度约等于 MAX_INFLIGHT；超过它说明调用方在以远超并发的速率灌帧，
# 继续收就是纯粹的内存增长。判否让调用方自己退避。
MAX_QUEUE_DEPTH = MAX_INFLIGHT * 4
# 关机时每一路 close（爬虫、会话）的最长等待秒数。取 10 秒：浏览器会话的退出要给
# Chromium 进程留收尾时间，而 sidecar 自己已经不再服务任何请求，等更久只是把
# 「有界关机」变回无界。
SHUTDOWN_CLOSE_TIMEOUT = 10.0

_WRITE_LOCK = threading.Lock()
_SLOTS = threading.Semaphore(MAX_INFLIGHT)
_QUEUE: list[dict[str, Any]] = []
_QUEUE_LOCK = threading.Lock()
_WORKERS_LOCK = threading.Lock()
_WORKERS: list[threading.Thread] = []
_REQUEST_TOKENS_LOCK = threading.Lock()
_REQUEST_TOKENS: dict[str, CancellationToken] = {}


def log(message: str) -> None:
    """写日志到 stderr。stdout 留给协议帧。"""
    print(f"[bridge] {message}", file=sys.stderr, flush=True)


def emit(frame: dict[str, Any]) -> None:
    """写一帧到 stdout 并立刻冲刷。

    冲刷是必须的：Host 侧按行阻塞读取，不冲的话响应会卡在缓冲区里直到进程退出。
    """
    line = json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
    with _WRITE_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def ok(request_id: Any, result: Any) -> dict[str, Any]:
    """构造成功响应帧。

    :param request_id - 原样回传请求的 id
    :param result - 业务结果
    :returns: 响应帧
    """
    return {"id": request_id, "ok": True, "result": result}


def fail(request_id: Any, code: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    """构造失败响应帧。

    :param request_id - 原样回传请求的 id
    :param code - 机器可读错误码
    :param message - 人读信息
    :param details - 可选的机器可读细节（例如动作失败的下标）
    :returns: 响应帧
    """
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error["details"] = details
    return {"id": request_id, "ok": False, "error": error}


def _register_request(request_id: Any) -> CancellationToken | None:
    """为已接收的请求登记 token；排队项也登记，出队后先检查再执行。"""
    from cancellation import CancellationToken

    if not isinstance(request_id, str):
        return None
    with _REQUEST_TOKENS_LOCK:
        token = _REQUEST_TOKENS.get(request_id)
        if token is None:
            token = CancellationToken()
            _REQUEST_TOKENS[request_id] = token
        return token


def _release_request(request_id: Any, token: CancellationToken | None) -> None:
    """只摘自己这一笔，避免延迟完成或重复 id 误删后来登记的 token。"""
    if token is None or not isinstance(request_id, str):
        return
    with _REQUEST_TOKENS_LOCK:
        if _REQUEST_TOKENS.get(request_id) is token:
            _REQUEST_TOKENS.pop(request_id, None)


def _cancel_request(request_id: Any) -> bool:
    """设置运行中或排队请求的取消事件；未知、已完成 id 都是 no-op。"""
    if not isinstance(request_id, str):
        return False
    with _REQUEST_TOKENS_LOCK:
        token = _REQUEST_TOKENS.get(request_id)
        if token is None:
            return False
        token.cancel()
        return True


# scrapling 的可选 extra（fetchers / rag）会按需导入这些包；只有它们缺失才算
# 「环境没装对」。其它 ModuleNotFoundError 是本插件自己的导入缺陷，不能包装成
# 安装提示——用户照提示装完仍然会失败。
OPTIONAL_DEPENDENCIES = frozenset(
    {
        "markdownify",
        "playwright",
        "patchright",
        "curl_cffi",
        "browserforge",
        "msgspec",
        "protego",
        "anyio",
        "click",
        "apify_fingerprint_datapoints",
    }
)


def handle(frame: dict[str, Any]) -> dict[str, Any]:
    """分发一个请求帧，并把取消 token 绑定到这一次 handler 调用。"""
    from cancellation import RequestCancelled, bind, raise_if_cancelled

    request_id = frame.get("id")
    token = _register_request(request_id)
    try:
        with bind(token) if token is not None else contextlib.nullcontext():
            try:
                raise_if_cancelled()
                return _handle_request(frame)
            except RequestCancelled:
                return fail(request_id, "SIDECAR_ABORTED", f"{frame.get('method')} was cancelled")
    finally:
        _release_request(request_id, token)


def _handle_request(frame: dict[str, Any]) -> dict[str, Any]:
    """校验并执行一个已绑定取消上下文的请求。"""
    import adapters
    from cancellation import RequestCancelled, raise_if_cancelled

    request_id = frame.get("id")
    method = frame.get("method")
    params = frame.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return fail(request_id, "BAD_ARGS", "params must be an object")
    if not isinstance(method, str):
        return fail(request_id, "BAD_ARGS", "method must be a string")

    handler: Callable[[dict[str, Any]], Any] | None = adapters.METHODS.get(method)
    if handler is None:
        return fail(request_id, "UNKNOWN_METHOD", f"unknown method: {method}")

    with _SLOTS:
        try:
            # 等待并发名额期间也可能收到 cancel；拿到名额后再判一次。
            raise_if_cancelled()
            return ok(request_id, handler(params))
        except RequestCancelled:
            raise
        except adapters.AdapterError as error:
            return fail(request_id, error.code, str(error), error.details)
        except ModuleNotFoundError as error:
            # 缺的是可选依赖，不是抓取失败。落到下面的 FETCH_FAILED 会把它说成「请求出错」，
            # 而模型与用户对这两种情况的正确反应完全不同：前者该退避重试，后者该去装包。
            # 报错必须指向后者，所以单列一个码，并把本插件的硬性安装命令直接写进去——
            # Scrapling 自己只说「装 markdownify」，而本插件要的是整个 extra。
            missing = error.name or "某个模块"
            if missing not in OPTIONAL_DEPENDENCIES:
                # 插件自身代码里的导入错误同样会抛 ModuleNotFoundError；把它说成
                # 「去装 rag extra」会让用户装完仍然报同一个错。
                log(f"{method} aborted: internal import failed: {missing}")
                return fail(
                    request_id,
                    "FETCH_FAILED",
                    f"内部依赖导入失败：{missing}（这是插件自身的缺陷，不是环境缺包）",
                )
            log(f"{method} aborted: missing dependency {missing}")
            return fail(
                request_id,
                "DEPENDENCY_MISSING",
                f"缺少可选依赖 {missing}，这次调用无法执行。本插件的默认 extractionType 是 "
                f'markdown，需要 scrapling 的 rag extra：pip install "scrapling[rag]>=0.5,<0.6"',
            )
        except Exception as error:  # noqa: BLE001 —— 任何异常都要变成一帧错误，不能让线程死掉
            log(f"{method} failed: {type(error).__name__}: {error}")
            log(traceback.format_exc())
            return fail(request_id, "FETCH_FAILED", f"{type(error).__name__}: {error}")


def _drain() -> dict[str, Any] | None:
    """取一帧待处理请求；队列空给 None。"""
    with _QUEUE_LOCK:
        return _QUEUE.pop(0) if _QUEUE else None


def _worker() -> None:
    """工作线程：取帧、处理、回帧。空闲时退出，由 ``_ensure_worker`` 按需再拉起。

    空闲退出而不是常驻，是为了让「跑过的 worker」不被记成活线程 —— 否则线程计数会
    只增不减，最后再多的请求也没有 worker 处理。
    """
    try:
        while True:
            frame = _drain()
            if frame is None:
                # 短暂等一下再退出：入队与起线程之间总有一个时间差，
                # 立刻退出等于把这个窗口留给运气。
                time.sleep(0.05)
                frame = _drain()
            if frame is None:
                # 「判定该退出」必须与入队互斥：读者是在 _QUEUE_LOCK 里 append 之后才去数
                # worker 的，而这里在同一个锁里复查队列 —— 否则会出现「_ensure_worker 看到
                # 我还活着所以不补人，我随后就退了」，那一帧被永久搁置在队列里。
                with _QUEUE_LOCK:
                    if _QUEUE:
                        continue
                    with _WORKERS_LOCK:
                        current = threading.current_thread()
                        if current in _WORKERS:
                            _WORKERS.remove(current)
                    return
            try:
                emit(handle(frame))
            except Exception as error:  # noqa: BLE001 —— 连序列化失败都不能让线程死掉
                request_id = frame.get("id")
                log(f"emit failed for request {request_id}: {type(error).__name__}: {error}")
                try:
                    emit(fail(request_id, "INTERNAL", f"failed to emit response: {type(error).__name__}: {error}"))
                except Exception as fallback_error:  # noqa: BLE001 —— 兜底帧也写不出去，只能留日志
                    log(
                        f"fallback frame for request {request_id} also failed: "
                        f"{type(fallback_error).__name__}: {fallback_error}"
                    )
    finally:
        with _WORKERS_LOCK:
            current = threading.current_thread()
            if current in _WORKERS:
                _WORKERS.remove(current)


def _ensure_worker(count: int) -> None:
    """保证活着的工作线程数达到 count。

    刻意**不用** ``threading.active_count()``：那是全局线程数，会把 Playwright、
    patchright 留下的后台线程一起算进来，于是本包自己的 worker 永远算不满，一个请求
    都不会被处理。这里只数本包自己拉起来的线程。

    :param count: 期望的存活线程数，上限 MAX_INFLIGHT
    """
    wanted = max(1, min(count, MAX_INFLIGHT))
    while True:
        with _WORKERS_LOCK:
            _WORKERS[:] = [item for item in _WORKERS if item.is_alive()]
            if len(_WORKERS) >= wanted:
                return
            worker = threading.Thread(target=_worker, daemon=True, name="bridge-worker")
            _WORKERS.append(worker)
            worker.start()


def _run_bounded(label: str, action: Callable[[], None], timeout: float) -> None:
    """在后台线程里跑一次关闭并等它有界完成。

    `close_all_crawls()` / `close_all_sessions()` 自己没有超时：它们要等 handler 释放
    持有的锁，而那时 drain 已经放弃等待，关机就会从「有界」变成等一个不确定的对端。
    超时后不重跑也不硬等——进程马上要退，这些资源由 OS 收；留一行日志是为了让宿主侧
    读得出「这一轮是超时收的场」而不是「关干净了」。
    """
    worker = threading.Thread(target=action, daemon=True, name=f"bridge-{label}")
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        log(f"shutdown: {label} still running after {timeout}s; leaving it to process exit")


def _shutdown_crawls() -> None:
    """退出前叫停全部爬虫，并给它们的线程一点收尾时间。

    蜘蛛跑在自己的线程里：进程退出它们才退，中间还能往 stdout 推事件帧 —— 那时宿主已经
    不读这一路了，帧落进管道就是没人认领的字节。所以爬虫要在会话之前关：蜘蛛自己也要用
    浏览器，先把会话抽走只会让它在下一次请求里抛。
    """

    def close() -> None:
        try:
            import crawl

            crawl.close_all_crawls()
        except Exception as error:  # noqa: BLE001 —— 关不掉也不能拖住关机
            log(f"failed to stop crawls: {type(error).__name__}: {error}")

    _run_bounded("close-crawls", close, SHUTDOWN_CLOSE_TIMEOUT)


def _shutdown_sessions() -> None:
    """退出前关掉全部会话。

    浏览器会话是独立进程：sidecar 自己退了、Chromium 还活着，就成了没人管的孤儿。
    """

    def close() -> None:
        try:
            import adapters

            adapters.close_all_sessions()
        except Exception as error:  # noqa: BLE001 —— 关不掉也不能拖住关机
            log(f"failed to close sessions: {type(error).__name__}: {error}")

    _run_bounded("close-sessions", close, SHUTDOWN_CLOSE_TIMEOUT)


def _drain_before_exit(timeout: float = 5.0) -> None:
    """关机前给在途请求一个把话说完的机会。

    收到 shutdown 就直接 return 的话，队列里已排队的请求会被静默丢掉 —— Host 侧看到的
    是「没等到响应」而不是「被关机打断」。所以这里有界地等一下：等空了就走，等不到就
    把还排着的帧逐条点名再走，不无限期拖住关机。

    点名只覆盖队列里的帧：已经出队、正在 handler 里跑的请求没有一处集中的登记面，要命名
    它们就得在 worker 的热路径上加簿记，这比一条关机日志不值。那一路的后果由
    `_shutdown_crawls` / `_shutdown_sessions` 的有界关闭负责清理（宿主侧等的是帧，不是关闭）。

    :param timeout - 最长等待秒数
    """
    deadline = time.monotonic() + timeout
    while True:
        with _QUEUE_LOCK:
            pending = list(_QUEUE)
        with _WORKERS_LOCK:
            busy = any(item.is_alive() for item in _WORKERS)
        if not pending and not busy:
            return
        if time.monotonic() >= deadline:
            ids = [str(item.get("id", "(无 id)")) for item in pending]
            log(
                f"shutdown: giving up after {timeout}s — {len(ids)} 帧仍在队列里未应答 "
                f"ids={','.join(ids) if ids else '(空)'}"
            )
            return
        time.sleep(0.02)


def read_loop() -> int:
    """按字节读 stdin 并切成一帧一帧，直到 EOF 或收到 shutdown。

    :returns: 进程退出码
    """
    import adapters
    from guard import configure_from_env

    configure_from_env()

    try:
        emit(
            {
                "event": "ready",
                "protocol": PROTOCOL_VERSION,
                "capabilities": adapters.capabilities(),
            }
        )
    except Exception as error:  # noqa: BLE001
        log(f"failed to report readiness: {type(error).__name__}: {error}")

    # 必须按块读（read1），既不能用 read(65536)，也不能用 readline()。
    # BufferedReader.read(n) 的语义是「读满 n 字节或遇到 EOF」：宿主只要保持管道开着
    # （而常驻进程本来就该一直开着），它就会一直等下去，第一个请求永远进不来。
    # 批量发完立刻 close stdin 的探针能靠这条语义侥幸通过，逐帧交互的客户端会挂死。
    # readline() 则把整行读进内存**才**交回来：宿主侧 FrameSplitter 在
    # MAX_FRAME_BYTES 处增量截断，这里若等整行，一个不带换行的超长写入仍会把无界字节
    # 吃进内存（两侧同解的对称性缺口）。read1 有多少给多少，配合自建的 pending
    # 增量判长，超限即弃帧报 BAD_FRAME 并清到下一行。
    # typeshed 把 sys.stdin.buffer 标成 BinaryIO，那份协议里没有 read1；运行时它是
    # _io.BufferedReader（管道与重定向文件都实测到这一型），cast 补这处过粗的标注。
    stream = cast(BufferedReader, sys.stdin.buffer)
    pending = bytearray()

    def handle_raw(raw: bytes) -> bool:
        """处理一个完整帧（含行尾换行）。交回 False = 收到 shutdown，读循环退出。"""
        if not raw.strip():
            return True
        if len(raw) > MAX_FRAME_BYTES:
            emit(
                fail(
                    None,
                    "BAD_FRAME",
                    f"frame of {len(raw)} bytes exceeds the {MAX_FRAME_BYTES} byte limit",
                )
            )
            return True
        try:
            frame = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            emit(fail(None, "BAD_FRAME", f"unparsable frame: {error}"))
            return True
        if not isinstance(frame, dict):
            emit(fail(None, "BAD_FRAME", "frame must be an object"))
            return True
        if frame.get("method") == "cancel":
            params = frame.get("params")
            target = params.get("id") if isinstance(params, dict) else None
            if not isinstance(target, str) or not target:
                emit(fail(frame.get("id"), "BAD_ARGS", "cancel requires a non-empty string id"))
                return True
            _cancel_request(target)
            emit(ok(frame.get("id"), {"cancelled": True}))
            return True
        if frame.get("method") == "shutdown":
            emit(ok(frame.get("id"), {"stopping": True}))
            _drain_before_exit()
            # 与 EOF 路径同一套收尾：浏览器会话是独立进程，不显式关掉就会活过 sidecar
            # 本身。宿主的优雅关闭走的就是这一帧（见 lib/sidecar.ts 的 dispose）。
            _shutdown_crawls()
            _shutdown_sessions()
            return False
        # 顺序要紧：先入队再起 worker。反过来的话，新起的线程可能立刻醒来、
        # 看到空队列就退出，这一帧就永远没人处理 —— 且只在时序凑巧时才会复现。
        busy_reply: dict[str, Any] | None = None
        with _QUEUE_LOCK:
            depth = len(_QUEUE)
            if depth >= MAX_QUEUE_DEPTH:
                busy_reply = fail(
                    frame.get("id"),
                    "BUSY",
                    f"{depth} requests already queued (limit {MAX_QUEUE_DEPTH})",
                )
            else:
                _register_request(frame.get("id"))
                _QUEUE.append(frame)
                depth += 1
        if busy_reply is not None:
            # emit 在锁外：stdout 一旦阻塞（宿主读得慢），持锁写流会把全部 worker 的
            # _drain 一起冻住 —— 回帧可以慢，队列不能停。
            emit(busy_reply)
            return True
        _ensure_worker(min(depth, MAX_INFLIGHT))
        return True

    for chunk in iter(lambda: stream.read1(65536), b""):
        pending.extend(chunk)
        while b"\n" in pending:
            index = pending.index(b"\n")
            raw = bytes(pending[: index + 1])
            del pending[: index + 1]
            if not handle_raw(raw):
                log("stdin closed")
                return 0
        if len(pending) > MAX_FRAME_BYTES:
            # 无换行的超长残帧：与宿主侧 FrameSplitter 同解——弃缓冲、报 BAD_FRAME、
            # 进程不死，后续带换行的合法帧照常处理。
            del pending[:]
            emit(
                fail(
                    None,
                    "BAD_FRAME",
                    f"a frame went over the {MAX_FRAME_BYTES} byte limit without a newline",
                )
            )
    log("stdin closed")
    _drain_before_exit()
    _shutdown_crawls()
    _shutdown_sessions()
    return 0


def main() -> int:
    """进程入口。

    :returns: 退出码
    """
    log(f"protocol {PROTOCOL_VERSION} ready; python {sys.version.split()[0]}")
    try:
        return read_loop()
    except KeyboardInterrupt:  # pragma: no cover —— 只有手动 Ctrl+C 才会走到
        log("interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
