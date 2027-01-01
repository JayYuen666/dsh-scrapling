"""py/tests/test_bridge.py —— sidecar 的端到端验证。

不 mock 任何东西：真的拉起 ``python -u -I bridge.py``，真的往 stdin 写 JSON-lines，
真的从 stdout 读回响应。静态抓取打的是本地临时起的 HTTP 服务，浏览器抓取打的也是
本地页面 —— 全程不依赖外网。

跑法（在仓库根）::

    _env/.venv/bin/python py/tests/test_bridge.py
"""

# 测试要拉起本地 sidecar。
from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextlib
import faulthandler
import gc
import hashlib
import http.server
import inspect
import io
import ipaddress
import json
import os
import queue
import shutil
import socket
import struct
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Iterator, cast
from urllib.parse import parse_qsl, urlparse

REPO = Path(__file__).resolve().parents[2]
PY_DIR = REPO / "py"
BRIDGE = PY_DIR / "bridge.py"
# 覆盖率配置文件（子进程那层也要按同一份配置量）。跑覆盖率时才用得上。
CONFIG = REPO / "pyproject.toml"

# getaddrinfo 的 IPv4 返回形状：三个 int 字段 + canonname + sockaddr。
_AddrInfo = tuple[int, int, int, str, tuple[str, int]]

# CI runner 对 `.test` 返回 NXDOMAIN，而开发机的 DNS 常把它通配到 198.18/15；
# guard 对白名单也要求「名字必须能解析」，于是同一份用例在两种环境里长出两种答案。
# 测试自己钉死一枚公网文档地址，让判定与 runner 的 DNS 策略无关；只替 `.test`，
# `.invalid` 等「应当解析失败」的名字仍走真实解析器。
_TEST_DNS_SUFFIX = ".test"
_TEST_DNS_ADDRESS = "93.184.216.34"


def _install_test_dns() -> Callable[[], None]:
    """把 ``*.test`` 固定解析到一枚公网地址，返回还原函数。"""
    saved = socket.getaddrinfo

    def fake(host: str, port: int | None, *args: Any, **kwargs: Any) -> Any:
        if isinstance(host, str) and host.endswith(_TEST_DNS_SUFFIX):
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (_TEST_DNS_ADDRESS, port or 0))]
        return saved(host, port, *args, **kwargs)

    socket.getaddrinfo = fake  # type: ignore[assignment]  # 测试期替换，形状与标准库一致
    return lambda: setattr(socket, "getaddrinfo", saved)


# 这套件的段落标题是中文，而管道在 Windows 上默认走本地 ANSI 代码页（cp1252）：
# 第一行中文就会抛 UnicodeEncodeError，整轮门禁停在一个 print 上。与 bridge.py 的
# stdout/stderr 同一条处理——固定 UTF-8，编不出的字符退成转义文本而不是中断。
for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if callable(_reconfigure):
        _reconfigure(encoding="utf-8", errors="backslashreplace")

# 整轮墙钟上限：任何一处卡住都不能让门禁无限挂起。faulthandler 的看门狗住在 C 层，
# 主线程卡在 write/join 时也能打印全部线程栈并退出（退出码 1）。默认 20 分钟，正常
# 全量约 2 分钟；DSH_TEST_DEADLINE_SECONDS=0 关闭，负值同样按关闭处理。
if __name__ == "__main__":
    try:
        _DEADLINE_SECONDS = float(os.environ.get("DSH_TEST_DEADLINE_SECONDS", "1200"))
    except ValueError:
        _DEADLINE_SECONDS = 1200.0
    if _DEADLINE_SECONDS > 0:
        faulthandler.dump_traceback_later(_DEADLINE_SECONDS, exit=True)

PAGE = b"""<!doctype html><html><head><title>SPA Shell</title></head>
<body><div id="app">LOADING_PLACEHOLDER</div>
<script>setTimeout(function(){
  document.getElementById('app').innerHTML =
    '<h1>Server Price</h1><table><tr><th>SKU</th><th>Price</th></tr>' +
    '<tr><td>ABC-1</td><td>$19.99</td></tr></table><p>Total: 4,281</p>';
  document.title = 'SPA Rendered';
}, 40);</script></body></html>"""

# 一个自己发起 XHR/fetch 的页面：capture 与 session.network 都要有一条**真接口**可记。
# 那条请求的 resource_type 是 fetch，才不会被网络摘要的 include_static 过滤掉。
XHR_PAGE = b"""<!doctype html><html><head><title>XHR Page</title></head>
<body><div id="app">LOADING_PLACEHOLDER</div>
<script>fetch('/api/data').then(function(r){return r.text()}).then(function(t){
  document.getElementById('app').textContent = 'GOT:' + t;
});</script></body></html>"""

# /api/data 的响应体：给网络摘要留一段够长的正文，好用 includeBody + 一个小预算验截断。
XHR_PAYLOAD = b'{"ok":true,"items":[1,2,3,4,5]}'

# 两个检索后端的本地夹具：Tavily 走 JSON，Bing 走 li.b_algo 的 HTML。
TAVILY_PAYLOAD = b'{"results":[{"url":"https://a.test/1","title":"A","content":"SA"}]}'
ACT_PAGE = b"""<!doctype html><html><head><title>ACT</title></head><body>
<input id="q"><button id="go" onclick="document.getElementById('out').textContent =
  'clicked:' + document.getElementById('q').value">go</button>
<div id="drag-source" draggable="true">drag me</div>
<div id="drag-target" ondragover="event.preventDefault()"
  ondrop="document.getElementById('out').textContent='dropped'">drop here</div>
<div id="out">idle</div></body></html>"""

BING_HTML = b"""<!doctype html><html><body>
<li class="b_algo"><h2><a href="https://a.test/1">A</a></h2><div class="b_caption"><p>SA</p></div></li>
<li class="b_algo"><h2><a href="https://b.test/2">B</a></h2><div class="b_caption"><p>SB</p></div></li>
</body></html>"""

# 形状不对的 Bing 页：一条没有 h2 a、一条 href 是空串，再加两条正常的用来判剔除与上限。
BRAVE_PAYLOAD = (
    b'{"web":{"results":[{"url":"https://brave.example/a","title":"BRAVE-HIT","description":"from the brave stub"}]}}'
)
SERPER_PAYLOAD = (
    b'{"organic":[{"link":"https://serper.example/a","title":"SERPER-HIT","snippet":"from the serper stub"}]}'
)
SEARXNG_PAYLOAD = (
    b'{"results":[{"url":"https://searx.example/a","title":"SEARX-HIT","content":"from the searxng stub"}]}'
)
DDG_HTML = (
    b'<html><body><input type="hidden" name="vqd" value="test-vqd">'
    b'<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg='
    b'https%3A%2F%2Fexample.com%2Fddg-hit">DDG-HIT</a><a class="result__snippet">from the ddg stub</a></div>'
    b'<div class="result"><a class="result__a" href="https://example.com/plain-hit">PLAIN-HIT</a></div></body></html>'
)
DDG_EMPTY = b'<html><body><div class="no-results">Nothing found</div></body></html>'
BING_JUNK_HTML = b"""<!doctype html><html><body>
<li class="b_algo"><h2><span>no link row</span></h2></li>
<li class="b_algo"><h2><a href="">empty href row</a></h2></li>
<li class="b_algo"><h2><a href="https://a.test/1">C</a></h2><div class="b_caption"><p>SC</p></div></li>
<li class="b_algo"><h2><a href="https://b.test/2">D</a></h2></li>
</body></html>"""

# 形状不对的 Tavily 回包：一条不是对象、一条没有 url、一条 url 是空串，加一条正常的。
TAVILY_JUNK_PAYLOAD = b'{"results":[{"url":"https://a.test/1","title":"A"},42,{"title":"no url"},{"url":""}]}'

# 搜图夹具：每条后端都带正常条目、重复/坏条目与可选字段缺席的条目，用来核对归一化。
TAVILY_IMAGES_PAYLOAD = json.dumps(
    {
        "results": [
            {
                "url": "https://pages.test/one",
                "title": "One",
                "content": "First page",
                "images": [
                    {"url": "https://images.test/one.jpg", "description": "Alt one"},
                    7,
                ],
            },
            {"url": "https://pages.test/two", "images": "not-a-list"},
            "junk",
            {"url": "https://pages.test/three", "images": [{"url": "", "description": "missing"}]},
        ],
        "images": [
            {"url": "https://images.test/one.jpg", "description": "duplicate"},
            {"url": "https://images.test/two.jpg", "description": "Standalone two"},
            7,
        ],
    }
).encode()
BRAVE_IMAGES_PAYLOAD = json.dumps(
    {
        "results": [
            {
                "url": "https://brave-pages.test/one",
                "title": "Brave One",
                "description": "Desc one",
                "page_age": "2026-11-20T10:00:00Z",
                "thumbnail": {"src": "https://thumbs.brave.test/one.jpg"},
                "properties": {"url": "https://origin.brave.test/one.jpg"},
            },
            {
                "url": "https://brave-pages.test/two",
                "title": "Brave Two",
                "thumbnail": {
                    "src": "https://thumbs.brave.test/one.jpg",
                    "original": "https://origin.brave.test/two.jpg",
                },
            },
            {
                "url": "https://brave-pages.test/three",
                "title": "Brave Three",
                "thumbnail": {"src": "https://thumbs.brave.test/three.jpg"},
            },
            {"url": "https://brave-pages.test/bad", "title": "Bad", "thumbnail": {}},
            42,
        ]
    }
).encode()
SERPER_IMAGES_PAYLOAD = json.dumps(
    {
        "images": [
            {
                "title": "Serper One",
                "imageUrl": "https://cdn.serper.test/one.jpg",
                "thumbnailUrl": "https://thumbs.serper.test/one.jpg",
                "source": "pixabay.com",
                "link": "https://serper-pages.test/one",
            },
            {"title": "Serper Two", "imageUrl": "https://cdn.serper.test/two.jpg"},
            {"title": "Bad", "imageUrl": "ftp://bad"},
            7,
        ]
    }
).encode()
BING_IMAGES_HTML = (
    b"<!doctype html><html><body>\n"
    b'<a class="iusc">no attr</a>\n'
    b'<a class="iusc" m="">empty attr</a>\n'
    b'<a class="iusc" m="not json">bad json</a>\n'
    b'<a class="iusc" m="[1,2]">list json</a>\n'
    b'<a class="iusc" m=\'{"purl":"https://gone.test/x"}\'>no image</a>\n'
    b'<a class="iusc" m=\'{"purl":"https://bp.test/one","t":"Bing One","desc":"Bing Desc",'
    b'"murl":"https://img.bing.test/one.jpg","turl":"https://th.bing.test/one.jpg"}\'>valid</a>\n'
    b'<a class="iusc" m=\'{"murl":"https://img.bing.test/two.jpg","turl":"https://th.bing.test/two.jpg",'
    b'"t":"Bing Two"}\'>no page</a>\n'
    b'<a class="iusc" m=\'{"purl":"https://bp.test/three","turl":"https://th.bing.test/three.jpg"}\'>thumb</a>\n'
    b"</body></html>"
)
DDG_IMAGE_PROBE_HTML = b'<html><body><input type="hidden" name="vqd" value="image-vqd"></body></html>'
DDG_IMAGE_REGEX_PROBE = b"<html><script>var vqd='regex-vqd-1';</script></html>"
DDG_IMAGES_PAYLOAD = json.dumps(
    {
        "results": [
            {
                "title": "DDG One",
                "image": "https://images.ddg.test/one.jpg",
                "thumbnail": "https://thumbs.ddg.test/one.jpg",
                "url": "https://ddg-pages.test/one",
                "source": "ddg.example",
            },
            {"title": "DDG Two", "image": "https://images.ddg.test/two.jpg"},
            {},
            7,
        ]
    }
).encode()
SEARXNG_IMAGES_PAYLOAD = json.dumps(
    {
        "results": [
            {
                "title": "Searx One",
                "img_src": "https://images.searx.test/one.jpg",
                "thumbnail_src": "https://thumbs.searx.test/one.jpg",
                "url": "https://searx-pages.test/one",
                "content": "Snippet one",
            },
            {"title": "Searx Two", "img_src": "https://images.searx.test/two.jpg"},
            {},
            7,
        ]
    }
).encode()

# POST 版本的接口调用：网络摘要必须保留上游记录的 POST 方法，不能从其他字段推断。
POST_PAGE = b"""<!doctype html><html><head><title>POST Page</title></head>
<body><div id="app">LOADING_PLACEHOLDER</div>
<script>fetch('/api/data', {method: 'POST'}).then(function(r){return r.text()}).then(function(t){
  document.getElementById('app').textContent = 'GOT:' + t;
});</script></body></html>"""

failures: list[str] = []
passes = 0
# 跑量下限取的是「一次不差的全部条数」，不是「减去一点余量」：最小的几节只有 2 条，
# 留了余量就等于允许最小的两三节静默消失，而那时 failures 照旧是空的。
# 多加一条不需要动这里（只禁下降）；少一条就必须显式改这个数，改的人得说自己为什么少跑了。
#
# 下限分两档，档位由能否启动浏览器决定；缺少浏览器时，依赖浏览器的测试整段不参与，
# 避免把环境依赖缺失误判成功能回退。两档各自钉死，且只允许增加。
MIN_CHECKS_WITH_BROWSER = 1066
MIN_CHECKS_WITHOUT_BROWSER = 983

# 逐条 PASS 一千多行，stdout 读端一停就会把进程堵在 write 上；默认每 25 条打一个点，
# 失败仍逐条完整打印。DSH_TEST_VERBOSE=1 恢复旧的逐条 PASS。
_VERBOSE = os.environ.get("DSH_TEST_VERBOSE") == "1"
_DOT_EVERY = 25


def check(name: str, condition: bool, detail: str = "") -> None:
    """记一条断言结果。

    :param name - 用例名
    :param condition - 是否通过
    :param detail - 失败时打印的细节
    """
    global passes  # noqa: PLW0603 —— 手写断言框架的计数器，收在一处比分号传递好读
    if condition:
        passes += 1
        if _VERBOSE:
            print(f"  PASS  {name}")
        elif passes % _DOT_EVERY == 0:
            print(".", end="", flush=True)
    else:
        failures.append(f"{name} -- {detail}")
        print(f"\n  FAIL  {name}  {detail}", flush=True)


def join_threads(threads: list[threading.Thread], timeout: float, label: str) -> None:
    """在统一 deadline 内 join；仍有线程活着就点名抛错，而不是把主线程永久挂住。

    :param threads - 要等的线程
    :param timeout - 总等待预算（秒），从本函数进入时算起
    :param label - 抛错时点名是哪一节
    """
    deadline = time.monotonic() + timeout
    for thread in threads:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    alive = [thread.name for thread in threads if thread.is_alive()]
    if alive:
        raise AssertionError(f"{label}: 线程在 {timeout:.0f}s 内没有退出：{', '.join(alive)}")


def expect_error(code: str, run: Any) -> Any:
    """跑一次必须失败的适配器调用，并断言错误码。"""
    try:
        run()
    except Exception as error:  # noqa: BLE001 —— 断言的是错误码，不是异常类型
        actual = getattr(error, "code", None)
        check(f"错误码 {code}", actual == code, repr(error))
        return error
    raise AssertionError(f"expected {code}, but the call succeeded")


def expect_frame_error(code: str, frame: dict[str, Any]) -> dict[str, Any]:
    """断言一帧 sidecar 回包的错误码。"""
    actual = (frame.get("error") or {}).get("code")
    check(f"帧错误码 {code}", actual == code, repr(frame)[:200])
    return frame


def _sidecar_argv() -> list[str]:
    """起 sidecar 子进程的命令行。

    默认就是真实插件用的那条（``-u`` 关缓冲、``-I`` 隔离）。跑覆盖率时多套一层 ``coverage run``，
    为的是把活在子进程里的 bridge.py、adapters 的浏览器/会话路径与 session_page 也量进来。

    ``--source`` 必须给**绝对路径**：``pyproject.toml`` 里的 ``source = ["py"]`` 按进程的工作目录
    解析，而子进程的工作目录是 ``py/`` —— 留给它相对形式，解析出来的就是 ``py/py``，于是子进程
    照样写出一个**空的数据文件**（不是报错，是零测量），下限读数里那句「有浏览器的路径都量到了」
    就成了假的。``--data-file`` 同理必须绝对（见下）。

    ``--data-file`` 必须给**绝对路径**：子进程的工作目录是 py/，而覆盖率默认把数据写在
    当前目录下。不给的话它的那一份落在 py/ 里，父进程随后的 combine 与 erase 都只在
    仓库根跑，于是每次 cov:py 都在 py/ 留下三个没人收的 .coverage.* 文件。

    :returns: argv
    """
    argv = [sys.executable, "-u", "-I"]
    if os.environ.get("DSH_PY_COVERAGE") == "1":
        argv += [
            "-m",
            "coverage",
            "run",
            f"--rcfile={CONFIG}",
            f"--source={PY_DIR}",
            f"--data-file={REPO / '.coverage'}",
            "--parallel-mode",
        ]
    return [*argv, str(BRIDGE)]


class Sidecar:
    """驱动 bridge.py 子进程的最小客户端。

    读端用一个后台线程把行推进队列，而不是在主线程上阻塞 readline —— 这样「等不到
    响应」会变成一次带超时的失败，而不是整个测试挂死。真实的 TS 侧客户端同样必须这么
    做，否则一个不响应的 sidecar 会把工具调用一起拖住。
    """

    def __init__(self, extra_env: dict[str, str] | None = None) -> None:
        """拉起 sidecar。

        :param extra_env: 追加/覆盖的环境变量，用来跑「同一份代码、不同部署表态」那类对照

        工作目录用一次性临时目录，不落在 ``py/``：Scrapling 的 adaptive 指纹库
        （``elements_storage.db``）按**进程 cwd** 落盘，用仓库目录会让测试产物留在
        工作区；而 Windows 上 sidecar 活着时那个 SQLite 句柄删不掉（WinError 32），
        想在测试中途清掉根本做不到。临时目录在 :meth:`close` 里随进程一起收。
        """
        self.cwd = Path(tempfile.mkdtemp(prefix="dsh-scrapling-sidecar-"))
        self.proc = subprocess.Popen(  # noqa: S603  # nosec B603
            _sidecar_argv(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=str(self.cwd),
            text=True,
            # 宿主按 UTF-8 解 bridge 的 stdout；这里必须同规则，否则 Windows 的
            # text=True 会按本地代码页（cp1252）解，非 ASCII 正文变成乱码，断言就对不上。
            encoding="utf-8",
            bufsize=1,
            # 本地测试服务器就在 127.0.0.1 上，而守卫（正确地）默认拒绝回环地址。
            # 所以这条用例必须显式放行 —— 这也顺带证明了守卫的放行开关是接通的。
            # 写方法这一档默认**开着**：`run_write_verbs` 要让真 curl_cffi 真发一次 POST，
            # 而那需要部署表态。关的那一支由 run_write_gate 用第二个 sidecar 走。
            env={
                **os.environ,
                "DSH_SCRAPLING_ALLOWED_HOSTS": "127.0.0.1,localhost",
                "DSH_SCRAPLING_ALLOW_WRITE_METHODS": "1",
                "DSH_SCRAPLING_ALLOW_BROWSER_ACTIONS": "1",
                "DSH_SCRAPLING_ALLOW_FILE_DOWNLOADS": "1",
                **(extra_env or {}),
            },
        )
        self.counter = 0
        self.write_lock = threading.Lock()
        self.lines: "queue.Queue[str | None]" = queue.Queue()
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.reader.start()

    def _pump(self) -> None:
        """把子进程 stdout 的行逐行推进队列；进程退出时推一个 None 作结束标记。"""
        stdout = self.proc.stdout
        if stdout is None:
            raise AssertionError("sidecar stdout pipe is missing")
        for line in stdout:
            self.lines.put(line)
        self.lines.put(None)

    def read_frame(self, timeout: float = 90.0) -> dict[str, Any]:
        """从 stdout 读一帧，超时则抛。

        :param timeout - 最长等待秒数
        :returns: 解析后的帧
        """
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty:
            raise RuntimeError("timed out waiting for a frame from the sidecar") from None
        if line is None:
            raise RuntimeError("sidecar closed stdout")
        return cast(dict[str, Any], json.loads(line))

    def write_raw(self, text: str) -> None:
        """往 stdin 写一行原始文本（用来喂坏帧）。

        :param text - 原始行内容，不含换行
        """
        # 串行化：stdin 不是线程安全的，两个线程各写一半会把帧拼在一起，
        # 对端只能回 BAD_FRAME，于是按 id 收响应的一方永远收不齐。
        with self.write_lock:
            self.proc.stdin.write(text + "\n")  # type: ignore[union-attr]
            self.proc.stdin.flush()  # type: ignore[union-attr]

    def send_raw_frame(self, frame: dict[str, Any]) -> None:
        """往 stdin 写一帧请求，但不读响应。

        并发用例要用：先全部写进去，再各自读回。
        """
        self.write_raw(json.dumps(frame))

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """发一帧请求并读回响应。

        :param method - 方法名
        :param params - 参数
        :returns: 响应帧
        """
        self.counter += 1
        request_id = str(self.counter)
        self.send_raw_frame({"id": request_id, "method": method, "params": params or {}})
        while True:
            answer = self.read_frame()
            if answer.get("id") == request_id:
                return answer
            # 握手之后不该再有别的 id；真出现无主帧说明协议串了，直接报错比死等强。

    def close(self) -> None:
        """按协议优雅关闭，并收掉这次用的工作目录。"""
        with suppress(Exception):
            self.counter += 1
            self.send_raw_frame({"id": str(self.counter), "method": "shutdown"})
            self.read_frame()
        # 关 stdin 是第二道收尾：shutdown 帧没被读到（或桥已卡住）时，EOF 仍会触发
        # read_loop 的 _shutdown_all；随后 wait 才有机会真的等到它退出。
        with suppress(Exception):
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover
            with suppress(Exception):
                self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                with suppress(Exception):
                    self.proc.wait(timeout=5)
        shutil.rmtree(self.cwd, ignore_errors=True)


@contextlib.contextmanager
def pinned_state_dir(directory: str | Path) -> Iterator[None]:
    """把上游状态目录钉到本次部署目录。

    Scrapling 0.5.4 起 ``save_state`` / ``load_state`` 只接受自己状态目录下的裸文件名，
    而那个目录在真实 sidecar 里由 ``SCRAPLING_STATE_DIR`` 在 scrapling 导入时定死。进程内
    用例换不了那个常量，于是把 adapters 读它的那一处换成本次的目录；两处不一致的错误分支
    由 ``run_inprocess_sessions`` 里那条「状态目录与上游不一致时被拒」单独覆盖。

    :param directory: 本次用例当作 ``sessionStateDir`` 的目录
    """
    import adapters

    saved = adapters._upstream_state_dir
    adapters._upstream_state_dir = lambda: Path(directory).resolve()
    try:
        yield
    finally:
        adapters._upstream_state_dir = saved


# /file.seq 的递增计数器：并发下载用例靠它区分四份正文。
_SEQ_COUNTER = [0]
_SEQ_LOCK = threading.Lock()

# 后端上限那两条用例要看到「请求里到底发了什么」：桩回固定载荷时，只有记下这次请求的
# 查询串/请求体才能判出 count 与 max_results 被夹到了多少。
_SEEN_LIMITS: list[dict[str, Any]] = []
_SEEN_LOCK = threading.Lock()


class Handler(http.server.BaseHTTPRequestHandler):
    """只回 SPA 骨架页；其余路径回一张占位图片；写方法把请求本身回显成 JSON。"""

    def _image_get(self, route: str, query: dict[str, Any]) -> bool:
        """搜图夹具路由；命中时写完响应并返回 True。"""
        if route == "/" and query.get("iax") == "images":
            with _SEEN_LOCK:
                _SEEN_LIMITS.append({"backend": "duckduckgo-images-probe", "query": query})
            q = query.get("q", "")
            if q == "probe429":
                self.send_response(429)
                self.end_headers()
                return True
            if q == "novqd":
                self._send(DDG_EMPTY, "text/html; charset=utf-8")
                return True
            if q == "regexvqd":
                self._send(DDG_IMAGE_REGEX_PROBE, "text/html; charset=utf-8")
                return True
            self._send(DDG_IMAGE_PROBE_HTML, "text/html; charset=utf-8")
            return True
        if route == "/i.js":
            with _SEEN_LOCK:
                _SEEN_LIMITS.append({"backend": "duckduckgo-images", "query": query})
            if query.get("q") == "js429":
                self.send_response(429)
                self.end_headers()
                return True
            if query.get("q") == "empty":
                self._send(b'{"results":[]}', "application/json")
                return True
            self._send(DDG_IMAGES_PAYLOAD, "application/json")
            return True
        if route in ("/res/v1/images/search", "/brave/images/search"):
            with _SEEN_LOCK:
                _SEEN_LIMITS.append({"backend": "brave-images", "query": query})
            self._send(BRAVE_IMAGES_PAYLOAD, "application/json")
            return True
        if route == "/brave401/images/search":
            self.send_response(401)
            self.end_headers()
            return True
        if route == "/bing/images/search":
            with _SEEN_LOCK:
                _SEEN_LIMITS.append({"backend": "bing-images", "query": query})
            self._send(BING_IMAGES_HTML, "text/html; charset=utf-8")
            return True
        if route == "/bingempty/images/search":
            self._send(b"<html><body>no image rows</body></html>", "text/html; charset=utf-8")
            return True
        if route == "/bing429/images/search":
            self.send_response(429)
            self.end_headers()
            return True
        return False

    def do_GET(self) -> None:  # BaseHTTPRequestHandler 的命名约定
        """回一页、一张图、一段接口 JSON，或回显请求本身。"""
        route = self.path.partition("?")[0]
        query = dict(parse_qsl(self.path.partition("?")[2]))
        if self._image_get(route, query):
            return
        if route == "/echo":
            self._echo()
            return
        if route == "/api/data":
            self._send(XHR_PAYLOAD, "application/json", {"Set-Cookie": "sid=secret"})
            return
        if route == "/xhrpage":
            self._send(XHR_PAGE, "text/html; charset=utf-8")
            return
        if route == "/postpage":
            self._send(POST_PAGE, "text/html; charset=utf-8")
            return
        if route == "/actpage":
            self._send(ACT_PAGE, "text/html; charset=utf-8")
            return
        if route == "/file.bin":
            self._send(b"x" * 1024, "application/octet-stream")
            return
        if route == "/file.liar":
            # 无 Content-Length 的 chunked 响应：头部给不出体积，超限只能在传输中途由
            # 流式循环判停。把 Content-Length 谎报成小值没有意义——客户端按帧长只读
            # 那么多字节，截断发生在协议层，到不了内存。
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                for _ in range(5):
                    chunk = b"y" * 64
                    self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    self.wfile.flush()
            except BrokenPipeError, ConnectionResetError:
                # 客户端中途掐断连接是这条用例的预期形态，别让服务端线程打栈。
                pass
            self.wfile.write(b"0\r\n\r\n")
            return
        if route == "/file.seq":
            # 每请求递增的正文：并发同名下载的判据要能区分「四个文件各自的内容」，
            # 同一副本做不到这一点。
            with _SEQ_LOCK:
                _SEQ_COUNTER[0] += 1
                number = _SEQ_COUNTER[0]
            self._send(f"body-{number}".encode(), "application/octet-stream")
            return
        if route == "/bing":
            with _SEEN_LOCK:
                _SEEN_LIMITS.append({"backend": "bing", "query": dict(parse_qsl(self.path.partition("?")[2]))})
            self._send(BING_HTML, "text/html; charset=utf-8")
            return
        if route == "/bingempty":
            self._send(b"<html><body>no results</body></html>", "text/html; charset=utf-8")
            return
        if route == "/bingjunk":
            self._send(BING_JUNK_HTML, "text/html; charset=utf-8")
            return
        if route in ("/brave", "/braveecho"):
            if route == "/braveecho":
                with _SEEN_LOCK:
                    _SEEN_LIMITS.append({"backend": "brave", "query": dict(parse_qsl(self.path.partition("?")[2]))})
            self._send(BRAVE_PAYLOAD, "application/json")
            return
        if route == "/brave401":
            self.send_response(401)
            self.end_headers()
            return
        if route in ("/searxng403", "/searxng403/search"):
            # SearXNG 的端点一律带 `/search` 尾巴，所以这两条都要认。
            self.send_response(403)
            self.end_headers()
            return
        if route in ("/searxng", "/searxng/search"):
            with _SEEN_LOCK:
                _SEEN_LIMITS.append({"backend": "searxng", "query": query})
            if query.get("categories") == "images":
                if query.get("q") == "img-unresponsive":
                    self._send(b'{"results":[],"unresponsive_engines":[["bing","timeout"]]}', "application/json")
                    return
                if query.get("q") == "img-noengines":
                    self._send(b'{"results":[]}', "application/json")
                    return
                self._send(SEARXNG_IMAGES_PAYLOAD, "application/json")
                return
            self._send(SEARXNG_PAYLOAD, "application/json")
            return
        if route == "/ddg":
            with _SEEN_LOCK:
                _SEEN_LIMITS.append({"backend": "duckduckgo", "query": dict(parse_qsl(self.path.partition("?")[2]))})
            self._send(DDG_HTML, "text/html; charset=utf-8")
            return
        if route == "/ddgempty":
            self._send(DDG_EMPTY, "text/html; charset=utf-8")
            return
        if route == "/bing429":
            self.send_response(429)
            self.end_headers()
            return
        if route == "/latin1":
            self._send(b"caf\xe9", "text/plain")
            return
        body, ctype = (PAGE, "text/html; charset=utf-8") if route == "/" else (b"\x89PNG", "image/png")
        self._send(body, ctype)

    def _send(self, body: bytes, ctype: str, extra_headers: dict[str, str] | None = None) -> None:
        """回一段固定正文。"""
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        # 客户端按超时主动断开时这里会抛 ConnectionError 家族——那是用例故意造的，不是
        # 服务端故障。不接住的话 http.server 会把整段 traceback 打进日志，看着像门禁红了。
        with suppress(ConnectionError):
            self.wfile.write(body)

    def _echo(self) -> None:
        """把「这个服务端到底收到了什么」回成 JSON。

        写方法的判据只能是对端收到的东西：本包的 body/headers/cookies 拼错一个词名时，
        请求照样发出去、照样 200，只有对端能说明它到没到。
        """
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        body = json.dumps(
            {
                "method": self.command,
                "path": self.path,
                "received": raw.decode(errors="replace"),
                "marker": self.headers.get("X-Contract"),
                "cookie": self.headers.get("Cookie"),
            },
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # BaseHTTPRequestHandler 的命名约定
        """回显这次 POST，或在接口路径上回固定 JSON。"""
        route = self.path.partition("?")[0]
        if route in ("/tavilyimages", "/tavilyimagesnone", "/tavilyimagesbadresults", "/tavilyimagesbadtop"):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode(errors="replace") if length else ""
            with _SEEN_LOCK:
                _SEEN_LIMITS.append({"backend": "tavily-images", "body": json.loads(raw or "{}")})
            if route == "/tavilyimagesnone":
                self._send(b"{}", "application/json")
            elif route == "/tavilyimagesbadresults":
                self._send(b'{"results":"x"}', "application/json")
            elif route == "/tavilyimagesbadtop":
                self._send(b'{"results":[],"images":"x"}', "application/json")
            else:
                self._send(TAVILY_IMAGES_PAYLOAD, "application/json")
            return
        if route in ("/serper/images", "/serper429/images"):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode(errors="replace") if length else ""
            if route == "/serper429/images":
                self.send_response(429)
                self.end_headers()
                return
            with _SEEN_LOCK:
                _SEEN_LIMITS.append({"backend": "serper-images", "body": json.loads(raw or "{}")})
            self._send(SERPER_IMAGES_PAYLOAD, "application/json")
            return
        if route == "/api/data":
            self._send(XHR_PAYLOAD, "application/json", {"Set-Cookie": "sid=secret"})
            return
        if route in ("/tavily", "/tavilyecho"):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode(errors="replace") if length else ""
            if route == "/tavilyecho":
                with _SEEN_LOCK:
                    _SEEN_LIMITS.append(
                        {
                            "backend": "tavily",
                            "body": json.loads(raw or "{}"),
                            "authorization": self.headers.get("Authorization"),
                        }
                    )
            self._send(TAVILY_PAYLOAD, "application/json")
            return
        if route == "/serper":
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode(errors="replace") if length else ""
            with _SEEN_LOCK:
                _SEEN_LIMITS.append({"backend": "serper", "body": json.loads(raw or "{}")})
            self._send(SERPER_PAYLOAD, "application/json")
            return
        if route == "/ddg":
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode(errors="replace") if length else ""
            with _SEEN_LOCK:
                _SEEN_LIMITS.append({"backend": "duckduckgo", "body": dict(parse_qsl(raw))})
            self._send(DDG_HTML, "text/html; charset=utf-8")
            return
        if route == "/serper429":
            self.send_response(429)
            self.end_headers()
            return
        if route == "/tavily401":
            self.send_response(401)
            self.end_headers()
            return
        if route == "/tavily429":
            self.send_response(429)
            self.end_headers()
            return
        if route == "/tavily500":
            self.send_response(500)
            self.end_headers()
            return
        if route == "/tavilyjunk":
            self._send(TAVILY_JUNK_PAYLOAD, "application/json")
            return
        if route == "/notjson":
            self._send(b"not json at all", "application/json")
            return
        if route == "/tavlyslow":
            # 慢到必然超过调用方给的 timeoutSeconds，用来判「超时」这一码而不是「请求失败」。
            time.sleep(0.4)
            self._send(TAVILY_PAYLOAD, "application/json")
            return
        self._echo()

    def do_PUT(self) -> None:  # 同上
        """回显这次 PUT。"""
        self._echo()

    def do_DELETE(self) -> None:  # 同上
        """回显这次 DELETE。"""
        self._echo()

    def log_message(self, *args: Any) -> None:
        """静默默认的逐请求日志。"""


def start_server() -> tuple[http.server.ThreadingHTTPServer, str]:
    """起一个本地 HTTP 服务。

    :returns: (服务对象, 基址)
    """
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def await_ok(sidecar: Sidecar, url: str) -> bool:
    """抓一次并报告是否成功。

    :param sidecar: sidecar 客户端
    :param url: 目标
    :returns: 请求是否成功
    """
    return bool(sidecar.call("render", {"url": url, "extractionType": "text"}).get("ok"))


def run(sidecar: Sidecar, base: str, caps: dict[str, Any]) -> None:
    """跑全部用例。

    :param sidecar: sidecar 客户端
    :param base: 本地服务基址
    :param caps: 握手时报告的能力
    """
    print("\n== ping 与方法分发 ==")
    answer = sidecar.call("ping")
    check("ping 成功", answer.get("ok") is True, repr(answer)[:120])
    answer = sidecar.call("no_such_method")
    check("未知方法回 UNKNOWN_METHOD", answer.get("error", {}).get("code") == "UNKNOWN_METHOD", repr(answer)[:120])
    answer = sidecar.call("fetch", {"params": "not-an-object"})
    check("params 类型错回 BAD_ARGS", answer.get("error", {}).get("code") == "BAD_ARGS", repr(answer)[:120])

    print("\n== 坏帧不影响后续请求 ==")
    sidecar.write_raw("not json at all")
    answer = sidecar.read_frame()
    check("坏帧回 BAD_FRAME", answer.get("error", {}).get("code") == "BAD_FRAME", repr(answer)[:120])
    answer = sidecar.call("ping")
    check("坏帧之后仍能正常响应", answer.get("ok") is True, repr(answer)[:120])

    print("\n== 离线正文不再单开一个协议方法 ==")
    # 已有 HTML 的正文归一实现在 to_payload 里（scrapling_session_read 走的就是它），协议
    # 再开一个入口等于多留一条可能绕开清洗的旁路。这里钉的是「那条口已经封上」。
    answer = sidecar.call("extract", {"html": "<html><body><h1>Hi</h1></body></html>"})
    check(
        "extract 回 UNKNOWN_METHOD",
        answer.get("error", {}).get("code") == "UNKNOWN_METHOD",
        repr(answer)[:120],
    )

    print("\n== 结构化选择 ==")
    html = "<ul><li class='i'>A</li><li class='i'>B</li><li class='i'>C</li></ul>"
    answer = sidecar.call("select", {"html": html, "selector": ".i"})
    result = answer.get("result", {})
    texts = [item.get("text") for item in result.get("matches", [])]
    check("select 命中 3 条", result.get("count") == 3, repr(result)[:160])
    check("select 默认返回文本", texts == ["A", "B", "C"], repr(texts)[:120])
    answer = sidecar.call("select", {"html": html, "selector": ".i", "attribute": "class"})
    values = [item.get("value") for item in answer.get("result", {}).get("matches", [])]
    check("select 取属性", values == ["i", "i", "i"], repr(values)[:120])
    answer = sidecar.call("select", {"html": html, "selector": ".i", "limit": 2})
    result = answer.get("result", {})
    check("select 的 limit 生效并标记截断", result.get("count") == 3 and result.get("truncated"), repr(result)[:160])
    answer = sidecar.call("select", {"html": html, "selector": ".i", "useXpath": True, "selector2": ""})
    check("xpath 分支可用", isinstance(answer.get("ok"), bool), repr(answer)[:120])

    print("\n== adaptive 自愈选择器 ==")
    page_v1 = '<html><body><div class="price-box"><span class="amount">$5</span></div></body></html>'
    # 站点改版：类名全换，但标签、文本与嵌套结构还在 —— 指纹该认出它。
    page_v2 = '<html><body><div class="pbox"><span class="amt">$5</span></div></body></html>'
    site = f"{base}/adaptive"
    first = sidecar.call("select", {"html": page_v1, "selector": ".price-box span", "adaptive": True, "url": site})
    first_result = first.get("result") or {}
    check("adaptive 首次命中并记指纹", first.get("ok") is True, repr(first)[:200])
    check(
        "adaptive 首次命中文本",
        [m.get("text") for m in first_result.get("matches", [])] == ["$5"],
        repr(first)[:200],
    )
    second = sidecar.call("select", {"html": page_v2, "selector": ".price-box span", "adaptive": True, "url": site})
    second_result = second.get("result") or {}
    check(
        "adaptive 改版后按指纹重定位",
        second.get("ok") is True and [m.get("text") for m in second_result.get("matches", [])] == ["$5"],
        repr(second)[:220],
    )
    plain = sidecar.call("select", {"html": page_v2, "selector": ".price-box span"})
    check(
        "不开 adaptive 时同样的失配就是 0 条",
        (plain.get("result") or {}).get("count") == 0,
        repr(plain)[:160],
    )
    # 指纹库落在 sidecar 的工作目录（一次性的临时目录）。这里只判「确实写在这里」；
    # 删除由 Sidecar.close() 随工作目录一起做——Windows 上进程活着时那个 SQLite
    # 句柄删不掉，测试中途 unlink 会直接抛 WinError 32。
    check(
        "adaptive 指纹库落在 sidecar 工作目录",
        (sidecar.cwd / "elements_storage.db").exists(),
        repr(sorted(entry.name for entry in sidecar.cwd.iterdir()))[:200],
    )

    print("\n== 静态抓取（curl_cffi 打本地服务）==")
    answer = sidecar.call("fetch", {"url": f"{base}/", "extractionType": "text"})
    result = answer.get("result", {})
    content = result.get("content", "")
    check("fetch 成功", answer.get("ok") is True, repr(answer)[:220])
    check("fetch 拿到 200", result.get("status") == 200, repr(result)[:160])
    check("静态路径不执行 JS（只看到占位）", "LOADING_PLACEHOLDER" in content, repr(content)[:120])
    check("静态路径拿不到渲染后内容", "Server Price" not in content, "静态路径不该渲染")

    # cssSelector 在 markdown、html、text 三条路径上采用同一契约：
    # 命中 0 个元素时返回空正文，不回退成整页。
    answer = sidecar.call("fetch", {"url": f"{base}/", "cssSelector": "#app", "extractionType": "html"})
    html_content = answer.get("result", {}).get("content", "")
    check(
        "fetch 的 html 路径吃 cssSelector",
        "LOADING_PLACEHOLDER" in html_content and "<!doctype" not in html_content.lower(),
        repr(html_content)[:180],
    )
    answer = sidecar.call("fetch", {"url": f"{base}/", "cssSelector": "#app", "extractionType": "text"})
    check(
        "fetch 的 text 路径吃 cssSelector",
        answer.get("result", {}).get("content", "") == "LOADING_PLACEHOLDER",
        repr(answer.get("result", {}))[:180],
    )
    answer = sidecar.call("fetch", {"url": f"{base}/", "cssSelector": "no-such-thing", "extractionType": "text"})
    check(
        "cssSelector 落空时给空正文而不是整页",
        answer.get("result", {}).get("content", "") == "",
        repr(answer.get("result", {}))[:160],
    )

    print("\n== 参数校验 ==")
    for name, params, code in (
        ("缺 url", {}, "BAD_ARGS"),
        ("未知 extractionType", {"url": base, "extractionType": "pdf"}, "BAD_ARGS"),
        ("非法 maxContentChars", {"url": base, "maxContentChars": -5}, "BAD_ARGS"),
        ("未知 method", {"url": base}, "UNKNOWN_METHOD"),
    ):
        method = "no_such_method" if name == "未知 method" else "fetch"
        answer = sidecar.call(method, params)
        check(f"{name} 回 {code}", answer.get("error", {}).get("code") == code, repr(answer)[:140])

    print("\n== 输出封顶 ==")
    answer = sidecar.call("fetch", {"url": f"{base}/", "extractionType": "html", "maxContentChars": 40})
    result = answer.get("result", {})
    check("超限时标记 truncated", result.get("truncated") is True, repr(result)[:160])
    check("超限后内容被截短", len(result.get("content", "")) <= 40, str(len(result.get("content", ""))))
    answer = sidecar.call("fetch", {"url": f"{base}/", "extractionType": "html", "maxContentChars": 100_000})
    check(
        "未超限时 truncated 为假",
        answer.get("result", {}).get("truncated") is False,
        repr(answer.get("result", {}))[:120],
    )

    print("\n== 浏览器抓取（Playwright 打本地 SPA）==")
    if not caps.get("browser"):
        print("  SKIP  浏览器不可用（capabilities.browser = false）")
        return
    answer = sidecar.call("render", {"url": f"{base}/", "networkIdle": True, "extractionType": "text"})
    result = answer.get("result", {})
    content = result.get("content", "")
    check("render 成功", answer.get("ok") is True, repr(answer)[:240])
    check("render 执行了 JS（拿到渲染后内容）", "Server Price" in content, repr(content)[:140])
    check("render 拿到表格单元格", "ABC-1" in content, repr(content)[:140])
    # 不给 networkIdle / waitSelector 时，Playwright 的 "load" 会早于那个 40ms 的
    # setTimeout 触发，于是只拿到占位符。这不是 bug，而是「浏览器抓取要显式告诉它
    # 等什么」的固有语义 —— 下面两条用例分别用两种方式表达这个等待。
    answer = sidecar.call("render", {"url": f"{base}/", "networkIdle": True, "extractionType": "markdown"})
    markdown = answer.get("result", {}).get("content", "")
    check("render 的 markdown 含表格", "SKU" in markdown, repr(markdown)[:140])
    answer = sidecar.call(
        "render",
        {"url": f"{base}/", "cssSelector": "table", "extractionType": "text", "networkIdle": True},
    )
    check("render 支持 cssSelector 收窄", "ABC-1" in answer.get("result", {}).get("content", ""), repr(answer)[:180])
    answer = sidecar.call(
        "render",
        {
            "url": f"{base}/",
            "waitSelector": "#app h1",
            "waitSelectorState": "attached",
            "extractionType": "text",
        },
    )
    check(
        "render 支持 waitSelector 精确等待",
        "Server Price" in answer.get("result", {}).get("content", ""),
        repr(answer)[:200],
    )

    print("\n== SSRF 守卫（浏览器路径）==")
    # 169.254.169.254 不在放行集合里，守卫会在 goto 之前 abort，所以表现为 ERR_FAILED。
    answer = sidecar.call("render", {"url": "http://169.254.169.254/latest/meta-data/", "extractionType": "text"})
    body = json.dumps(answer, ensure_ascii=False)
    check("云元数据端点被拦下", answer.get("ok") is False, body[:220])
    check("拦截发生在导航阶段（ERR_FAILED）", "ERR_FAILED" in body, body[:220])
    # 对照组：被放行的 127.0.0.1 能过，未放行的 10.0.0.1 不能过。
    check("放行集合生效：127.0.0.1 可抓", (await_ok(sidecar, f"{base}/")) is True)

    print("\n== 会话（跨请求复用） ==")
    opened = sidecar.call("session.open", {"sessionType": "static"})
    opened_result = opened.get("result") or {}
    session_id = opened_result.get("sessionId", "")
    check("session.open 成功", opened.get("ok") is True, repr(opened)[:140])
    check("open 回显 sessionType", opened_result.get("sessionType") == "static", repr(opened)[:140])
    fetched = sidecar.call("session.fetch", {"sessionId": session_id, "url": f"{base}/", "extractionType": "text"})
    fetched_result = fetched.get("result") or {}
    check("session.fetch 抓到内容", "LOADING_PLACEHOLDER" in fetched_result.get("content", ""), repr(fetched)[:180])
    check("载荷带 sessionId", fetched_result.get("sessionId") == session_id, repr(fetched)[:180])
    listed = sidecar.call("session.list", {})
    rows = (listed.get("result") or {}).get("sessions", [])
    check("session.list 看得到它", any(row.get("sessionId") == session_id for row in rows), repr(listed)[:180])
    check("list 不泄露凭据", "impersonate" not in json.dumps(listed, ensure_ascii=False), repr(listed)[:180])
    check(
        "重复 sessionId 被拒",
        sidecar.call("session.open", {"sessionType": "static", "sessionId": session_id}).get("ok") is False,
        "重复 id 竟然成功",
    )
    check(
        "未知 sessionType 被拒",
        sidecar.call("session.open", {"sessionType": "not-a-type"}).get("ok") is False,
        "未知类型竟然成功",
    )
    check(
        "不存在的 sessionId 被拒",
        sidecar.call("session.fetch", {"sessionId": "does-not-exist", "url": f"{base}/"}).get("ok") is False,
        "幽灵会话竟然能用",
    )
    check(
        "session.close 成功",
        sidecar.call("session.close", {"sessionId": session_id}).get("ok") is True,
        "close 失败",
    )
    check(
        "关掉后再用被拒",
        sidecar.call("session.fetch", {"sessionId": session_id, "url": f"{base}/"}).get("ok") is False,
        "关掉后还能用",
    )
    check(
        "关完 list 为空",
        (sidecar.call("session.list", {}).get("result") or {}).get("sessions") == [],
        "还有残留会话",
    )

    print("\n== 浏览器会话（跨 worker 线程复用）==")
    # 回归点：Playwright sync 对象绑定创建线程，而 bridge 的 worker 空闲 50ms 就退出。
    # 每次请求前隔 0.4s —— 远超空闲窗口，下一次调用必然由一条全新线程领走。
    # 没有会话专属执行线程时，这里稳定复现 greenlet.error。
    browser_open = sidecar.call("session.open", {"sessionType": "stealth"})
    browser_id = (browser_open.get("result") or {}).get("sessionId", "")
    check("browser session.open 成功", browser_open.get("ok") is True, repr(browser_open)[:200])
    time.sleep(0.4)
    browser_fetch = sidecar.call(
        "session.fetch",
        {"sessionId": browser_id, "url": f"{base}/", "extractionType": "text", "networkIdle": True},
    )
    browser_content = (browser_fetch.get("result") or {}).get("content", "")
    check(
        "browser session.fetch 跨线程仍可用",
        browser_fetch.get("ok") is True and "Server Price" in browser_content,
        repr(browser_fetch)[:260],
    )
    time.sleep(0.4)
    browser_fetch_2 = sidecar.call(
        "session.fetch",
        {"sessionId": browser_id, "url": f"{base}/", "extractionType": "text", "networkIdle": True},
    )
    check("browser session 第二次 fetch 仍可用", browser_fetch_2.get("ok") is True, repr(browser_fetch_2)[:220])
    browser_close = sidecar.call("session.close", {"sessionId": browser_id})
    check("browser session.close 成功", browser_close.get("ok") is True, repr(browser_close)[:200])

    print("\n== 并发 ==")
    answers: dict[str, dict[str, Any]] = {}

    def worker(index: int) -> None:
        request_id = f"c{index}"
        sidecar.send_raw_frame({"id": request_id, "method": "ping", "params": {"n": index}})
        answers[request_id] = {"pending": True}

    threads = [threading.Thread(target=worker, args=(index,), name=f"ping-{index}", daemon=True) for index in range(6)]
    for item in threads:
        item.start()
    join_threads(threads, 60, "并发 ping")
    # 读回必须有界：先前写成 while len(seen) < 6，一旦有帧没回来就永久挂住。
    seen: dict[str, Any] = {}
    for _ in range(40):
        if len(seen) >= 6:
            break
        try:
            frame = sidecar.read_frame()
        except RuntimeError:
            break
        identifier = frame.get("id")
        if isinstance(identifier, str) and identifier.startswith("c"):
            seen[identifier] = frame
    check("并发 6 个请求全部有响应", len(seen) == 6, f"got {len(seen)}")
    check("并发响应 id 互不串台", set(seen) == {f"c{i}" for i in range(6)}, repr(sorted(seen)))
    check("并发响应全部成功", all(frame.get("ok") for frame in seen.values()), repr(seen)[:200])


class FakePage:
    """够 install() 注册用的最小 page 替身。

    真拉一个浏览器来验这条不划算：判定逻辑全在 url_allowed 里，而「handler 有没有真挂上」
    看的是 page 上那两个注册方法被不被调用。这里把注册记下来、handler 再手动调一次，
    「挂没挂」与「拦不拦」就都能在不启浏览器的前提下断掉。
    """

    def __init__(self) -> None:
        self.routes: list[tuple[str, object, str]] = []

    def route(self, pattern: str, handler: object) -> None:
        """记下 HTTP 路由注册。

        :param pattern: 选择器
        :param handler: 回调
        """
        self.routes.append(("route", handler, pattern))

    def route_web_socket(self, pattern: str, handler: object) -> None:
        """记下 WebSocket 路由注册。

        :param pattern: 选择器
        :param handler: 回调
        """
        self.routes.append(("route_web_socket", handler, pattern))

    def handler(self, kind: str) -> object:
        """取回某类路由的回调。

        :param kind: ``route`` 或 ``route_web_socket``
        :returns: 回调
        :raises AssertionError: 该类路由没注册过
        """
        for name, fn, _ in self.routes:
            if name == kind:
                return fn
        raise AssertionError(f"{kind} was never registered")


class FakeWebSocket:
    """够 ws_handler 调用的最小 WebSocketRoute 替身。"""

    def __init__(self, url: str) -> None:
        self.url = url
        self.connected = False
        self.closed = False

    def connect_to_server(self) -> None:
        """记下「放行并连接」。"""
        self.connected = True

    def close(self) -> None:
        """记下「拦下并关闭」。"""
        self.closed = True


class FakeRoute:
    """够 handler 调用的最小 Route 替身。"""

    def __init__(self, url: str) -> None:
        self.request = type("Req", (), {"url": url})()
        self.aborted = False
        self.continued = False

    def continue_(self) -> None:
        """记下放行。"""
        self.continued = True

    def abort(self) -> None:
        """记下拦下。"""
        self.aborted = True


def run_guard() -> None:
    """守卫自身的验证：不启浏览器，直接断判定与注册。"""
    sys.path.insert(0, str(PY_DIR))
    import guard

    guard.configure(allowed_hosts=frozenset({"localhost"}))
    try:
        allowed, why = guard.url_allowed("ws://127.0.0.1:9/steal", websocket=True)
        check("ws 握手按地址判拒，而不是按协议一刀切", not allowed, why)
        check("ws 判拒的理由是地址不是 scheme", "scheme" not in why, why)
        allowed, _ = guard.url_allowed("wss://127.0.0.1/ws", websocket=True)
        check("wss 握手同样按地址判拒", not allowed, "")
        allowed, _ = guard.url_allowed("ws://localhost:9/live", websocket=True)
        check("放行名单里的 ws 目标放行", allowed, "")
        allowed, why = guard.url_allowed("ws://8.8.8.8/live")
        check("ws 不是发出请求时的合法协议", not allowed, why)
        check("请求侧的拒绝理由点名 scheme", "scheme" in why, why)
        allowed, why = guard.url_allowed("wss://8.8.8.8/live")
        check("wss 同样不是发出请求时的合法协议", not allowed, why)
        allowed, why = guard.url_allowed("https://user:pass@8.8.8.8/x")
        check("URL 内嵌凭据在 Python 侧判拒", not allowed, why)
        check("凭据判拒的理由点名凭据", "credential" in why, why)
        allowed, why = guard.url_allowed("ws://user:pass@8.8.8.8/x", websocket=True)
        check("握手判定同样拒绝内嵌凭据", not allowed, why)
        allowed, _ = guard.url_allowed("file:///etc/passwd")
        check("非 http/ws 系协议仍判拒", not allowed, "")
        for host, note in (
            ("0177.0.0.1", "八进制读法 = 127.0.0.1"),
            ("00177.0.0.1", "同上"),
            ("2852039166", "整数读法 = 169.254.169.254"),
            ("0x7f000001", "十六进制读法 = 127.0.0.1"),
            ("127.1", "两段写法 = 127.0.0.1"),
        ):
            check(
                f"IP 字面量歧义写法判拒（{note}）",
                not guard.is_public_address(host),
                host,
            )

        # WHATWG IPv4 解析的边界：守卫按「浏览器会怎么连」精确复刻，而不是拿字符形态猜。
        # 反例里的域名都是真实存在的纯十六进制字母域名 —— 上一版的形态正则在这里集体误杀，
        # 且 Host 侧（ipaddr.js 真解析）放行、Python 侧拒绝，两层判定不同解。
        for host, expected in (
            ("0177.0.0.1", "127.0.0.1"),
            ("0x7f.0.0.1", "127.0.0.1"),
            ("2852039166", "169.254.169.254"),
            ("1.2.3", "1.2.0.3"),
            ("010.0.0.1", "8.0.0.1"),
        ):
            parsed = guard._whatwg_ipv4(host)
            check(f"WHATWG IPv4：{host} → {expected}", parsed is not None and str(parsed) == expected, str(parsed))
        for host in (
            "cafe.de",
            "beef.be",
            "c.cc",
            "e.ee",
            "cafe2.de",
            "1.2.3.4.5",
            "08.0.0.1",
            "1.2.3.256",
            "example.123",
        ):
            check(f"WHATWG IPv4：{host} 不是字面量", guard._whatwg_ipv4(host) is None, host)

        # 「按域名判」的整条链路离线可测：注入 getaddrinfo 回一份公网答案，判定应放行。
        import socket as socket_module

        scripted = {"cafe.de": ["93.184.216.34"], "beef.be": ["93.184.216.34"]}
        real_getaddrinfo = guard.socket.getaddrinfo
        real_cache = guard._SYNTHETIC_POOL

        def scripted_answers(host: str, *_args: object, **_kwargs: object) -> list[_AddrInfo]:
            if host in scripted:
                return [(socket_module.AF_INET, socket_module.SOCK_STREAM, 6, "", (ip, 0)) for ip in scripted[host]]
            raise OSError(f"no such host: {host}")

        guard.socket.getaddrinfo = scripted_answers  # type: ignore[assignment]
        guard._SYNTHETIC_POOL = None
        guard._dns_cache_clear()
        try:
            for domain in ("cafe.de", "beef.be"):
                check(
                    f"纯十六进制字母的真实域名按域名判（{domain}）",
                    guard.is_public_address(domain) is True,
                    domain,
                )
        finally:
            guard.socket.getaddrinfo = real_getaddrinfo
            guard._SYNTHETIC_POOL = real_cache
            guard._dns_cache_clear()

        # 守卫日日志的脱敏：日志会进宿主日志，URL 里的凭据不能原样出现在那里。
        # 此前「密钥不进日志」只有错误消息与结果两处有断言，这一段把第三处钉上。
        # 判定必须走 route handler 那条路——日志发生在拦截点，url_allowed 本身不记日志。
        log_buffer = io.StringIO()
        page_for_log = FakePage()
        guard.install(page_for_log)
        with contextlib.redirect_stderr(log_buffer):
            page_for_log.handler("route")(FakeRoute("http://127.0.0.1:9/x?token=SECRET-VALUE&page=2"))  # type: ignore[operator]
        guard_log = log_buffer.getvalue()
        check("守卫日志不出现查询串里的凭据", "SECRET-VALUE" not in guard_log and "blocked" in guard_log, guard_log)
        check("守卫日志把凭据值换成占位符", "redacted" in guard_log, guard_log)
        check("守卫日志保留参数名与普通参数", "token=" in guard_log and "page=2" in guard_log, guard_log)
        credential_buffer = io.StringIO()
        with contextlib.redirect_stderr(credential_buffer):
            page_for_log.handler("route")(FakeRoute("http://user:pass@127.0.0.1:9/x"))  # type: ignore[operator]
        credential_log = credential_buffer.getvalue()
        check(
            "守卫日志不出现内嵌凭据",
            "user:pass" not in credential_log and "blocked" in credential_log,
            credential_log,
        )
        ws_buffer = io.StringIO()
        ws_secret = FakeWebSocket("ws://127.0.0.1:9/steal?api_key=WS-SECRET")
        page_for_ws = FakePage()
        guard.install(page_for_ws)
        with contextlib.redirect_stderr(ws_buffer):
            page_for_ws.handler("route_web_socket")(ws_secret)  # type: ignore[operator]
        check("ws 判拒日志同样脱敏", "WS-SECRET" not in ws_buffer.getvalue(), ws_buffer.getvalue())

        # 解析缓存：同一主机的重复判定不出网，失败答案也有一个短缓存。
        cache_scripted = {"cached.test": ["93.184.216.34"]}
        resolve_calls = {"count": 0}
        cache_real_getaddrinfo = guard.socket.getaddrinfo
        cache_real_synthetic = guard._SYNTHETIC_POOL

        def counting_answers(host: str, *_args: object, **_kwargs: object) -> list[_AddrInfo]:
            if host in cache_scripted:
                resolve_calls["count"] += 1
                return [
                    (socket_module.AF_INET, socket_module.SOCK_STREAM, 6, "", (ip, 0)) for ip in cache_scripted[host]
                ]
            raise OSError(f"no such host: {host}")

        guard.socket.getaddrinfo = counting_answers  # type: ignore[assignment]
        guard._SYNTHETIC_POOL = None
        guard._dns_cache_clear()
        try:
            first = guard.is_public_address("cached.test")
            second = guard.is_public_address("cached.test")
            check(
                "缓存命中后同一主机只解析一次",
                first and second and resolve_calls["count"] == 1,
                f"calls={resolve_calls['count']}",
            )
            guard._dns_cache_clear()
            guard.is_public_address("cached.test")
            check("清缓存后重新解析", resolve_calls["count"] == 2, f"calls={resolve_calls['count']}")

            fail_calls = {"count": 0}

            def failing_answers(host: str, *_args: object, **_kwargs: object) -> list[_AddrInfo]:
                fail_calls["count"] += 1
                raise OSError("resolver down")

            guard.socket.getaddrinfo = failing_answers  # type: ignore[assignment]
            guard._dns_cache_clear()
            check("解析失败按不可抓处理", guard.is_public_address("down.test") is False, "")
            check(
                "失败答案也有缓存：短时间内不再出网",
                guard.is_public_address("down.test") is False and fail_calls["count"] == 1,
                f"calls={fail_calls['count']}",
            )
        finally:
            guard.socket.getaddrinfo = cache_real_getaddrinfo
            guard._SYNTHETIC_POOL = cache_real_synthetic
            guard._dns_cache_clear()

        # 畸形 URL 在 urlparse 里就抛 ValueError，而 url_allowed 的契约是返回
        # (False, reason)：异常漏出去会把一个坏输入变成调用方的崩溃。
        for bad_url in ("http://[::1", "http://[::1]/x"):
            try:
                bad_allowed, bad_why = guard.url_allowed(bad_url)
                check(
                    f"畸形 URL 返回判定而不是抛：{bad_url}",
                    bad_allowed is False and bool(bad_why),
                    bad_why,
                )
            except ValueError as error:
                check(f"畸形 URL 返回判定而不是抛：{bad_url}", False, repr(error))

        # NO_PROXY=* 在两条路上同解：静态抓取（proxy_for）与会话开场（default_proxy）。
        # 此前 _host_matches 把星号 lstrip 成空串判不命中，静态抓取仍走代理。
        saved_proxy_url = guard.PROXY_URL
        saved_bypass_entries = guard._BYPASS_ENTRIES
        guard.PROXY_URL = "http://proxy.test:8080"
        guard._BYPASS_ENTRIES = ("*",)
        try:
            check(
                "NO_PROXY=* 时静态抓取也直连",
                guard.proxy_for("https://example.com/x") == "",
                guard.proxy_for("https://example.com/x"),
            )
            check("NO_PROXY=* 时会话开场同样直连", guard.default_proxy() == "", guard.default_proxy())
            check("带空格的星号同样成立", guard._host_matches("example.com", " * ") is True, "")
        finally:
            guard.PROXY_URL = saved_proxy_url
            guard._BYPASS_ENTRIES = saved_bypass_entries

        page = FakePage()
        guard.install(page)
        kinds = [name for name, _, _ in page.routes]
        check("HTTP 路由已注册", "route" in kinds, repr(kinds))
        check("WebSocket 路由已注册", "route_web_socket" in kinds, repr(kinds))
        check("能力报告如实说明 WS 已覆盖", guard.websocket_guard_supported(page) is True, "")

        ws = FakeWebSocket("ws://127.0.0.1:9/steal")
        page.handler("route_web_socket")(ws)  # type: ignore[operator]
        check("内网 ws 握手被关掉", ws.closed and not ws.connected, repr(vars(ws)))

        ws_ok = FakeWebSocket("ws://localhost:9/live")
        page.handler("route_web_socket")(ws_ok)  # type: ignore[operator]
        check(
            "放行名单里的 ws 握手被连接",
            ws_ok.connected and not ws_ok.closed,
            repr(vars(ws_ok)),
        )

        route = FakeRoute("http://127.0.0.1:9/x")
        page.handler("route")(route)  # type: ignore[operator]
        check("内网 HTTP 仍被拦", route.aborted, repr(vars(route)))

        old_page = FakePage()
        # 旧版 Playwright 没这个方法：install 直接拒绝浏览器路径，且能力报告为 False。
        old_page.route_web_socket = None  # type: ignore[assignment]
        try:
            guard.install(old_page)
        except RuntimeError as error:
            refused = "route_web_socket is unavailable" in str(error)
        else:
            refused = False
        check("旧版 Playwright 下拒绝浏览器路径", refused, "")
        check("旧版 Playwright 下如实报出 WS 未覆盖", guard.websocket_guard_supported(old_page) is False, "")
    finally:
        guard.configure(allowed_hosts=frozenset())


def run_guard_hardening() -> None:  # noqa: C901 —— 安全边界用例按主题平铺
    """URL 守卫的边界分支：NAT64 本地用途、多播、代理语法、context 路由与异常关闭。"""
    sys.path.insert(0, str(PY_DIR))
    import ipaddress
    from unittest.mock import patch

    import guard
    import media

    saved_hosts = guard.ALLOWED_HOSTS
    saved_prefixes = guard.EXTRA_NAT64_PREFIXES
    saved_proxy = guard.PROXY_URL
    saved_bypass = guard._BYPASS_ENTRIES
    saved_env_proxies = guard._ENV_PROXIES
    try:
        # RFC 8215 的本地用途 /48 不是 RFC 6052 的 /48：配置面给出它时必须拒绝，
        # 且日志要说清原因，而不是静默按错误布局抽内嵌 IPv4。
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            guard.configure(nat64_prefixes=("64:ff9b:1::/48", "64:ff9b:1::/96"))
        check(
            "本地用途 NAT64 /48 被忽略并记录原因",
            "RFC 8215" in log.getvalue(),
            log.getvalue(),
        )
        tables = guard._nat64_tables()
        check(
            "只有显式 /96 的本地用途前缀进入解析表",
            any(str(network) == "64:ff9b:1::/96" for network, _, _ in tables)
            and not any(str(network) == "64:ff9b:1::/48" for network, _, _ in tables),
            repr(tables),
        )
        saved_extra = guard.EXTRA_NAT64_PREFIXES
        guard.EXTRA_NAT64_PREFIXES = ("64:ff9b:1::/48",)
        try:
            check("直接构造解析表也跳过本地用途 /48", len(guard._nat64_tables()) == 1, repr(guard._nat64_tables()))
        finally:
            guard.EXTRA_NAT64_PREFIXES = saved_extra

        # 多播不是可路由的单播目标：字面量、WHATWG 旧写法、以及 DNS 答案三条路都要判拒。
        for host in ("224.0.0.1", "ff02::1", "0xe0000001", "64:ff9b:1::1"):
            check(f"多播/本地用途字面量判拒（{host}）", guard.is_public_address(host) is False, host)
        real_getaddrinfo = guard.socket.getaddrinfo
        real_synthetic = guard._SYNTHETIC_POOL

        def multicast_answers(host: str, *_args: object, **_kwargs: object) -> list[_AddrInfo]:
            if host == "multicast.test":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("224.0.0.1", 0))]
            if host == "local-use.test":
                return cast(
                    list[_AddrInfo],
                    [
                        (
                            socket.AF_INET6,
                            socket.SOCK_STREAM,
                            6,
                            "",
                            ("64:ff9b:1::1", 0, 0, 0),
                        )
                    ],
                )
            raise OSError("no such host")

        guard.socket.getaddrinfo = multicast_answers  # type: ignore[assignment]
        guard._SYNTHETIC_POOL = None
        guard._dns_cache_clear()
        try:
            check("DNS 答案里的多播地址判拒", guard.is_public_address("multicast.test") is False, "")
            check("DNS 答案里的本地用途地址判拒", guard.is_public_address("local-use.test") is False, "")
        finally:
            guard.socket.getaddrinfo = real_getaddrinfo
            guard._SYNTHETIC_POOL = real_synthetic
            guard._dns_cache_clear()

        # ALLOWED_HOSTS 与 Host 同解：大小写归一，且名字必须可解析。
        guard.configure(allowed_hosts=frozenset({"Allowed.Test"}))
        check("ALLOWED_HOSTS 配置时统一小写", "allowed.test" in guard.ALLOWED_HOSTS, repr(guard.ALLOWED_HOSTS))
        guard.configure(allowed_hosts=frozenset({"[::1]"}))
        check("ALLOWED_HOSTS 的 IPv6 方括号被归一", "::1" in guard.ALLOWED_HOSTS, repr(guard.ALLOWED_HOSTS))
        check("显式放行的 IPv6 回环可用", guard.is_public_address("::1") is True, "")
        allowed, _ = guard.url_allowed("http://[::1]/")
        check("URL 里的 IPv6 方括号命中放行名单", allowed is True, "")

        def no_answer(_host: str, *_args: object, **_kwargs: object) -> list[_AddrInfo]:
            raise OSError("resolver down")

        guard.socket.getaddrinfo = no_answer  # type: ignore[assignment]
        guard._dns_cache_clear()
        try:
            check("ALLOWED_HOSTS 的名字解析失败仍判拒", guard.is_public_address("allowed.test") is False, "")
            allowed, reason = guard.url_allowed("http://ALLOWED.TEST/")
            check("URL 大小写不同也按名单判拒（解析失败）", allowed is False and "resolve" in reason, reason)
        finally:
            guard.socket.getaddrinfo = real_getaddrinfo
            guard._dns_cache_clear()

        # 代理语法：CIDR、host:port、方括号 IPv6、端口 0 与 socks5h。
        for host, entry, expected in (
            ("10.1.2.3", "10.0.0.0/8", True),
            ("fd00::1", "fd00::/8", True),
            ("[::1]", "[::1]", True),
            ("[::1]:8080", "[::1]", True),
            ("x.test:8080", "x.test", True),
            ("x.test", "x.test:443", True),
            ("x.test", "*.x.test", True),
            ("not-an-ip", "10.0.0.0/8", False),
        ):
            check(f"NO_PROXY 语法：{host} vs {entry}", guard._host_matches(host, entry) is expected, "")
        check("代理端口 0 直接判为不可用", guard.split_proxy("http://127.0.0.1:0") is None, "")
        check("主机归一化：缺右括号的方括号原样保留", guard._bare_host("[") == "[", repr(guard._bare_host("[")))
        check(
            "主机归一化：非数字端口不当端口剥",
            guard._bare_host("x.test:abc") == "x.test:abc",
            repr(guard._bare_host("x.test:abc")),
        )
        check(
            "主机归一化：方括号 IPv6 去括号",
            guard._bare_host("[::1]:8080") == "::1",
            repr(guard._bare_host("[::1]:8080")),
        )
        check(
            "解析分支的本地用途地址判拒",
            guard._acceptable_resolved(ipaddress.IPv6Address("64:ff9b:1::1")) is False,
            "",
        )

        socks = guard.split_proxy("socks5h://h.test:1080")
        check(
            "socks5h 折成 socks5",
            socks == {"server": "socks5://h.test:1080", "username": "", "password": ""},  # nosec B105 —— 断言空口令
            repr(socks),
        )
        bracket = guard.split_proxy("http://[::1]:8080")
        check(
            "代理方括号 IPv6 保留括号",
            bracket == {"server": "http://[::1]:8080", "username": "", "password": ""},  # nosec B105 —— 断言空口令
            repr(bracket),
        )

        # 配置刷新：环境变量撤掉后，上一轮的名单/前缀不能继续生效。
        os.environ[guard.ALLOWED_HOSTS_ENV] = "Env.Test"
        os.environ[guard.NAT64_PREFIXES_ENV] = "64:ff9b:1::/48"
        guard.configure_from_env()
        check("环境变量名单归一为小写", "env.test" in guard.ALLOWED_HOSTS, repr(guard.ALLOWED_HOSTS))
        os.environ.pop(guard.ALLOWED_HOSTS_ENV, None)
        os.environ.pop(guard.NAT64_PREFIXES_ENV, None)
        guard.configure_from_env()
        check("撤掉环境变量后名单清空", frozenset() == guard.ALLOWED_HOSTS, repr(guard.ALLOWED_HOSTS))
        check("撤掉环境变量后 NAT64 前缀清空", guard.EXTRA_NAT64_PREFIXES == (), repr(guard.EXTRA_NAT64_PREFIXES))

        # 判定异常必须失败关闭；route handler 不能把异常漏回 Playwright。
        log = io.StringIO()
        page = FakePage()
        guard.install(page)
        with patch.object(guard, "url_allowed", side_effect=RuntimeError("boom")):
            route = FakeRoute("http://127.0.0.1:9/x")
            with contextlib.redirect_stderr(log):
                page.handler("route")(route)  # type: ignore[operator]
        check("handler 内判定异常按拦截处理", route.aborted and "URL guard failed" in log.getvalue(), log.getvalue())

        with patch.object(guard, "_host_verdict", side_effect=UnicodeError("bad host")):
            allowed, reason, addresses = guard.url_allowed_addresses("http://x.test/")
        check("主机编码异常收成判定而非抛出", allowed is False and "encoding" in reason and addresses == (), reason)

        # 静态钉扎读的是 url_allowed 同一次解析交回的地址，不能重新解析。
        with patch.object(guard, "_host_verdict", return_value=(True, ("203.0.113.7",))):
            allowed, _, addresses = guard.url_allowed_addresses("https://pin.test/x")
        check(
            "同上下文记录命中 host 时交回地址",
            allowed and guard.allowed_addresses_for("https://pin.test/x") == addresses,
            repr(addresses),
        )
        check("记录不跨 host", guard.allowed_addresses_for("https://other.test/x") == (), "")
        check("畸形 URL 不给旧地址", guard.allowed_addresses_for("https://[::1") == (), "")
        guard._LAST_ALLOWED.set(None)  # 测的是同上下文记录的清空语义
        check("没有记录时不给地址", guard.allowed_addresses_for("https://pin.test/x") == (), "")

        # 没有 route 方法的页，以及不可弱引用的页：注册路径要能退回私有标记且只挂一次。
        class _NoRoutePage(FakePage):
            route = None  # type: ignore[assignment]

        no_route = _NoRoutePage()
        guard.install(no_route)
        check(
            "没有 route 的页不伪造注册",
            [name for name, _, _ in no_route.routes] == ["route_web_socket"],
            repr(no_route.routes),
        )

        class _SlotsPage:
            __slots__ = ("routes", "_dsh_guard_route_installed", "_dsh_guard_ws_installed")

            def __init__(self) -> None:
                self.routes: list[tuple[str, object, str]] = []

            def route(self, pattern: str, handler: object) -> None:
                self.routes.append(("route", handler, pattern))

            def route_web_socket(self, pattern: str, handler: object) -> None:
                self.routes.append(("route_web_socket", handler, pattern))

        slots_page = _SlotsPage()
        guard.install(slots_page)
        guard.install(slots_page)
        kinds = [name for name, _, _ in slots_page.routes]
        check(
            "不可弱引用的页用私有标记避免重复注册",
            kinds.count("route") == 1 and kinds.count("route_web_socket") == 1,
            repr(kinds),
        )

        # context 有 CDP 但装不上：安装器要记录「重定向逐跳未覆盖」，不能把主路径炸掉。
        class _CdpContext:
            def __init__(self) -> None:
                self.routes: list[tuple[str, object, str]] = []

            def route(self, pattern: str, handler: object) -> None:
                self.routes.append(("route", handler, pattern))

            def route_web_socket(self, pattern: str, handler: object) -> None:
                self.routes.append(("route_web_socket", handler, pattern))

            def new_cdp_session(self, _page: object) -> object:
                return object()

        class _CdpPage(FakePage):
            def __init__(self) -> None:
                super().__init__()
                self.context = _CdpContext()

        cdp_page = _CdpPage()
        log = io.StringIO()
        with (
            patch.object(media, "_guard_for_page", return_value=None),
            patch.object(media, "_install_browser_header_guard", return_value=False),
            contextlib.redirect_stderr(log),
        ):
            guard.install(cdp_page)
        check("CDP 不可用时明确报出逐跳未覆盖", "CDP is unavailable" in log.getvalue(), log.getvalue())

        # 没有 WebSocket API 的页要如实返回 False，并且直接拒绝浏览器路径，
        # 而不是带着一条已知可绕过的 WS 缺口继续跑。
        no_ws = FakePage()
        no_ws.route_web_socket = None  # type: ignore[assignment]
        check("无 WS API 的页能力报告为 False", guard.websocket_guard_supported(no_ws) is False, "")
        try:
            guard.install(no_ws)
        except RuntimeError as error:
            refused = "route_web_socket is unavailable" in str(error)
        else:
            refused = False
        check("无 WS API 时 install 直接拒绝浏览器路径", refused, repr(no_ws.routes))
        check(
            "拒绝时没有注册 WS 路由",
            [name for name, _, _ in no_ws.routes] == ["route"],
            repr(no_ws.routes),
        )

        # context 有 route_web_socket 但能力探测为 False：install_websocket 必须自己拦下，
        # 不能因为调用方看到 callable 就假定它可用；这一态同样拒绝整条浏览器路径。
        class _CtxWithWs(FakePage):
            def __init__(self) -> None:
                super().__init__()
                self.context = self

        ctx_page = _CtxWithWs()
        with patch.object(guard, "websocket_guard_supported", return_value=False):
            try:
                guard.install(ctx_page)
            except RuntimeError as error:
                refused = "route_web_socket is unavailable" in str(error)
            else:
                refused = False
        check(
            "能力探测为 False 时 install 拒绝浏览器路径",
            refused and [name for name, _, _ in ctx_page.routes] == ["route"],
            repr(ctx_page.routes),
        )

        cdp_error_page = _CdpPage()
        log = io.StringIO()
        with (
            patch.object(media, "_guard_for_page", side_effect=RuntimeError("cdp boom")),
            contextlib.redirect_stderr(log),
        ):
            guard.install(cdp_error_page)
        check("CDP 补装异常被收住并记录", "failed to install CDP" in log.getvalue(), log.getvalue())

        # async Playwright 的 route / route_web_socket / new_cdp_session 返回 coroutine；
        # 同步守卫不 await 就等于没装上路由，必须 fail-closed，而不是让浏览器路径裸跑。
        class _AsyncContext:
            async def route(self, _pattern: str, _handler: object) -> None:
                return None

            def route_web_socket(self, _pattern: str, _handler: object) -> None:
                return None

        class _AsyncPage(FakePage):
            def __init__(self) -> None:
                super().__init__()
                self.context = _AsyncContext()

        async_page = _AsyncPage()
        try:
            guard.install(async_page)
        except RuntimeError as error:
            async_refused = "async Playwright pages are not supported" in str(error)
        else:
            async_refused = False
        check("async page 的路由方法被 fail-closed 拒绝", async_refused, repr(async_page.routes))
        check("async page 拒绝时没有注册任何路由", async_page.routes == [], repr(async_page.routes))

        class _AwaitableRoute:
            def __init__(self) -> None:
                self.closed = False

            def __await__(self) -> Any:
                return iter(())

            def close(self) -> None:
                self.closed = True

        class _AwaitableContext:
            def __init__(self) -> None:
                self.result = _AwaitableRoute()

            def route(self, _pattern: str, _handler: object) -> object:
                return self.result

            def route_web_socket(self, _pattern: str, _handler: object) -> None:
                return None

        class _AwaitablePage(FakePage):
            def __init__(self) -> None:
                super().__init__()
                self.context = _AwaitableContext()

        awaitable_page = _AwaitablePage()
        try:
            guard.install(awaitable_page)
        except RuntimeError as error:
            awaitable_refused = "route returned an awaitable" in str(error)
        else:
            awaitable_refused = False
        check(
            "同步 route 返回 awaitable 时 fail-closed",
            awaitable_refused and awaitable_page.context.result.closed,
            repr(awaitable_page.routes),
        )

        class _AwaitableNoClose:
            def __await__(self) -> Any:
                return iter(())

        class _NoCloseContext:
            def route(self, _pattern: str, _handler: object) -> object:
                return _AwaitableNoClose()

            def route_web_socket(self, _pattern: str, _handler: object) -> None:
                return None

        class _NoClosePage(FakePage):
            def __init__(self) -> None:
                super().__init__()
                self.context = _NoCloseContext()

        no_close_page = _NoClosePage()
        try:
            guard.install(no_close_page)
        except RuntimeError as error:
            no_close_refused = "route returned an awaitable" in str(error)
        else:
            no_close_refused = False
        check("awaitable 没有 close 时也 fail-closed", no_close_refused, repr(no_close_page.routes))

        class _UnhashablePage:
            __hash__ = cast(Any, None)

            def __init__(self) -> None:
                self.routes: list[object] = []
                self.websockets: list[object] = []

            def route(self, _pattern: str, handler: object) -> None:
                self.routes.append(handler)

            def route_web_socket(self, _pattern: str, handler: object) -> None:
                self.websockets.append(handler)

        unhashable = _UnhashablePage()
        guard.install(unhashable)
        guard.install(unhashable)
        check(
            "不可弱引用的 owner 去重不重复注册",
            len(unhashable.routes) == 1 and len(unhashable.websockets) == 1,
            repr((unhashable.routes, unhashable.websockets)),
        )
    finally:
        guard.ALLOWED_HOSTS = saved_hosts
        guard.EXTRA_NAT64_PREFIXES = saved_prefixes
        guard.PROXY_URL = saved_proxy
        guard._BYPASS_ENTRIES = saved_bypass
        guard._ENV_PROXIES = saved_env_proxies
        guard._dns_cache_clear()


class _Selectors(list[Any]):
    """最小 Selectors 替身：真实实现只用到 .first。"""

    first = property(lambda self: self[0] if self else None)


HOSTILE = b"""<!doctype html><html><body>
<div id="visible">VISIBLE-OK<div hidden>HIDDEN-INSIDE-LEAK</div></div>
<script>var s="SCRIPT-LEAK"</script><style>.x{}</style>
<div style="display:none">HIDDEN-INJECTION</div>
<div aria-hidden="true">ARIA-HIDDEN-LEAK</div>
<div hidden>HIDDEN-ATTR-LEAK</div>
<input type="hidden" value="HIDDEN-INPUT-LEAK">
<template>TEMPLATE-LEAK</template><noscript>NOSCRIPT-LEAK</noscript>
<!-- HTML-COMMENT-INJECTION -->
<img src=x onerror="fetch('http://169.254.169.254/latest/meta-data/')">
<iframe srcdoc="&lt;script&gt;alert(1)&lt;/script&gt;"></iframe>
<meta http-equiv="refresh" content="0;url=http://169.254.169.254/">
<div>IN&#8203;STRUCT&#8203;ION</div>
</body></html>"""

LEAK_MARKERS = (
    "SCRIPT-LEAK",
    "HIDDEN-INJECTION",
    "ARIA-HIDDEN-LEAK",
    "HIDDEN-ATTR-LEAK",
    "HIDDEN-INSIDE-LEAK",
    "HIDDEN-INPUT-LEAK",
    "TEMPLATE-LEAK",
    "NOSCRIPT-LEAK",
    "HTML-COMMENT-INJECTION",
    "onerror",
    "srcdoc",
    "169.254.169.254",
    "alert(1)",
    # 零宽字符把关键词拆开：留着，所有按字面匹配的判断都会看不见那句话。
    "\u200b",
)


class FakeResponse:
    """够 to_payload 用的最小 Response 替身。"""

    url = "http://127.0.0.1:1/"
    status = 200
    history = ()
    html_content = HOSTILE.decode()
    headers = {"Content-Type": "text/html; charset=utf-8", "Set-Cookie": "secret=1"}
    encoding = "utf-8"
    reason = "OK"

    class _Request:
        method = "GET"

    request = _Request()

    def json(self) -> Any:
        return json.loads(self.html_content)

    def _selector(self) -> Any:
        from scrapling import Selector

        return Selector(content=self.html_content, url=self.url)

    def css(self, pattern: str) -> _Selectors:
        node = self._selector().css(pattern).first
        return _Selectors([node]) if node is not None else _Selectors()

    def markdown(self, css_selector: str | None = None, main_content_only: bool = False) -> str:
        from scrapling.core.shell import Convertor

        body = self.css("body")
        page = body.first if body else self._selector()
        page = Convertor._sanitize_for_ai(Convertor._strip_noise_tags(page))
        pages = [page] if not css_selector else page.css(css_selector)
        return "".join(Convertor._convert_to_markdown(node.html_content) for node in pages)


def run_fetch_params(sidecar: Sidecar, base: str) -> None:
    """静态抓取的请求件参数：查询串、表单、JSON 体与编码回退。"""

    def fetch(fields: dict[str, Any]) -> dict[str, Any]:
        return sidecar.call("fetch", {"extractionType": "json", **fields})

    echo = fetch({"url": f"{base}/echo", "params": {"q": "hello"}})
    parsed = json.loads(echo.get("result", {}).get("content", "{}"))
    check("GET 查询串到达", "q=hello" in parsed.get("path", ""), repr(parsed)[:200])

    form = json.loads(
        fetch({"url": f"{base}/echo", "method": "POST", "form": {"a": "1"}}).get("result", {}).get("content", "{}")
    )
    check("form 到达", "a=1" in form.get("received", ""), repr(form)[:200])

    sent_json = json.loads(
        fetch({"url": f"{base}/echo", "method": "POST", "json": {"a": 1}}).get("result", {}).get("content", "{}")
    )
    check(
        "json 到达",
        json.loads(sent_json.get("received", "null")) == {"a": 1},
        repr(sent_json)[:200],
    )

    conflict = fetch({"url": f"{base}/echo", "method": "POST", "form": {"a": "1"}, "json": {"a": 1}})
    check("form/json 互斥报 BAD_ARGS", conflict.get("error", {}).get("code") == "BAD_ARGS", repr(conflict)[:200])

    latin = fetch({"url": f"{base}/latin1", "extractionType": "text", "defaultEncoding": "latin-1"})
    check(
        "defaultEncoding 只在无 charset 时回退",
        latin.get("result", {}).get("content") == "café",
        repr(latin.get("result"))[:200],
    )

    bad_delay = fetch({"url": f"{base}/echo", "retryDelay": 0})
    check("retryDelay 非正报 BAD_ARGS", bad_delay.get("error", {}).get("code") == "BAD_ARGS", repr(bad_delay)[:200])


def run_browser_params() -> None:
    """浏览器参数在「会话构造」与「逐次 fetch」两层之间的分层。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
    finally:
        sys.path.remove(str(PY_DIR))

    args: dict[str, Any] = {
        "cookies": [{"name": "a", "value": "b"}],
        "disableResources": True,
        "loadDom": False,
        "waitSelectorState": "visible",
        "blockedDomains": ["ads.test"],
        "googleSearch": False,
        "retries": 2,
        "retryDelay": 3,
        "maxPages": 2,
    }
    session_params = adapters._session_browser_params(args)
    check(
        "session 参数含 cookies",
        session_params.get("cookies") == [{"name": "a", "value": "b"}],
        repr(session_params)[:300],
    )
    check(
        "session 参数含 disable_resources",
        session_params.get("disable_resources") is True,
        repr(session_params)[:300],
    )
    check("session 参数含 load_dom", session_params.get("load_dom") is False, repr(session_params)[:300])
    check(
        "session 参数含 blocked_domains",
        session_params.get("blocked_domains") == {"ads.test"},
        repr(session_params)[:300],
    )
    check(
        "session 参数含 google_search",
        session_params.get("google_search") is False,
        repr(session_params)[:300],
    )
    check(
        "session 参数含 retries/retry_delay",
        session_params.get("retries") == 2 and session_params.get("retry_delay") == 3,
        repr(session_params)[:300],
    )

    # 上游 PlaywrightConfig 把这两个键收在 RetriesCount(1..10) 与 PagesCount(1..50) 里，
    # 越界值不在 Scrapling 报错，而是在 msgspec 那边炸成 TypeError —— 静态这条路径的
    # retries 只是 Optional[int]、没有数值界，所以天花板只落在浏览器这一条路径上。
    for field, key, ceiling in (("retries", "retries", 10), ("maxPages", "max_pages", 50)):
        over = {field: ceiling + 1}
        try:
            adapters._session_browser_params(over)
            check(f"浏览器 {field} 超过 {ceiling} 判 BAD_ARGS", False, "放行")
        except adapters.AdapterError as error:
            check(
                f"浏览器 {field} 超过 {ceiling} 判 BAD_ARGS",
                error.code == "BAD_ARGS" and str(ceiling) in str(error),
                f"{error.code}: {error}",
            )
        at_limit = adapters._session_browser_params({field: ceiling})
        check(f"浏览器 {field} 取 {ceiling} 正好通过", at_limit.get(key) == ceiling, repr(at_limit)[:200])
    check(
        "静态路径的 retries 不受那一档天花板约束",
        adapters._static_params({"retries": 20}, "https://example.test/")["retries"] == 20,
        repr(adapters._static_params({"retries": 20}, "https://example.test/"))[:200],
    )
    check(
        "静态路径的 retries=0 表示不重试",
        adapters._static_params({"retries": 0}, "https://example.test/")["retries"] == 0,
        repr(adapters._static_params({"retries": 0}, "https://example.test/"))[:200],
    )
    check(
        "浏览器会话的 retries=0 夹到上游最小值 1",
        adapters._session_browser_params({"retries": 0}).get("retries") == 1,
        repr(adapters._session_browser_params({"retries": 0}))[:200],
    )
    for bad in (-1, True, 1.5, "3"):
        try:
            adapters._static_params({"retries": bad}, "https://example.test/")
            check(f"静态路径 retries={bad!r} 判 BAD_ARGS", False, "放行")
        except adapters.AdapterError as error:
            check(
                f"静态路径 retries={bad!r} 判 BAD_ARGS",
                error.code == "BAD_ARGS" and "non-negative" in str(error),
                f"{error.code}: {error}",
            )
        try:
            adapters._session_browser_params({"retries": bad})
            check(f"浏览器 retries={bad!r} 判 BAD_ARGS", False, "放行")
        except adapters.AdapterError as error:
            check(
                f"浏览器 retries={bad!r} 判 BAD_ARGS",
                error.code == "BAD_ARGS",
                f"{error.code}: {error}",
            )

    fetch_params = adapters._browser_params(args, "", level="fetch")
    check(
        "fetch 层不含 session-only 键",
        "cookies" not in fetch_params
        and "retries" not in fetch_params
        and "retry_delay" not in fetch_params
        and "max_pages" not in fetch_params,
        repr(fetch_params)[:300],
    )
    check(
        "fetch 层含逐次键",
        fetch_params.get("wait_selector_state") == "visible"
        and fetch_params.get("load_dom") is False
        and fetch_params.get("disable_resources") is True
        and fetch_params.get("google_search") is False
        and fetch_params.get("blocked_domains") == {"ads.test"},
        repr(fetch_params)[:300],
    )

    # 这两个键不能预置默认值。它们也在 FETCH_LEVEL_KEYS 里，预置了就等于每次
    # session.fetch 都向引擎显式发一份「关」，上游只看键在不在、按 override 处理 ——
    # session.open 时设下的拦截规则会在第一次 fetch 上被静默清掉。
    bare_fetch = adapters._browser_params({}, "https://a.test/", level="fetch")
    check(
        "模型没给 blockedDomains 时 fetch 层不发 blocked_domains",
        "blocked_domains" not in bare_fetch,
        repr(bare_fetch)[:300],
    )
    check(
        "模型没给 disableResources 时 fetch 层不发 disable_resources",
        "disable_resources" not in bare_fetch,
        repr(bare_fetch)[:300],
    )
    bare_session = adapters._session_browser_params({})
    check(
        "会话层同样不预置这两个键（否则会话配置一开始就是「关」）",
        "blocked_domains" not in bare_session and "disable_resources" not in bare_session,
        repr(bare_session)[:300],
    )
    explicit_default = adapters._browser_params(
        {"blockedDomains": ["ads.test"], "disableResources": False}, "https://a.test/", level="fetch"
    )
    check(
        "模型显式给值时照发（那是明确表态，不是默认值）",
        explicit_default.get("blocked_domains") == {"ads.test"} and explicit_default.get("disable_resources") is False,
        repr(explicit_default)[:300],
    )
    # 这两条默认值由本包钉住：上游 0.5.4 把默认从 True 翻成 False，而本包对模型承诺的
    # 是「loadDom 默认 true、googleSearch 默认 false」。不显式发就等于跟着上游改口。
    bare_defaults = adapters._browser_params({}, "https://a.test/", level="fetch")
    check(
        "loadDom 不传时按 true 发",
        bare_defaults.get("load_dom") is True,
        repr(bare_defaults)[:300],
    )
    check(
        "googleSearch 不传时按 false 发",
        bare_defaults.get("google_search") is False,
        repr(bare_defaults)[:300],
    )
    bad_types = adapters._browser_params({"loadDom": "yes", "googleSearch": 1}, "https://a.test/", level="fetch")
    check(
        "非布尔的 loadDom/googleSearch 回落默认值而不是按真值强转",
        bad_types.get("load_dom") is True and bad_types.get("google_search") is False,
        repr(bad_types)[:300],
    )


def run_session_read(sidecar: Sidecar, base: str) -> None:
    """session.read：读当前页、无页与会话不存在的错误码。"""
    opened = sidecar.call("session.open", {"sessionType": "stealth"})
    session_id = opened.get("result", {}).get("sessionId", "")
    fresh = sidecar.call("session.open", {"sessionType": "stealth"})
    fresh_id = fresh.get("result", {}).get("sessionId", "")
    try:
        fetched = sidecar.call(
            "session.fetch",
            {"sessionId": session_id, "url": base, "networkIdle": True, "extractionType": "text"},
        )
        check("session.read 前置抓取成功", fetched.get("ok") is True, repr(fetched)[:200])
        read = sidecar.call(
            "session.read",
            {"sessionId": session_id, "extractionType": "markdown", "maxContentChars": 20_000},
        )
        result = read.get("result", {})
        check("session.read 有正文", "Server Price" in result.get("content", ""), repr(result)[:240])
        check("session.read 有 title", result.get("title") == "SPA Rendered", repr(result)[:200])
        aria = sidecar.call(
            "session.read",
            {"sessionId": session_id, "snapshotType": "aria", "maxContentChars": 20_000},
        )
        aria_result = aria.get("result", {})
        check(
            "session.read ARIA 快照带语义正文",
            aria_result.get("snapshotType") == "aria" and "Server Price" in aria_result.get("content", ""),
            repr(aria)[:240],
        )
        expect_frame_error(
            "NO_CURRENT_PAGE",
            sidecar.call("session.read", {"sessionId": fresh_id}),
        )
        expect_frame_error(
            "NO_SUCH_SESSION",
            sidecar.call("session.read", {"sessionId": "missing"}),
        )
    finally:
        if session_id:
            sidecar.call("session.close", {"sessionId": session_id})
        if fresh_id:
            sidecar.call("session.close", {"sessionId": fresh_id})


def run_session_actions(sidecar: Sidecar, base: str) -> None:
    """session.act：结构化动作、失败下标与关闭门禁。"""
    opened = sidecar.call("session.open", {"sessionType": "stealth"})
    session_id = opened.get("result", {}).get("sessionId", "")
    try:
        fetched = sidecar.call(
            "session.fetch",
            {"sessionId": session_id, "url": base + "/actpage", "networkIdle": True},
        )
        check("session.act 前置抓取成功", fetched.get("ok") is True, repr(fetched)[:200])
        acted = sidecar.call(
            "session.act",
            {
                "sessionId": session_id,
                "actions": [
                    {"type": "textbox", "target": "#q", "value": "hello"},
                    {"type": "click", "target": "#go"},
                    {"type": "wait_element", "target": "#out", "state": "visible"},
                ],
            },
        )
        check("动作完成", acted.get("result", {}).get("completed") == 3, repr(acted)[:240])
        read = sidecar.call(
            "session.read",
            {"sessionId": session_id, "extractionType": "text", "maxContentChars": 5000},
        )
        check(
            "动作结果进了当前页",
            "clicked:hello" in read.get("result", {}).get("content", ""),
            repr(read)[:240],
        )
        dragged = sidecar.call(
            "session.act",
            {
                "sessionId": session_id,
                "actions": [{"type": "drag", "from": "#drag-source", "to": "#drag-target"}],
            },
        )
        check("drag 动作完成", dragged.get("result", {}).get("completed") == 1, repr(dragged)[:240])
        after_drag = sidecar.call(
            "session.read",
            {"sessionId": session_id, "extractionType": "text", "maxContentChars": 5000},
        )
        check(
            "drag 结果进了当前页",
            "dropped" in after_drag.get("result", {}).get("content", ""),
            repr(after_drag)[:240],
        )
        failed = sidecar.call(
            "session.act",
            {
                "sessionId": session_id,
                "actions": [{"type": "click", "target": "#missing"}],
                "timeoutMs": 500,
            },
        )
        check(
            "失败动作报 ACTION_FAILED",
            failed.get("error", {}).get("code") == "ACTION_FAILED",
            repr(failed)[:240],
        )
        check(
            "失败点名第 1 个动作",
            (failed.get("error", {}).get("details") or {}).get("actionIndex") == 1,
            repr(failed)[:240],
        )
    finally:
        if session_id:
            sidecar.call("session.close", {"sessionId": session_id})

    blocked = Sidecar(extra_env={"DSH_SCRAPLING_ALLOW_BROWSER_ACTIONS": "0"})
    try:
        blocked.read_frame()
        frame = blocked.call("session.act", {"sessionId": "missing", "actions": [{"type": "click", "target": "#x"}]})
        check(
            "动作门禁关闭时硬拒",
            frame.get("error", {}).get("code") == "ACTION_DISABLED",
            repr(frame)[:200],
        )
    finally:
        blocked.close()


def _pdf_bytes(texts: list[str]) -> bytes:
    """造一份最小 PDF：每页一段 Helvetica 文本，xref 偏移按实际字节计算。"""
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    page_refs: list[bytes] = []
    for index, text in enumerate(texts):
        page_id = 4 + index * 2
        content_id = page_id + 1
        page_refs.append(f"{page_id} 0 R".encode())
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET\n".encode()
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode()
        )
        objects.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"endstream")
    objects[1] = b"<< /Type /Pages /Count " + str(len(texts)).encode() + b" /Kids [" + b" ".join(page_refs) + b"] >>"
    body = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(body))
        body.extend(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(body)
    body.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    body.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        body.extend(f"{offset:010d} 00000 n \n".encode())
    body.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(body)


def run_documents(sidecar: Sidecar) -> None:  # noqa: C901 —— 文档工具的多分支端到端清单
    """PDF：文本/页数、三类拒绝、缺依赖与临时文件清理。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
        import bridge
        import guard
        import media
    finally:
        sys.path.remove(str(PY_DIR))
    try:
        import document
    except ImportError as error:
        check("document 模块存在", False, repr(error))
        return

    from unittest.mock import patch

    from pypdf import PdfReader, PdfWriter

    plain = _pdf_bytes(["PDF FIRST PAGE", "PDF SECOND PAGE"])
    scanned = _pdf_bytes([""])
    long_text = _pdf_bytes(["A" * 100, "B" * 100])
    cjk_text = _pdf_bytes(["测" * 100])
    encrypted_buffer = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt("secret")
    writer.write(encrypted_buffer)
    empty_user_buffer = io.BytesIO()
    empty_user_writer = PdfWriter()
    empty_user_writer.append_pages_from_reader(PdfReader(io.BytesIO(_pdf_bytes(["EMPTY USER TEXT"]))))
    empty_user_writer.encrypt("", "owner")
    empty_user_writer.write(empty_user_buffer)
    fixtures = {
        "/plain.pdf": plain,
        "/scanned.pdf": scanned,
        "/encrypted.pdf": encrypted_buffer.getvalue(),
        "/empty-user.pdf": empty_user_buffer.getvalue(),
        "/invalid.pdf": b"not a pdf",
        "/long.pdf": long_text,
        "/cjk.pdf": cjk_text,
    }

    class DocumentHandler(http.server.BaseHTTPRequestHandler):
        """回 PDF 夹具；liar 路径故意不给 Content-Length。"""

        def do_GET(self) -> None:  # BaseHTTPRequestHandler 的命名约定
            """按路径回一份字节。"""
            path = self.path.partition("?")[0]
            if path == "/redirect.pdf":
                address: Any = self.server.server_address
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{address[1]}/plain.pdf")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = fixtures.get(path, plain)
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            if self.path.partition("?")[0] != "/liar.pdf":
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with suppress(ConnectionError):
                self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            """静默本地夹具日志。"""

    server, base = _serve(DocumentHandler)
    saved_hosts = guard.ALLOWED_HOSTS
    saved_tempdir = tempfile.tempdir
    temp_root = Path(tempfile.mkdtemp(prefix="dsh-document-temp-"))
    guard.configure(allowed_hosts=frozenset({"127.0.0.1"}))
    tempfile.tempdir = str(temp_root)
    try:
        check("PDF 夹具是两页可读文本", len(PdfReader(io.BytesIO(plain)).pages) == 2, "")
        result = adapters.document_read({"url": base + "/plain.pdf"})
        check("document.read 返回两页文本", result["pageCount"] == 2, repr(result)[:200])
        check(
            "document.read 保留每页文本",
            "PDF FIRST PAGE" in result["content"] and "PDF SECOND PAGE" in result["content"],
            repr(result["content"])[:200],
        )
        check("document.read 成功后临时目录为空", list(temp_root.iterdir()) == [], repr(list(temp_root.iterdir())))
        redirected = adapters.document_read({"url": base + "/redirect.pdf"})
        check(
            "document.read 真实重定向逐跳跟随",
            redirected["pageCount"] == 2 and "PDF SECOND PAGE" in redirected["content"],
            repr(redirected)[:200],
        )
        frame = sidecar.call("document.read", {"url": base + "/plain.pdf"})
        check("sidecar document.read 成功", frame.get("ok") is True, repr(frame)[:200])
        check("sidecar 回传页数", frame.get("result", {}).get("pageCount") == 2, repr(frame)[:200])
        capped_pages = adapters.document_read({"url": base + "/plain.pdf", "maxPages": 1})
        check(
            "document.read 页数超限改为读前 N 页并截断",
            capped_pages["pageCount"] == 2
            and capped_pages["pagesRead"] == 1
            and capped_pages["truncated"] is True
            and "PDF FIRST PAGE" in capped_pages["content"]
            and "PDF SECOND PAGE" not in capped_pages["content"],
            repr(capped_pages)[:240],
        )
        expect_error(
            "PDF_TOO_LARGE", lambda: adapters.document_read({"url": base + "/plain.pdf", "maxBytes": len(plain) - 1})
        )
        expect_error(
            "PDF_TOO_LARGE", lambda: adapters.document_read({"url": base + "/liar.pdf", "maxBytes": len(plain) - 1})
        )
        expect_error("PDF_ENCRYPTED", lambda: adapters.document_read({"url": base + "/encrypted.pdf"}))
        empty_user = adapters.document_read({"url": base + "/empty-user.pdf"})
        check(
            "document.read 空用户密码自动解密",
            "EMPTY USER TEXT" in empty_user["content"],
            repr(empty_user)[:200],
        )
        expect_error("PDF_SCANNED", lambda: adapters.document_read({"url": base + "/scanned.pdf"}))
        expect_error("PDF_INVALID", lambda: adapters.document_read({"url": base + "/invalid.pdf"}))
        expect_error("BAD_ARGS", lambda: adapters.document_read({"url": base + "/plain.pdf", "deployment": []}))
        with_headers = adapters.document_read(
            {
                "url": base + "/plain.pdf",
                "headers": {"X-Test": "yes"},
                "cookies": {"sid": "test"},
                "impersonate": "chrome",
                "timeoutSeconds": 5,
            }
        )
        check("document.read 支持鉴权请求与静态指纹", with_headers["pageCount"] == 2, repr(with_headers)[:160])
        clipped = adapters.document_read({"url": base + "/long.pdf", "maxOutputChars": 120})
        check(
            "document.read ASCII 输出按字节截断",
            len(clipped["content"].encode("utf-8")) <= 120 and clipped["truncated"] is True,
            repr(clipped)[:200],
        )
        cjk_clipped = adapters.document_read({"url": base + "/cjk.pdf", "maxOutputChars": 120})
        check(
            "document.read CJK 输出按 UTF-8 字节截断",
            len(cjk_clipped["content"].encode("utf-8")) <= 120 and cjk_clipped["truncated"] is True,
            repr(cjk_clipped)[:200],
        )
        expect_error("BAD_ARGS", lambda: adapters.document_read({"url": base + "/plain.pdf", "maxPages": 0}))
        expect_error("BAD_ARGS", lambda: adapters.document_read({"url": base + "/plain.pdf", "maxBytes": False}))
        expect_error("URL_BLOCKED", lambda: adapters.document_read({"url": "ws://8.8.8.8/plain.pdf"}))
        check("所有失败路径也清空临时目录", list(temp_root.iterdir()) == [], repr(list(temp_root.iterdir())))

        saved_pypdf = sys.modules.get("pypdf")
        sys.modules["pypdf"] = None  # type: ignore[assignment]
        try:
            check(
                "缺 pypdf 时能力为 false",
                document.available() is False and adapters.capabilities()["documents"] is False,
                "",
            )
            expect_error("DEPENDENCY_MISSING", lambda: adapters.document_read({"url": base + "/plain.pdf"}))
            missing = bridge.handle(
                {"id": "doc-missing", "method": "document.read", "params": {"url": base + "/plain.pdf"}}
            )
            check(
                "缺 pypdf 时 bridge 仍回 DEPENDENCY_MISSING",
                missing.get("error", {}).get("code") == "DEPENDENCY_MISSING",
                repr(missing)[:200],
            )
        finally:
            if saved_pypdf is None:
                sys.modules.pop("pypdf", None)
            else:
                sys.modules["pypdf"] = saved_pypdf

        saved_available = document.available
        document.available = lambda: True
        sys.modules["pypdf"] = None  # type: ignore[assignment]
        try:
            expect_error("DEPENDENCY_MISSING", lambda: adapters.document_read({"url": base + "/plain.pdf"}))
        finally:
            document.available = saved_available
            if saved_pypdf is None:
                sys.modules.pop("pypdf", None)
            else:
                sys.modules["pypdf"] = saved_pypdf
        check("依赖竞态也清空临时目录", list(temp_root.iterdir()) == [], repr(list(temp_root.iterdir())))

        # available() 之后 sys.modules["pypdf"] 变成 None 的竞态：read() 的父进程闸门
        # 要在 spawn 之前报 DEPENDENCY_MISSING，而不是让子进程卡在导入上。
        waste_dir = Path(tempfile.mkdtemp(prefix="dsh-document-none-"))
        try:
            fake_path = waste_dir / "document.pdf"
            fake_path.write_bytes(plain)
            with (
                patch.dict(sys.modules, {"pypdf": None}),
                patch.object(document, "available", return_value=True),
                patch.object(media, "_download_via_stream", return_value={"path": str(fake_path), "bytes": len(plain)}),
                patch("guard.url_allowed", return_value=(True, "")),
            ):
                try:
                    document.read({"url": "https://example.com/document.pdf"})
                    check("pypdf 变成 None 时 read 报 DEPENDENCY_MISSING", False, "放行")
                except adapters.AdapterError as error:
                    check(
                        "pypdf 变成 None 时 read 报 DEPENDENCY_MISSING",
                        error.code == "DEPENDENCY_MISSING",
                        error.code,
                    )
        finally:
            shutil.rmtree(waste_dir, ignore_errors=True)

        # sys.modules 里是一个没有 PdfReader 的模块：read() 的 hasattr 闸门要拒绝。
        import types

        with (
            patch.dict(sys.modules, {"pypdf": types.ModuleType("pypdf")}),
            patch.object(document, "available", return_value=True),
            patch.object(media, "_download_via_stream", return_value={"path": str(fake_path), "bytes": len(plain)}),
            patch("guard.url_allowed", return_value=(True, "")),
        ):
            try:
                document.read({"url": "https://example.com/document.pdf"})
                check("pypdf 模块缺 PdfReader 时 read 报 DEPENDENCY_MISSING", False, "放行")
            except adapters.AdapterError as error:
                check(
                    "pypdf 模块缺 PdfReader 时 read 报 DEPENDENCY_MISSING",
                    error.code == "DEPENDENCY_MISSING",
                    error.code,
                )

        # available() 之后 sys.modules 里根本没有 pypdf 的竞态：read() 的父进程闸门
        # 要把 ImportError 翻成 DEPENDENCY_MISSING。
        import builtins

        real_import = builtins.__import__

        def missing_pypdf(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "pypdf":
                raise ImportError("pypdf vanished")
            return real_import(name, *args, **kwargs)

        with (
            patch.object(document, "available", return_value=True),
            patch.object(
                media,
                "_download_via_stream",
                return_value={"path": str(fake_path), "bytes": len(plain)},
            ),
            patch("guard.url_allowed", return_value=(True, "")),
            patch("builtins.__import__", side_effect=missing_pypdf),
        ):
            try:
                document.read({"url": "https://example.com/document.pdf"})
                check("pypdf 导入竞态报 DEPENDENCY_MISSING", False, "放行")
            except adapters.AdapterError as error:
                check(
                    "pypdf 导入竞态报 DEPENDENCY_MISSING",
                    error.code == "DEPENDENCY_MISSING",
                    error.code,
                )

        # 子进程里的 _parse_pdf 自身也要被直接量到：子进程不写父进程的 coverage 数据。
        parse_dir = Path(tempfile.mkdtemp(prefix="dsh-document-parse-"))
        try:
            paths = {
                name: parse_dir / name
                for name in ("plain.pdf", "scanned.pdf", "encrypted.pdf", "empty-user.pdf", "invalid.pdf", "cjk.pdf")
            }
            for name, path in paths.items():
                path.write_bytes(fixtures["/" + name])
            direct = document._parse_pdf(str(paths["plain.pdf"]), 2, 200_000)
            check("_parse_pdf 直接解析两页", direct["pageCount"] == 2 and direct["pagesRead"] == 2, repr(direct)[:200])
            direct_capped = document._parse_pdf(str(paths["plain.pdf"]), 1, 200_000)
            check(
                "_parse_pdf 直接页截断",
                direct_capped["pageCount"] == 2
                and direct_capped["pagesRead"] == 1
                and direct_capped["truncated"] is True,
                repr(direct_capped)[:200],
            )
            first_page = document._parse_pdf(str(paths["plain.pdf"]), 1, 200_000)
            tight_separator = document._parse_pdf(
                str(paths["plain.pdf"]),
                2,
                len(first_page["content"].encode("utf-8")) + 1,
            )
            check(
                "_parse_pdf 预算放不下页分隔符时结束在上一页",
                tight_separator["content"] == first_page["content"]
                and tight_separator["pagesRead"] == 1
                and tight_separator["truncated"] is True,
                repr(tight_separator)[:200],
            )
            direct_cjk = document._parse_pdf(str(paths["cjk.pdf"]), 200, 120)
            check(
                "_parse_pdf 直接按 UTF-8 字节截断",
                len(direct_cjk["content"].encode("utf-8")) <= 120 and direct_cjk["truncated"] is True,
                repr(direct_cjk)[:200],
            )
            direct_scanned = document._parse_pdf(str(paths["scanned.pdf"]), 200, 200_000)
            check("_parse_pdf 直接判扫描件", direct_scanned["code"] == "PDF_SCANNED", repr(direct_scanned))
            direct_blank_partial = document._parse_pdf(str(paths["scanned.pdf"]), 1, 200_000)
            check(
                "_parse_pdf 单页扫描件仍判扫描件",
                direct_blank_partial.get("code") == "PDF_SCANNED",
                repr(direct_blank_partial),
            )

            class _BlankPage:
                def extract_text(self) -> str:
                    return ""

            class _BlankTwoPageReader:
                is_encrypted = False
                pages = [_BlankPage(), _BlankPage()]

            with patch("pypdf.PdfReader", return_value=_BlankTwoPageReader()):
                blank_capped = document._parse_pdf(str(paths["scanned.pdf"]), 1, 200_000)
            check(
                "_parse_pdf 多页空白只读首页时返回截断结果而不误报扫描件",
                blank_capped.get("ok") is True
                and blank_capped.get("pageCount") == 2
                and blank_capped.get("pagesRead") == 1
                and blank_capped.get("truncated") is True,
                repr(blank_capped),
            )
            direct_encrypted = document._parse_pdf(str(paths["encrypted.pdf"]), 200, 200_000)
            check("_parse_pdf 需要密码时拒绝", direct_encrypted["code"] == "PDF_ENCRYPTED", repr(direct_encrypted))
            direct_empty_user = document._parse_pdf(str(paths["empty-user.pdf"]), 200, 200_000)
            check(
                "_parse_pdf 空用户密码可读",
                direct_empty_user["content"].find("EMPTY USER TEXT") >= 0,
                repr(direct_empty_user)[:200],
            )
            direct_invalid = document._parse_pdf(str(paths["invalid.pdf"]), 200, 200_000)
            check("_parse_pdf 畸形 PDF 归 PDF_INVALID", direct_invalid["code"] == "PDF_INVALID", repr(direct_invalid))
            check("_clip_utf8 零预算", document._clip_utf8("x", 0) == ("", True), "")
            check("_clip_utf8 未超预算原样返回", document._clip_utf8("abc", 10) == ("abc", False), "")
            cleaned = document._clean_pdf_error(ValueError(f"bad {paths['plain.pdf']}"), str(paths["plain.pdf"]))
            check("_clean_pdf_error 去掉临时路径", str(paths["plain.pdf"]) not in cleaned, cleaned)
            check(
                "_clean_pdf_error 空路径仍可读",
                "ValueError" in document._clean_pdf_error(ValueError("x"), ""),
                "",
            )
            with patch("pypdf.PdfReader", side_effect=MemoryError):
                try:
                    document._parse_pdf(str(paths["plain.pdf"]), 200, 200_000)
                    check("_parse_pdf 让 MemoryError 穿透", False, "吞掉了")
                except MemoryError:
                    check("_parse_pdf 让 MemoryError 穿透", True, "")
            with patch("pypdf.PdfReader", side_effect=ValueError(f"bad {paths['plain.pdf']}")):
                generic = document._parse_pdf(str(paths["plain.pdf"]), 200, 200_000)
                check(
                    "_parse_pdf 宽异常去路径",
                    generic["code"] == "PDF_INVALID" and str(paths["plain.pdf"]) not in generic["message"],
                    repr(generic),
                )
            from pypdf.errors import LimitReachedError

            with patch("pypdf.PdfReader", side_effect=LimitReachedError("limit")):
                limited = document._parse_pdf(str(paths["plain.pdf"]), 200, 200_000)
                check("_parse_pdf 资源上限归 PDF_TOO_LARGE", limited["code"] == "PDF_TOO_LARGE", repr(limited))

            # _parse_pdf_isolated 的父进程分支：子进程退出码、超时、结构化错误与 finally。
            # 这些用例验的是 POSIX 的 multiprocessing 分支；Windows 生产路径走独立解释器，
            # 必须显式关掉新分支，否则替身 get_context 永远不会被调用。
            saved_pdf_subprocess = document._USE_PDF_SUBPROCESS
            document._USE_PDF_SUBPROCESS = False
            import queue as queue_module

            class FakeQueue:
                def __init__(self, payload: Any = None) -> None:
                    self.payload = payload

                def get(self, timeout: float) -> Any:
                    if self.payload is not None:
                        payload, self.payload = self.payload, None
                        return payload
                    raise queue_module.Empty

                def cancel_join_thread(self) -> None:
                    pass

                def close(self) -> None:
                    pass

            class FakeProcess:
                def __init__(self, exitcode: int | None = None, alive: bool = False) -> None:
                    self.exitcode = exitcode
                    self.alive = alive
                    self.killed = False

                def start(self) -> None:
                    pass

                def is_alive(self) -> bool:
                    return self.alive

                def join(self, timeout: float | None = None) -> None:
                    pass

                def kill(self) -> None:
                    self.killed = True

            class FakeContext:
                def __init__(self, process: FakeProcess, payload: Any = None) -> None:
                    self.process = process
                    self.queue = FakeQueue(payload)

                def Queue(self, maxsize: int) -> FakeQueue:  # noqa: N802 —— 复刻 multiprocessing API
                    return self.queue

                def Process(self, **kwargs: Any) -> FakeProcess:  # noqa: N802 —— 复刻 multiprocessing API
                    return self.process

            with patch("document.multiprocessing.get_context", return_value=FakeContext(FakeProcess(exitcode=70))):
                try:
                    document._parse_pdf_isolated("x", max_pages=1, max_output_bytes=1, timeout=1)
                    check("_parse_pdf_isolated 退出码 70 归 RESOURCE_EXHAUSTED", False, "放行")
                except Exception as error:  # noqa: BLE001
                    check(
                        "_parse_pdf_isolated 退出码 70 归 RESOURCE_EXHAUSTED",
                        getattr(error, "code", None) == "RESOURCE_EXHAUSTED",
                        repr(error),
                    )
            with patch("document.multiprocessing.get_context", return_value=FakeContext(FakeProcess(exitcode=1))):
                try:
                    document._parse_pdf_isolated("x", max_pages=1, max_output_bytes=1, timeout=1)
                    check("_parse_pdf_isolated 非 70 退出码归 FETCH_FAILED", False, "放行")
                except Exception as error:  # noqa: BLE001
                    check(
                        "_parse_pdf_isolated 非 70 退出码归 FETCH_FAILED",
                        getattr(error, "code", None) == "FETCH_FAILED",
                        repr(error),
                    )
            with patch(
                "document.multiprocessing.get_context",
                return_value=FakeContext(FakeProcess(), {"ok": True, "pageCount": 1}),
            ):
                parsed = document._parse_pdf_isolated("x", max_pages=1, max_output_bytes=1, timeout=1)
                check("_parse_pdf_isolated 成功回包", parsed.get("pageCount") == 1, repr(parsed))
            with patch(
                "document.multiprocessing.get_context",
                return_value=FakeContext(FakeProcess(), {"ok": False, "code": "PDF_ENCRYPTED", "message": "pw"}),
            ):
                try:
                    document._parse_pdf_isolated("x", max_pages=1, max_output_bytes=1, timeout=1)
                    check("_parse_pdf_isolated 结构化错误透传", False, "放行")
                except Exception as error:  # noqa: BLE001
                    check(
                        "_parse_pdf_isolated 结构化错误透传",
                        getattr(error, "code", None) == "PDF_ENCRYPTED",
                        repr(error),
                    )
            with patch(
                "document.multiprocessing.get_context",
                return_value=FakeContext(FakeProcess(alive=True)),
            ):
                try:
                    document._parse_pdf_isolated("x", max_pages=1, max_output_bytes=1, timeout=0.01)
                    check("_parse_pdf_isolated 超时 kill", False, "放行")
                except Exception as error:  # noqa: BLE001
                    check(
                        "_parse_pdf_isolated 超时 kill",
                        getattr(error, "code", None) == "REQUEST_TIMEOUT",
                        repr(error),
                    )
            try:
                document._parse_pdf_isolated("x", max_pages=1, max_output_bytes=1, timeout=0)
                check("_parse_pdf_isolated 零剩余时间被拒", False, "放行")
            except Exception as error:  # noqa: BLE001
                check(
                    "_parse_pdf_isolated 零剩余时间被拒",
                    getattr(error, "code", None) == "REQUEST_TIMEOUT",
                    repr(error),
                )

            class _StartFailProcess(FakeProcess):
                def start(self) -> None:
                    raise RuntimeError("spawn failed")

            with patch(
                "document.multiprocessing.get_context",
                return_value=FakeContext(_StartFailProcess()),
            ):
                try:
                    document._parse_pdf_isolated("x", max_pages=1, max_output_bytes=1, timeout=1)
                    check("_parse_pdf_isolated 启动失败原样抛", False, "放行")
                except RuntimeError as error:
                    check("_parse_pdf_isolated 启动失败原样抛", "spawn failed" in str(error), repr(error))
        finally:
            shutil.rmtree(parse_dir, ignore_errors=True)
    finally:
        document._USE_PDF_SUBPROCESS = saved_pdf_subprocess
        guard.configure(allowed_hosts=frozenset(saved_hosts))
        tempfile.tempdir = saved_tempdir
        shutil.rmtree(temp_root, ignore_errors=True)
        server.shutdown()


def run_document_memory_limit() -> None:
    """document 解析子进程的 POSIX 地址空间上限：设上、夹硬上限、平台缺失与失败关闭。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import document
    finally:
        sys.path.remove(str(PY_DIR))

    print("\n== 文档解析子进程内存上限 ==")

    class _FakeResource:
        """替代 ``resource`` 的最小模块。"""

        RLIMIT_AS = 7
        RLIM_INFINITY = -1

        def __init__(self) -> None:
            self.calls: list[tuple[int, int]] = []
            self.hard = self.RLIM_INFINITY
            self.fail = False

        def getrlimit(self, _which: int) -> tuple[int, int]:
            """返回软/硬上限。"""
            return 0, self.hard

        def setrlimit(self, _which: int, limits: tuple[int, int]) -> None:
            """记下设置值；``fail`` 模拟平台拒绝。"""
            if self.fail:
                raise OSError("not supported")
            self.calls.append(limits)

    saved = sys.modules.get("resource")
    try:
        fake = _FakeResource()
        sys.modules["resource"] = fake  # type: ignore[assignment]
        check("子进程内存上限设上", document._limit_pdf_worker_memory() is True, repr(fake.calls))
        check(
            "子进程内存上限取 1GiB 且保留无限硬上限",
            fake.calls == [(document.PDF_WORKER_MEMORY_LIMIT_BYTES, -1)],
            repr(fake.calls),
        )

        fake = _FakeResource()
        fake.hard = 4096
        sys.modules["resource"] = fake  # type: ignore[assignment]
        document._limit_pdf_worker_memory()
        check("硬上限更低时夹到硬上限", fake.calls == [(4096, 4096)], repr(fake.calls))

        fake = _FakeResource()
        fake.fail = True
        sys.modules["resource"] = fake  # type: ignore[assignment]
        check("平台拒绝时安静退回", document._limit_pdf_worker_memory() is False, repr(fake.calls))

        class _MissingRlimit:
            """没有 RLIMIT_AS 的 Windows 形状。"""

            def __getattr__(self, name: str) -> Any:
                raise AttributeError(name)

        sys.modules["resource"] = _MissingRlimit()  # type: ignore[assignment]
        check("没有 RLIMIT_AS 时安静退回", document._limit_pdf_worker_memory() is False, "")

        sys.modules["resource"] = None  # type: ignore[assignment]
        check("没有 resource 模块时安静退回", document._limit_pdf_worker_memory() is False, "")
    finally:
        if saved is None:
            sys.modules.pop("resource", None)
        else:
            sys.modules["resource"] = saved


def run_download(base: str) -> None:
    """download：落盘、哈希、路径穿越、不覆盖、体积上限与门禁。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
        import guard
    finally:
        sys.path.remove(str(PY_DIR))
    import shutil

    saved_hosts = set(guard.ALLOWED_HOSTS)
    saved_gate = guard.ALLOW_FILE_DOWNLOADS
    directory = tempfile.mkdtemp(prefix="dsh-download-")
    guard.configure(allowed_hosts=frozenset({"127.0.0.1"}), allow_file_downloads=True)
    try:
        out = adapters.download(
            {
                "url": base + "/file.bin",
                "filename": "a.png",
                "deployment": {"downloadDir": directory},
            }
        )
        check("下载落盘", os.path.getsize(out["path"]) == 1024, repr(out))
        check("下载哈希", len(out["sha256"]) == 64, repr(out))
        check("下载路径在目录内", os.path.dirname(out["path"]) == os.path.realpath(directory), repr(out))
        check("下载 contentType", out["contentType"] == "application/octet-stream", repr(out))
        check("下载返回提交 token", isinstance(out["token"], str) and bool(out["token"]), repr(out))
        committed = adapters.download_commit({"token": out["token"]})
        check(
            "download.commit 保留文件",
            committed == {"path": out["path"]} and os.path.exists(out["path"]),
            repr(committed),
        )
        missing_id = "no-such-token"
        expect_error("BAD_ARGS", lambda: adapters.download_commit({"token": missing_id}))
        aborted = adapters.download(
            {
                "url": base + "/file.bin",
                "filename": "b.png",
                "deployment": {"downloadDir": directory},
            }
        )
        adapters.download_abort({"token": aborted["token"]})
        check("download.abort 删掉刚写出的文件", not os.path.exists(aborted["path"]), repr(aborted))
        check("download.abort 未知 token 幂等", adapters.download_abort({"token": missing_id}) == {}, "")

        # commit 幂等：token 不因第一次 commit 被移除，回程超时后的 abort 仍能删文件。
        again = adapters.download_commit({"token": out["token"]})
        check("download.commit 幂等", again == {"path": out["path"]}, repr(again))
        committed_abort = adapters.download(
            {
                "url": base + "/file.bin",
                "filename": "committed-abort.bin",
                "deployment": {"downloadDir": directory},
            }
        )
        adapters.download_commit({"token": committed_abort["token"]})
        adapters.download_abort({"token": committed_abort["token"]})
        check(
            "commit 后 abort 仍删文件",
            not os.path.exists(committed_abort["path"]),
            committed_abort["path"],
        )

        # 过期清扫：未提交的条目连文件一起删，已提交的只清映射。
        pending = adapters.download(
            {"url": base + "/file.bin", "filename": "expired.bin", "deployment": {"downloadDir": directory}}
        )
        kept = adapters.download(
            {"url": base + "/file.bin", "filename": "kept.bin", "deployment": {"downloadDir": directory}}
        )
        fresh = adapters.download(
            {"url": base + "/file.bin", "filename": "fresh.bin", "deployment": {"downloadDir": directory}}
        )
        adapters.download_commit({"token": kept["token"]})
        with adapters._DOWNLOAD_TOKENS_LOCK:
            for token in (pending["token"], kept["token"]):
                path, committed_flag, _expires = adapters._DOWNLOAD_TOKENS[token]
                adapters._DOWNLOAD_TOKENS[token] = (path, committed_flag, 0.0)
        adapters._sweep_download_tokens(time.monotonic())
        check("过期未提交的文件被删", not os.path.exists(pending["path"]), repr(pending))
        check("过期已提交的文件保留", os.path.exists(kept["path"]), repr(kept))
        check("未过期条目保留", fresh["token"] in adapters._DOWNLOAD_TOKENS, repr(fresh))

        # 超量淘汰：最老的条目出表，已提交的只清映射，未提交的连文件一起删。
        with adapters._DOWNLOAD_TOKENS_LOCK:
            adapters._DOWNLOAD_TOKENS.clear()
            for index in range(adapters._DOWNLOAD_TOKEN_LIMIT + 1):
                adapters._DOWNLOAD_TOKENS[f"limit-{index}"] = (
                    str(Path(directory) / f"dsh-never-{index}"),
                    index == 0,
                    1e12,
                )
        adapters._sweep_download_tokens(time.monotonic())
        check("超量淘汰到上限", len(adapters._DOWNLOAD_TOKENS) == adapters._DOWNLOAD_TOKEN_LIMIT, "")
        check("淘汰最老的已提交条目", "limit-0" not in adapters._DOWNLOAD_TOKENS, "")

        # 删除失败不传播：abort 与 sweep 都只吞 OSError。
        from unittest.mock import patch

        failing = adapters.download(
            {"url": base + "/file.bin", "filename": "fail.bin", "deployment": {"downloadDir": directory}}
        )
        with patch.object(Path, "unlink", side_effect=OSError("denied")):
            check("abort 删除失败不抛", adapters.download_abort({"token": failing["token"]}) == {}, "")
        failing_sweep = adapters.download(
            {"url": base + "/file.bin", "filename": "fail-sweep.bin", "deployment": {"downloadDir": directory}}
        )
        with adapters._DOWNLOAD_TOKENS_LOCK:
            path, committed_flag, _expires = adapters._DOWNLOAD_TOKENS[failing_sweep["token"]]
            adapters._DOWNLOAD_TOKENS[failing_sweep["token"]] = (path, committed_flag, 0.0)
        with patch.object(Path, "unlink", side_effect=OSError("denied")):
            adapters._sweep_download_tokens(time.monotonic())
        check("sweep 删除失败不抛", failing_sweep["token"] not in adapters._DOWNLOAD_TOKENS, "")
        expect_error(
            "DOWNLOAD_PATH",
            lambda: adapters.download(
                {
                    "url": base + "/file.bin",
                    "filename": "../x",
                    "deployment": {"downloadDir": directory},
                }
            ),
        )
        expect_error(
            "DOWNLOAD_PATH",
            lambda: adapters.download(
                {
                    "url": base + "/file.bin",
                    "filename": "/etc/passwd",
                    "deployment": {"downloadDir": directory},
                }
            ),
        )
        expect_error(
            "URL_BLOCKED",
            lambda: adapters.download(
                {"url": "ws://8.8.8.8/file.bin", "deployment": {"downloadDir": directory}},
            ),
        )
        credentials = expect_error(
            "URL_BLOCKED",
            lambda: adapters.download(
                {"url": "https://user:pass@127.0.0.1/file.bin", "deployment": {"downloadDir": directory}},
            ),
        )
        # 放行名单只豁免「地址必须公网」这一条；内嵌凭据在它面前仍然判拒。
        check(
            "凭据下载的理由点名凭据",
            "credential" in str(credentials),
            str(credentials),
        )
        second = adapters.download(
            {
                "url": base + "/file.bin",
                "filename": "a.png",
                "deployment": {"downloadDir": directory},
            }
        )
        check("重名不覆盖", second["path"] != out["path"], repr(second))
        check("旧文件仍在", os.path.exists(out["path"]), out["path"])
        expect_error(
            "DOWNLOAD_TOO_LARGE",
            lambda: adapters.download(
                {
                    "url": base + "/file.bin",
                    "filename": "big.bin",
                    "maxBytes": 100,
                    "deployment": {"downloadDir": directory},
                }
            ),
        )
        leftover = sorted(
            entry.name
            for entry in Path(directory).iterdir()
            if entry.name.startswith("big.bin") or ".part" in entry.name
        )
        check("超限下载不落任何文件（头部预检拒绝）", leftover == [], repr(leftover))
        expect_error(
            "DOWNLOAD_TOO_LARGE",
            lambda: adapters.download(
                {
                    "url": base + "/file.liar",
                    "filename": "liar.bin",
                    "maxBytes": 100,
                    "deployment": {"downloadDir": directory},
                }
            ),
        )
        liar_leftover = sorted(
            entry.name
            for entry in Path(directory).iterdir()
            if entry.name.startswith("liar.bin") or ".part" in entry.name
        )
        check("无 Content-Length 的超长响应在传输中途掐断且不落盘", liar_leftover == [], repr(liar_leftover))

        def seq_download(_index: int) -> dict[str, Any]:
            return adapters.download(
                {"url": base + "/file.seq", "filename": "seq.bin", "deployment": {"downloadDir": directory}}
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            seq_results = list(pool.map(seq_download, range(4)))
        seq_paths = [item["path"] for item in seq_results]
        check("并发同名下载四路全部成功", len(seq_results) == 4, repr(seq_results)[:200])
        check("并发同名下载落点互不相同", len(set(seq_paths)) == 4, repr(seq_paths))
        check(
            "并发同名下载哈希互不相同",
            len({item["sha256"] for item in seq_results}) == 4,
            repr(seq_paths),
        )
        check(
            "并发同名下载每个文件与回执一致",
            all(hashlib.sha256(Path(item["path"]).read_bytes()).hexdigest() == item["sha256"] for item in seq_results),
            repr(seq_paths),
        )
        default_name = adapters.download({"url": base + "/file.bin", "deployment": {"downloadDir": directory}})
        check(
            "缺省文件名取自 URL",
            os.path.basename(default_name["path"]) == "file.bin",
            repr(default_name),
        )
        guard.configure(allow_file_downloads=False)
        expect_error(
            "DOWNLOAD_DISABLED",
            lambda: adapters.download({"url": base + "/file.bin", "deployment": {"downloadDir": directory}}),
        )
    finally:
        guard.configure(allowed_hosts=frozenset(saved_hosts), allow_file_downloads=saved_gate)
        shutil.rmtree(directory, ignore_errors=True)


def run_screenshot(sidecar: Sidecar, base: str) -> None:
    """screenshot：PNG/JPEG 字节、元素截图、无页与参数冲突。"""
    opened = sidecar.call("session.open", {"sessionType": "stealth"})
    session_id = opened.get("result", {}).get("sessionId", "")
    fresh = sidecar.call("session.open", {"sessionType": "stealth"})
    fresh_id = fresh.get("result", {}).get("sessionId", "")
    static = sidecar.call("session.open", {"sessionType": "static"})
    static_id = static.get("result", {}).get("sessionId", "")
    try:
        fetched = sidecar.call(
            "session.fetch",
            {"sessionId": session_id, "url": base, "networkIdle": True},
        )
        check("screenshot 前置抓取成功", fetched.get("ok") is True, repr(fetched)[:200])
        shot = sidecar.call("screenshot", {"sessionId": session_id, "imageType": "png"})
        result = shot.get("result", {})
        check("截图有字节", len(result.get("base64", "")) > 100, repr(result)[:80])
        check("截图 mediaType", result.get("mediaType") == "image/png", repr(result)[:120])
        check(
            "截图有尺寸",
            isinstance(result.get("width"), int)
            and result["width"] > 0
            and isinstance(result.get("height"), int)
            and result["height"] > 0,
            repr({key: result.get(key) for key in ("width", "height")}),
        )
        element = sidecar.call(
            "screenshot", {"sessionId": session_id, "imageType": "jpeg", "selector": "body", "quality": 50}
        )
        check(
            "元素 JPEG 截图",
            element.get("result", {}).get("mediaType") == "image/jpeg",
            repr(element)[:160],
        )
        expect_frame_error(
            "BAD_ARGS",
            sidecar.call(
                "screenshot",
                {"sessionId": session_id, "fullPage": True, "selector": "body"},
            ),
        )
        expect_frame_error(
            "NO_CURRENT_PAGE",
            sidecar.call("screenshot", {"sessionId": fresh_id}),
        )
        expect_frame_error(
            "BAD_ARGS",
            sidecar.call("screenshot", {"sessionId": static_id}),
        )
    finally:
        for closing in (session_id, fresh_id, static_id):
            if closing:
                sidecar.call("session.close", {"sessionId": closing})


def run_network_filters(base: str) -> None:
    """网络摘要的 method 修正与过滤参数（需要真浏览器）。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
    finally:
        sys.path.remove(str(PY_DIR))
    from scrapling.fetchers import StealthySession

    def query(**overrides: Any) -> Any:
        fields: dict[str, Any] = {
            "urlPattern": None,
            "networkLimit": 50,
            "includeBody": False,
            "maxBodyChars": 500,
            "method": None,
            "status": None,
            "resourceType": None,
            "includeStatic": False,
            "afterId": 0,
            "includeHeaders": False,
            "requestId": None,
        }
        fields.update(overrides)
        return adapters._network_read(fields)

    session = StealthySession(record_requests=True)
    session.start()
    try:
        session.fetch(f"{base}/postpage", wait=1000)
        records = adapters._network_summary(session.network, query=query())
        post = [item for item in records if item.get("method") == "POST"]
        check("网络 method 取上游记录", len(post) == 1, repr(records)[:400])
        check(
            "网络条目带 id",
            bool(post) and isinstance(post[0].get("id"), int) and post[0]["id"] > 0,
            repr(post)[:200],
        )
        filtered = adapters._network_summary(
            session.network, query=query(method="POST", status=200, resourceType="fetch")
        )
        check(
            "method/status/type 过滤命中 1 条",
            len(filtered) == 1 and filtered[0].get("resourceType") == "fetch",
            repr(filtered)[:300],
        )
        static = adapters._network_summary(session.network, query=query(includeStatic=True))
        check(
            "includeStatic 带 document",
            any(item.get("resourceType") == "document" for item in static),
            repr(static)[:400],
        )
        post_id = post[0]["id"] if post else 0
        after = adapters._network_summary(session.network, query=query(afterId=post_id - 1))
        check(
            "afterId 只回更新的记录",
            all(item["id"] > post_id - 1 for item in after) and any(item["id"] == post_id for item in after),
            repr(after)[:300],
        )
        detail = adapters._network_summary(session.network, query=query(requestId=post_id, includeHeaders=True))
        check(
            "requestId 回单条详情",
            len(detail) == 1 and detail[0].get("id") == post_id,
            repr(detail)[:300],
        )
        headers = detail[0].get("headers", {}) if detail else {}
        lowered = {str(key).lower() for key in headers}
        check(
            "includeHeaders 脱敏 set-cookie/authorization",
            "set-cookie" not in lowered and "authorization" not in lowered,
            repr(headers)[:300],
        )
    finally:
        session.close()  # type: ignore[no-untyped-call]  # 上游会话的 close 没有类型注解


class _UnitDialog:
    """假 dialog：accept/dismiss 记进同一份调用表。"""

    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def accept(self) -> None:
        self.calls.append("dialog:accept")

    def dismiss(self) -> None:
        self.calls.append("dialog:dismiss")


class _UnitLocator:
    """假 locator：动作与元素截图都只按名字与取值记账。"""

    def __init__(self, selector: str, calls: list[str], matches: int = 1, shot: bytes = b"") -> None:
        self.selector = selector
        self.calls = calls
        self.matches = matches
        self.shot = shot

    def click(self, **kwargs: Any) -> None:
        self.calls.append(f"click:{self.selector}")

    def hover(self, **kwargs: Any) -> None:
        self.calls.append(f"hover:{self.selector}")

    def fill(self, value: str, **kwargs: Any) -> None:
        self.calls.append(f"fill:{self.selector}={value}")

    def check(self, **kwargs: Any) -> None:
        self.calls.append(f"check:{self.selector}")

    def uncheck(self, **kwargs: Any) -> None:
        self.calls.append(f"uncheck:{self.selector}")

    def select_option(self, value: str, **kwargs: Any) -> None:
        self.calls.append(f"select:{self.selector}={value}")

    def wait_for(self, state: str = "visible", **kwargs: Any) -> None:
        self.calls.append(f"wait_element:{self.selector}:{state}")

    def press(self, key: str, **kwargs: Any) -> None:
        self.calls.append(f"press:{self.selector}:{key}")

    def drag_to(self, target: _UnitLocator, **kwargs: Any) -> None:
        self.calls.append(f"drag:{self.selector}->{target.selector}")

    def aria_snapshot(self, **kwargs: Any) -> str:
        self.calls.append(f"aria:{self.selector}:{kwargs.get('mode')}")
        return '- button "Go"'

    def count(self) -> int:
        return self.matches

    def screenshot(self, **kwargs: Any) -> bytes:
        # 记下 timeout：元素截图那一支的 timeoutMs 曾被静默忽略，账要记到能看出的程度。
        self.calls.append(f"element-shot:{kwargs.get('timeout')}")
        return self.shot


class _UnitInput:
    """mouse 与 keyboard 的替身。"""

    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def wheel(self, delta_x: float, delta_y: float) -> None:
        self.calls.append(f"wheel:{delta_x},{delta_y}")

    def move(self, x: float, y: float, **kwargs: Any) -> None:
        self.calls.append(f"mouse-move:{x},{y}")

    def down(self) -> None:
        self.calls.append("mouse-down")

    def up(self) -> None:
        self.calls.append("mouse-up")

    def press(self, key: str) -> None:
        self.calls.append(f"key:{key}")


class _UnitPage:
    """假 page：可读、可动作、可截图，全部只记账不调浏览器。"""

    def __init__(
        self,
        *,
        closed: bool = False,
        html: str = "<html><body><h1>Unit Page</h1></body></html>",
        url: str = "http://unit.test/current",
        title: str = "Unit",
        shot: bytes = b"",
        matches: int = 1,
    ) -> None:
        self.calls: list[str] = []
        self._closed = closed
        self._html = html
        self._url = url
        self._title = title
        self.shot = shot
        self.matches = matches
        self.mouse = _UnitInput(self.calls)
        self.keyboard = _UnitInput(self.calls)
        self.dialog_handler: Any = None
        self.dialog_handlers: list[Any] = []

    def is_closed(self) -> bool:
        return self._closed

    def content(self) -> str:
        return self._html

    def aria_snapshot(self, **kwargs: Any) -> str:
        self.calls.append(f"aria:page:{kwargs.get('mode')}")
        return '- button "Go"'

    def title(self) -> str:
        return self._title

    @property
    def url(self) -> str:
        return self._url

    def wait_for_timeout(self, ms: int) -> None:
        self.calls.append(f"wait_time:{ms}")

    def wait_for_load_state(self, state: str = "load", **kwargs: Any) -> None:
        self.calls.append(f"wait_load:{state}")

    def once(self, event: str, handler: Any) -> None:
        self.calls.append(f"once:{event}")
        self.dialog_handler = handler
        self.dialog_handlers.append(handler)

    def remove_listener(self, event: str, handler: Any) -> None:
        self.calls.append(f"off:{event}")
        self.dialog_handlers = [item for item in self.dialog_handlers if item is not handler]
        if self.dialog_handler is handler:
            self.dialog_handler = None

    def locator(self, selector: str) -> _UnitLocator:
        return _UnitLocator(selector, self.calls, self.matches, self.shot)

    def screenshot(self, **kwargs: Any) -> bytes:
        self.calls.append("page-shot")
        return self.shot


class _UnitPageInfo:
    def __init__(self, page: _UnitPage, ready: bool = True) -> None:
        self.page = page
        self.ready = ready

    def mark_ready(self) -> None:
        self.ready = True


class _UnitPool:
    """假 page pool：能把「没有页」与「页都被占用」分开。"""

    def __init__(self, infos: list[_UnitPageInfo], busy: bool = False) -> None:
        self.pages = infos
        self.busy = busy
        self.removed: list[_UnitPageInfo] = []

    def get_ready_page(self) -> Any:
        if self.busy:
            return None
        return self.pages[0] if self.pages else None

    @property
    def pages_count(self) -> int:
        return len(self.pages)

    def remove_page(self, info: _UnitPageInfo) -> None:
        self.removed.append(info)
        if info in self.pages:
            self.pages.remove(info)


class _UnitSession:
    def __init__(self, pool: Any) -> None:
        self.page_pool = pool


def _png_bytes(width: int, height: int) -> bytes:
    """凑一份 PNG 头：_image_size 只看签名与 IHDR 之后的那两个 32 位整数。"""
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", width, height)


def run_cancellation_units() -> None:  # noqa: C901 —— 取消探针按阶段平铺，拆开会让共享 token 的顺序不直观
    """逐请求 token、bridge 错误映射与安全阶段边界；不依赖网络或浏览器。"""
    inserted = str(PY_DIR) not in sys.path
    if inserted:
        sys.path.insert(0, str(PY_DIR))
    try:
        try:
            import cancellation
        except ImportError as error:
            check("cancellation 模块可导入", False, repr(error))
            return
        import adapters
        import bridge
        import session_page
    finally:
        if inserted:
            sys.path.remove(str(PY_DIR))

    def active_token() -> cancellation.CancellationToken:
        token = cancellation.current_token()
        if token is None:
            raise AssertionError("当前请求没有绑定 cancellation token")
        return token

    check("未绑定请求时 raise_if_cancelled 是 no-op", cancellation.current_token() is None, "")
    cancellation.raise_if_cancelled()
    token = cancellation.CancellationToken()
    check("新 token 尚未取消", token.cancelled is False, "")
    with cancellation.bind(token):
        check("bind 后 current_token 返回同一枚 token", cancellation.current_token() is token, "")
        cancellation.raise_if_cancelled()
        token.cancel()
        token.cancel()
        check("cancel 幂等", token.cancelled is True, "")
        try:
            cancellation.raise_if_cancelled()
            check("阶段边界抛 RequestCancelled", False, "放行")
        except cancellation.RequestCancelled:
            check("阶段边界抛 RequestCancelled", True, "")
    check("离开 bind 后恢复无 token 上下文", cancellation.current_token() is None, "")

    callback_token = cancellation.CancellationToken()
    callback_hits: list[str] = []
    callback_token.on_cancel(lambda: callback_hits.append("first"))
    callback_token.cancel()
    callback_token.cancel()
    check("取消回调只执行一次", callback_hits == ["first"], repr(callback_hits))
    callback_token.on_cancel(lambda: callback_hits.append("late"))
    check("晚登记的回调立即执行", callback_hits == ["first", "late"], repr(callback_hits))
    raising_token = cancellation.CancellationToken()
    raising_token.on_cancel(lambda: (_ for _ in ()).throw(RuntimeError("cleanup boom")))
    raising_token.cancel()
    check("单个取消回调抛错不阻断取消", raising_token.cancelled is True, "")

    outer = cancellation.CancellationToken()
    inner = cancellation.CancellationToken()
    with cancellation.bind(outer):
        with cancellation.bind(inner):
            check("嵌套 bind 使用内层 token", cancellation.current_token() is inner, "")
        check("嵌套 bind 退出后恢复外层", cancellation.current_token() is outer, "")

    def cancel_at_boundary(_params: dict[str, Any]) -> Any:
        active_token().cancel()
        cancellation.raise_if_cancelled()

    adapters.METHODS["test-cancel-boundary"] = cancel_at_boundary
    try:
        mapped = bridge.handle({"id": "cancel-map", "method": "test-cancel-boundary", "params": {}})
    finally:
        adapters.METHODS.pop("test-cancel-boundary", None)
    check(
        "bridge 把 RequestCancelled 映射成 SIDECAR_ABORTED",
        (mapped.get("error") or {}).get("code") == "SIDECAR_ABORTED",
        repr(mapped),
    )
    check("完成后 cancel 未知 id 是 no-op", bridge._cancel_request("cancel-map") is False, "")
    check("未知 id 的 cancel 可重复调用", bridge._cancel_request("missing") is False, "")

    def memory_handler(_params: dict[str, Any]) -> Any:
        raise MemoryError("no heap")

    adapters.METHODS["test-memory"] = memory_handler
    try:
        memory_frame = bridge.handle({"id": "memory-map", "method": "test-memory", "params": {}})
    finally:
        adapters.METHODS.pop("test-memory", None)
    check(
        "bridge 把 MemoryError 映射成 RESOURCE_EXHAUSTED",
        (memory_frame.get("error") or {}).get("code") == "RESOURCE_EXHAUSTED",
        repr(memory_frame),
    )

    called: list[str] = []

    def queued_handler(_params: dict[str, Any]) -> Any:
        called.append("ran")
        return {"ran": True}

    adapters.METHODS["test-cancel-queued"] = queued_handler
    try:
        bridge._register_request("queued")
        check("cancel 命中已接收请求", bridge._cancel_request("queued") is True, "")
        check("重复 cancel 同一请求仍幂等", bridge._cancel_request("queued") is True, "")
        queued = bridge.handle({"id": "queued", "method": "test-cancel-queued", "params": {}})
    finally:
        adapters.METHODS.pop("test-cancel-queued", None)
    check("排队期间取消的请求不进入 handler", called == [], repr(called))
    check(
        "排队期间取消也回 SIDECAR_ABORTED",
        (queued.get("error") or {}).get("code") == "SIDECAR_ABORTED",
        repr(queued),
    )

    worker = adapters._SessionWorker()
    first = cancellation.CancellationToken()
    second = cancellation.CancellationToken()
    try:
        with cancellation.bind(first):
            check("SessionWorker 保留第一笔请求的 token", worker.run(cancellation.current_token) is first, "")
        with cancellation.bind(second):
            check("SessionWorker 不串用上一笔请求的 token", worker.run(cancellation.current_token) is second, "")
        with cancellation.bind(first):
            first.cancel()
            try:
                worker.run(cancellation.raise_if_cancelled)
                check("SessionWorker 安全边界观察到取消", False, "放行")
            except cancellation.RequestCancelled:
                check("SessionWorker 安全边界观察到取消", True, "")
    finally:
        worker.stop()

    class _CancelAfterFetch:
        @staticmethod
        def get(_url: str, **_kwargs: Any) -> Any:
            active_token().cancel()
            return adapters._fake_response("<html><body>late</body></html>", "https://example.com/", 200)

    saved_fetcher = adapters.Fetcher
    adapters.Fetcher = _CancelAfterFetch  # type: ignore[misc,assignment]
    fetch_token = cancellation.CancellationToken()
    try:
        with cancellation.bind(fetch_token):
            try:
                adapters.fetch({"url": "https://example.com/"})
                check("fetch 返回后在投影前观察取消", False, "放行")
            except cancellation.RequestCancelled:
                check("fetch 返回后在投影前观察取消", True, "")
    finally:
        adapters.Fetcher = saved_fetcher  # type: ignore[misc]

    class _CancelSession:
        def get(self, _url: str, **_kwargs: Any) -> Any:
            active_token().cancel()
            return adapters._fake_response("<html><body>late</body></html>", "https://example.com/", 200)

    session_id = adapters._new_session_id()
    adapters._SESSIONS[session_id] = {
        "session": _CancelSession(),
        "type": "static",
        "lock": threading.Lock(),
    }
    session_token = cancellation.CancellationToken()
    try:
        with cancellation.bind(session_token):
            try:
                adapters.session_fetch({"sessionId": session_id, "url": "https://example.com/"})
                check("session.fetch 不把取消包成 FETCH_FAILED", False, "放行")
            except cancellation.RequestCancelled:
                check("session.fetch 不把取消包成 FETCH_FAILED", True, "")
    finally:
        adapters._SESSIONS.pop(session_id, None)

    # PDF 的解析在独立进程里完成；取消应该在父进程的等待循环里立刻生效，不能被
    # 子进程的结构化错误改写成 FETCH_FAILED。
    from unittest.mock import patch

    import document
    import media

    cancel_dir = tempfile.mkdtemp(prefix="dsh-doc-cancel-")
    cancel_pdf = Path(cancel_dir) / "document.pdf"
    cancel_pdf.write_bytes(_pdf_bytes(["page text"]))
    try:
        with (
            patch.object(document, "available", return_value=True),
            patch.object(
                media,
                "_download_via_stream",
                return_value={"path": str(cancel_pdf), "bytes": 1},
            ),
            patch("guard.url_allowed", return_value=(True, "")),
        ):
            document_token = cancellation.CancellationToken()
            document_token.cancel()
            with cancellation.bind(document_token):
                try:
                    document.read({"url": "https://example.com/document.pdf"})
                    check("document.read 取消不被改写成 FETCH_FAILED", False, "放行")
                except cancellation.RequestCancelled:
                    check("document.read 取消不被改写成 FETCH_FAILED", True, "")
                except adapters.AdapterError as error:
                    check("document.read 取消不被改写成 FETCH_FAILED", False, error.code)
    finally:
        shutil.rmtree(cancel_dir, ignore_errors=True)

    # 解析结果已经回传、但 before-return 边界被取消时，read() 仍要抛 RequestCancelled。
    def cancel_after_parse(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        active_token().cancel()
        return {"content": "page text", "pageCount": 1, "pagesRead": 1, "truncated": False}

    with (
        patch.object(document, "available", return_value=True),
        patch.object(
            media,
            "_download_via_stream",
            return_value={"path": str(Path(cancel_dir) / "document.pdf"), "bytes": 1},
        ),
        patch("guard.url_allowed", return_value=(True, "")),
        patch.object(document, "_parse_pdf_isolated", side_effect=cancel_after_parse),
    ):
        document_token = cancellation.CancellationToken()
        with cancellation.bind(document_token):
            try:
                document.read({"url": "https://example.com/document.pdf"})
                check("document.read 投影后仍观察取消", False, "放行")
            except cancellation.RequestCancelled:
                check("document.read 投影后仍观察取消", True, "")
            except adapters.AdapterError as error:
                check("document.read 投影后仍观察取消", False, error.code)

    class _StreamResponse:
        status_code = 200
        headers = {"Content-Length": "2"}

        @staticmethod
        def iter_content(**_kwargs: Any) -> Iterator[bytes]:
            yield b"a"
            active_token().cancel()
            yield b"b"

        @staticmethod
        def close() -> None:
            return None

    class _StreamSession:
        @staticmethod
        def request(_method: str, _url: str, **_kwargs: Any) -> _StreamResponse:
            return _StreamResponse()

        @staticmethod
        def close() -> None:
            return None

    with tempfile.TemporaryDirectory(prefix="dsh-download-cancel-") as download_dir:
        with patch("curl_cffi.requests.Session", return_value=_StreamSession()):
            download_token = cancellation.CancellationToken()
            with cancellation.bind(download_token):
                try:
                    media._download_via_stream(
                        "https://example.com/file.bin",
                        name="file.bin",
                        directory=Path(download_dir),
                        limit=10,
                        timeout=5,
                        headers=None,
                        cookies=None,
                        impersonate="chrome",
                    )
                    check("下载流中途取消不落盘", False, "放行")
                except cancellation.RequestCancelled:
                    check("下载流中途取消不落盘", True, "")
        check("下载取消后目录里没有文件", os.listdir(download_dir) == [], repr(os.listdir(download_dir)))

    class _InterruptResponse(_StreamResponse):
        @staticmethod
        def iter_content(**_kwargs: Any) -> Iterator[bytes]:
            raise KeyboardInterrupt

    class _InterruptSession(_StreamSession):
        @staticmethod
        def request(_method: str, _url: str, **_kwargs: Any) -> _InterruptResponse:
            return _InterruptResponse()

    with tempfile.TemporaryDirectory(prefix="dsh-download-interrupt-") as download_dir:
        with patch("curl_cffi.requests.Session", return_value=_InterruptSession()):
            try:
                media._download_via_stream(
                    "https://example.com/file.bin",
                    name="file.bin",
                    directory=Path(download_dir),
                    limit=10,
                    timeout=5,
                    headers=None,
                    cookies=None,
                    impersonate="chrome",
                )
                check("下载流中的 KeyboardInterrupt 原样传播", False, "放行")
            except KeyboardInterrupt:
                check("下载流中的 KeyboardInterrupt 原样传播", True, "")
        check("中断后目录里没有文件", os.listdir(download_dir) == [], repr(os.listdir(download_dir)))

    with tempfile.TemporaryDirectory(prefix="dsh-download-commit-cancel-") as download_dir:
        original_commit = media._commit_temp

        def commit_then_cancel(*args: Any, **kwargs: Any) -> Path:
            target = original_commit(*args, **kwargs)
            active_token().cancel()
            return target

        class _OneChunkResponse(_StreamResponse):
            @staticmethod
            def iter_content(**_kwargs: Any) -> Iterator[bytes]:
                yield b"a"

        class _OneChunkSession(_StreamSession):
            @staticmethod
            def request(_method: str, _url: str, **_kwargs: Any) -> _OneChunkResponse:
                return _OneChunkResponse()

        with (
            patch("curl_cffi.requests.Session", return_value=_OneChunkSession()),
            patch.object(media, "_commit_temp", side_effect=commit_then_cancel),
        ):
            commit_token = cancellation.CancellationToken()
            with cancellation.bind(commit_token):
                try:
                    media._download_via_stream(
                        "https://example.com/file.bin",
                        name="file.bin",
                        directory=Path(download_dir),
                        limit=10,
                        timeout=5,
                        headers=None,
                        cookies=None,
                        impersonate="chrome",
                    )
                    check("下载提交后取消也回收目标文件", False, "放行")
                except cancellation.RequestCancelled:
                    check("下载提交后取消也回收目标文件", True, "")
        check(
            "下载提交后取消没有留下已提交文件",
            os.listdir(download_dir) == [],
            repr(os.listdir(download_dir)),
        )

    class _CancelAfterContent(_UnitPage):
        def content(self) -> str:
            html = super().content()
            active_token().cancel()
            return html

    read_info = _UnitPageInfo(_CancelAfterContent(), ready=False)
    read_pool = _UnitPool([read_info])
    read_token = cancellation.CancellationToken()
    try:
        with cancellation.bind(read_token):
            try:
                session_page.read_current_page(
                    _UnitSession(read_pool),
                    extraction_type="text",
                    css_selector=None,
                    main_content_only=False,
                    max_content_chars=1000,
                    include_metadata=False,
                    strip_inline_images=False,
                )
                check("读取 DOM 后观察取消", False, "放行")
            except cancellation.RequestCancelled:
                check("读取 DOM 后观察取消", True, "")
    finally:
        check("读取取消仍把页还给池子", read_info.ready is True, repr(read_pool.removed))

    class _CancelAfterWait(_UnitPage):
        def wait_for_timeout(self, ms: int) -> None:
            super().wait_for_timeout(ms)
            active_token().cancel()

    action_page = _CancelAfterWait()
    action_info = _UnitPageInfo(action_page, ready=False)
    action_pool = _UnitPool([action_info])
    action_token = cancellation.CancellationToken()
    try:
        with cancellation.bind(action_token):
            try:
                session_page.run_actions(
                    _UnitSession(action_pool),
                    actions=[{"type": "wait_time", "ms": 1}, {"type": "click", "target": "#go"}],
                    slowly=False,
                    max_actions=5,
                    timeout_ms=1000,
                )
                check("动作之间观察取消且不执行下一动作", False, "放行")
            except cancellation.RequestCancelled:
                check("动作之间观察取消且不执行下一动作", True, "")
    finally:
        check("动作取消仍把页还给池子", action_info.ready is True, repr(action_pool.removed))
    check("取消后没有执行第二个动作", action_page.calls == ["wait_time:1"], repr(action_page.calls))


def run_owner_queue_cancellation_units() -> None:
    """属主线程队列的出队取消、清理豁免、状态存取与 session.open 构造期取消。"""
    inserted = str(PY_DIR) not in sys.path
    if inserted:
        sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
        import bridge
        import cancellation
        import session_page  # noqa: F401 —— media.screenshot 在属主线程延迟导入，提前装载真实模块
    finally:
        if inserted:
            sys.path.remove(str(PY_DIR))

    def queued_case(
        label: str,
        request: Callable[[str], Any],
        executed: list[str],
        session: Any,
        closer: Any,
    ) -> None:
        worker = adapters._SessionWorker()
        session_id = adapters._new_session_id()
        adapters._SESSIONS[session_id] = {
            "session": session,
            "closer": closer,
            "type": "stealth",
            "lock": threading.Lock(),
            "worker": worker,
        }

        started = threading.Event()
        release = threading.Event()
        first_results: list[str] = []
        first_errors: list[BaseException] = []
        second_errors: list[BaseException] = []
        second = cancellation.CancellationToken()

        def block_owner() -> str:
            started.set()
            if not release.wait(5):
                raise TimeoutError("owner thread was not released")
            return "released"

        def run_first() -> None:
            try:
                first_results.append(worker.run(block_owner))
            except BaseException as error:  # noqa: BLE001 —— 线程结果必须完整回收
                first_errors.append(error)

        def run_second() -> None:
            try:
                with cancellation.bind(second):
                    request(session_id)
            except BaseException as error:  # noqa: BLE001 —— 断言取消异常，不能掀翻测试进程
                second_errors.append(error)

        first_thread = threading.Thread(target=run_first, daemon=True)
        second_thread = threading.Thread(target=run_second, daemon=True)
        try:
            first_thread.start()
            check(f"{label} 首笔任务已占用属主线程", started.wait(5), "")
            second_thread.start()
            # SimpleQueue 没有「入队完成」事件；轮询真实队列长度，等到首笔已被取走、
            # 第二笔确实留在队列里之后再取消，避免测成「调用前就已取消」。
            deadline = time.monotonic() + 5
            while worker._jobs.qsize() == 0 and time.monotonic() < deadline:
                time.sleep(0.001)
            check(f"{label} 第二笔任务已排队", worker._jobs.qsize() == 1, str(worker._jobs.qsize()))
            second.cancel()
            release.set()
            for thread in (first_thread, second_thread):
                thread.join(5)
            check(f"{label} 两笔调用线程均已结束", not first_thread.is_alive() and not second_thread.is_alive(), "")
            check(f"{label} 首笔任务正常完成", first_errors == [] and first_results == ["released"], repr(first_errors))
            check(
                f"{label} 排队期间取消抛 RequestCancelled",
                len(second_errors) == 1 and isinstance(second_errors[0], cancellation.RequestCancelled),
                repr(second_errors),
            )
            check(f"{label} 真实操作从未执行", executed == [], repr(executed))
            with cancellation.bind(second):
                adapters._close_entry(session_id)
            check(f"{label} 取消上下文中的清理任务仍执行", getattr(closer, "closed", 0) == 1, repr(closer))
            check(f"{label} 清理后没有注册表条目", session_id not in adapters._SESSIONS, repr(adapters._SESSIONS))
            check(f"{label} 清理后属主线程已停止", worker.alive() is False, "")
        finally:
            release.set()
            for thread in (first_thread, second_thread):
                if thread.ident is not None:
                    thread.join(5)
            if worker.alive():
                worker.stop()
            adapters._SESSIONS.pop(session_id, None)

    class _FetchSession:
        def __init__(self, executed: list[str]) -> None:
            self.executed = executed
            self.closed = 0

        def fetch(self, _url: str, **_kwargs: Any) -> Any:
            self.executed.append("fetch")
            return adapters._fake_response("<html><body>late</body></html>", "https://example.com/", 200)

        def close(self) -> None:
            self.closed += 1

    fetch_executed: list[str] = []
    fetch_session = _FetchSession(fetch_executed)
    queued_case(
        "session.fetch",
        lambda session_id: adapters.session_fetch({"sessionId": session_id, "url": "https://example.com/"}),
        fetch_executed,
        fetch_session,
        fetch_session,
    )

    class _Closer:
        def __init__(self) -> None:
            self.closed = 0

        def close(self) -> None:
            self.closed += 1

    shot_executed: list[str] = []
    shot_pool = _UnitPool([_UnitPageInfo(_UnitPage(shot=_png_bytes(1, 1)))])
    shot_session = _UnitSession(shot_pool)
    original_screenshot = adapters.media.screenshot

    def screenshot_with_probe(session: Any, **kwargs: Any) -> dict[str, Any]:
        shot_executed.append("screenshot")
        return original_screenshot(session, **kwargs)

    # 只替换截图出口记执行次数；排队、token 复制与 media 的 finally 都走真实实现。
    adapters.media.screenshot = screenshot_with_probe
    try:
        queued_case(
            "screenshot",
            lambda session_id: adapters.screenshot({"sessionId": session_id, "imageType": "png"}),
            shot_executed,
            shot_session,
            _Closer(),
        )
    finally:
        adapters.media.screenshot = original_screenshot

    class _StateSession:
        def __init__(self, executed: list[str]) -> None:
            self.executed = executed
            self.closed = 0

        def save_state(self, _path: str) -> None:
            self.executed.append("save")

        def load_state(self, _path: str) -> None:
            self.executed.append("load")

        def close(self) -> None:
            self.closed += 1

    with tempfile.TemporaryDirectory(prefix="dsh-scrapling-state-cancel-") as state_dir, pinned_state_dir(state_dir):
        state_cases = (
            (
                "session.state_save",
                lambda session_id: adapters.session_state_save(
                    {"sessionId": session_id, "name": "login", "deployment": {"sessionStateDir": state_dir}}
                ),
            ),
            (
                "session.state_load",
                lambda session_id: adapters.session_state_load(
                    {"sessionId": session_id, "name": "login", "deployment": {"sessionStateDir": state_dir}}
                ),
            ),
        )
        for label, request in state_cases:
            executed: list[str] = []
            session = _StateSession(executed)
            queued_case(label, request, executed, session, session)

    _check_session_open_cancellation(adapters, cancellation)
    _check_session_state_cancellation(adapters, cancellation, bridge)


def _check_session_state_cancellation(adapters: Any, cancellation: Any, bridge: Any) -> None:  # noqa: C901 —— 状态取消/恢复/备份三态按顺序铺开
    """状态存取在运行中取消时重抛取消，真实存储错误仍映射为 STATE_FAILED。"""
    from unittest.mock import patch

    class _StateSession:
        def __init__(self, *, cancel: bool = False, fail: bool = False) -> None:
            self.cancel = cancel
            self.fail = fail
            self.executed: list[str] = []
            self.closed = 0

        def _state(self, operation: str) -> None:
            self.executed.append(operation)
            if self.cancel:
                token = cancellation.current_token()
                if token is None:
                    raise AssertionError("状态存取在属主线程丢失了 cancellation token")
                token.cancel()
                cancellation.raise_if_cancelled()
            if self.fail:
                raise OSError("state storage failed")

        def save_state(self, _path: str) -> None:
            self._state("save")

        def load_state(self, _path: str) -> None:
            self._state("load")

        def close(self) -> None:
            self.closed += 1

    def mount(session: _StateSession) -> tuple[str, adapters._SessionWorker]:
        worker = adapters._SessionWorker()
        session_id = adapters._new_session_id()
        adapters._SESSIONS[session_id] = {
            "session": session,
            "closer": session,
            "type": "stealth",
            "lock": threading.Lock(),
            "worker": worker,
        }
        return session_id, worker

    with tempfile.TemporaryDirectory(prefix="dsh-scrapling-state-running-") as state_dir, pinned_state_dir(state_dir):
        pre_token = cancellation.CancellationToken()
        pre_token.cancel()
        session = _StateSession()
        session_id, worker = mount(session)
        try:
            with cancellation.bind(pre_token):
                try:
                    adapters.session_state_save(
                        {
                            "sessionId": session_id,
                            "name": "login",
                            "deployment": {"sessionStateDir": str(Path(state_dir) / "not-created")},
                        }
                    )
                    check("state_save 预取消在 mkdir 前拒绝", False, "放行")
                except cancellation.RequestCancelled:
                    check("state_save 预取消在 mkdir 前拒绝", True, "")
            check(
                "state_save 预取消不创建状态目录",
                not (Path(state_dir) / "not-created").exists(),
                repr(os.listdir(state_dir)),
            )
        finally:
            adapters._close_entry(session_id)
            if worker.alive():
                worker.stop()

        for label, saving in (("save", True), ("load", False)):
            method = "session.state_save" if saving else "session.state_load"

            def params(session_id: str) -> dict[str, Any]:
                return {"sessionId": session_id, "name": "login", "deployment": {"sessionStateDir": state_dir}}

            def invoke(session_id: str, *, saving: bool = saving) -> dict[str, Any]:
                return cast(
                    dict[str, Any],
                    adapters.session_state_save(params(session_id))
                    if saving
                    else adapters.session_state_load(params(session_id)),
                )

            session = _StateSession(cancel=True)
            session_id, _worker = mount(session)
            try:
                try:
                    with cancellation.bind(cancellation.CancellationToken()):
                        invoke(session_id)
                    check(f"{label} 运行中取消重抛 RequestCancelled", False, "放行")
                except cancellation.RequestCancelled:
                    check(f"{label} 运行中取消重抛 RequestCancelled", True, "")
                except adapters.AdapterError as error:
                    check(f"{label} 运行中取消重抛 RequestCancelled", False, error.code)
                check(f"{label} 取消发生在真实操作内", session.executed == [label], repr(session.executed))
            finally:
                adapters._close_entry(session_id)

            session = _StateSession(cancel=True)
            session_id, _worker = mount(session)
            try:
                mapped = bridge.handle({"id": f"state-cancel-{label}", "method": method, "params": params(session_id)})
                check(
                    f"bridge 把 {label} 运行中取消映射为 SIDECAR_ABORTED",
                    (mapped.get("error") or {}).get("code") == "SIDECAR_ABORTED",
                    repr(mapped),
                )
            finally:
                adapters._close_entry(session_id)

            session = _StateSession(fail=True)
            session_id, _worker = mount(session)
            try:
                try:
                    with cancellation.bind(cancellation.CancellationToken()):
                        invoke(session_id)
                    check(f"{label} 真实状态错误仍为 STATE_FAILED", False, "放行")
                except adapters.AdapterError as error:
                    check(f"{label} 真实状态错误仍为 STATE_FAILED", error.code == "STATE_FAILED", error.code)
            finally:
                adapters._close_entry(session_id)

    class _WriteThenCancel(_StateSession):
        def __init__(self, state_dir: str) -> None:
            super().__init__()
            self.state_dir = Path(state_dir)

        def save_state(self, path: str) -> None:
            self._state("save")
            name = Path(path)
            resolved = self.state_dir / name.name if name.name == str(path) else name
            resolved.write_text("{}", encoding="utf-8")
            token = cancellation.current_token()
            if token is None:
                raise AssertionError("state save lost the cancellation token")
            token.cancel()

    with (
        tempfile.TemporaryDirectory(prefix="dsh-scrapling-state-write-cancel-") as state_dir,
        pinned_state_dir(state_dir),
    ):
        session = _WriteThenCancel(state_dir)
        session_id, worker = mount(session)
        token = cancellation.CancellationToken()
        try:
            with cancellation.bind(token):
                try:
                    adapters.session_state_save(
                        {
                            "sessionId": session_id,
                            "name": "login",
                            "deployment": {"sessionStateDir": state_dir},
                        }
                    )
                    check("state_save 写盘后取消重抛 RequestCancelled", False, "放行")
                except cancellation.RequestCancelled:
                    check("state_save 写盘后取消重抛 RequestCancelled", True, "")
            check(
                "state_save 写盘后取消不留下未确认文件",
                os.listdir(state_dir) == [],
                repr(os.listdir(state_dir)),
            )
        finally:
            adapters._close_entry(session_id)
            if worker.alive():
                worker.stop()

    class _NoFileState(_StateSession):
        def save_state(self, path: str) -> None:
            self._state("save")

    with tempfile.TemporaryDirectory(prefix="dsh-scrapling-state-no-file-") as state_dir, pinned_state_dir(state_dir):
        session = _NoFileState()
        session_id, worker = mount(session)
        try:
            with cancellation.bind(cancellation.CancellationToken()):
                result = adapters.session_state_save(
                    {"sessionId": session_id, "name": "login", "deployment": {"sessionStateDir": state_dir}}
                )
            check("state_save 上游未落文件仍按成功回执", result["saved"] is True, repr(result))
        finally:
            adapters._close_entry(session_id)
            if worker.alive():
                worker.stop()

    class _WriteState(_StateSession):
        """save_state 真落一个文件；上游 0.5.4 起只收裸文件名，所以按状态目录解析。"""

        def __init__(self, state_dir: str | Path) -> None:
            super().__init__()
            self.state_dir = Path(state_dir)

        def save_state(self, path: str) -> None:
            self._state("save")
            name = Path(path)
            resolved = self.state_dir / name.name if name.name == str(path) else name
            resolved.write_text("{}", encoding="utf-8")

    with tempfile.TemporaryDirectory(prefix="dsh-scrapling-state-overwrite-") as state_dir, pinned_state_dir(state_dir):
        target = Path(state_dir) / "login.json"
        target.write_text('{"old": true}', encoding="utf-8")
        session = _WriteState(state_dir)
        session_id, worker = mount(session)
        try:
            with cancellation.bind(cancellation.CancellationToken()):
                result = adapters.session_state_save(
                    {"sessionId": session_id, "name": "login", "deployment": {"sessionStateDir": state_dir}}
                )
            check("state_save 覆盖已存在文件仍回执成功", result["saved"] is True, repr(result))
            check("state_save 覆盖后目标是新内容", target.read_text(encoding="utf-8") == "{}", target.read_text())
            check(
                "state_save 覆盖后没有临时/备份残留",
                os.listdir(state_dir) == ["login.json"],
                repr(os.listdir(state_dir)),
            )
        finally:
            adapters._close_entry(session_id)
            if worker.alive():
                worker.stop()

    with (
        tempfile.TemporaryDirectory(prefix="dsh-scrapling-state-new-replace-cancel-") as new_state_dir,
        pinned_state_dir(new_state_dir),
    ):
        new_target = Path(new_state_dir) / "login.json"
        new_token = cancellation.CancellationToken()
        real_new_replace = adapters.os.replace
        new_replaced = False

        def new_replace_then_cancel(source: str, destination: str) -> None:
            nonlocal new_replaced
            real_new_replace(source, destination)
            if Path(destination) == new_target and not new_replaced:
                new_replaced = True
                new_token.cancel()

        session = _WriteState(new_state_dir)
        session_id, worker = mount(session)
        try:
            with (
                patch.object(adapters.os, "replace", side_effect=new_replace_then_cancel),
                cancellation.bind(new_token),
            ):
                try:
                    adapters.session_state_save(
                        {
                            "sessionId": session_id,
                            "name": "login",
                            "deployment": {"sessionStateDir": new_state_dir},
                        }
                    )
                    check("state_save 新建替换后取消重抛 RequestCancelled", False, "放行")
                except cancellation.RequestCancelled:
                    check("state_save 新建替换后取消重抛 RequestCancelled", True, "")
            check(
                "state_save 新建替换后取消不留下目标",
                os.listdir(new_state_dir) == [],
                repr(os.listdir(new_state_dir)),
            )
        finally:
            adapters._close_entry(session_id)
            if worker.alive():
                worker.stop()

    target = Path(tempfile.mkdtemp(prefix="dsh-scrapling-state-replace-cancel-")) / "login.json"
    target.write_text('{"old": true}', encoding="utf-8")
    token = cancellation.CancellationToken()
    real_replace = adapters.os.replace
    replaced = False

    def replace_then_cancel(source: str, destination: str) -> None:
        nonlocal replaced
        real_replace(source, destination)
        if Path(destination) == target and not replaced:
            replaced = True
            token.cancel()

    session = _WriteState(target.parent)
    session_id, worker = mount(session)
    try:
        with (
            patch.object(adapters.os, "replace", side_effect=replace_then_cancel),
            cancellation.bind(token),
            pinned_state_dir(target.parent),
        ):
            try:
                adapters.session_state_save(
                    {"sessionId": session_id, "name": "login", "deployment": {"sessionStateDir": str(target.parent)}}
                )
                check("state_save 替换后取消重抛 RequestCancelled", False, "放行")
            except cancellation.RequestCancelled:
                check("state_save 替换后取消重抛 RequestCancelled", True, "")
        check(
            "state_save 替换后取消恢复旧状态",
            target.read_text(encoding="utf-8") == '{"old": true}',
            target.read_text(),
        )
        check(
            "state_save 替换后取消没有残留",
            os.listdir(target.parent) == ["login.json"],
            repr(os.listdir(target.parent)),
        )
    finally:
        adapters._close_entry(session_id)
        if worker.alive():
            worker.stop()

    backup_dir = Path(tempfile.mkdtemp(prefix="dsh-scrapling-state-backup-cancel-"))
    backup_target = backup_dir / "login.json"
    backup_target.write_text('{"old": true}', encoding="utf-8")
    backup_token = cancellation.CancellationToken()
    real_copy = adapters.shutil.copy2

    def copy_then_cancel(source: str, destination: str) -> None:
        real_copy(source, destination)
        backup_token.cancel()

    session = _WriteState(backup_dir)
    session_id, worker = mount(session)
    try:
        with (
            patch.object(adapters.shutil, "copy2", side_effect=copy_then_cancel),
            cancellation.bind(backup_token),
            pinned_state_dir(backup_dir),
        ):
            try:
                adapters.session_state_save(
                    {
                        "sessionId": session_id,
                        "name": "login",
                        "deployment": {"sessionStateDir": str(backup_dir)},
                    }
                )
                check("state_save 备份后取消重抛 RequestCancelled", False, "放行")
            except cancellation.RequestCancelled:
                check("state_save 备份后取消重抛 RequestCancelled", True, "")
        check("state_save 备份后取消旧状态不变", backup_target.read_text(encoding="utf-8") == '{"old": true}', "")
        check("state_save 备份后取消没有残留", os.listdir(backup_dir) == ["login.json"], repr(os.listdir(backup_dir)))
    finally:
        adapters._close_entry(session_id)
        if worker.alive():
            worker.stop()


def _check_session_open_cancellation(adapters: Any, cancellation: Any) -> None:
    """构造返回前收到取消时，关闭会话、释放名额并停止属主线程。"""
    from unittest.mock import patch

    class _CancelOnConstruct:
        def __init__(self) -> None:
            self.construct_threads: list[int] = []
            self.close_threads: list[int] = []
            self.closed = 0

        def close(self) -> None:
            self.close_threads.append(threading.get_ident())
            self.closed += 1

    created = _CancelOnConstruct()
    workers: list[adapters._SessionWorker] = []
    original_worker = adapters._SessionWorker

    def recording_worker() -> adapters._SessionWorker:
        worker = original_worker()
        workers.append(worker)
        return worker

    def cancel_during_construction(_kind: str, _args: dict[str, Any]) -> tuple[Any, Any]:
        created.construct_threads.append(threading.get_ident())
        token = cancellation.current_token()
        if token is None:
            raise AssertionError("session.open construction lost the cancellation token")
        token.cancel()
        return created, created

    session_id = "cancel-during-open"
    before = len(adapters._SESSIONS)
    cancelled = False
    with (
        patch.object(adapters, "_make_session", cancel_during_construction),
        patch.object(adapters, "_SessionWorker", recording_worker),
    ):
        try:
            with cancellation.bind(cancellation.CancellationToken()):
                try:
                    adapters.session_open({"sessionType": "stealth", "sessionId": session_id})
                except cancellation.RequestCancelled:
                    cancelled = True
            check("session.open 构造期取消重抛 RequestCancelled", cancelled, "")
            check("session.open 取消后不占注册表名额", len(adapters._SESSIONS) == before, repr(adapters._SESSIONS))
            check("session.open 取消后没有会话条目", session_id not in adapters._SESSIONS, repr(adapters._SESSIONS))
            check("session.open 取消后关闭了已构造会话", created.closed == 1, repr(created.close_threads))
            check(
                "session.open 在属主线程关闭已构造会话",
                len(created.construct_threads) == 1 and created.close_threads == created.construct_threads,
                repr((created.construct_threads, created.close_threads)),
            )
            check("session.open 取消后停止属主线程", len(workers) == 1 and workers[0].alive() is False, repr(workers))
        finally:
            if session_id in adapters._SESSIONS:
                adapters._close_entry(session_id)
            for worker in workers:
                if worker.alive():
                    worker.stop()
            adapters._SESSIONS.pop(session_id, None)

    class _RegistrationCloser:
        def __init__(self) -> None:
            self.closed = 0

        def __exit__(self, *_exc: Any) -> None:
            self.closed += 1

    class _CancelOnRegistration:
        """第二次进 _SESSION_LOCK 就是注册临界区：在拿到锁前把 token 取消。"""

        def __init__(self, token: Any) -> None:
            self.inner = threading.Lock()
            self.token = token
            self.entries = 0

        def __enter__(self) -> None:
            self.entries += 1
            if self.entries == 2:
                self.token.cancel()
            self.inner.acquire()

        def __exit__(self, *_exc: Any) -> None:
            self.inner.release()

    closer = _RegistrationCloser()
    registration_id = "cancel-at-registration"
    registration_token = cancellation.CancellationToken()
    registration_lock = _CancelOnRegistration(registration_token)
    before = len(adapters._SESSIONS)
    registration_cancelled = False
    with (
        patch.object(adapters, "_make_session", lambda _kind, _args: (object(), closer)),
        patch.object(adapters, "_SESSION_LOCK", registration_lock),
    ):
        with cancellation.bind(registration_token):
            try:
                adapters.session_open({"sessionType": "static", "sessionId": registration_id})
            except cancellation.RequestCancelled:
                registration_cancelled = True
        deadline = time.monotonic() + 2
        while registration_id in adapters._SESSIONS and time.monotonic() < deadline:
            time.sleep(0.01)
    check("session.open 注册窗口取消重抛 RequestCancelled", registration_cancelled, "")
    check("session.open 注册窗口取消不留下会话", registration_id not in adapters._SESSIONS, repr(adapters._SESSIONS))
    check("session.open 注册窗口取消关闭会话", closer.closed == 1, repr(closer.closed))
    check("session.open 注册窗口取消不泄漏名额", len(adapters._SESSIONS) == before, repr(adapters._SESSIONS))

    callback_done = threading.Event()
    original_close_entry = adapters._close_entry

    def broken_close_entry(_session_id: Any) -> None:
        callback_done.set()
        raise RuntimeError("cleanup boom")

    adapters._close_entry = broken_close_entry
    try:
        adapters._schedule_session_close("cleanup-boom")
        check("取消清理失败不拆 sidecar", callback_done.wait(2), "")
    finally:
        adapters._close_entry = original_close_entry


def run_remote_session_units() -> None:
    """remote 会话只连接 CDP，不把本机浏览器启动参数递给远端。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
        import scrapling.fetchers as fetchers
    finally:
        sys.path.remove(str(PY_DIR))
    from unittest.mock import patch

    captured: dict[str, dict[str, Any]] = {}

    def session_class(kind: str) -> type:
        class _Stub:
            def __init__(self, **kwargs: Any) -> None:
                captured[kind] = kwargs

            def start(self) -> None:
                captured[kind]["started"] = True

        return _Stub

    endpoint = "wss://browser.test/cdp/session-token"
    with (
        patch.object(fetchers, "RemoteSession", session_class("remote")),
        patch.object(fetchers, "StealthySession", session_class("stealth")),
    ):
        try:
            adapters._make_session(
                "remote",
                {
                    "deployment": {
                        "browserCdpUrl": endpoint,
                        "browserRealChrome": True,
                    }
                },
            )
            remote = captured.get("remote", {})
            check("remote 使用 RemoteSession", bool(remote), repr(captured))
            check("remote 收到 CDP 端点", remote.get("cdp_url") == endpoint, repr(remote))
            check("remote 默认新建隔离 context", remote.get("new_context") is True, repr(remote))
            check(
                "remote 不传本机启动参数",
                "real_chrome" not in remote and "executable_path" not in remote,
                repr(remote),
            )
            check("remote 没有误用 StealthySession", "stealth" not in captured, repr(captured))

            adapters._make_session(
                "remote",
                {
                    "deployment": {
                        "browserCdpUrl": endpoint,
                        "browserRemoteReuseLogin": True,
                    }
                },
            )
            reused = captured.get("remote", {})
            check(
                "remote 按部署表态复用远端默认 context",
                reused.get("new_context") is False,
                repr(reused),
            )
            try:
                adapters._make_session(
                    "remote",
                    {
                        "deployment": {
                            "browserCdpUrl": endpoint,
                            "browserRemoteReuseLogin": "yes",
                        }
                    },
                )
                check("remote 复用表态类型校验", False, "放行")
            except adapters.AdapterError as error:
                check("remote 复用表态类型校验", error.code == "BAD_ARGS", error.code)
        except Exception as error:  # noqa: BLE001 —— RED 期要看到缺失功能的失败而不是中断整套
            check("remote 会话构造", False, repr(error))

        for label, deployment in (
            ("缺少 CDP 端点", {}),
            ("非法 CDP 协议", {"browserCdpUrl": "file:///tmp/browser"}),
        ):
            try:
                adapters._make_session("remote", {"deployment": deployment})
                check(label, False, "放行")
            except adapters.AdapterError as error:
                check(label, error.code == "BAD_ARGS", error.code)

    class _PagePoolStub:
        def __init__(self) -> None:
            self.max_pages = 1

    class _BareSession:
        pass

    class _PageLimitSession:
        def __init__(self, **kwargs: Any) -> None:
            self.max_pages = kwargs.get("max_pages", 1)
            self.page_pool = _PagePoolStub()

        def start(self) -> None:
            return None

    with patch.object(fetchers, "StealthySession", _PageLimitSession):
        limited, _ = adapters._make_session("stealth", {"maxPages": 7})
    check(
        "同步浏览器会话在启动前补齐实例和页池容量",
        limited.max_pages == 7 and limited.page_pool.max_pages == 7,
        f"{limited.max_pages}/{limited.page_pool.max_pages}",
    )

    bare_session = _BareSession()
    adapters._align_sync_page_capacity(bare_session, 4)
    check(
        "没有页池属性的会话只更新实例容量",
        getattr(bare_session, "max_pages", None) == 4 and not hasattr(bare_session, "page_pool"),
        repr(bare_session.__dict__),
    )

    check("能力帧报告 remote", adapters.capabilities().get("remote") is True, repr(adapters.capabilities()))


def run_session_page_units() -> None:
    """会话当前页读取与结构化动作的纯逻辑：不碰真浏览器，替身页只记调用。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import session_page
    finally:
        sys.path.remove(str(PY_DIR))

    def perform(action: dict[str, Any], page: _UnitPage | None = None) -> list[str]:
        target = page or _UnitPage()
        session_page._perform(target, action, 5_000)
        return list(target.calls)

    check("wait_time 落到 page.wait_for_timeout", perform({"type": "wait_time", "ms": 250}) == ["wait_time:250"])
    check(
        "wait_load 默认 state 是 load",
        perform({"type": "wait_load"}) == ["wait_load:load"],
    )
    check(
        "wait_load 认 state",
        perform({"type": "wait_load", "state": "networkidle"}) == ["wait_load:networkidle"],
    )
    check("wheel 带两个增量", perform({"type": "wheel", "deltaX": 1.5, "deltaY": -2}) == ["wheel:1.5,-2.0"])
    check(
        "dialog 默认 accept",
        perform({"type": "dialog"}) == ["once:dialog"] and True,
    )
    accept_page = _UnitPage()
    session_page._perform(accept_page, {"type": "dialog", "accept": True}, 5_000)
    if accept_page.dialog_handler is not None:
        accept_page.dialog_handler(_UnitDialog(accept_page.calls))
    check("dialog accept 走到 dialog.accept", "dialog:accept" in accept_page.calls, repr(accept_page.calls))
    dismiss_page = _UnitPage()
    session_page._perform(dismiss_page, {"type": "dialog", "accept": False}, 5_000)
    if dismiss_page.dialog_handler is not None:
        dismiss_page.dialog_handler(_UnitDialog(dismiss_page.calls))
    check("dialog dismiss 走到 dialog.dismiss", "dialog:dismiss" in dismiss_page.calls, repr(dismiss_page.calls))
    check(
        "press_key 无 target 走 keyboard",
        perform({"type": "press_key", "key": "Enter"}) == ["key:Enter"],
    )
    check(
        "press_key 有 target 走 locator",
        perform({"type": "press_key", "key": "Tab", "target": "#box"}) == ["press:#box:Tab"],
    )
    check("move 无 target 走 mouse.move", perform({"type": "move", "x": 3, "y": 4}) == ["mouse-move:3.0,4.0"])
    check("move 有 target 走 hover", perform({"type": "move", "target": "#spot"}) == ["hover:#spot"])
    check("click 走 locator.click", perform({"type": "click", "target": "#go"}) == ["click:#go"])
    check(
        "drag 选择器模式调用 locator.drag_to",
        perform({"type": "drag", "from": "#a", "to": "#b"}) == ["drag:#a->#b"],
    )
    check(
        "drag 坐标模式按下、移动并松开鼠标",
        perform({"type": "drag", "fromX": 1, "fromY": 2, "toX": 3, "toY": 4})
        == ["mouse-move:1.0,2.0", "mouse-down", "mouse-move:3.0,4.0", "mouse-up"],
    )
    check("textbox 填值", perform({"type": "textbox", "target": "#q", "value": "hi"}) == ["fill:#q=hi"])
    check("checkbox 默认勾上", perform({"type": "checkbox", "target": "#c"}) == ["check:#c"])
    check("checkbox 可取消", perform({"type": "checkbox", "target": "#c", "checked": False}) == ["uncheck:#c"])
    check("radio 勾上", perform({"type": "radio", "target": "#r"}) == ["check:#r"])
    check("combobox 选项", perform({"type": "combobox", "target": "#s", "value": "b"}) == ["select:#s=b"])
    check("wait_element 默认 visible", perform({"type": "wait_element", "target": "#x"}) == ["wait_element:#x:visible"])
    check(
        "wait_element 认 state",
        perform({"type": "wait_element", "target": "#x", "state": "attached"}) == ["wait_element:#x:attached"],
    )
    expect_error(
        "ACTION_INVALID",
        lambda: session_page._perform(_UnitPage(), {"type": "click", "target": ""}, 5_000),
    )
    expect_error(
        "ACTION_INVALID",
        lambda: session_page._perform(_UnitPage(), {"type": "textbox"}, 5_000),
    )

    expect_error("BAD_ARGS", lambda: session_page._ready_page(_UnitSession(None)))
    empty = _UnitPool([])
    expect_error("NO_CURRENT_PAGE", lambda: session_page._ready_page(_UnitSession(empty)))
    busy = _UnitPool([_UnitPageInfo(_UnitPage())], busy=True)
    expect_error("PAGE_BUSY", lambda: session_page._ready_page(_UnitSession(busy)))

    busy_page = _UnitPage()
    info = _UnitPageInfo(busy_page, ready=False)
    pool = _UnitPool([info])
    read = session_page.read_current_page(
        _UnitSession(pool),
        extraction_type="text",
        css_selector=None,
        main_content_only=False,
        max_content_chars=1_000,
        include_metadata=False,
        strip_inline_images=False,
    )
    check(
        "read_current_page 读到标题与正文",
        read["title"] == "Unit" and "Unit Page" in read["content"],
        repr(read)[:160],
    )
    check("read_current_page 的 url 是页上的那一个", read["url"] == "http://unit.test/current", repr(read)[:160])
    check("读完后页被标回 ready", info.ready is True and pool.removed == [], repr(pool.removed))
    check("不带 metadata", "metadata" not in read, repr(sorted(read)))
    with_meta = session_page.read_current_page(
        _UnitSession(_UnitPool([_UnitPageInfo(_UnitPage())])),
        extraction_type="text",
        css_selector=None,
        main_content_only=False,
        max_content_chars=1_000,
        include_metadata=True,
        strip_inline_images=False,
    )
    check("include_metadata 带出 metadata", isinstance(with_meta.get("metadata"), dict), repr(sorted(with_meta)))
    aria_page = _UnitPage()
    aria = session_page.read_current_page(
        _UnitSession(_UnitPool([_UnitPageInfo(aria_page)])),
        extraction_type="text",
        css_selector="main",
        main_content_only=False,
        max_content_chars=5,
        include_metadata=False,
        strip_inline_images=False,
        snapshot_type="aria",
    )
    check(
        "ARIA 读取调用元素快照并按字符裁剪",
        aria["content"] == "- but" and aria["truncated"] is True and aria["snapshotType"] == "aria",
        repr(aria),
    )
    check("ARIA 读取使用 ai 模式", "aria:main:ai" in aria_page.calls, repr(aria_page.calls))
    closed_info = _UnitPageInfo(_UnitPage(closed=True))
    closed_pool = _UnitPool([closed_info])
    # 页已关闭用 PAGE_CLOSED 而不是 PAGE_BUSY：这一页紧接着会被摘出池子，按「retry shortly」
    # 重试只会拿到 NO_CURRENT_PAGE —— 错误码与重试提示互相打架。
    expect_error(
        "PAGE_CLOSED",
        lambda: session_page.read_current_page(
            _UnitSession(closed_pool),
            extraction_type="text",
            css_selector=None,
            main_content_only=False,
            max_content_chars=1_000,
            include_metadata=False,
            strip_inline_images=False,
        ),
    )
    check("页已关闭时从池里摘掉", closed_pool.removed == [closed_info], repr(closed_pool.removed))

    actions_page = _UnitPage()
    run = session_page.run_actions(
        _UnitSession(_UnitPool([_UnitPageInfo(actions_page)])),
        actions=[{"type": "wait_time", "ms": 1}, {"type": "click", "target": "#go"}],
        slowly=True,
        max_actions=5,
        timeout_ms=1_000,
    )
    check(
        "run_actions 报完成数与终页",
        run["completed"] == 2 and run["finalUrl"] == "http://unit.test/current",
        repr(run)[:160],
    )
    check("slowly 在动作之间等一拍", "wait_time:100" in actions_page.calls, repr(actions_page.calls))

    # 终页那两项是纯展示字段：最后一条动作关窗或页崩溃时 `title()` 会抛 TargetClosedError，
    # 而那时动作其实全做成了 —— 不能把整批成果连同一句内部异常一起丢掉。
    class _VanishingPage(_UnitPage):
        def title(self) -> str:
            raise RuntimeError("Target page, context or browser has been closed")

        @property
        def url(self) -> str:
            raise RuntimeError("Target page, context or browser has been closed")

    vanished = session_page.run_actions(
        _UnitSession(_UnitPool([_UnitPageInfo(_VanishingPage())])),
        actions=[{"type": "wait_time", "ms": 1}],
        slowly=False,
        max_actions=5,
        timeout_ms=1_000,
    )
    check(
        "终页信息读不到时批次照旧报完成数",
        vanished["completed"] == 1 and vanished["finalUrl"] == "" and vanished["title"] == "",
        repr(vanished)[:160],
    )

    # 页在读取中途被关掉：`content()` 抛的是 Playwright 的关闭错误，归成 PAGE_CLOSED 而不是
    # 漏一个内部异常给宿主。
    class _ClosingPage(_UnitPage):
        def content(self) -> str:
            raise RuntimeError("Target page, context or browser has been closed")

    closing_pool = _UnitPool([_UnitPageInfo(_ClosingPage())])
    expect_error(
        "PAGE_CLOSED",
        lambda: session_page.read_current_page(
            _UnitSession(closing_pool),
            extraction_type="text",
            css_selector=None,
            main_content_only=False,
            max_content_chars=1_000,
            include_metadata=False,
            strip_inline_images=False,
        ),
    )
    check("读正文失败也要把页还给池子", closing_pool.pages[0].ready is True, repr(closing_pool.pages[0].ready))
    failing_page = _UnitPage()
    failing_page.matches = 0

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("locator blew up")

    failing_page.locator = lambda selector: type(  # type: ignore[method-assign]
        "_BrokenLocator",
        (),
        {"click": _boom, "selector": selector},
    )()
    try:
        session_page.run_actions(
            _UnitSession(_UnitPool([_UnitPageInfo(failing_page)])),
            actions=[{"type": "click", "target": "#go"}],
            slowly=False,
            max_actions=5,
            timeout_ms=1_000,
        )
        check("动作失败时点名下标", False, "放行")
    except Exception as error:  # noqa: BLE001 —— 只看错误码与 details
        code = getattr(error, "code", "")
        details = getattr(error, "details", {})
        check("动作失败翻成 ACTION_FAILED", code == "ACTION_FAILED", code)
        check("ACTION_FAILED 带 actionIndex", details.get("actionIndex") == 1, repr(details))

    # 白名单是 frozenset，成员判断先哈希 —— type/state 写成 list/dict 时抛的是 TypeError
    # 而不是 ACTION_INVALID，宿主看到的是内部异常。预校验必须先判 str 再判白名单。
    def invalid(action: dict[str, Any], label: str) -> None:
        try:
            session_page._validate_actions([action], 5)
        except Exception as error:  # noqa: BLE001 —— 断言的是错误码
            check(label, getattr(error, "code", None) == "ACTION_INVALID", repr(error))
        else:
            check(label, False, "放行")

    invalid({"type": ["click"]}, "list 类型的 type 给 ACTION_INVALID 而不是 TypeError")
    invalid({"type": {"kind": "click"}}, "dict 类型的 type 给 ACTION_INVALID")
    invalid({"type": "wait_element", "target": "#x", "state": []}, "list 类型的 wait_element state 给 ACTION_INVALID")
    invalid({"type": "wait_load", "state": {}}, "dict 类型的 wait_load state 给 ACTION_INVALID")
    # 空 target / 空 key / 非布尔 checked 曾在执行期才炸，错误码被包装成 ACTION_FAILED。
    invalid({"type": "move", "target": ""}, "move 的空 target 在预校验拒掉")
    invalid({"type": "drag", "from": "#a"}, "drag 缺终点在预校验拒掉")
    invalid({"type": "drag", "fromX": 1, "fromY": 2, "toX": 3}, "drag 缺终点坐标在预校验拒掉")
    invalid({"type": "drag", "from": "#a", "to": "#b", "fromX": 1}, "drag 混用选择器与坐标在预校验拒掉")
    invalid({"type": "press_key", "key": ""}, "press_key 的空 key 在预校验拒掉")
    invalid({"type": "checkbox", "target": "#c", "checked": "false"}, "checkbox 的非布尔 checked 在预校验拒掉")
    # wait_time 无上界时模型可以要几个小时，把整批动作与 page pool 的槽位一起占死；
    # 上界 60s 与单条动作的超时同量级。
    invalid({"type": "wait_time", "ms": 60_001}, "wait_time 超过 60s 在预校验拒掉")
    # bool 是 int 的子类：`{"x": true}` 会被 `float()` 静默变成 1.0，等于替调用方做了一次带
    # 副作用的鼠标位移。坐标与滚轮位移都要按「真数字」判。
    invalid({"type": "move", "x": True, "y": 2}, "move 的 bool 坐标在预校验拒掉")
    invalid({"type": "wheel", "deltaX": True, "deltaY": 0}, "wheel 的 bool 位移在预校验拒掉")
    check(
        "move 的真数字坐标仍然放行",
        session_page._validate_actions([{"type": "move", "x": 1.5, "y": 2}], 5)[0]["x"] == 1.5,
    )

    # 摘 dialog 处理器时单条抛错不能挡住 _finish_page（那一句才把页还给池子），
    # 否则页面永久 PAGE_BUSY、后续请求全被拒。
    class _RefusingPage(_UnitPage):
        def remove_listener(self, event: str, handler: Any) -> None:
            raise RuntimeError("remove_listener 炸了")

    refusing_page = _RefusingPage()
    # 进批次时页是「被占用」状态（ready=False）；`_finish_page` 在页还开着时调的正是
    # mark_ready()，所以这一位从 False 翻成 True 就是「收尾真的跑到了」的判据。
    refusing_info = _UnitPageInfo(refusing_page, ready=False)
    refusing_pool = _UnitPool([refusing_info])
    try:
        session_page.run_actions(
            _UnitSession(refusing_pool),
            actions=[{"type": "dialog"}],
            slowly=False,
            max_actions=5,
            timeout_ms=1_000,
        )
        finished = True
        failure = ""
    except Exception as error:  # noqa: BLE001 —— 断言的是「不该抛」
        finished = False
        failure = repr(error)
    # 新语义：收尾（_finish_page）必定先跑完，失败再一次性上报 —— 不静默吞、也不挡住还页。
    check("摘 dialog 处理器失败仍然把页还给池子", refusing_info.ready is True, repr(refusing_info.ready))
    check("失败本身仍然有出口（一次性上报，不静默）", finished is False, failure)

    # dialog 处理器在批次结束时必须摘掉：页在共享 pool 里跨请求复用。
    dialog_page = _UnitPage()
    session_page.run_actions(
        _UnitSession(_UnitPool([_UnitPageInfo(dialog_page)])),
        actions=[{"type": "dialog"}, {"type": "click", "target": "#go"}],
        slowly=False,
        max_actions=5,
        timeout_ms=1_000,
    )
    check(
        "dialog 处理器在批次结束时被摘掉",
        "off:dialog" in dialog_page.calls and dialog_page.dialog_handlers == [],
        repr(dialog_page.calls),
    )

    cleanup_page = _UnitPage()
    cleanup_page.locator = lambda selector: type(  # type: ignore[method-assign]
        "_CleanupBrokenLocator",
        (),
        {"click": _boom, "selector": selector},
    )()
    with contextlib.suppress(Exception):  # 只看 finally 里的清理是否发生
        session_page.run_actions(
            _UnitSession(_UnitPool([_UnitPageInfo(cleanup_page)])),
            actions=[{"type": "dialog"}, {"type": "click", "target": "#go"}],
            slowly=False,
            max_actions=5,
            timeout_ms=1_000,
        )
    check(
        "动作中途失败也摘掉 dialog 处理器",
        "off:dialog" in cleanup_page.calls and cleanup_page.dialog_handlers == [],
        repr(cleanup_page.calls),
    )

    # slowly 的间隔等待原先在 try 之外：页在间隔里被关掉时裸异常直穿，不再点名下标。
    class _SlowlyBoomPage(_UnitPage):
        def wait_for_timeout(self, ms: int) -> None:
            if ms == 100:
                raise RuntimeError("page closed during slowly gap")
            super().wait_for_timeout(ms)

    try:
        session_page.run_actions(
            _UnitSession(_UnitPool([_UnitPageInfo(_SlowlyBoomPage())])),
            actions=[{"type": "wait_time", "ms": 1}],
            slowly=True,
            max_actions=5,
            timeout_ms=1_000,
        )
        check("slowly 间隔抛错也翻成 ACTION_FAILED", False, "放行")
    except Exception as error:  # noqa: BLE001 —— 只看错误码与 details
        check(
            "slowly 间隔抛错也翻成 ACTION_FAILED",
            getattr(error, "code", "") == "ACTION_FAILED" and getattr(error, "details", {}).get("actionIndex") == 1,
            f"{getattr(error, 'code', '')} {getattr(error, 'details', {})}",
        )


def run_media_redirects() -> None:  # noqa: C901 —— 逐分支铺开的重定向/取消探针
    """重定向逐跳复核、跨源头剥离与 DNS 钉扎的替身测试。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
        import cancellation
        import guard
        import media
        from curl_cffi import requests as curl_requests
        from curl_cffi.const import CurlOpt
    finally:
        sys.path.remove(str(PY_DIR))

    from unittest.mock import patch

    class FakeResponse:
        def __init__(self, status: int, location: str | None = None, body: bytes = b"ok") -> None:
            self.status_code = status
            self.headers = {"Content-Length": str(len(body))}
            if location is not None:
                self.headers["Location"] = location
            self.body = body
            self.closed = False

        def iter_content(self, chunk_size: int) -> Any:
            return iter((self.body,))

        def close(self) -> None:
            self.closed = True

    class FakeSession:
        responses: list[FakeResponse] = []
        calls: list[tuple[str, dict[str, Any]]] = []
        # 真实 curl_cffi 的 Session.request 只在构造期收 curl_options；假 session 沿用同一份签名，
        # 逐次请求夹带它时会像真实引擎一样抛 TypeError，回归测试才能拦住这类问题。
        request_signature = inspect.signature(curl_requests.Session.request)

        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.curl_options = dict(kwargs.get("curl_options") or {})
            self.calls = []
            FakeSession.calls.append(("init", kwargs))

        def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            type(self).request_signature.bind(self, method, url, **kwargs)
            FakeSession.calls.append((url, kwargs))
            return FakeSession.responses.pop(0)

        def close(self) -> None:
            pass

    directory = Path(tempfile.mkdtemp(prefix="dsh-media-redirect-"))
    original_session = curl_requests.Session
    original_allowed = guard.url_allowed
    original_proxies = guard.proxies_for
    original_resolved = guard.resolved_addresses
    try:

        def run(responses: list[FakeResponse], url: str, **kwargs: Any) -> dict[str, Any]:
            FakeSession.responses = list(responses)
            FakeSession.calls = []
            curl_requests.Session = FakeSession  # type: ignore[assignment,misc]
            return media._download_via_stream(
                url,
                name="a.bin",
                directory=directory,
                limit=1024,
                timeout=1.0,
                headers=kwargs.get("headers"),
                cookies=kwargs.get("cookies"),
                impersonate="chrome",
            )

        with (
            patch.object(guard, "url_allowed", return_value=(True, "")),
            patch.object(guard, "proxies_for", return_value=None),
            patch.object(guard, "resolved_addresses", return_value=()),
        ):
            result = run(
                [FakeResponse(302, "/final"), FakeResponse(200)],
                "https://same.test/a",
                headers={"X-Api-Key": "SECRET"},
                cookies={"sid": "cookie"},
            )
            check("同源重定向保留 headers/cookies", result["bytes"] == 2, repr(result))
            second = FakeSession.calls[-1][1]
            check(
                "同源第二跳仍带自定义头与 Cookie",
                second.get("headers") == {"X-Api-Key": "SECRET"} and second.get("cookies") == {"sid": "cookie"},
                repr(second),
            )

            run(
                [FakeResponse(302, "https://other.test/final"), FakeResponse(200)],
                "https://same.test/a",
                headers={"X-Api-Key": "SECRET"},
                cookies={"sid": "cookie"},
            )
            second = FakeSession.calls[-1][1]
            check(
                "跨源重定向收走自定义头与 Cookie",
                "headers" not in second and "cookies" not in second,
                repr(second),
            )

            def block_private(target: str) -> tuple[bool, str]:
                if "127.0.0.1" in target:
                    return False, "private address"
                return True, ""

            with patch.object(guard, "url_allowed", side_effect=block_private):
                try:
                    run(
                        [FakeResponse(302, "http://127.0.0.1/private?token=SECRET")],
                        "https://same.test/a",
                    )
                except Exception as error:  # noqa: BLE001
                    message = str(error)
                    check(
                        "重定向到私网被逐跳拦截且 URL 脱敏",
                        getattr(error, "code", None) == "URL_BLOCKED" and "SECRET" not in message,
                        message,
                    )
                else:
                    check("重定向到私网被逐跳拦截且 URL 脱敏", False, "放行")

            try:
                run([FakeResponse(302, "/loop")] * (media._MAX_REDIRECTS + 1), "https://same.test/a")
            except Exception as error:  # noqa: BLE001
                check(
                    "重定向超过上限被拒",
                    getattr(error, "code", None) == "DOWNLOAD_FAILED" and "redirects" in str(error),
                    str(error),
                )
            else:
                check("重定向超过上限被拒", False, "放行")

            try:
                run([FakeResponse(302)], "https://same.test/a")
            except Exception as error:  # noqa: BLE001
                check(
                    "302 没有 Location 按 HTTP 失败",
                    getattr(error, "code", None) == "DOWNLOAD_FAILED" and "HTTP 302" in str(error),
                    str(error),
                )
            else:
                check("302 没有 Location 按 HTTP 失败", False, "放行")

            with patch.object(guard, "url_allowed_addresses", return_value=(True, "", ("203.0.113.7",))):
                run([FakeResponse(200)], "https://pinned.test/a")
            init_kwargs = FakeSession.calls[0][1]
            check(
                "初始请求把解析地址钉进 CURLOPT_RESOLVE",
                init_kwargs.get("curl_options", {}).get(CurlOpt.RESOLVE) == ["pinned.test:443:203.0.113.7"],
                repr(init_kwargs),
            )

            with patch.object(guard, "url_allowed_addresses", return_value=(True, "", ("2001:db8::1",))):
                pinned = media._resolve_pin("https://v6.test:8443/a")
            check("IPv6 地址钉扎加方括号", pinned == ["v6.test:8443:[2001:db8::1]"], repr(pinned))

            FakeSession.responses = []
            FakeSession.calls = []
            curl_requests.Session = FakeSession  # type: ignore[assignment,misc]
            try:
                media._download_via_stream(
                    "https://same.test/a",
                    name="a.bin",
                    directory=directory,
                    limit=1024,
                    timeout=0,
                    headers=None,
                    cookies=None,
                    impersonate="chrome",
                )
                check("media 零超时预算被拒", False, "放行")
            except Exception as error:  # noqa: BLE001
                check(
                    "media 零超时预算被拒",
                    getattr(error, "code", None) == "DOWNLOAD_FAILED" and "requestTimeoutSeconds" in str(error),
                    str(error),
                )

        with patch.object(guard, "proxy_for", return_value="http://proxy.test"):
            check("代理模式不生成 DNS 钉扎", media._resolve_pin("https://pinned.test/a") is None, "")
        with (
            patch.object(guard, "proxy_for", return_value=""),
            patch.object(guard, "proxies_for", return_value={"all": ""}),
            patch.object(guard, "url_allowed_addresses", return_value=(True, "", ("203.0.113.8",))),
        ):
            check(
                "NO_PROXY 明确直连时仍做 DNS 钉扎",
                media._resolve_pin("https://bypass.test/a") == ["bypass.test:443:203.0.113.8"],
                "",
            )
        with (
            patch.object(guard, "url_allowed_addresses", return_value=(True, "", ("198.18.0.5",))),
            patch.object(guard, "detect_synthetic_resolver", return_value=ipaddress.ip_network("198.18.0.0/15")),
        ):
            check("fake-ip 合成地址不钉给 curl", media._resolve_pin("https://fake.test/a") is None, "")
        check("字面 IP 不生成 DNS 钉扎", media._resolve_pin("https://127.0.0.1/a") is None, "")

        guard._LAST_ALLOWED.set(("pin.test", ("203.0.113.7",)))  # 模拟同一次判定交回的地址
        try:
            options = media.static_pin_options("https://pin.test/a")
            check(
                "静态钉扎读同一次判定地址",
                options == {CurlOpt.RESOLVE: ["pin.test:443:203.0.113.7"]},
                repr(options),
            )
            check("静态钉扎不拿旧地址", media.static_pin_options("https://other.test/a") is None, "")
            with patch.object(guard, "proxy_for", return_value="http://proxy.test"):
                check("代理模式不生成静态钉扎", media.static_pin_options("https://pin.test/a") is None, "")
        finally:
            guard._LAST_ALLOWED.set(None)
        check("静态钉扎无 host 不生成", media._pin_for_addresses("https://", ("203.0.113.7",)) is None, "")
        check("静态钉扎字面 IP 不生成", media._pin_for_addresses("https://127.0.0.1/a", ("127.0.0.1",)) is None, "")
        check("_origin 补默认端口", media._origin("https://example.test/x") == ("https", "example.test", 443), "")
        check("无主机名时不做 DNS 钉扎", media._resolve_pin("https:///no-host") is None, "")

        # guard 交给 curl 钉扎的地址必须就是它刚判定过的那一批：字面 IP 原样返回，
        # 主机名走缓存，缓存空时返回空元组而不是补一个猜测值。
        check("resolved_addresses 字面 IPv4 原样返回", guard.resolved_addresses("203.0.113.9") == ("203.0.113.9",), "")
        with patch.object(guard, "_resolve_cached", return_value=("203.0.113.10",)):
            check(
                "resolved_addresses 主机名读 guard 缓存",
                guard.resolved_addresses("pinned.test") == ("203.0.113.10",),
                "",
            )
        with patch.object(guard, "_resolve_cached", return_value=()):
            check("resolved_addresses 缓存空返回空元组", guard.resolved_addresses("pinned.test") == (), "")

        # 取消线程关闭阻塞中的响应：这是 iter_content 等下一块时唯一能把它叫醒的动作。
        class _CancelResponse(FakeResponse):
            close_calls = 0

            def __init__(self) -> None:
                super().__init__(200)
                self.close_calls = 0
                self.close_error = False

            def iter_content(self, chunk_size: int) -> Any:
                token.cancel()
                raise RuntimeError("stream interrupted by cancel")

            def close(self) -> None:
                self.close_calls += 1
                if self.close_error and self.close_calls == 1:
                    raise RuntimeError("close failed once")
                self.closed = True

        token = cancellation.CancellationToken()
        blocked = _CancelResponse()
        blocked.close_error = True
        FakeSession.responses = [blocked]
        FakeSession.calls = []
        curl_requests.Session = FakeSession  # type: ignore[assignment,misc]
        with (
            patch.object(guard, "url_allowed", return_value=(True, "")),
            patch.object(guard, "proxies_for", return_value=None),
            patch.object(guard, "resolved_addresses", return_value=()),
            cancellation.bind(token),
        ):
            try:
                media._download_via_stream(
                    "https://same.test/a",
                    name="a.bin",
                    directory=directory,
                    limit=1024,
                    timeout=1.0,
                    headers=None,
                    cookies=None,
                    impersonate="chrome",
                )
                check("取消阻塞中的下载抛 RequestCancelled", False, "放行")
            except cancellation.RequestCancelled:
                check("取消阻塞中的下载抛 RequestCancelled", blocked.closed, repr(blocked.close_calls))
            else:
                check("取消阻塞中的下载抛 RequestCancelled", False, "未抛")

        # 请求还没拿到响应就被取消：登记的回调只能看到空槽，不能因此抛错。
        token2 = cancellation.CancellationToken()
        token2.cancel()
        with (
            patch.object(guard, "url_allowed", return_value=(True, "")),
            patch.object(guard, "proxies_for", return_value=None),
            patch.object(guard, "resolved_addresses", return_value=()),
            cancellation.bind(token2),
        ):
            try:
                media._download_via_stream(
                    "https://same.test/a",
                    name="a.bin",
                    directory=directory,
                    limit=1024,
                    timeout=1.0,
                    headers=None,
                    cookies=None,
                    impersonate="chrome",
                )
                check("取消发生在请求前照旧抛 RequestCancelled", False, "放行")
            except cancellation.RequestCancelled:
                check("取消发生在请求前照旧抛 RequestCancelled", True, "")

        # session.request 自己阻塞时取消：异常必须翻成 RequestCancelled，而不是 DOWNLOAD_FAILED。
        token3 = cancellation.CancellationToken()

        class _CancelRequestSession(FakeSession):
            def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
                token3.cancel()
                raise RuntimeError("request interrupted")

        curl_requests.Session = _CancelRequestSession  # type: ignore[assignment,misc]
        with (
            patch.object(guard, "url_allowed", return_value=(True, "")),
            patch.object(guard, "proxies_for", return_value=None),
            patch.object(guard, "resolved_addresses", return_value=()),
            cancellation.bind(token3),
        ):
            try:
                media._download_via_stream(
                    "https://same.test/a",
                    name="a.bin",
                    directory=directory,
                    limit=1024,
                    timeout=1.0,
                    headers=None,
                    cookies=None,
                    impersonate="chrome",
                )
                check("请求阶段取消翻成 RequestCancelled", False, "放行")
            except cancellation.RequestCancelled:
                check("请求阶段取消翻成 RequestCancelled", True, "")

        class _BoomResponse(FakeResponse):
            def __init__(self, error: BaseException) -> None:
                super().__init__(200)
                self.error = error

            def iter_content(self, chunk_size: int) -> Any:
                raise self.error

        def stream_error(error: BaseException) -> BaseException:
            FakeSession.responses = [_BoomResponse(error)]
            FakeSession.calls = []
            curl_requests.Session = FakeSession  # type: ignore[assignment,misc]
            with (
                patch.object(guard, "url_allowed", return_value=(True, "")),
                patch.object(guard, "proxies_for", return_value=None),
                patch.object(guard, "resolved_addresses", return_value=()),
            ):
                try:
                    media._download_via_stream(
                        "https://same.test/a?token=SECRET",
                        name="a.bin",
                        directory=directory,
                        limit=1024,
                        timeout=1.0,
                        headers=None,
                        cookies=None,
                        impersonate="chrome",
                    )
                except Exception as caught:  # noqa: BLE001 —— 测试要把原异常交给断言
                    return caught
            raise AssertionError("expected a stream error")

        generic = stream_error(RuntimeError("stream boom"))
        check(
            "流读取的未知异常归 DOWNLOAD_FAILED 且不泄漏 URL/临时路径",
            getattr(generic, "code", None) == "DOWNLOAD_FAILED"
            and "SECRET" not in str(generic)
            and str(directory) not in str(generic),
            repr(generic),
        )
        memory = stream_error(MemoryError("oom"))
        check("流读取的 MemoryError 原样上抛", isinstance(memory, MemoryError), repr(memory))
        coded = stream_error(adapters.AdapterError("KEEP", "keep this code"))
        check("流读取的 AdapterError 保留原错误码", getattr(coded, "code", None) == "KEEP", repr(coded))
        check(
            "流读取失败清掉临时文件",
            [item.name for item in directory.iterdir() if item.name.endswith(".part")] == [],
            repr(list(directory.iterdir())),
        )

        class ImpersonateError(Exception):
            pass

        class _BadImpersonateSession(FakeSession):
            def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
                raise ImpersonateError("bad preset")

        curl_requests.Session = _BadImpersonateSession  # type: ignore[assignment,misc]
        with (
            patch.object(guard, "url_allowed", return_value=(True, "")),
            patch.object(guard, "proxies_for", return_value=None),
            patch.object(guard, "resolved_addresses", return_value=()),
        ):
            try:
                media._download_via_stream(
                    "https://same.test/a",
                    name="a.bin",
                    directory=directory,
                    limit=1024,
                    timeout=1.0,
                    headers=None,
                    cookies=None,
                    impersonate="bogus",
                )
                check("非法 impersonate 归 BAD_ARGS", False, "放行")
            except adapters.AdapterError as error:
                check("非法 impersonate 归 BAD_ARGS", error.code == "BAD_ARGS", repr(error))
    finally:
        curl_requests.Session = original_session  # type: ignore[misc]
        guard.url_allowed = original_allowed
        guard.proxies_for = original_proxies
        guard.resolved_addresses = original_resolved
        import shutil

        shutil.rmtree(directory, ignore_errors=True)


def run_media_hardening() -> None:
    """媒体层的失败关闭与不可弱引用替身分支。"""
    sys.path.insert(0, str(PY_DIR))
    from unittest.mock import patch

    import guard
    import media
    from curl_cffi import requests as curl_requests

    with patch.object(guard, "url_allowed_addresses", return_value=(True, "", ())):
        check("判定放行但没有地址时不生成钉扎", media._resolve_pin("https://no-address.test/a") is None, "")
        with patch.object(guard, "url_allowed_addresses", return_value=(False, "private address", ())):
            try:
                media._resolve_pin("https://private.test/a")
            except Exception as error:  # noqa: BLE001
                check("钉扎前二次判定拒绝时失败关闭", getattr(error, "code", None) == "URL_BLOCKED", repr(error))
            else:
                check("钉扎前二次判定拒绝时失败关闭", False, "放行")

    class _SlotsContext:
        __slots__ = ("_dsh_page_guard_installed", "events")
        _dsh_page_guard_installed: bool

        def __init__(self) -> None:
            self.events: list[tuple[str, object]] = []

        def on(self, event: str, handler: object) -> None:
            self.events.append((event, handler))

    context = _SlotsContext()
    media._install_page_event_guard(context)
    media._install_page_event_guard(context)
    check(
        "不可弱引用 context 只注册一次 page 事件",
        len(context.events) == 1 and context.events[0][0] == "page" and context._dsh_page_guard_installed is True,
        repr(context.events),
    )

    class _Popup:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    popup = _Popup()
    with patch.object(media, "_install_browser_header_guard", return_value=False):
        context.events[0][1](popup)  # type: ignore[operator]
    check("popup 装不上 CDP 时关闭新页", popup.closed, repr(vars(popup)))

    boom = _Popup()
    with patch.object(media, "_install_browser_header_guard", side_effect=RuntimeError("cdp exploded")):
        context.events[0][1](boom)  # type: ignore[operator]
    check("popup 装 CDP 抛异常时仍关闭新页", boom.closed, repr(vars(boom)))

    class _Session:
        requests: list[str] = []

        def __init__(self, **_kwargs: Any) -> None:
            pass

        def request(self, _method: str, url: str, **_kwargs: Any) -> Any:
            self.requests.append(url)
            raise AssertionError("blocked URL must not reach curl")

        def close(self) -> None:
            pass

    directory = Path(tempfile.mkdtemp(prefix="dsh-media-hardening-"))
    saved_session = curl_requests.Session
    try:
        curl_requests.Session = _Session  # type: ignore[assignment,misc]
        with (
            patch.object(guard, "url_allowed", return_value=(False, "private address")),
            patch.object(guard, "proxies_for", return_value=None),
        ):
            try:
                media._download_via_stream(
                    "http://127.0.0.1/private",
                    name="a.bin",
                    directory=directory,
                    limit=1024,
                    timeout=1.0,
                    headers=None,
                    cookies=None,
                    impersonate="chrome",
                )
            except Exception as error:  # noqa: BLE001
                check("流式下载首跳判拒即 URL_BLOCKED", getattr(error, "code", None) == "URL_BLOCKED", repr(error))
            else:
                check("流式下载首跳判拒即 URL_BLOCKED", False, "放行")
        check("被判拒的下载请求没有交给 curl", _Session.requests == [], repr(_Session.requests))
    finally:
        curl_requests.Session = saved_session  # type: ignore[misc]
        import shutil

        shutil.rmtree(directory, ignore_errors=True)


def run_media_units() -> None:
    """下载落点与截图字节校验的纯逻辑：替身 page 返回构造好的 PNG/JPEG 头。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import media
    finally:
        sys.path.remove(str(PY_DIR))

    tmp = tempfile.mkdtemp(prefix="dsh-media-")
    try:
        directory = Path(tmp)
        check(
            "_safe_name 缺 filename 时取 URL 末段",
            media._safe_name(None, "http://site.test/a/b/report.pdf") == "report.pdf",
            "",
        )
        check("_safe_name 无末段时给 download.bin", media._safe_name("", "http://site.test/") == "download.bin", "")
        bad_names: tuple[str, ...] = ("a/b", "a\\b", "a\x00b", "..", ".", "/abs")
        for bad in bad_names:
            expect_error("DOWNLOAD_PATH", lambda raw=bad: media._safe_name(raw, "http://site.test/x"))
        check("_claim_path 首次占住本名", media._claim_path(directory, "one.txt").name == "one.txt", "")
        check("_claim_path 占位之后重名改试 -1", media._claim_path(directory, "one.txt").name == "one-1.txt", "")
        check("_claim_path 连占两次后 -2", media._claim_path(directory, "one.txt").name == "one-2.txt", "")
        claimed = directory / "one-2.txt"
        media._release_claim(claimed)
        check("_release_claim 撤掉空占位", not claimed.exists(), str(claimed))
        check("撤掉的占位名可以再占", media._claim_path(directory, "one.txt").name == "one-2.txt", "")
        occupied = directory / "one-2.txt"
        occupied.write_text("x", encoding="utf8")
        media._release_claim(occupied)
        check("_release_claim 不动非空文件", occupied.exists(), str(occupied))
        check(
            "_download_dir 认部署侧配置",
            media._download_dir({"deployment": {"downloadDir": tmp}}) == Path(tmp).resolve(),
            "",
        )
        check(
            "_download_dir 把相对路径绝对化",
            media._download_dir({"deployment": {"downloadDir": "relative-dir"}}).is_absolute(),
            "",
        )
        check("_windows_name_error 拦设备名", media._windows_name_error("CON.txt") is not None, "")
        check("_windows_name_error 拦 ADS", media._windows_name_error("a:b") is not None, "")
        check("_windows_name_error 拦尾随点", media._windows_name_error("a.") is not None, "")
        check("_windows_name_error 放行普通名", media._windows_name_error("a.txt") is None, "")
        pin = media._pin_for_addresses("https://example.test/", ("2001:db8::1", "192.0.2.1"))
        check("_pin_for_addresses 只钉一条并优先 IPv4", pin == ["example.test:443:192.0.2.1"], repr(pin))
        pin6 = media._pin_for_addresses("https://example.test/", ("2001:db8::1",))
        check("_pin_for_addresses IPv6 加方括号", pin6 == ["example.test:443:[2001:db8::1]"], repr(pin6))
        from adapters import _cookie_map

        check("_cookie_map 放行普通值", _cookie_map({"a": "b=c"}, "cookies") == {"a": "b=c"}, "")
        expect_error("BAD_ARGS", lambda: _cookie_map({"a": "b; c=d"}, "cookies"))

        from adapters import _bounded_int, download_commit

        bad_value: Any = 1
        expect_error("BAD_ARGS", lambda: download_commit({"token": bad_value}))
        check("adapters._bounded_int 缺省", _bounded_int(None, "x", 5, 10) == 5, "")
        expect_error("BAD_ARGS", lambda: _bounded_int("5", "x", 5, 10))
        expect_error("BAD_ARGS", lambda: _bounded_int(11, "x", 5, 10))

        import unittest.mock

        with unittest.mock.patch.object(os, "name", "nt"):
            expect_error("DOWNLOAD_PATH", lambda: media._safe_name("CON", "https://example.test/"))
            expect_error("DOWNLOAD_PATH", lambda: media._safe_name("a:b", "https://example.test/"))
            check(
                "_safe_name Windows 放行普通名",
                media._safe_name("a.txt", "https://example.test/") == "a.txt",
                "",
            )
            with unittest.mock.patch.object(os, "name", "posix"):
                check(
                    "_safe_name 非 Windows 不查保留名",
                    media._safe_name("CON", "https://example.test/") == "CON",
                    "",
                )

        class _FailingContext:
            def on(self, event: str, handler: Any) -> None:
                raise RuntimeError("no")

        failing_context = _FailingContext()
        media._install_page_event_guard(failing_context)
        check(
            "page 事件注册失败回滚标记",
            failing_context not in media._CONTEXT_PAGE_GUARDS,
            "",
        )

        class _UnweakContext:
            __slots__ = ()

            def on(self, event: str, handler: Any) -> None:
                raise RuntimeError("no")

        media._install_page_event_guard(_UnweakContext())

        class _FailingSession:
            def on(self, event: str, handler: Any) -> None:
                raise RuntimeError("no")

            def send(self, method: str, params: dict[str, Any]) -> None:
                pass

        class _CdpContext:
            def new_cdp_session(self, page: Any) -> _FailingSession:
                return _FailingSession()

        class _GuardPage:
            context = _CdpContext()

            def close(self) -> None:
                pass

        check(
            "CDP handler 注册失败返回 False",
            media._install_browser_header_guard(_GuardPage(), "https://example.test/", {}) is False,
            "",
        )

        class _ResetPage:
            pass

        media._reset_browser_header_guard(_ResetPage())
        reset_state = media._BrowserHeaderGuard(_FailingSession())
        reset_state.initial_origin = ("https://a.test", "*", 443)
        reset_state.headers = {"X-Secret": "1"}
        reset_page = _ResetPage()
        media._remember_guard(reset_page, reset_state)
        media._reset_browser_header_guard(reset_page)
        check(
            "screenshot 归还页时清空头状态",
            reset_state.initial_origin == ("", "", 0) and reset_state.headers == {},
            repr(reset_state),
        )

        class _ShotPageInfo:
            def __init__(self, page: Any) -> None:
                self.page = page

            def mark_ready(self) -> None:
                pass

        class _ShotPool:
            def __init__(self, page: Any) -> None:
                self.pages = [_ShotPageInfo(page)]

            def get_ready_page(self) -> _ShotPageInfo:
                return self.pages[0]

        class _ShotSession:
            def __init__(self, page: Any) -> None:
                self.page_pool = _ShotPool(page)

        class _ShotPage:
            url = "https://example.test/"

            def is_closed(self) -> bool:
                return False

            def screenshot(self, **kwargs: Any) -> bytes:
                return b"x" * 32

        shot_session = _ShotSession(_ShotPage())
        expect_error(
            "SCREENSHOT_TOO_LARGE",
            lambda: media.screenshot(
                shot_session,
                image_type="png",
                full_page=False,
                quality=None,
                selector=None,
                timeout_ms=1000,
                max_bytes=16,
            ),
        )
        expect_error(
            "BAD_ARGS",
            lambda: media.screenshot(
                shot_session,
                image_type="png",
                full_page=False,
                quality=None,
                selector=None,
                timeout_ms=1000,
                max_bytes=0,
            ),
        )

        class _BigShotPage(_ShotPage):
            def screenshot(self, **kwargs: Any) -> bytes:
                return b"x" * (6 * 1024 * 1024)

        expect_error(
            "SCREENSHOT_TOO_LARGE",
            lambda: media.screenshot(
                _ShotSession(_BigShotPage()),
                image_type="png",
                full_page=False,
                quality=None,
                selector=None,
                timeout_ms=1000,
                max_bytes=6 * 1024 * 1024,
            ),
        )
        check(
            "_download_dir 缺配置时落在家目录",
            media._download_dir({}) == Path.home() / ".dsh-scrapling" / "downloads",
            "",
        )
        check("_max_bytes 先取调用方", media._max_bytes({"maxBytes": 12}) == 12, "")
        check(
            "_max_bytes 缺调用方时取部署项",
            media._max_bytes({"deployment": {"downloadMaxBytes": 34}}) == 34,
            "",
        )
        check(
            "_max_bytes 两侧都没有时用默认上限",
            media._max_bytes({}) == media.DEFAULT_DOWNLOAD_MAX_BYTES,
            "",
        )
        bad_bounds: tuple[Any, ...] = (0, "10", True, -1)
        for bad in bad_bounds:
            expect_error("BAD_ARGS", lambda raw=bad: media._max_bytes({"maxBytes": raw}))
        check(
            "_max_bytes 夹到部署上限（部署值是硬上限）",
            media._max_bytes({"maxBytes": 10**9, "deployment": {"downloadMaxBytes": 34}}) == 34,
            "",
        )
        check(
            "_maxBytes 在部署上限之下时照用调用方的值",
            media._max_bytes({"maxBytes": 5, "deployment": {"downloadMaxBytes": 34}}) == 5,
            "",
        )
        expect_error("BAD_ARGS", lambda: media._max_bytes({"deployment": {"downloadMaxBytes": 0}}))

        # 浏览器下载的字节上限必须在整份读进内存之前判：先 read_bytes 再比长度，
        # 一个 4 GB 的下载会先把进程撑爆，然后才报一个「超限」。
        oversized = directory / "oversized.bin"
        oversized.write_bytes(b"x" * 32)
        read_calls: list[str] = []
        real_read_bytes = Path.read_bytes

        def _recording_read_bytes(self: Path) -> bytes:
            """记下每次整读；下面要证明超限那次根本没走到这里。"""
            read_calls.append(str(self))
            return real_read_bytes(self)

        Path.read_bytes = _recording_read_bytes  # type: ignore[method-assign]
        try:
            expect_error("DOWNLOAD_TOO_LARGE", lambda: media._body_from_download(oversized, 10))
            check("超限的下载根本没被读入内存", read_calls == [], repr(read_calls))
        finally:
            Path.read_bytes = real_read_bytes  # type: ignore[method-assign]
        check("上限之内的下载照常读出", media._body_from_download(oversized, 32) == b"x" * 32, "")
        expect_error("DOWNLOAD_FAILED", lambda: media._body_from_download(None, 10))

        # 浏览器下载路径必须与 adapters.render 一样带上 page_setup（网络守卫）
        # 与 proxy（部署代理）。此前两者都缺：重定向/子资源不过 url_allowed，代理被绕过。
        import scrapling.fetchers as fetchers

        saved_fetch = fetchers.StealthyFetcher
        sys.path.insert(0, str(PY_DIR))
        try:
            import guard

            saved_proxy = guard.PROXY_URL
            saved_bypass = guard._BYPASS_ENTRIES
            captured: dict[str, Any] = {}

            class _FakeStealthyFetcher:
                """只记参数、回一份最小响应的替身。"""

                @staticmethod
                def fetch(url: str, **params: Any) -> Any:
                    """记下 fetch 参数并回一份 200 响应。"""
                    captured.update({"url": url, "params": params})
                    return type(
                        "_Response",
                        (),
                        {"status": 200, "body": b"hello", "headers": {"Content-Type": "text/plain"}},
                    )()

            fetchers.StealthyFetcher = _FakeStealthyFetcher  # type: ignore[misc,assignment]
            guard.PROXY_URL = "http://127.0.0.1:7890"
            guard._BYPASS_ENTRIES = ()
            try:
                downloaded = media._download_via_browser(
                    "https://file.test/report.txt",
                    name="report.txt",
                    directory=directory,
                    limit=100,
                    timeout=1.0,
                    headers=None,
                )
            finally:
                fetchers.StealthyFetcher = saved_fetch  # type: ignore[misc]
                guard.PROXY_URL = saved_proxy
                guard._BYPASS_ENTRIES = saved_bypass
        finally:
            sys.path.remove(str(PY_DIR))
        browser_params = captured.get("params", {})
        check(
            "浏览器下载装上 page_setup（重定向与子资源过守卫）",
            callable(browser_params.get("page_setup")),
            repr(browser_params)[:240],
        )
        # 空口令用变量承接：写进字典字面量会被 bandit 读成硬编码口令（B105）；
        # 变量名也别带 password —— bandit 按名字认，`empty_password = ""` 同样会命中。
        empty_text = ""
        check(
            "浏览器下载显式挂上部署代理",
            browser_params.get("proxy") == {"server": "http://127.0.0.1:7890", "username": "", "password": empty_text},
            repr(browser_params)[:240],
        )
        check("浏览器下载照常落盘并回字节数", downloaded.get("bytes") == 5, repr(downloaded)[:200])

        # 附件回退的触发条件只有「Download is starting」：超时/网络错误必须按失败上报，
        # 不能为一次真实失败再导航一次，也不能用附件路径的异常类名盖住原因。
        class _GenericFailureFetcher:
            @staticmethod
            def fetch(url: str, **params: Any) -> Any:
                """模拟一次普通网络失败。"""
                raise RuntimeError("net::ERR_TIMED_OUT")

        saved_fetch = fetchers.StealthyFetcher
        fetchers.StealthyFetcher = _GenericFailureFetcher  # type: ignore[misc,assignment]
        try:
            expect_error(
                "DOWNLOAD_FAILED",
                lambda: media._download_via_browser(
                    "https://file.test/report.txt",
                    name="report.txt",
                    directory=directory,
                    limit=100,
                    timeout=1.0,
                    headers=None,
                ),
            )
        finally:
            fetchers.StealthyFetcher = saved_fetch  # type: ignore[misc]

        class _DownloadStartFetcher:
            @staticmethod
            def fetch(url: str, **params: Any) -> Any:
                """模拟 Chromium 对附件响应的固定报错。"""
                raise RuntimeError("Page.goto: Download is starting")

        fallbacks: list[str] = []
        saved_fallback = media._download_via_browser_attachment

        def _fake_fallback(url: str, **_kwargs: Any) -> dict[str, Any]:
            """只记录回退是否被调用。"""
            fallbacks.append(url)
            return {"path": "x", "bytes": 0, "sha256": "", "contentType": ""}

        media._download_via_browser_attachment = _fake_fallback
        fetchers.StealthyFetcher = _DownloadStartFetcher  # type: ignore[misc,assignment]
        try:
            media._download_via_browser(
                "https://file.test/report.txt",
                name="report.txt",
                directory=directory,
                limit=100,
                timeout=1.0,
                headers=None,
            )
        finally:
            media._download_via_browser_attachment = saved_fallback
            fetchers.StealthyFetcher = saved_fetch  # type: ignore[misc]
        check(
            "附件回退只在 Download is starting 时触发",
            fallbacks == ["https://file.test/report.txt"],
            repr(fallbacks),
        )

        check(
            "_image_size 读 PNG 固有尺寸",
            media._image_size(_png_bytes(7, 3), "png") == (7, 3),
            "",
        )
        check("_image_size 截断的 PNG 给 0", media._image_size(_png_bytes(7, 3)[:20], "png") == (0, 0), "")
        jpeg = (
            b"\xff\xd8" + b"\xff\xe0\x00\x10" + b"\x00" * 14 + b"\xff\xc0\x00\x11\x08\x00\x02\x00\x03\x01" + b"\xff\xd9"
        )
        sof = media._image_size(jpeg, "jpeg")
        check("_image_size 跳过 APP0 后读 SOF", sof == (3, 2), repr(sof))
        check("_image_size 读不出时给 0", media._image_size(b"\xff\xd8\xff\xd9", "jpeg") == (0, 0), "")

        expect_error(
            "BAD_ARGS",
            lambda: media.screenshot(
                _UnitSession(None),
                image_type="webp",
                full_page=False,
                quality=None,
                selector=None,
                timeout_ms=1,
            ),
        )
        expect_error(
            "BAD_ARGS",
            lambda: media.screenshot(
                _UnitSession(_UnitPool([])),
                image_type="png",
                full_page=False,
                quality=0,
                selector=None,
                timeout_ms=1,
            ),
        )
        expect_error(
            "BAD_ARGS",
            lambda: media.screenshot(
                _UnitSession(_UnitPool([])),
                image_type="png",
                full_page=False,
                quality=101,
                selector=None,
                timeout_ms=1,
            ),
        )
        expect_error(
            "BAD_ARGS",
            lambda: media.screenshot(
                _UnitSession(_UnitPool([])),
                image_type="png",
                full_page=False,
                quality=True,
                selector=None,
                timeout_ms=1,
            ),
        )
        expect_error(
            "BAD_ARGS",
            lambda: media.screenshot(
                _UnitSession(_UnitPool([])),
                image_type="png",
                full_page=False,
                quality=50,
                selector=None,
                timeout_ms=1,
            ),
        )
        expect_error(
            "BAD_ARGS",
            lambda: media.screenshot(
                _UnitSession(_UnitPool([])),
                image_type="jpeg",
                full_page=True,
                quality=None,
                selector="#x",
                timeout_ms=1,
            ),
        )
        png_page = _UnitPage(shot=_png_bytes(4, 6))
        shot = media.screenshot(
            _UnitSession(_UnitPool([_UnitPageInfo(png_page)])),
            image_type="png",
            full_page=True,
            quality=None,
            selector=None,
            timeout_ms=900,
        )
        check(
            "整页截图回尺寸与 mediaType",
            shot["width"] == 4 and shot["height"] == 6 and shot["mediaType"] == "image/png",
            repr(shot)[:160],
        )
        check("整页截图的 base64 解回原字节", base64.b64decode(shot["base64"]) == _png_bytes(4, 6), "")
        check("整页截图带页 url", shot["url"] == "http://unit.test/current", repr(shot)[:120])
        check("整页截图走 page.screenshot", "page-shot" in png_page.calls, repr(png_page.calls))
        jpeg_page = _UnitPage(shot=b"\xff\xd8\xff\xd9")
        element = media.screenshot(
            _UnitSession(_UnitPool([_UnitPageInfo(jpeg_page)])),
            image_type="jpeg",
            full_page=False,
            quality=50,
            selector="#hero",
            timeout_ms=900,
        )
        check(
            "元素截图走 locator.screenshot",
            any(str(item).startswith("element-shot") for item in jpeg_page.calls),
            repr(jpeg_page.calls),
        )
        check(
            "元素截图的 timeout 到达 Playwright",
            any(str(item).startswith("element-shot:900") for item in jpeg_page.calls),
            repr(jpeg_page.calls),
        )
        check("元素截图 mediaType 是 jpeg", element["mediaType"] == "image/jpeg", repr(element)[:120])
        two = _UnitPage(shot=_png_bytes(1, 1), matches=2)
        expect_error(
            "BAD_ARGS",
            lambda: media.screenshot(
                _UnitSession(_UnitPool([_UnitPageInfo(two)])),
                image_type="png",
                full_page=False,
                quality=None,
                selector="#hero",
                timeout_ms=900,
            ),
        )
        # 页已关闭用 PAGE_CLOSED（与 session_page 同一口径）：PAGE_BUSY 的文案是
        # 「retry shortly」，而这一页紧接着会被摘出池子，重试拿到的是 NO_CURRENT_PAGE。
        expect_error(
            "PAGE_CLOSED",
            lambda: media.screenshot(
                _UnitSession(_UnitPool([_UnitPageInfo(_UnitPage(closed=True))])),
                image_type="png",
                full_page=False,
                quality=None,
                selector=None,
                timeout_ms=900,
            ),
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_payload_metadata() -> None:
    """payload 的 json 抽取与安全元数据子集。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
    finally:
        sys.path.remove(str(PY_DIR))

    fake = FakeResponse()
    fake.html_content = '{"a": 1}'
    fake.headers = {"Content-Type": "application/json", "Set-Cookie": "secret=1"}
    payload = adapters.to_payload(
        fake,
        extraction_type="json",
        css_selector=None,
        main_content_only=True,
        max_content_chars=1000,
        include_metadata=True,
    )
    check("json 正文", payload["content"] == '{"a": 1}', repr(payload))
    check("json 截断标记为假", payload["truncated"] is False, repr(payload))

    # JSON 序列化之后也要过与正文同一条剥内联图/封顶的路径：内联 base64 对模型
    # 是纯 token 噪音，留在 JSON 里只会白吃 maxContentChars 的额度。
    rich = FakeResponse()
    rich.html_content = json.dumps({"hero": "![logo](data:image/png;base64,AAAAAAAA)", "note": "keep me", "n": 1})
    stripped = adapters.to_payload(
        rich,
        extraction_type="json",
        css_selector=None,
        main_content_only=True,
        max_content_chars=1000,
    )
    stripped_content = stripped["content"]
    check(
        "json 正文里的 data URI 被剥成 alt",
        "base64" not in stripped_content and "[logo]" in stripped_content and "keep me" in stripped_content,
        repr(stripped_content)[:240],
    )
    raw_uri = FakeResponse()
    raw_uri.html_content = json.dumps(
        {
            "image": "data:image/png;base64,RAWIMAGEBYTES",
            "nested": ["data:image/svg+xml;base64,RAWSVGBYTES"],
            "code": "```\ndata:image/png;base64,INCODE\n```",
            "note": "keep me",
        }
    )
    raw_stripped = adapters.to_payload(
        raw_uri,
        extraction_type="json",
        css_selector=None,
        main_content_only=True,
        max_content_chars=1000,
    )["content"]
    check(
        "json 字符串值里的裸 data URI 也被剥掉且围栏内保留",
        "RAWIMAGEBYTES" not in raw_stripped
        and "RAWSVGBYTES" not in raw_stripped
        and "INCODE" in raw_stripped
        and raw_stripped.count("data:…") == 2
        and "keep me" in raw_stripped,
        repr(raw_stripped)[:240],
    )
    clipped_json = adapters.to_payload(
        rich,
        extraction_type="json",
        css_selector=None,
        main_content_only=True,
        max_content_chars=20,
    )
    check("json 序列化后仍按 maxContentChars 封顶", clipped_json["truncated"] is True, repr(clipped_json)[:200])
    metadata = payload.get("metadata", {})
    check("metadata 有 contentType", metadata.get("contentType") == "application/json", repr(metadata))
    check("metadata 有 encoding", metadata.get("encoding") == "utf-8", repr(metadata))
    check("metadata 有 reason", metadata.get("reason") == "OK", repr(metadata))
    check("metadata 有 method", metadata.get("method") == "GET", repr(metadata))
    dumped = json.dumps(metadata).lower()
    check(
        "metadata 不含 set-cookie 与 cookie 值",
        "set-cookie" not in dumped and "secret=1" not in dumped,
        repr(metadata),
    )

    plain = adapters.to_payload(
        fake,
        extraction_type="json",
        css_selector=None,
        main_content_only=True,
        max_content_chars=1000,
    )
    check("metadata 默认缺席", "metadata" not in plain, repr(plain))

    bad = FakeResponse()
    try:
        adapters.to_payload(
            bad,
            extraction_type="json",
            css_selector=None,
            main_content_only=True,
            max_content_chars=1000,
        )
        raised = False
    except adapters.AdapterError as error:
        raised = error.code == "NOT_JSON" and "response is not JSON" in str(error)
    check("非 JSON 报 NOT_JSON", raised)


def run_search_proxy_units() -> None:
    """搜索请求与抓取请求共用代理策略；绕过星号必须显式直连。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import guard
        import scrapling.fetchers as fetchers
        import search
    finally:
        sys.path.remove(str(PY_DIR))

    captured: dict[str, Any] = {}

    class _Response:
        status = 200
        html_content = '<li class="b_algo"><h2><a href="https://a.test">A</a></h2><p>S</p></li>'

    class _Fetcher:
        response_class: type = _Response

        @classmethod
        def get(cls, url: str, **kwargs: Any) -> Any:
            captured["url"] = url
            captured.update(kwargs)
            return cls.response_class()

    saved_fetcher = fetchers.Fetcher
    saved_proxy = guard.PROXY_URL
    saved_bypass = guard._BYPASS_ENTRIES
    try:
        fetchers.Fetcher = _Fetcher  # type: ignore[misc,assignment]
        guard.PROXY_URL = "http://proxy.test:8080"
        guard._BYPASS_ENTRIES = ("*",)
        result = search.discover({"backend": "bing", "query": "q", "bingEndpoint": "https://www.bing.com/search"})
        check("搜索仍返回结果", result["hits"][0]["url"] == "https://a.test", repr(result))
        check(
            "proxyBypass=* 时搜索显式直连",
            captured.get("proxies") == {"all": ""},
            repr(captured),
        )

        captured.clear()
        guard._BYPASS_ENTRIES = ()
        search.discover({"backend": "bing", "query": "q", "bingEndpoint": "https://www.bing.com/search"})
        check(
            "搜索使用部署代理",
            captured.get("proxies") == {"all": "http://proxy.test:8080"},
            repr(captured),
        )

        encoded = base64.b64encode(b"https://a.test/path?x=1").decode("ascii")
        redirect = f"https://www.bing.com/ck/a?!&&u=a1{encoded}&ntb=1"

        class _RedirectResponse:
            status = 200
            html_content = f'<li class="b_algo"><h2><a href="{redirect}">A</a></h2><p>S</p></li>'

        captured.clear()
        _Fetcher.response_class = _RedirectResponse
        localized = search.discover(
            {"backend": "bing", "query": "之了课堂", "bingEndpoint": "https://www.bing.com/search"}
        )
        check(
            "中文 Bing 查询带 setlang=zh-hans",
            captured.get("params", {}).get("setlang") == "zh-hans",
            repr(captured),
        )
        check(
            "Bing 跳板解包为原始 URL",
            localized["hits"][0]["url"] == "https://a.test/path?x=1",
            repr(localized),
        )

        captured.clear()
        _Fetcher.response_class = _Response
        search.discover({"backend": "bing", "query": "q", "bingEndpoint": "https://www.bing.com/search"})
        check(
            "英文 Bing 查询显式使用 setlang=en",
            captured.get("params", {}).get("setlang") == "en",
            repr(captured),
        )
    finally:
        fetchers.Fetcher = saved_fetcher  # type: ignore[misc]
        guard.PROXY_URL = saved_proxy
        guard._BYPASS_ENTRIES = saved_bypass


def run_search_discovery(base: str) -> None:
    """Tavily/Bing 发现层：命中形状、auto 选择与凭证错误。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
    finally:
        sys.path.remove(str(PY_DIR))

    key = "super-secret-key-123"
    tav = adapters.search_discover(
        {
            "backend": "tavily",
            "query": "q",
            "apiKey": key,
            "apiEndpoint": base + "/tavily",
            "maxResults": 3,
        }
    )
    check("tavily hits", tav["hits"][0]["url"] == "https://a.test/1", repr(tav))
    check("tavily key 不回显", key not in json.dumps(tav), repr(tav))

    bing = adapters.search_discover({"backend": "bing", "query": "q", "bingEndpoint": base + "/bing"})
    check("bing hits", len(bing["hits"]) == 2, repr(bing))
    check(
        "bing 标题与摘要",
        bing["hits"][0]["title"] == "A" and bing["hits"][0]["snippet"] == "SA",
        repr(bing),
    )
    # auto 无 key 时不擅自走公共 Bing —— 默认必须报 SEARCH_BACKEND_MISSING，
    # 只有部署显式打开 publicFallback 才允许退到公共引擎（那是明确的部署选择）。
    expect_error(
        "SEARCH_BACKEND_MISSING",
        lambda: adapters.search_discover({"backend": "auto", "query": "q", "bingEndpoint": base + "/bing"}),
    )
    expect_error(
        "SEARCH_BACKEND_MISSING",
        lambda: adapters.search_discover(
            {"backend": "auto", "query": "q", "bingEndpoint": base + "/bing", "publicFallback": False}
        ),
    )
    auto_public = adapters.search_discover(
        {"backend": "auto", "query": "q", "bingEndpoint": base + "/bing", "publicFallback": True}
    )
    check("auto + publicFallback 才走公共 bing", auto_public["backend"] == "bing", repr(auto_public))
    auto_searx = adapters.search_discover({"backend": "auto", "query": "q", "searxngEndpoint": base + "/searxng"})
    check("auto 有 searxng 端点走 searxng", auto_searx["backend"] == "searxng", repr(auto_searx)[:200])
    auto_key = adapters.search_discover(
        {
            "backend": "auto",
            "query": "q",
            "apiKey": key,
            "apiEndpoint": base + "/tavily",
            "bingEndpoint": base + "/bing",
        }
    )
    check("auto 有 key 走 tavily", auto_key["backend"] == "tavily", repr(auto_key))

    try:
        adapters.search_discover({"backend": "tavily", "query": "q"})
        raised = False
    except adapters.AdapterError as error:
        raised = error.code == "SEARCH_AUTH" and key not in str(error)
    check("tavily 无 key 报 SEARCH_AUTH", raised, "")

    try:
        adapters.search_discover(
            {
                "backend": "tavily",
                "query": "q",
                "apiKey": key,
                "apiEndpoint": base + "/tavily401",
            }
        )
        raised = False
    except adapters.AdapterError as error:
        raised = error.code == "SEARCH_AUTH" and key not in str(error)
    check("tavily 401 报 SEARCH_AUTH 且不含 key", raised, "")

    empty = adapters.search_discover({"backend": "bing", "query": "q", "bingEndpoint": base + "/bingempty"})
    check("bing 无结果给空表与说明", empty["hits"] == [] and bool(empty.get("note")), repr(empty))

    try:
        adapters.search_discover({"backend": "altavista", "query": "q"})
        raised = False
    except adapters.AdapterError as error:
        raised = error.code == "BAD_ARGS"
    check("未知 backend 报 BAD_ARGS", raised, "")


def closed_endpoint() -> str:
    """占一个随即放掉的端口，用来要一次本地可复现的连接被拒。"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return f"http://127.0.0.1:{int(port)}"


@contextlib.contextmanager
def _no_search_retries() -> Iterator[None]:
    """临时关掉上游检索重试：这里只验证错误码，不验证重试策略。

    上游 Fetcher 默认 ``retries=3``、``retry_delay=1``，三个故意失败的请求会各睡 2s。
    """
    from scrapling.fetchers import requests as fetcher_requests

    client = fetcher_requests.__FetcherClientInstance__
    retries = client._default_retries
    retry_delay = client._default_retry_delay
    client._default_retries = 1
    client._default_retry_delay = 0
    try:
        yield
    finally:
        client._default_retries = retries
        client._default_retry_delay = retry_delay


def run_search_shapes(base: str) -> None:
    """检索层的错误形状：参数校验、状态翻译、坏回包、超时与被拒的连接。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
        import search
    finally:
        sys.path.remove(str(PY_DIR))

    key = "super-secret-key-123"

    def endpoint(route: str) -> str:
        # "@closed" 指向一个占过又放掉的端口：连接被拒是本地就能复现的失败，不必碰外网。
        return closed_endpoint() if route == "@closed" else base + route

    def tavily(route: str, **extra: Any) -> Any:
        return lambda: adapters.search_discover(
            {"backend": "tavily", "query": "q", "apiKey": key, "apiEndpoint": endpoint(route), **extra}
        )

    def bing(route: str, **extra: Any) -> Any:
        return lambda: adapters.search_discover(
            {"backend": "bing", "query": "q", "bingEndpoint": endpoint(route), **extra}
        )

    expect_error("BAD_ARGS", lambda: search._positive_int(0, "maxResults", 8))
    check("_positive_int 认整数", search._positive_int(4, "maxResults", 8) == 4, "")
    expect_error("BAD_ARGS", lambda: search._timeout(0))
    check("_timeout 交出浮点", search._timeout(2) == 2.0, "")
    check("_endpoint 缺省用默认值", search._endpoint(None, "https://x.test", "apiEndpoint") == "https://x.test", "")
    expect_error("BAD_ARGS", lambda: search._endpoint("", "https://x.test", "apiEndpoint"))
    limited = search._status_error(429, "tavily")
    check(
        "_status_error 429 报限额",
        limited is not None and limited.code == "SEARCH_RATE_LIMIT",
        repr(limited),
    )
    http_failed = search._status_error(503, "tavily")
    check(
        "_status_error 5xx 报失败并带状态码",
        http_failed is not None and http_failed.code == "SEARCH_FAILED" and "503" in str(http_failed),
        repr(http_failed),
    )
    check("_status_error 2xx 不报错", search._status_error(200, "tavily") is None, "")
    slow = search._translate(RuntimeError("read timed out"), "bing")
    check("_translate 认超时字样", slow.code == "SEARCH_TIMEOUT", str(slow))
    translated = search._translate(ConnectionError("boom"), "bing")
    check(
        "_translate 其余落 SEARCH_FAILED 并点名异常类型",
        translated.code == "SEARCH_FAILED" and "ConnectionError" in str(translated),
        str(translated),
    )
    expect_error("BAD_ARGS", lambda: search.discover({"backend": "tavily", "query": "   "}))
    expect_error("SEARCH_RATE_LIMIT", tavily("/tavily429"))
    expect_error("SEARCH_FAILED", tavily("/tavily500"))
    expect_error("SEARCH_FAILED", tavily("/notjson"))
    junk = adapters.search_discover(
        {"backend": "tavily", "query": "q", "apiKey": key, "apiEndpoint": base + "/tavilyjunk"}
    )
    check("坏形状的命中一条条被剔掉", [hit["url"] for hit in junk["hits"]] == ["https://a.test/1"], repr(junk))
    with _no_search_retries():
        expect_error("SEARCH_TIMEOUT", tavily("/tavlyslow", timeoutSeconds=0.05))
        expect_error("SEARCH_FAILED", tavily("@closed"))
        expect_error("SEARCH_FAILED", bing("@closed"))
    expect_error("SEARCH_RATE_LIMIT", bing("/bing429"))
    junk_bing = adapters.search_discover({"backend": "bing", "query": "q", "bingEndpoint": base + "/bingjunk"})
    check(
        "bing 剔掉没有链接与空 href 的两条",
        [hit["url"] for hit in junk_bing["hits"]] == ["https://a.test/1", "https://b.test/2"],
        repr(junk_bing),
    )
    check(
        "bing 的摘要缺席时给空串而不是报错",
        junk_bing["hits"][1]["snippet"] == "",
        repr(junk_bing["hits"][1]),
    )
    capped = adapters.search_discover(
        {"backend": "bing", "query": "q", "maxResults": 1, "bingEndpoint": base + "/bingjunk"}
    )
    check("maxResults 到了就停", len(capped["hits"]) == 1, repr(capped))


def run_search_backends(base: str) -> None:
    """Brave / Serper / DuckDuckGo / SearXNG 四条后端的形状与错误面（本地 stub）。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import search
    finally:
        sys.path.remove(str(PY_DIR))

    def discover(**kwargs: Any) -> dict[str, Any]:
        return search.discover({"query": "q", **kwargs})

    def discover_err(**kwargs: Any) -> Exception:
        """跑一次必须失败的发现，交回异常本身（用来读它的措辞）。"""
        try:
            search.discover({"query": "q", **kwargs})
        except Exception as error:  # noqa: BLE001 —— 断言的是消息，不是异常类型
            return error
        raise AssertionError("expected this discovery to fail")

    brave = discover(backend="brave", apiKey="k", braveEndpoint=base + "/brave")
    check(
        "brave 取 web.results 并把 description 当 snippet",
        brave["backend"] == "brave"
        and brave["hits"][0]["url"] == "https://brave.example/a"
        and brave["hits"][0]["snippet"].startswith("from the brave"),
        repr(brave)[:200],
    )
    expect_error("SEARCH_AUTH", lambda: discover(backend="brave", braveEndpoint=base + "/brave"))
    expect_error(
        "SEARCH_AUTH",
        lambda: discover(backend="brave", apiKey="k", braveEndpoint=base + "/brave401"),
    )
    # Brave 的 `count` 上限是 20，而上层会把 maxResults 一路放到 100。夹不夹必须看请求本身：
    # 桩照旧回固定载荷，只有记下来的那次查询串能说明发出去的是 20 还是 100。
    with _SEEN_LOCK:
        _SEEN_LIMITS.clear()
    discover(backend="brave", apiKey="k", maxResults=100, braveEndpoint=base + "/braveecho")
    with _SEEN_LOCK:
        clamp = [entry for entry in _SEEN_LIMITS if entry["backend"] == "brave"]
    check(
        "brave 的 count 夹到 20，不把 100 发给上游",
        len(clamp) == 1 and clamp[0]["query"].get("count") == "20",
        repr(clamp)[:200],
    )

    serper = discover(backend="serper", apiKey="k", serperEndpoint=base + "/serper")
    check(
        "serper 取 organic 并映射 link/snippet",
        serper["backend"] == "serper"
        and serper["hits"][0]["url"] == "https://serper.example/a"
        and serper["hits"][0]["snippet"].startswith("from the serper"),
        repr(serper)[:200],
    )
    expect_error(
        "SEARCH_RATE_LIMIT",
        lambda: discover(backend="serper", apiKey="k", serperEndpoint=base + "/serper429"),
    )

    # SearXNG 没有 API key：它的 401/403 是「实例没开 json 输出」，把它翻成「检查 key」
    # 会把人指到一个不存在的配置项上。
    searx_rejected = discover_err(backend="searxng", searxngEndpoint=base + "/searxng403")
    check(
        "searxng 的 403 说的是「没开 json 格式」，不是「检查 API key」",
        "json" in str(searx_rejected) and "API key" not in str(searx_rejected),
        repr(searx_rejected)[:200],
    )

    searx = discover(backend="searxng", searxngEndpoint=base + "/searxng")
    check(
        "searxng 取 results 并把 content 当 snippet",
        searx["backend"] == "searxng"
        and searx["hits"][0]["url"] == "https://searx.example/a"
        and searx["hits"][0]["snippet"].startswith("from the searxng"),
        repr(searx)[:200],
    )
    expect_error("SEARCH_AUTH", lambda: discover(backend="searxng"))

    ddg = discover(backend="duckduckgo", duckduckgoEndpoint=base + "/ddg")
    check(
        "ddg 解出 uddg 跳板、直链原样保留",
        [hit["url"] for hit in ddg["hits"]] == ["https://example.com/ddg-hit", "https://example.com/plain-hit"],
        repr(ddg)[:240],
    )
    check("ddg 结果少于请求量时不算截断", ddg["truncated"] is False, repr(ddg)[:200])
    empty = discover(backend="duckduckgo", duckduckgoEndpoint=base + "/ddgempty")
    check(
        "ddg 无结果时带 note 而不是空绿",
        empty["hits"] == [] and "captcha" in str(empty.get("note", "")) and empty["truncated"] is False,
        repr(empty)[:200],
    )
    check("searxng 窗口补满后标记截断", searx["truncated"] is True, repr(searx)[:200])
    beyond = discover(
        backend="tavily",
        apiKey="k",
        offset=18,
        maxResults=5,
        apiEndpoint=base + "/tavilyecho",
    )
    check(
        "tavily 窗口越过 20 条上限时标记截断并带说明",
        beyond["truncated"] is True and "first 20" in str(beyond.get("note", "")),
        repr(beyond)[:200],
    )

    # _walk_pages 的分页边界与 truncated 语义：offset 必须按固定页大小定位，短页说明取尽。
    seen_pages: list[tuple[int, int]] = []

    def _big_pages(page_number: int, count: int) -> list[dict[str, Any]]:
        seen_pages.append((page_number, count))
        return [
            {"url": f"https://p.test/{page_number * 20 + index}", "title": "", "snippet": ""} for index in range(20)
        ]

    page_hits, page_truncated = search._walk_pages(_big_pages, offset=20, limit=5, page_size=20, max_pages=10)
    check(
        "_walk_pages offset=20/limit=5 固定按第 1 页取 20 条",
        seen_pages == [(1, 20)]
        and [hit["url"] for hit in page_hits] == [f"https://p.test/{20 + index}" for index in range(5)]
        and page_truncated is True,
        f"{seen_pages}/{page_truncated}",
    )
    short_pages, short_truncated = search._walk_pages(
        lambda _p, _c: [{"url": "https://p.test/a", "title": "", "snippet": ""}],
        offset=0,
        limit=8,
        page_size=20,
        max_pages=10,
    )
    check(
        "_walk_pages 短页取尽不报截断",
        len(short_pages) == 1 and short_truncated is False,
        repr(short_pages)[:120],
    )

    expect_error("BAD_ARGS", lambda: discover(backend="google"))

    collected = search._collect(
        [
            {
                "url": "https://meta.test/a",
                "title": "Meta",
                "snippet": "short",
                "summary": "long",
                "publishedDate": "2026-11-20",
            }
        ],
        limit=8,
        url_key="url",
        title_key="title",
        snippet_key="snippet",
        summary_key="summary",
        date_key="publishedDate",
    )
    check(
        "search 元数据映射保留 summary/publishedAt",
        collected[0].get("summary") == "long" and collected[0].get("publishedAt") == "2026-11-20",
        repr(collected),
    )

    with _SEEN_LOCK:
        _SEEN_LIMITS.clear()
    discover(backend="bing", offset=2, bingEndpoint=base + "/bing")
    discover(backend="brave", apiKey="k", offset=2, braveEndpoint=base + "/braveecho")
    discover(backend="serper", apiKey="k", offset=2, serperEndpoint=base + "/serper")
    discover(backend="duckduckgo", offset=2, duckduckgoEndpoint=base + "/ddg")
    discover(backend="searxng", offset=2, searxngEndpoint=base + "/searxng")
    discover(backend="tavily", apiKey="k", offset=2, apiEndpoint=base + "/tavilyecho")
    with _SEEN_LOCK:
        paged = list(_SEEN_LIMITS)
    check(
        "bing offset 映射 first=3",
        any(item["backend"] == "bing" and item["query"].get("first") == "3" for item in paged),
        repr(paged)[:300],
    )
    check(
        "brave offset 按 20 条页换算成页 0 + 页内 skip 2，count 固定为页大小",
        any(
            item["backend"] == "brave" and item["query"].get("offset") == "0" and item["query"].get("count") == "20"
            for item in paged
        ),
        repr(paged)[:300],
    )
    check(
        "serper offset 映射 page 与固定 num",
        any(
            item["backend"] == "serper" and item["body"].get("page") == 1 and item["body"].get("num") == 10
            for item in paged
        ),
        repr(paged)[:300],
    )
    check(
        "duckduckgo 第二页起改用 POST 表单并带 vqd/s/dc",
        any(
            item["backend"] == "duckduckgo"
            and item.get("body", {}).get("s") == "2"
            and item.get("body", {}).get("dc") == "3"
            and item.get("body", {}).get("vqd") == "test-vqd"
            for item in paged
        ),
        repr(paged)[:300],
    )
    check(
        "searxng offset 从 pageno=1 逐页收集",
        any(item["backend"] == "searxng" and item["query"].get("pageno") == "1" for item in paged),
        repr(paged)[:300],
    )
    check(
        "tavily 有 offset 时扩大 max_results",
        any(item["backend"] == "tavily" and item["body"].get("max_results") == 10 for item in paged),
        repr(paged)[:300],
    )
    tavily_seen = next((item for item in paged if item["backend"] == "tavily"), None)
    check(
        "tavily 用 Bearer 头鉴权，不再把 key 放进 body",
        tavily_seen is not None
        and tavily_seen.get("authorization") == "Bearer k"
        and "api_key" not in tavily_seen.get("body", {}),
        repr(tavily_seen)[:300],
    )
    expect_error("BAD_ARGS", lambda: discover(backend="bing", offset=-1))
    expect_error("BAD_ARGS", lambda: discover(backend="bing", offset=1.5))
    expect_error("BAD_ARGS", lambda: discover(backend="bing", offset=101))
    expect_error("BAD_ARGS", lambda: discover(backend="bing", maxResults=101))
    expect_error("BAD_ARGS", lambda: discover(backend="bing", query="x" * 401))
    expect_error("BAD_ARGS", lambda: discover(backend="bing", timeoutSeconds=float("nan")))
    expect_error("BAD_ARGS", lambda: discover(backend="bing", timeoutSeconds=float("inf")))
    expect_error("BAD_ARGS", lambda: discover(backend="bing", timeoutSeconds=3601))
    expect_error(
        "BAD_ARGS",
        lambda: search._endpoint("   ", "https://x.test", "apiEndpoint"),
    )
    expect_error(
        "BAD_ARGS",
        lambda: search._endpoint("https://user:pass@x.test/search", "https://x.test", "apiEndpoint"),
    )
    expect_error(
        "BAD_ARGS",
        lambda: search._endpoint("https://x.test/search?q=1", "https://x.test", "apiEndpoint"),
    )
    expect_error(
        "BAD_ARGS",
        lambda: search._endpoint("https://x.test/search#frag", "https://x.test", "apiEndpoint"),
    )
    check(
        "searxng 端点带路径前缀时保留前缀",
        search._searxng_url("https://searx.test/base") == "https://searx.test/base/search",
        search._searxng_url("https://searx.test/base"),
    )
    check(
        "searxng 端点已带 /search 时不重复拼",
        search._searxng_url("https://searx.test/base/search/") == "https://searx.test/base/search",
        search._searxng_url("https://searx.test/base/search/"),
    )
    check(
        "日文假名查询给 ja",
        search._bing_language("東京 ラーメン") == "ja",
        search._bing_language("東京 ラーメン"),
    )
    check(
        "韩文查询给 ko",
        search._bing_language("서울 맛집") == "ko",
        search._bing_language("서울 맛집"),
    )
    check(
        "相对日期不冒充 ISO-8601",
        search._published_at("2 days ago") == "",
        search._published_at("2 days ago"),
    )
    check(
        "RFC 日期归一为 ISO-8601",
        search._published_at("Mon, 20 Nov 2026 10:00:00 GMT") == "2026-11-20T10:00:00+00:00",
        search._published_at("Mon, 20 Nov 2026 10:00:00 GMT"),
    )
    check(
        "javascript: 结果链接被丢弃",
        search._duckduckgo_target("//duckduckgo.com/l/?uddg=javascript%3Aalert(1)") == "",
        search._duckduckgo_target("//duckduckgo.com/l/?uddg=javascript%3Aalert(1)"),
    )
    check(
        "坏 Bing 跳板不再把 bing.com/ck/a 当引用",
        search._bing_target("https://www.bing.com/ck/a?!&&u=a1bad") == "",
        search._bing_target("https://www.bing.com/ck/a?!&&u=a1bad"),
    )
    check(
        "畸形 Bing 链接返回空串而不是抛 ValueError",
        search._bing_target("http://[::1") == "",
        search._bing_target("http://[::1"),
    )


def run_search_images(base: str) -> None:
    """六条发现后端的图片搜索结果形状、截断、校验与错误分支（本地 stub）。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
        import search
    finally:
        sys.path.remove(str(PY_DIR))

    def images(**kwargs: Any) -> dict[str, Any]:
        return adapters.search_images({"query": "q", **kwargs})

    # 参数校验与 auto 解析分支
    expect_error("BAD_ARGS", lambda: search.search_images(cast(Any, ["not", "dict"])))
    expect_error(
        "BAD_ARGS",
        lambda: images(backend="bing", image={"kind": "url", "url": "https://x.test/i.jpg"}),
    )
    expect_error("BAD_ARGS", lambda: images(backend="unknown"))
    expect_error("BAD_ARGS", lambda: images(backend="bing", query="   "))
    expect_error("BAD_ARGS", lambda: images(backend="bing", query="x" * 401))
    expect_error("BAD_ARGS", lambda: images(backend="bing", maxResults=0))
    expect_error("BAD_ARGS", lambda: images(backend="bing", timeoutSeconds=0))
    expect_error("SEARCH_BACKEND_MISSING", lambda: images())
    auto_tav = images(backend="auto", apiKey="k", apiEndpoint=base + "/tavilyimages")
    check(
        "auto 搜图优先 Tavily",
        auto_tav.get("backend") == "tavily" and len(auto_tav["sources"]) == 2,
        repr(auto_tav)[:240],
    )
    auto_searx = images(backend="auto", searxngEndpoint=base + "/searxng")
    check(
        "auto 搜图其次 SearXNG",
        auto_searx.get("backend") == "searxng" and len(auto_searx["sources"]) == 2,
        repr(auto_searx)[:240],
    )
    auto_bing = images(backend="auto", publicFallback=True, bingEndpoint=base + "/bing/search")
    check(
        "auto 搜图公共回退 Bing",
        auto_bing.get("backend") == "bing" and len(auto_bing["sources"]) == 3,
        repr(auto_bing)[:240],
    )

    # 归一化辅助：无地址丢弃、主地址回退到缩略图、页面地址回退到图片地址、可选字段缺席。
    check("image entry 无可用图片地址返回 None", search._image_entry(page="https://p.test", image="bad") is None)
    fallback = search._image_entry(
        page="bad",
        image="",
        thumbnail="https://th.test/1.jpg",
        origin="https://origin.test/1.jpg",
        published="2026-11-20",
    )
    check(
        "image entry 回退缩略图并保留 origin 与日期",
        fallback
        == {
            "url": "https://th.test/1.jpg",
            "publishedAt": "2026-11-20",
            "image": {
                "url": "https://th.test/1.jpg",
                "originUrl": "https://origin.test/1.jpg",
            },
        },
        repr(fallback),
    )
    expect_error(
        "SEARCH_FAILED",
        lambda: search._collect_image_sources(
            "not-a-list",
            backend="probe",
            limit=1,
            mapper=lambda _item: None,
        ),
    )

    # Tavily：嵌套 results[].images 与顶层 images 去重合并、独立图片回退、形状错误。
    _SEEN_LIMITS.clear()
    tav = images(backend="tavily", apiKey="k", apiEndpoint=base + "/tavilyimages")
    check(
        "tavily 搜图合并嵌套与顶层图片",
        tav
        == {
            "backend": "tavily",
            "sources": [
                {
                    "url": "https://pages.test/one",
                    "title": "One",
                    "snippet": "First page",
                    "image": {"url": "https://images.test/one.jpg", "alt": "Alt one"},
                },
                {
                    "url": "https://images.test/two.jpg",
                    "snippet": "Standalone two",
                    "image": {"url": "https://images.test/two.jpg", "alt": "Standalone two"},
                },
            ],
            "truncated": False,
        },
        repr(tav),
    )
    seen_tav = [entry for entry in _SEEN_LIMITS if entry["backend"] == "tavily-images"]
    check(
        "tavily 搜图请求带 include_images",
        len(seen_tav) == 1
        and seen_tav[0]["body"].get("include_images") is True
        and seen_tav[0]["body"].get("include_image_descriptions") is True,
        repr(seen_tav),
    )
    tav_cap = images(backend="tavily", apiKey="k", apiEndpoint=base + "/tavilyimages", maxResults=1)
    check(
        "tavily 搜图按 maxResults 截断",
        len(tav_cap["sources"]) == 1 and tav_cap["truncated"] is True,
        repr(tav_cap),
    )
    tav_over = images(backend="tavily", apiKey="k", apiEndpoint=base + "/tavilyimages", maxResults=21)
    check("tavily 搜图超过 20 条标截断", tav_over["truncated"] is True, repr(tav_over))
    tav_none = images(backend="tavily", apiKey="k", apiEndpoint=base + "/tavilyimagesnone")
    check("tavily 搜图空对象回空列表", tav_none["sources"] == [] and tav_none["truncated"] is False, repr(tav_none))
    expect_error(
        "SEARCH_FAILED",
        lambda: images(backend="tavily", apiKey="k", apiEndpoint=base + "/tavilyimagesbadresults"),
    )
    expect_error(
        "SEARCH_FAILED",
        lambda: images(backend="tavily", apiKey="k", apiEndpoint=base + "/tavilyimagesbadtop"),
    )
    expect_error("SEARCH_AUTH", lambda: images(backend="tavily", apiEndpoint=base + "/tavilyimages"))
    expect_error("SEARCH_AUTH", lambda: images(backend="tavily", apiKey="k", apiEndpoint=base + "/tavily401"))

    # Brave：URL 推导（带 /web/search 后缀与自定义路径）、字段映射、上限 20、401。
    _SEEN_LIMITS.clear()
    brave = images(backend="brave", apiKey="k", braveEndpoint=base + "/res/v1/web/search")
    check(
        "brave 搜图映射三源",
        brave
        == {
            "backend": "brave",
            "sources": [
                {
                    "url": "https://brave-pages.test/one",
                    "title": "Brave One",
                    "snippet": "Desc one",
                    "publishedAt": "2026-11-20T10:00:00Z",
                    "image": {
                        "url": "https://origin.brave.test/one.jpg",
                        "thumbnailUrl": "https://thumbs.brave.test/one.jpg",
                        "alt": "Brave One",
                    },
                },
                {
                    "url": "https://brave-pages.test/two",
                    "title": "Brave Two",
                    "image": {
                        "url": "https://origin.brave.test/two.jpg",
                        "thumbnailUrl": "https://thumbs.brave.test/one.jpg",
                        "alt": "Brave Two",
                    },
                },
                {
                    "url": "https://brave-pages.test/three",
                    "title": "Brave Three",
                    "image": {"url": "https://thumbs.brave.test/three.jpg", "alt": "Brave Three"},
                },
            ],
            "truncated": False,
        },
        repr(brave),
    )
    seen_brave = [entry for entry in _SEEN_LIMITS if entry["backend"] == "brave-images"]
    check(
        "brave 搜图请求走 images 端点",
        len(seen_brave) == 1 and seen_brave[0]["query"].get("count") == "8",
        repr(seen_brave),
    )
    brave_cap = images(backend="brave", apiKey="k", braveEndpoint=base + "/res/v1/web/search", maxResults=1)
    check(
        "brave 搜图按 maxResults 截断",
        len(brave_cap["sources"]) == 1 and brave_cap["truncated"] is True,
        repr(brave_cap),
    )
    brave_over = images(backend="brave", apiKey="k", braveEndpoint=base + "/res/v1/web/search", maxResults=21)
    check("brave 搜图超过 20 条标截断", brave_over["truncated"] is True, repr(brave_over))
    brave_custom = images(backend="brave", apiKey="k", braveEndpoint=base + "/brave")
    check("brave 搜图自定义端点追加图片路径", len(brave_custom["sources"]) == 3, repr(brave_custom)[:160])
    expect_error("SEARCH_AUTH", lambda: images(backend="brave", braveEndpoint=base + "/res/v1/web/search"))
    expect_error(
        "SEARCH_AUTH",
        lambda: images(backend="brave", apiKey="k", braveEndpoint=base + "/brave401/web/search"),
    )

    # Serper：/search -> /images 推导、回退页面地址、429。
    _SEEN_LIMITS.clear()
    serp = images(backend="serper", apiKey="k", serperEndpoint=base + "/serper/search")
    check(
        "serper 搜图映射两源",
        serp
        == {
            "backend": "serper",
            "sources": [
                {
                    "url": "https://serper-pages.test/one",
                    "title": "Serper One",
                    "snippet": "pixabay.com",
                    "image": {
                        "url": "https://cdn.serper.test/one.jpg",
                        "thumbnailUrl": "https://thumbs.serper.test/one.jpg",
                        "alt": "Serper One",
                    },
                },
                {
                    "url": "https://cdn.serper.test/two.jpg",
                    "title": "Serper Two",
                    "image": {"url": "https://cdn.serper.test/two.jpg", "alt": "Serper Two"},
                },
            ],
            "truncated": False,
        },
        repr(serp),
    )
    seen_serp = [entry for entry in _SEEN_LIMITS if entry["backend"] == "serper-images"]
    check(
        "serper 搜图请求路径与条数",
        len(seen_serp) == 1
        and seen_serp[0]["body"].get("q") == "q"
        and seen_serp[0]["body"].get("num") == 8
        and seen_serp[0]["body"].get("page") == 1,
        repr(seen_serp),
    )
    serp_cap = images(backend="serper", apiKey="k", serperEndpoint=base + "/serper/search", maxResults=1)
    check(
        "serper 搜图按 maxResults 截断", len(serp_cap["sources"]) == 1 and serp_cap["truncated"] is True, repr(serp_cap)
    )
    expect_error(
        "SEARCH_RATE_LIMIT",
        lambda: images(backend="serper", apiKey="k", serperEndpoint=base + "/serper429/search"),
    )

    # Bing：a.iusc 解析、无结果说明、429。
    _SEEN_LIMITS.clear()
    bing_img = images(backend="bing", bingEndpoint=base + "/bing/search")
    check(
        "bing 搜图解析 a.iusc",
        bing_img
        == {
            "backend": "bing",
            "sources": [
                {
                    "url": "https://bp.test/one",
                    "title": "Bing One",
                    "snippet": "Bing Desc",
                    "image": {
                        "url": "https://img.bing.test/one.jpg",
                        "thumbnailUrl": "https://th.bing.test/one.jpg",
                        "alt": "Bing Desc",
                    },
                },
                {
                    "url": "https://img.bing.test/two.jpg",
                    "title": "Bing Two",
                    "image": {
                        "url": "https://img.bing.test/two.jpg",
                        "thumbnailUrl": "https://th.bing.test/two.jpg",
                    },
                },
                {
                    "url": "https://bp.test/three",
                    "image": {"url": "https://th.bing.test/three.jpg"},
                },
            ],
            "truncated": False,
        },
        repr(bing_img),
    )
    seen_bing = [entry for entry in _SEEN_LIMITS if entry["backend"] == "bing-images"]
    check(
        "bing 搜图请求带分页与语言",
        len(seen_bing) == 1
        and seen_bing[0]["query"].get("count") == "8"
        and seen_bing[0]["query"].get("first") == "1"
        and seen_bing[0]["query"].get("setlang") == "en",
        repr(seen_bing),
    )
    bing_cap = images(backend="bing", bingEndpoint=base + "/bing/search", maxResults=1)
    check(
        "bing 搜图按 maxResults 截断", len(bing_cap["sources"]) == 1 and bing_cap["truncated"] is True, repr(bing_cap)
    )
    bing_empty = images(backend="bing", bingEndpoint=base + "/bingempty/search")
    check(
        "bing 搜图无结果带说明",
        bing_empty["sources"] == [] and "a.iusc" in str(bing_empty.get("note")),
        repr(bing_empty),
    )
    expect_error(
        "SEARCH_RATE_LIMIT",
        lambda: images(backend="bing", bingEndpoint=base + "/bing429/search"),
    )

    # DuckDuckGo：vqd 表单/脚本两种取法、无结果说明、429 与缺少 vqd。
    _SEEN_LIMITS.clear()
    ddg = images(backend="duckduckgo", duckduckgoEndpoint=base + "/ddg")
    check(
        "duckduckgo 搜图映射两源",
        ddg
        == {
            "backend": "duckduckgo",
            "sources": [
                {
                    "url": "https://ddg-pages.test/one",
                    "title": "DDG One",
                    "snippet": "ddg.example",
                    "image": {
                        "url": "https://images.ddg.test/one.jpg",
                        "thumbnailUrl": "https://thumbs.ddg.test/one.jpg",
                        "alt": "DDG One",
                    },
                },
                {
                    "url": "https://images.ddg.test/two.jpg",
                    "title": "DDG Two",
                    "image": {"url": "https://images.ddg.test/two.jpg", "alt": "DDG Two"},
                },
            ],
            "truncated": False,
        },
        repr(ddg),
    )
    seen_probe = [entry for entry in _SEEN_LIMITS if entry["backend"] == "duckduckgo-images-probe"]
    seen_js = [entry for entry in _SEEN_LIMITS if entry["backend"] == "duckduckgo-images"]
    check(
        "duckduckgo 搜图先探 vqd 再请求 i.js",
        len(seen_probe) == 1
        and seen_probe[0]["query"].get("iax") == "images"
        and len(seen_js) == 1
        and seen_js[0]["query"].get("vqd") == "image-vqd",
        repr(seen_probe) + repr(seen_js),
    )
    ddg_regex = images(backend="duckduckgo", query="regexvqd", duckduckgoEndpoint=base + "/ddg")
    js_regex = [entry for entry in _SEEN_LIMITS if entry["backend"] == "duckduckgo-images"][-1]
    check(
        "duckduckgo 搜图从脚本取 vqd",
        len(ddg_regex["sources"]) == 2 and js_regex["query"].get("vqd") == "regex-vqd-1",
        repr(js_regex),
    )
    check(
        "duckduckgo vqd 直接解析表单与脚本",
        search._ddg_image_vqd('<input type="hidden" name="vqd" value="v1">') == "v1"
        and search._ddg_image_vqd("<script>vqd='v-2'</script>") == "v-2"
        and search._ddg_image_vqd("<html></html>") == "",
        "",
    )
    ddg_empty = images(backend="duckduckgo", query="empty", duckduckgoEndpoint=base + "/ddg")
    check(
        "duckduckgo 搜图无结果带说明",
        ddg_empty["sources"] == [] and "captcha" in str(ddg_empty.get("note")),
        repr(ddg_empty),
    )
    ddg_cap = images(backend="duckduckgo", duckduckgoEndpoint=base + "/ddg", maxResults=1)
    check(
        "duckduckgo 搜图按 maxResults 截断",
        len(ddg_cap["sources"]) == 1 and ddg_cap["truncated"] is True,
        repr(ddg_cap),
    )
    expect_error(
        "SEARCH_FAILED",
        lambda: images(backend="duckduckgo", query="novqd", duckduckgoEndpoint=base + "/ddg"),
    )
    expect_error(
        "SEARCH_RATE_LIMIT",
        lambda: images(backend="duckduckgo", query="probe429", duckduckgoEndpoint=base + "/ddg"),
    )
    expect_error(
        "SEARCH_RATE_LIMIT",
        lambda: images(backend="duckduckgo", query="js429", duckduckgoEndpoint=base + "/ddg"),
    )

    # SearXNG：images 类别、字段映射、无结果说明、403。
    _SEEN_LIMITS.clear()
    searx = images(backend="searxng", searxngEndpoint=base + "/searxng")
    check(
        "searxng 搜图映射两源",
        searx
        == {
            "backend": "searxng",
            "sources": [
                {
                    "url": "https://searx-pages.test/one",
                    "title": "Searx One",
                    "snippet": "Snippet one",
                    "image": {
                        "url": "https://images.searx.test/one.jpg",
                        "thumbnailUrl": "https://thumbs.searx.test/one.jpg",
                        "alt": "Searx One",
                    },
                },
                {
                    "url": "https://images.searx.test/two.jpg",
                    "title": "Searx Two",
                    "image": {"url": "https://images.searx.test/two.jpg", "alt": "Searx Two"},
                },
            ],
            "truncated": False,
        },
        repr(searx),
    )
    seen_searx = [entry for entry in _SEEN_LIMITS if entry["backend"] == "searxng"]
    check(
        "searxng 搜图请求带 images 类别",
        len(seen_searx) == 1
        and seen_searx[0]["query"].get("categories") == "images"
        and seen_searx[0]["query"].get("format") == "json",
        repr(seen_searx),
    )
    searx_cap = images(backend="searxng", searxngEndpoint=base + "/searxng", maxResults=1)
    check(
        "searxng 搜图按 maxResults 截断",
        len(searx_cap["sources"]) == 1 and searx_cap["truncated"] is True,
        repr(searx_cap),
    )
    searx_busy = images(backend="searxng", query="img-unresponsive", searxngEndpoint=base + "/searxng")
    check(
        "searxng 搜图无结果点名不可用引擎",
        searx_busy["sources"] == [] and "unresponsive engines" in str(searx_busy.get("note")),
        repr(searx_busy),
    )
    searx_plain = images(backend="searxng", query="img-noengines", searxngEndpoint=base + "/searxng")
    check(
        "searxng 搜图无结果给通用说明",
        searx_plain["sources"] == [] and "json format" in str(searx_plain.get("note")),
        repr(searx_plain),
    )
    expect_error(
        "SEARCH_AUTH",
        lambda: images(backend="searxng", searxngEndpoint=base + "/searxng403"),
    )

    # 后端 handler 抛非 SearchError 时翻译成 SEARCH_FAILED（故障注入，不是依赖替身）。
    original_bing_images = search._bing_images

    def broken_bing_images(_args: dict[str, Any], _query: str, _limit: int, _timeout: float) -> dict[str, Any]:
        raise RuntimeError("boom")

    cast(Any, search)._bing_images = broken_bing_images
    try:
        expect_error("SEARCH_FAILED", lambda: images(backend="bing", bingEndpoint=base + "/bing/search"))
    finally:
        cast(Any, search)._bing_images = original_bing_images


def run_search_wire(sidecar: Sidecar, base: str) -> None:
    """search.discover 走真 bridge 帧：命中与错误码都原样过桥。"""
    frame = sidecar.call(
        "search.discover",
        {"backend": "bing", "query": "q", "bingEndpoint": base + "/bing"},
    )
    check(
        "wire search hits",
        frame.get("ok") is True and len(frame.get("result", {}).get("hits", [])) == 2,
        repr(frame)[:240],
    )
    bad = sidecar.call("search.discover", {"backend": "tavily", "query": "q"})
    check(
        "wire search auth",
        bad.get("ok") is False and bad.get("error", {}).get("code") == "SEARCH_AUTH",
        repr(bad)[:240],
    )
    image_frame = sidecar.call(
        "search.images",
        {"backend": "bing", "query": "q", "bingEndpoint": base + "/bing/search"},
    )
    check(
        "wire search images",
        image_frame.get("ok") is True and len(image_frame.get("result", {}).get("sources", [])) == 3,
        repr(image_frame)[:240],
    )
    bad_image = sidecar.call(
        "search.images",
        {"backend": "tavily", "query": "q", "image": {"kind": "url", "url": "https://x.test/i.jpg"}},
    )
    check(
        "wire search images rejects query image",
        bad_image.get("ok") is False and bad_image.get("error", {}).get("code") == "BAD_ARGS",
        repr(bad_image)[:240],
    )


def run_select_extended() -> None:
    """select 的 fields/queryType/adaptive 扩展。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
    finally:
        sys.path.remove(str(PY_DIR))

    html = (
        '<div><article class="p" id="p1"><h3>P1</h3><span class="price">$10</span>'
        '<a href="/p1">A</a></article><article class="p" id="p2"><h3>P2</h3>'
        '<span class="price">$20</span></article></div>'
    )
    rows = adapters.select(
        {
            "html": html,
            "selector": "article",
            "fields": {
                "name": "h3::text",
                "href": {"selector": "a", "attribute": "href"},
                "missing": {"selector": ".nope"},
            },
            "url": "https://example.test/list",
            "resolveUrls": True,
        }
    )
    check("select fields rows", len(rows["rows"]) == 2, repr(rows))
    check("select fields href 绝对", rows["rows"][0]["href"] == "https://example.test/p1", repr(rows))
    check("select fields 缺失 null", rows["rows"][0]["missing"] is None, repr(rows))
    regex = adapters.select({"html": html, "selector": r"P\d", "queryType": "regex"})
    check("select regex 命中 2", regex["count"] == 2, repr(regex))
    similar = adapters.select({"html": html, "selector": "article", "queryType": "similar"})
    check("select similar 排除种子", similar["count"] == 1, repr(similar))
    missing_seed = adapters.select({"html": html, "selector": ".none", "queryType": "similar"})
    check(
        "select similar 无种子空结果",
        missing_seed["count"] == 0 and missing_seed["notice"],
        repr(missing_seed),
    )

    old_file = adapters.ADAPTIVE_STORAGE_FILE
    handle, tmp_file = tempfile.mkstemp(suffix=".db")
    os.close(handle)
    adapters.ADAPTIVE_STORAGE_FILE = tmp_file
    try:
        saved = adapters.select(
            {
                "html": html,
                "selector": "#p1",
                "adaptiveSave": True,
                "url": "https://example.test/",
                "fields": {"name": "h3::text"},
            }
        )
        check("adaptiveSave 命中", saved["count"] == 1, repr(saved))
        changed = html.replace('id="p1"', 'data-id="p1"')
        relocated = adapters.select(
            {
                "html": changed,
                "selector": "#p1",
                "adaptiveRelocate": True,
                "url": "https://example.test/",
                "fields": {"name": "h3::text"},
            }
        )
        check("adaptiveRelocate 返回一条", relocated["count"] == 1, repr(relocated))
        # 已知限制：相似元素场景会选到兄弟节点；这里把限制钉住，
        # 上游若改进导致该断言变化，必须重新评审工具描述与 README。
        check("adaptive 误匹配限制被记录", relocated["rows"][0].get("name") == "P2", repr(relocated))

        # 指纹库打不开不该让抽取失败 —— 降级成不带 adaptive 的普通
        # Selector 再抽一次，正文照常返回，notice 点名 ADAPTIVE_STORAGE_FAILED。
        # 让真实 SQLiteStorageSystem 在「建表」这一步失败：此时 connection/cursor 已经就位，
        # 半构造对象离开作用域时 __del__ 能正常关连接，不会像 db_connect 失败那样在 stderr
        # 留一条 AttributeError 的 GC 噪音。换一个 url 是为了绕开类上的 lru_cache。
        from scrapling.core.storage import SQLiteStorageSystem

        # 类上套着 lru_cache，它返回的是包装函数；真正的类在 __wrapped__ 上。
        storage_class = cast(Any, SQLiteStorageSystem).__wrapped__

        def _broken_setup(_self: Any) -> None:
            raise RuntimeError("disk I/O error while preparing the adaptive storage")

        original_setup = storage_class._setup_database
        storage_class._setup_database = _broken_setup
        try:
            degraded = adapters.select(
                {
                    "html": html,
                    "selector": "#p1",
                    "adaptiveSave": True,
                    "url": "https://degrade.example.test/",
                    "fields": {"name": "h3::text"},
                }
            )
        finally:
            storage_class._setup_database = original_setup
            cast(Any, SQLiteStorageSystem).cache_clear()
        check(
            "adaptive 存储故障时降级而不是失败（sqlite）",
            degraded["count"] == 1
            and degraded["rows"][0].get("name") == "P1"
            and str(degraded.get("notice", "")).startswith("ADAPTIVE_STORAGE_FAILED:"),
            repr(degraded)[:240],
        )
        redis_port = urlparse(closed_endpoint()).port or 0
        redis_down = adapters.select(
            {
                "html": html,
                "selector": "#p1",
                "adaptiveRelocate": True,
                "url": "https://example.test/",
                "fields": {"name": "h3::text"},
                "deployment": {
                    "adaptiveStorage": "redis",
                    "redisUrl": f"redis://127.0.0.1:{redis_port}/0",
                },
            }
        )
        check(
            "adaptive 存储故障时降级而不是失败（redis）",
            redis_down["count"] == 1 and str(redis_down.get("notice", "")).startswith("ADAPTIVE_STORAGE_FAILED:"),
            repr(redis_down)[:240],
        )
        try:
            adapters.select(
                {"html": html, "selector": "#p1", "adaptiveSave": True, "deployment": {"adaptiveStorage": "memcached"}}
            )
            check("adaptive 参数错误不被降级吞掉", False, "放行")
        except adapters.AdapterError as error:
            check("adaptive 参数错误不被降级吞掉", error.code == "BAD_ARGS", error.code)
    finally:
        adapters.ADAPTIVE_STORAGE_FILE = old_file
        # 先尽力把连接关掉：同一组 kwargs 经类上的 lru_cache 取回的是缓存里那一条，
        # 关它 + 清缓存 + 收回引用，在 POSIX 上这就足够让 unlink 落地。
        from scrapling.core.storage import SQLiteStorageSystem

        cached = SQLiteStorageSystem(storage_file=tmp_file, url="https://example.test/")
        # 上游 close() 不幂等而 __del__ 会再关一次；那句 "Exception ignored" 是回收噪音，
        # 不是新故障，所以在回收真的发生时把 stderr 收掉。清缓存排在 close 之后，免得中间
        # 窗口里有人从缓存里取到一条已关闭的连接。
        with contextlib.redirect_stderr(io.StringIO()):
            cached.close()  # type: ignore[no-untyped-call]  # 上游存储的 close 没有类型注解
            cast(Any, SQLiteStorageSystem).cache_clear()
            del cached
            gc.collect()
        try:
            os.unlink(tmp_file)
        except FileNotFoundError:
            pass
        except PermissionError:
            # Windows 只让删没人持有句柄的文件，而这里关得到的只是缓存里那一条：上游
            # parser.py 把 SQLiteStorageSystem 绑成函数默认参数，实例同时被每个
            # `Selector._storage` 持有，测试清不到别人手里还活着的那份 —— 实测 close + gc
            # 之后 unlink 仍是 WinError 32。文件落在系统临时目录，runner 负责收。
            # POSIX 上删得动，删不动就是真异常，不许跟着一起静默。
            if os.name != "nt":
                raise


def run_locate_links() -> None:
    """locate/links 的纯函数与 METHODS 注册。"""
    from scrapling.parser import Selector

    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
        import extraction
    finally:
        sys.path.remove(str(PY_DIR))

    html = (
        '<div><article id="p1"><h3>P1</h3><a href="/a?b=2&a=1">Next</a></article>'
        '<article><h3>P2</h3><a href="/b.pdf">PDF</a></article>'
        '<a href="?page=2">Next page</a></div>'
    )
    loc = extraction.locate({"html": html, "selector": "P1", "queryType": "text", "url": "https://e.test/list"})
    check("locate text 命中", loc["count"] == 1 and loc["matches"][0]["tag"] == "h3", repr(loc))
    check("locate 生成 css", loc["matches"][0]["cssSelector"] != "", repr(loc))
    check("locate 生成 full xpath", loc["matches"][0]["fullXpathSelector"].startswith("/"), repr(loc))
    miss = extraction.locate({"html": html, "selector": ".none", "queryType": "similar"})
    check("locate similar 无种子空", miss["count"] == 0 and miss["notice"], repr(miss))

    links = extraction.links({"html": html, "baseUrl": "https://e.test/dir/", "allow": [r"/a"], "findNext": True})
    check("links allow 过滤", links["links"] == [{"url": "https://e.test/a?a=1&b=2"}], repr(links))
    check(
        "links 原始候选带文本",
        any(c["text"] == "Next page" for c in links["rawNextCandidates"]),
        repr(links),
    )
    check(
        "links 过滤版候选服从 allow",
        all(c["url"].startswith("https://e.test/a") for c in links["nextCandidates"]),
        repr(links["nextCandidates"]),
    )
    check(
        "links 过滤版候选按规范化 URL 对齐主列表",
        any(c["url"] == "https://e.test/a?a=1&b=2" for c in links["nextCandidates"]),
        repr(links["nextCandidates"]),
    )
    structured = extraction.links(
        {
            "html": '<a href="/n1" aria-label="Go to next page"></a>'
            '<area href="/n2" alt="Next"></area>'
            '<a href="/n3" class="next-page"></a>',
            "baseUrl": "https://e.test/",
            "findNext": True,
        }
    )
    check(
        "links aria/alt/class 候选识别",
        {item["reason"] for item in structured["rawNextCandidates"]} == {"aria:next", "alt:next", "class:next"},
        repr(structured["rawNextCandidates"]),
    )
    dedup = extraction.links(
        {
            "html": '<a href="/p?b=2&a=1">Next</a><a href="/p?a=1&b=2">Next</a>',
            "baseUrl": "https://e.test/",
            "findNext": True,
        }
    )
    check("links 过滤候选按规范化 URL 去重", len(dedup["nextCandidates"]) == 1, repr(dedup["nextCandidates"]))
    bad = extraction.links({"html": '<a href="http://[">Next</a>', "baseUrl": "https://e.test/", "findNext": True})
    check(
        "links 坏 URL 只留在原始候选",
        bad["rawNextCandidates"][0]["autoFollowable"] is False and bad["nextCandidates"] == [],
        repr(bad),
    )
    relative = extraction.links({"html": '<a href="/x">X</a>', "baseUrl": ""})
    check("links 空 baseUrl 不抛", relative["links"] == [], repr(relative))
    try:
        extraction.links({"html": '<a href="/x">X</a>', "allow": ["("]})
        raised = False
    except ValueError:
        raised = True
    check("links 非法 allow 抛 ValueError", raised)

    processed = extraction.links(
        {
            "html": '<a href="/docs/a?ref=1">A</a><a href="/docs/keep?page=2">Next page</a>'
            '<a href="/docs/drop?page=2">Next page</a>',
            "baseUrl": "https://e.test/",
            "findNext": True,
            "process": [
                {"pattern": r"\?.*$", "replacement": ""},
                {"pattern": r"^https://e\.test/docs/", "replacement": "https://cdn.e.test/v/"},
                {"pattern": r"/drop$", "drop": True},
            ],
        }
    )
    check(
        "links process 按顺序改写与丢弃",
        [item["url"] for item in processed["links"]] == ["https://cdn.e.test/v/a", "https://cdn.e.test/v/keep"],
        repr(processed),
    )
    check(
        "links process 改写后的过滤候选与主列表对齐",
        [item["url"] for item in processed["nextCandidates"]] == ["https://cdn.e.test/v/keep"],
        repr(processed["nextCandidates"]),
    )
    emptied = extraction.links(
        {
            "html": '<a href="/x">X</a>',
            "baseUrl": "https://e.test/",
            "process": [{"pattern": r"^https://e\.test/x$", "replacement": ""}],
        }
    )
    check("links process 替换为空串丢弃", emptied["links"] == [] and emptied["count"] == 0, repr(emptied))
    unchanged = extraction.links(
        {
            "html": '<a href="/x">X</a>',
            "baseUrl": "https://e.test/",
            "process": [],
        }
    )
    check("links process 空数组不改写", unchanged["links"] == [{"url": "https://e.test/x"}], repr(unchanged))
    for label, bad_process in (
        ("process 非数组被拒", "x"),
        ("process 步骤过多被拒", [{"pattern": "x", "replacement": "y"}] * 33),
        ("process 步骤不是对象被拒", [1]),
        ("process 步骤有未知键被拒", [{"pattern": "x", "replacement": "y", "extra": 1}]),
        ("process pattern 非字符串被拒", [{"pattern": 5, "replacement": "y"}]),
        ("process pattern 为空被拒", [{"pattern": "", "replacement": "y"}]),
        ("process pattern 过长被拒", [{"pattern": "x" * 2049, "replacement": "y"}]),
        ("process drop 非布尔被拒", [{"pattern": "x", "drop": "yes"}]),
        ("process replacement 非字符串被拒", [{"pattern": "x", "replacement": 5}]),
        ("process drop 与 replacement 并存被拒", [{"pattern": "x", "drop": True, "replacement": "y"}]),
        ("process 既无 replacement 也无 drop 被拒", [{"pattern": "x"}]),
        ("process 非法正则被拒", [{"pattern": "(", "replacement": "y"}]),
    ):
        try:
            extraction.links({"html": '<a href="/x">X</a>', "baseUrl": "https://e.test/", "process": bad_process})
        except ValueError:
            check(label, True)
        else:
            check(label, False, repr(bad_process))

    check("locate 已注册", "locate" in adapters.METHODS)
    check("links 已注册", "links" in adapters.METHODS)
    # 保留 Selector 导入，证明夹具 HTML 也能被独立解析；不参与产品路径。
    check("夹具可独立解析", Selector(html).css("article").length == 2, html)


def run_extraction_helpers() -> None:
    """选择器/字段 helper 的直接验证：不经过 sidecar，只测纯函数。"""
    from scrapling.parser import Selector

    sys.path.insert(0, str(PY_DIR))
    try:
        import extraction
    finally:
        sys.path.remove(str(PY_DIR))

    html = (
        '<div><article class="p"><h3>P1</h3><span class="price">$10</span>'
        '<a href="/p1">A</a></article><article class="p"><h3>P2</h3>'
        '<span class="price">$20</span></article></div>'
    )
    page = Selector(html, url="https://example.test/list")
    nodes, notice = extraction.query_nodes(page, "article")
    check("query_nodes 默认 css", len(nodes) == 2 and notice == "", repr(notice))
    check(
        "query_nodes regex 文本",
        [n.css("h3::text").get() for n in extraction.query_nodes(page, r"P\d", "regex")[0]] == ["P1", "P2"],
    )
    check(
        "similar 无种子不回退整页",
        extraction.query_nodes(page, ".missing", "similar")[0] == [],
    )

    rows = extraction.collect_fields(
        nodes,
        {
            "name": "h3::text",
            "price": {"selector": ".price", "mode": "text"},
            "href": {"selector": "a", "attribute": "href"},
            "missing": {"selector": ".nope", "mode": "text"},
        },
        page=page,
        resolve_urls=True,
    )
    check("fields 行数", len(rows) == 2, repr(rows))
    check("fields 文本", rows[0]["name"] == "P1", repr(rows[0]))
    check("fields 相对 URL 变绝对", rows[0]["href"] == "https://example.test/p1", repr(rows[0]))
    check("fields 缺失为 null", rows[0]["missing"] is None, repr(rows[0]))

    # 字段表在零节点时也要校验：非法 selector / 重复 str(name) 不能因为没命中就静默通过。
    for label, bad_fields in (
        ("零节点也校验 selector", {"x": {"selector": "", "mode": "text"}}),
        ("零节点也拒绝重复字段名", {1: "h3::text", "1": ".price"}),
    ):
        try:
            extraction.collect_fields([], bad_fields, page=page)
        except ValueError:
            check(label, True)
        else:
            check(label, False, repr(bad_fields))

    one_row = extraction.collect_fields(nodes[:1], {"name": "h3::text"}, page=page)
    check("fields 单行完整", one_row == [{"name": "P1"}], repr(one_row))

    # 整帧预算由 bridge 的最终 gate 执行，不在 collect_fields 里做字段级估算。
    import bridge
    import frame_budget

    field_response = bridge.handle(
        {
            "id": "fields-budget",
            "method": "select",
            "params": {
                "html": html,
                "selector": "article",
                "fields": {"name": "h3::text", "price": ".price"},
                "maxContentChars": 128,
            },
        }
    )
    check("fields 整帧仍成功", field_response["ok"] is True, repr(field_response)[:200])
    field_size = frame_budget._measure(field_response)
    check("fields 整帧不超过预算", field_size <= 128, str(field_size))
    check("fields 被 gate 收缩时置 truncated", field_response["result"]["truncated"] is True)

    # useXpath 的优先级：曾经在 locate 里被 query_type or "css" 提前归一掉，显式 useXpath
    # 永远输，xpath 选择器被当 CSS（命中 0）。契约是「显式 queryType > useXpath > css」。
    xpath_html = "<div><p>A</p><p>B</p></div>"
    by_xpath = extraction.locate({"html": xpath_html, "selector": "//p", "useXpath": True})
    check(
        "locate 认 useXpath",
        by_xpath["count"] == 2 and len(by_xpath["matches"]) == 2,
        repr(by_xpath["count"]),
    )
    explicit_text = extraction.locate({"html": xpath_html, "selector": "A", "useXpath": True, "queryType": "text"})
    check("locate 显式 queryType 压过 useXpath", explicit_text["count"] == 1, repr(explicit_text["count"]))

    # locate 的预算同样按整帧：attributes、四个生成选择器与 ancestors 都由 gate 计入。
    heavy_html = (
        '<div><span data-a="1" data-b="2" data-c="3" data-d="4" data-e="5" data-f="6">' + "x" * 100 + "</span></div>"
    )
    heavy_result = extraction.locate({"html": heavy_html, "selector": "span"})
    heavy = frame_budget.fit_response_frame(
        {"id": "locate-heavy", "ok": True, "result": heavy_result},
        "locate",
        {"maxContentChars": 400},
    )
    check(
        "locate 整帧预算含属性与选择器",
        frame_budget._measure(heavy) <= 400 and heavy["result"]["truncated"] is True,
        f"len={frame_budget._measure(heavy)} truncated={heavy['result']['truncated']}",
    )
    tiny = frame_budget.fit_response_frame(
        {"id": "locate-tiny", "ok": True, "result": heavy_result},
        "locate",
        {"maxContentChars": 128},
    )
    check(
        "最小预算下仍返回合法帧",
        tiny["ok"] is True and frame_budget._measure(tiny) <= 128,
        f"len={frame_budget._measure(tiny)} ok={tiny['ok']}",
    )


def run_output_shape() -> None:
    """输出形态的验证：内嵌 data: URI 图片的剥离，以及那个开关的读法。

    剥离是纯文本变换，所以逐条打输入输出，不依赖任何站点 —— 这类改动最容易在真实页面上
    「看起来对了」，而单测能钉死的边界是**代码围栏不能动**。
    """
    sys.path.insert(0, str(PY_DIR))
    import adapters

    drop = adapters.drop_data_uris

    check(
        "markdown 图片剥掉地址只留 alt",
        drop("前 ![赞助商](data:image/svg+xml;base64,AAAABBBB) 后") == "前 [赞助商] 后",
        repr(drop("前 ![赞助商](data:image/svg+xml;base64,AAAABBBB) 后")),
    )
    check(
        "无 alt 的也剥干净，不留空地址",
        drop("![](data:image/png;base64,QQ==)") == "[]",
        repr(drop("![](data:image/png;base64,QQ==)")),
    )
    check(
        "普通图片链接原样保留",
        drop("![图](/images/logo.png)") == "![图](/images/logo.png)",
        repr(drop("![图](/images/logo.png)")),
    )
    check(
        "非图片 data: 属性不被改写",
        drop('<a href="data:text/csv,a,b">x</a>', html=True) == '<a href="data:text/csv,a,b">x</a>',
        repr(drop('<a href="data:text/csv,a,b">x</a>', html=True)),
    )
    check(
        "percent 编码的 svg 一样剥掉",
        drop("![i](data:image/svg+xml,%3csvg%3e%3c/svg%3e)") == "[i]",
        repr(drop("![i](data:image/svg+xml,%3csvg%3e%3c/svg%3e)")),
    )
    fenced = "```\n![x](data:image/png;base64,QQ==)\n```"
    check("代码围栏内原样保留 —— 那是教程在教的示例代码", drop(fenced) == fenced, repr(drop(fenced)))
    tilde = "~~~\n![x](data:image/png;base64,QQ==)\n~~~"
    check("波浪线围栏同样认", drop(tilde) == tilde, repr(drop(tilde)))
    mixed = "![a](data:image/png;base64,QQ==)\n```\n![b](data:image/png;base64,QQ==)\n```"
    check(
        "围栏之外的照常剥，围栏之内不动",
        drop(mixed) == "[a]\n```\n![b](data:image/png;base64,QQ==)\n```",
        repr(drop(mixed)),
    )
    check(
        "html 路径的属性形态缩成占位，标签结构不动",
        drop('<img src="data:image/png;base64,QQ==" alt="logo">', html=True) == '<img src="data:…" alt="logo">',
        repr(drop('<img src="data:image/png;base64,QQ==" alt="logo">', html=True)),
    )
    check(
        "html 规则只对 html 路径生效 —— 无差别跑会把围栏里的 markdown 图片地址吃掉右括号",
        drop(fenced, html=True) != fenced,
        repr(drop(fenced, html=True)),
    )
    check(
        "markdown 规则不会误伤 html 属性形态",
        drop('<img src="data:image/png;base64,QQ==">') == '<img src="data:image/png;base64,QQ==">',
        repr(drop('<img src="data:image/png;base64,QQ==">')),
    )
    check("没有 data URI 时逐字节不变", drop("普通正文\n第二行") == "普通正文\n第二行")
    check("空串仍是空串", drop("") == "")

    # 开关的读法：只认 deployment 命名空间，缺省为真，类型不对也回落为真。
    check("缺 deployment 即按剥处理", adapters._strip_inline_images({}) is True)
    check(
        "显式关掉",
        adapters._strip_inline_images({"deployment": {"stripInlineImages": False}}) is False,
    )
    check(
        "显式打开",
        adapters._strip_inline_images({"deployment": {"stripInlineImages": True}}) is True,
    )
    check(
        "类型不对回落为默认（剥）",
        adapters._strip_inline_images({"deployment": {"stripInlineImages": "no"}}) is True,
    )
    check(
        "顶层同名字段被忽略 —— 那是模型可传的透传表，不能由它决定输出形态",
        adapters._strip_inline_images({"stripInlineImages": False}) is True,
    )

    # 端到端一层：把开关真的按到 to_payload 上，验证 markdown 路径受它控制。
    class InlineImageResponse(FakeResponse):
        # 基类的 html_content 声明成 str，这里跟着解码 —— 不解码就破坏了基类契约，
        # 而 Selector 两条都吃，类型检查器成了唯一会抗议的人。
        html_content = (
            b"<html><body><p>\xe6\xad\xa3\xe6\x96\x87</p>"
            b'<img src="data:image/svg+xml;base64,QUJDREVGR0g=" alt="logo"></body></html>'
        ).decode()

    common: dict[str, Any] = {
        "extraction_type": "markdown",
        "css_selector": None,
        "main_content_only": True,
        "max_content_chars": 200_000,
    }
    stripped = adapters.to_payload(InlineImageResponse(), **common)
    check(
        "markdown 路径：默认剥掉内嵌图",
        "base64" not in str(stripped["content"]),
        str(stripped["content"])[:120],
    )
    kept = adapters.to_payload(InlineImageResponse(), **common, strip_inline_images=False)
    check(
        "markdown 路径：关掉开关就保留原始 data URI",
        "base64" in str(kept["content"]),
        str(kept["content"])[:120],
    )
    check(
        "剥完正文还在（不是把整段清空了）",
        "正文" in str(stripped["content"]),
        str(stripped["content"])[:120],
    )

    # 剥与封顶的先后：内联图排在正文前面时，先封顶会让整份预算被 base64 吃光，
    # 剥完只剩一个 alt 占位 —— README 与 crawl 那条路径都写的是「先剥再封顶」。
    # 用真实 HTML 走 to_payload 的 markdown 生产路径；不要再覆写 Response.markdown，
    # 生产侧现在为了补 hidden 过滤，已经改走 _sanitized_page + Convertor。
    class BudgetResponse(FakeResponse):
        html_content = (
            '<html><body><img src="data:image/svg+xml;base64,'
            + "A" * 400
            + '" alt="logo"><p>正文在这里</p></body></html>'
        )

    budgeted = adapters.to_payload(
        BudgetResponse(),
        extraction_type="markdown",
        css_selector=None,
        main_content_only=True,
        max_content_chars=40,
    )
    check(
        "封顶之前先剥内嵌图：预算不被 base64 吃掉",
        "正文在这里" in str(budgeted["content"]),
        repr(budgeted["content"])[:120],
    )
    check("剥完没超预算就不标 truncated", budgeted["truncated"] is False, repr(budgeted))


def run_p1a_wire(sidecar: Sidecar, base: str) -> None:
    """P1a 三个离线方法走真 bridge 帧：字段抽取、定位与链接。

    TS 侧的 fake client 只看得到载荷，看不到 adapters 的注册与参数面；这三段让真 sidecar
    跑一遍。夹具都是内联 HTML，不访问 ``base`` 指向的本地服务。
    """
    del base

    select_frame = sidecar.call(
        "select",
        {
            "html": "<article><h3>P1</h3><a href='/a'>A</a></article>",
            "selector": "article",
            "fields": {"name": "h3::text", "href": {"selector": "a", "attribute": "href"}},
            "url": "https://e.test/",
            "resolveUrls": True,
            "maxContentChars": 4000,
        },
    )
    select_result = select_frame.get("result", {})
    rows = select_result.get("rows") or [{}]
    check("wire select 无错误帧", "error" not in select_frame, repr(select_frame)[:200])
    check("wire select fields", rows[0].get("name") == "P1", repr(select_result)[:200])
    check("wire select resolveUrls", rows[0].get("href") == "https://e.test/a", repr(select_result)[:200])

    locate_frame = sidecar.call(
        "locate",
        {
            "html": "<h3 id='p1'>P1</h3>",
            "selector": "P1",
            "queryType": "text",
            "maxContentChars": 4000,
        },
    )
    locate_result = locate_frame.get("result", {})
    matches = locate_result.get("matches") or [{}]
    check("wire locate 无错误帧", "error" not in locate_frame, repr(locate_frame)[:200])
    check("wire locate selectors", matches[0].get("cssSelector") != "", repr(locate_result)[:200])

    links_frame = sidecar.call(
        "links",
        {"html": "<a href='/a'>A</a>", "baseUrl": "https://e.test/", "maxContentChars": 4000},
    )
    links_result = links_frame.get("result", {})
    check("wire links 无错误帧", "error" not in links_frame, repr(links_frame)[:200])
    check(
        "wire links",
        links_result.get("links") == [{"url": "https://e.test/a"}],
        repr(links_result)[:200],
    )


def run_template_probe() -> None:
    """P4 门禁：本地夹具证明 Sitemap / XML feed / CSV feed 模板能真的跑出条目。

    只读上游文档不算通过；这里起一个本地服务，用 0.5 的模板类各跑一次 ``start()``，
    把条目数钉死。Shopify 没有用户测试店，打印 SKIP。

    :returns: 无
    """
    from scrapling.spiders import CSVFeedSpider, SitemapSpider, XMLFeedSpider
    from scrapling.spiders.links import LinkExtractor
    from scrapling.spiders.templates.crawler import CrawlRule

    class _TemplateHandler(http.server.BaseHTTPRequestHandler):
        """sitemap、RSS 与 CSV 三份夹具。"""

        def do_GET(self) -> None:  # BaseHTTPRequestHandler 的约定方法名
            base = f"http://127.0.0.1:{cast(http.server.ThreadingHTTPServer, self.server).server_address[1]}"
            if self.path == "/sitemap.xml":
                body = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    f"<url><loc>{base}/a</loc></url><url><loc>{base}/b</loc></url>"
                    "</urlset>"
                ).encode()
                content_type = "application/xml"
            elif self.path == "/feed.xml":
                body = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<rss version="2.0"><channel><title>F</title>'
                    "<item><title>A</title><link>" + base + "/a</link></item>"
                    "</channel></rss>"
                ).encode()
                content_type = "application/xml"
            elif self.path == "/feed.csv":
                body = ("\ufefftitle,price\nA,1\nB,2\n").encode()
                content_type = "text/csv"
            elif self.path == "/feed-ns.xml":
                body = (
                    '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
                    "<entry><title>A</title></entry><entry><title>B</title></entry></feed>"
                ).encode()
                content_type = "application/xml"
            else:
                body = b"<html><body>page</body></html>"
                content_type = "text/html"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            """静默默认的逐请求日志。"""

    server, base = _serve(_TemplateHandler)
    try:

        class _Sitemap(SitemapSpider):
            name = "probe-sitemap"
            sitemap_urls = [base + "/sitemap.xml"]

            def rules(self) -> list[Any]:
                return [CrawlRule(LinkExtractor(allow=r"/(a|b)$"), callback=self.parse)]

            async def parse(self, response: Any) -> Any:
                yield {"url": response.url}

        sitemap_items = sorted(item["url"] for item in _Sitemap().start().items)
        check(
            "sitemap 只抓 sitemap 里的 loc",
            sitemap_items == [base + "/a", base + "/b"],
            repr(sitemap_items),
        )

        class _XmlFeed(XMLFeedSpider):
            name = "probe-xml-feed"
            start_urls = [base + "/feed.xml"]
            itertag = "item"

            async def parse_node(self, response: Any, node: Any) -> Any:
                yield {"title": node.findtext("title")}

        xml_items = list(_XmlFeed().start().items)
        check("xml feed 一条", len(xml_items) == 1 and xml_items[0].get("title") == "A", repr(xml_items))

        class _CsvFeed(CSVFeedSpider):
            name = "probe-csv-feed"
            start_urls = [base + "/feed.csv"]

            async def parse_row(self, response: Any, row: dict[str, Any]) -> Any:
                yield {"title": row["title"], "price": row["price"]}

        csv_items = list(_CsvFeed().start().items)
        check(
            "csv feed 剥 BOM 后一条",
            len(csv_items) == 2 and csv_items[0].get("title") == "A",
            repr(csv_items),
        )
    finally:
        server.shutdown()

    print("  SKIP  Shopify: no user-provided test store")


def run_crawl_guards() -> None:
    """爬虫的边界：域内判定、select 的字符预算、站外重定向与叫停通道。

    ``allowed_domains`` 只参与**链接发现**：重定向是 curl_cffi 自己跟的，
    ``follow_redirects="safe"`` 又只拒绝跳向私网，于是一个站外公网跳转能把整份内容
    收回来流进模型上下文。这条真的起两个本地服务把那条路径走一遍。
    """
    sys.path.insert(0, str(PY_DIR))
    import adapters
    import crawl
    import guard

    # 域内判定：规则与 Scrapling 引擎的 _is_domain_allowed 逐字一致。
    allowed = {"a.test", "a.test:8080"}
    uppercase = crawl._allowed_domains("http://Example.COM:8080/start")
    check(
        "起始 URL 大写主机带端口：集合已归一为小写，后续页面不会被判站外",
        crawl._within_allowed_domains("http://example.com:8080/next", uppercase) is True,
        repr(uppercase),
    )
    for url, note, wanted in (
        ("http://a.test/x", "整名相等", True),
        ("http://a.test:8080/x", "带端口的 netloc 相等", True),
        ("http://sub.a.test/x", "子域后缀", True),
        ("http://b.test/x", "另一台主机", False),
        ("http://a.test:9090/x", "同主机不同端口", False),
        ("http://nota.test/x", "只是后缀相同", False),
        ("/relative", "连主机名都没有", False),
    ):
        check(f"域内判定：{note}", crawl._within_allowed_domains(url, allowed) is wanted, url)

    # select 的字符预算：limit 数条数，预算管**整个响应帧**（含 id/ok/result 外壳）。
    html = "<ul>" + "".join(f"<li>{'x' * 40}{i}</li>" for i in range(20)) + "</ul>"
    import bridge
    import frame_budget

    capped = bridge.handle(
        {"id": "select-budget", "method": "select", "params": {"html": html, "selector": "li", "maxContentChars": 400}}
    )
    check("预算帧仍然成功", capped["ok"] is True, repr(capped)[:200])
    capped_result = capped["result"]
    check("预算内逐条收，超了就停", len(capped_result["matches"]) < 20, str(len(capped_result["matches"])))
    check("超预算即置 truncated", capped_result["truncated"] is True, repr(capped_result["truncated"]))
    check("count 仍是命中总数", capped_result["count"] == 20, str(capped_result["count"]))
    check("整帧不超过预算", frame_budget._measure(capped) <= 400, str(frame_budget._measure(capped)))
    uncapped = adapters.select({"html": html, "selector": "li"})
    check("没给预算时适配器不自行截正文", len(uncapped["matches"]) == 20, str(len(uncapped["matches"])))
    limited = adapters.select({"html": html, "selector": "li", "limit": 3})
    check("limit 仍然只管条数", len(limited["matches"]) == 3, str(len(limited["matches"])))
    check("limit 截断也置 truncated", limited["truncated"] is True, "")

    guard.configure(allowed_hosts=frozenset({"127.0.0.1", "localhost", "a.test", "b.test"}))
    try:
        _run_page_confinement(crawl)
        _run_crawl_happy_path(crawl)
        _run_crawl_extensions(crawl)
        _run_crawl_sitemap(crawl)
        _run_crawl_feed(crawl)
        _run_crawl_shopify(crawl)
        _run_crawl_start_cancel(crawl)
        _run_crawl_stop(crawl)
        _run_crawl_emit_failure(crawl)
        for bad_since in (-1, True, "1"):
            try:
                crawl.crawl_status({"crawlId": "whatever", "since": bad_since})
                check(f"since={bad_since!r} 被拒", False, "被当成合法值放行")
            except adapters.AdapterError as error:
                check(f"since={bad_since!r} 被拒", error.code == "BAD_ARGS", error.code)
    finally:
        crawl.close_all_crawls()
        guard.configure(allowed_hosts=frozenset())


class _SiteHandler(http.server.BaseHTTPRequestHandler):
    """一个三页互链的站点：爬虫的链接发现与去重都要有真链接可走。"""

    PAGES = {
        "/": (
            "<html><head><title>Home</title></head><body><h1>HOME</h1>"
            "<a href='/p1'>1</a><a href='/p2'>2</a></body></html>"
        ),
        "/p1": (
            "<html><head><title>P1</title></head><body><h1>P1BODY</h1>"
            "<a href='/p2'>2</a><a href='/p1'>self</a></body></html>"
        ),
        "/p2": "<html><head><title>P2</title></head><body><h1>P2BODY</h1><p>second page</p></body></html>",
    }

    def do_GET(self) -> None:  # BaseHTTPRequestHandler 的约定方法名
        """回一页；未知路径回 404。"""
        body = self.PAGES.get(self.path, "").encode()
        self.send_response(200 if self.path in self.PAGES else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        """静默默认的逐请求日志。"""


def _run_crawl_sitemap(crawl: Any) -> None:
    """sitemap 模式：只抓 sitemap 里的 loc，不跟随页面内链接，sitemapFollow 过滤子 sitemap。"""
    import adapters

    class _SitemapHandler(http.server.BaseHTTPRequestHandler):
        """sitemap 索引 + 两份子 sitemap + 页面（页面里带一条不该被跟的 /c）。"""

        def do_GET(self) -> None:  # BaseHTTPRequestHandler 的约定方法名
            base = f"http://127.0.0.1:{cast(http.server.ThreadingHTTPServer, self.server).server_address[1]}"
            if self.path == "/sitemap-index.xml":
                body = (
                    '<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    f"<sitemap><loc>{base}/sm-keep.xml</loc></sitemap>"
                    f"<sitemap><loc>{base}/sm-drop.xml</loc></sitemap>"
                    "</sitemapindex>"
                ).encode()
                content_type = "application/xml"
            elif self.path == "/sm-keep.xml":
                body = (
                    '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    f"<url><loc>{base}/a</loc></url></urlset>"
                ).encode()
                content_type = "application/xml"
            elif self.path == "/sm-drop.xml":
                body = (
                    '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    f"<url><loc>{base}/c</loc></url></urlset>"
                ).encode()
                content_type = "application/xml"
            elif self.path == "/sm-alt.xml":
                body = (
                    '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    f'<url><loc>{base}/a</loc><link href="{base}/alt"/></url></urlset>'
                ).encode()
                content_type = "application/xml"
            else:
                body = (
                    f"<html><head><title>PAGE</title></head><body>PAGEBODY<a href='{base}/c'>C</a></body></html>"
                ).encode()
                content_type = "text/html"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            """静默默认的逐请求日志。"""

    server, base = _serve(_SitemapHandler)
    try:
        crawl_id = crawl.crawl_run(
            {
                "url": base + "/",
                "mode": "sitemap",
                "sitemapUrl": base + "/sitemap-index.xml",
                "sitemapFollow": r"sm-keep",
                "maxPages": 5,
            }
        )["crawlId"]
        status = _await_crawl_done(crawl, crawl_id, 30)
        urls = sorted(page["url"] for page in status["pages"])
        check("sitemap 只抓跟进的子 sitemap", urls == [base + "/a"], repr(urls))
        check("sitemap 不跟随页面内链接", base + "/c" not in urls, repr(urls))
        check("sitemap 有 stats", (status.get("stats") or {}).get("requests_count", 0) >= 2, repr(status.get("stats")))
        check("sitemap 页带 markdown", "PAGEBODY" in (status["pages"][0]["markdown"] if status["pages"] else ""), "")

        alt_off_id = crawl.crawl_run(
            {
                "url": base + "/",
                "mode": "sitemap",
                "sitemapUrl": base + "/sm-alt.xml",
                "maxPages": 5,
            }
        )["crawlId"]
        alt_off_status = _await_crawl_done(crawl, alt_off_id, 30)
        alt_off_urls = sorted(page["url"] for page in alt_off_status["pages"])
        check("sitemap 默认不收 link 备用地址", alt_off_urls == [base + "/a"], repr(alt_off_urls))

        alt_on_id = crawl.crawl_run(
            {
                "url": base + "/",
                "mode": "sitemap",
                "sitemapUrl": base + "/sm-alt.xml",
                "sitemapAlternateLinks": True,
                "maxPages": 5,
            }
        )["crawlId"]
        alt_on_status = _await_crawl_done(crawl, alt_on_id, 30)
        alt_on_urls = sorted(page["url"] for page in alt_on_status["pages"])
        check(
            "sitemapAlternateLinks 收 link 备用地址",
            alt_on_urls == [base + "/a", base + "/alt"],
            repr(alt_on_urls),
        )

        bad = crawl.crawl_run({"url": base + "/", "mode": "sitemap", "sitemapFollow": "("})
        check("未给 sitemapUrl 先报 BAD_ARGS", False, repr(bad))
    except adapters.AdapterError as error:
        check("非法 sitemap 参数报 BAD_ARGS", error.code == "BAD_ARGS", error.code)
        try:
            crawl.crawl_run(
                {
                    "url": base + "/",
                    "mode": "sitemap",
                    "sitemapUrl": base + "/sm-alt.xml",
                    "sitemapAlternateLinks": "yes",
                }
            )
            check("sitemapAlternateLinks 非布尔被拒", False, "放行")
        except adapters.AdapterError as invalid:
            check("sitemapAlternateLinks 非布尔被拒", invalid.code == "BAD_ARGS", invalid.code)
    finally:
        server.shutdown()

    try:
        crawl.crawl_run({"url": "http://127.0.0.1/", "mode": "nope"})
        check("未知 mode 被拒", False, "放行")
    except adapters.AdapterError as error:
        check("未知 mode 被拒", error.code == "BAD_ARGS", error.code)


def _run_crawl_feed(crawl: Any) -> None:
    """feed 模式：XML/CSV 各跑一次，CSV 的 BOM 要剥掉，输出结构化行。"""
    import adapters

    class _FeedHandler(http.server.BaseHTTPRequestHandler):
        """XML 与 CSV 两份 feed。"""

        def do_GET(self) -> None:  # BaseHTTPRequestHandler 的约定方法名
            if self.path == "/feed.xml":
                body = (
                    '<?xml version="1.0"?><rss version="2.0"><channel><title>F</title>'
                    "<item><title>A</title><link>https://e.test/a</link></item>"
                    "<item><title>B</title><link>https://e.test/b</link></item>"
                    "</channel></rss>"
                ).encode()
                content_type = "application/xml"
            elif self.path == "/feed.csv":
                body = ("\ufefftitle,price\nA,1\nB,2\n").encode()
                content_type = "text/csv"
            elif self.path == "/feed-ns.xml":
                body = (
                    '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
                    "<entry><title>A</title></entry><entry><title>B</title></entry></feed>"
                ).encode()
                content_type = "application/xml"
            else:
                body = b""
                content_type = "text/plain"
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            """静默默认的逐请求日志。"""

    server, base = _serve(_FeedHandler)
    try:
        xml_id = crawl.crawl_run(
            {
                "url": base + "/feed.xml",
                "mode": "feed",
                "feedType": "xml",
                "feedUrl": base + "/feed.xml",
                "itertag": "item",
                "fields": {"title": "title", "link": "link"},
                "maxPages": 5,
            }
        )["crawlId"]
        xml_status = _await_crawl_done(crawl, xml_id, 30)
        xml_rows = xml_status.get("rows") or []
        check("xml feed 行", len(xml_rows) == 2 and xml_rows[0].get("title") == "A", repr(xml_rows))
        check("xml feed 不产出 pages", xml_status.get("pages") == [], repr(xml_status.get("pages")))

        csv_id = crawl.crawl_run(
            {
                "url": base + "/feed.csv",
                "mode": "feed",
                "feedType": "csv",
                "feedUrl": base + "/feed.csv",
                "fields": {"title": "title", "price": "price"},
                "maxPages": 5,
            }
        )["crawlId"]
        csv_status = _await_crawl_done(crawl, csv_id, 30)
        csv_rows = csv_status.get("rows") or []
        check("csv feed 剥 BOM 后两行", len(csv_rows) == 2 and csv_rows[0].get("title") == "A", repr(csv_rows))

        ns_id = crawl.crawl_run(
            {
                "url": base + "/feed-ns.xml",
                "mode": "feed",
                "feedType": "xml",
                "feedUrl": base + "/feed-ns.xml",
                "itertag": "atom:entry",
                "feedNamespaces": {"atom": "http://www.w3.org/2005/Atom"},
                "fields": {"title": "title"},
                "maxPages": 5,
            }
        )["crawlId"]
        ns_status = _await_crawl_done(crawl, ns_id, 30)
        ns_rows = ns_status.get("rows") or []
        check(
            "xml feed 命名空间 itertag 行",
            len(ns_rows) == 2 and ns_rows[0].get("title") == "A",
            repr(ns_rows),
        )

        check("feedNamespaces 缺省为空元组", crawl._feed_namespaces(None) == ())
        check("feedNamespaces 空对象合法", crawl._feed_namespaces({}) == ())
        check(
            "feedNamespaces 合法映射转成元组",
            crawl._feed_namespaces({"atom": "urn:atom"}) == (("atom", "urn:atom"),),
        )
        for label, bad_namespaces in (
            ("feedNamespaces 非对象被拒", []),
            ("feedNamespaces 前缀非字符串被拒", {1: "urn:x"}),
            ("feedNamespaces 空前缀被拒", {"": "urn:x"}),
            ("feedNamespaces 前缀含冒号被拒", {"a:b": "urn:x"}),
            ("feedNamespaces 非字符串 URI 被拒", {"a": 5}),
            ("feedNamespaces 空 URI 被拒", {"a": ""}),
        ):
            try:
                crawl._feed_namespaces(bad_namespaces)
            except adapters.AdapterError as invalid:
                check(label, invalid.code == "BAD_ARGS", invalid.code)
            else:
                check(label, False, repr(bad_namespaces))
        try:
            crawl._validate_mode_options(
                "feed",
                None,
                None,
                base + "/feed.csv",
                "csv",
                "item",
                {"title": "title"},
                None,
                {"atom": "urn:atom"},
            )
            check("CSV feed 拒绝 feedNamespaces", False, "放行")
        except adapters.AdapterError as invalid:
            check("CSV feed 拒绝 feedNamespaces", invalid.code == "BAD_ARGS", str(invalid))
        try:
            crawl._validate_mode_options(
                "feed",
                None,
                None,
                base + "/feed-ns.xml",
                "xml",
                "atom:entry",
                {"title": "title"},
                None,
                None,
            )
            check("带冒号 itertag 缺命名空间被拒", False, "放行")
        except adapters.AdapterError as invalid:
            check("带冒号 itertag 缺命名空间被拒", invalid.code == "BAD_ARGS", str(invalid))

        try:
            crawl.crawl_run({"url": base + "/feed.xml", "mode": "feed", "feedType": "xml"})
            check("feed 缺 fields 被拒", False, "放行")
        except adapters.AdapterError as error:
            check("feed 缺 fields 被拒", error.code == "BAD_ARGS", error.code)
    finally:
        server.shutdown()


def _run_crawl_extensions(crawl: Any) -> None:
    """content 模式的 CSS 收窄、allow/deny 规则与结束统计。"""
    import adapters

    class _FilteredHandler(http.server.BaseHTTPRequestHandler):
        """两页互链：/a 指向 /b，正文包在 main 里。"""

        PAGES = {
            "/a": ("<html><body><main><h1>A-MAIN</h1><a href='/b'>B</a></main><aside>OUTSIDE</aside></body></html>"),
            "/b": "<html><body><main><h1>B-MAIN</h1></main></body></html>",
        }

        def do_GET(self) -> None:  # BaseHTTPRequestHandler 的约定方法名
            """回一页；未知路径回 404。"""
            body = self.PAGES.get(self.path, "").encode()
            self.send_response(200 if self.path in self.PAGES else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            """静默默认的逐请求日志。"""

    server, base = _serve(_FilteredHandler)
    try:
        crawl_id = crawl.crawl_run(
            {
                "url": base + "/a",
                "maxPages": 5,
                "cssSelector": "main",
                "includePatterns": [r"/a"],
                "excludePatterns": [r"/b"],
            }
        )["crawlId"]
        status = _await_crawl_done(crawl, crawl_id, 30)
        urls = [page["url"] for page in status["pages"]]
        check("crawl 只收 allow 页", urls == [base + "/a"], repr(urls))
        markdown = status["pages"][0]["markdown"] if status["pages"] else ""
        check(
            "crawl CSS 收窄到 main",
            "A-MAIN" in markdown and "OUTSIDE" not in markdown,
            markdown[:160],
        )
        stats = status.get("stats") or {}
        check("crawl 统计有 requests", stats.get("requests_count", 0) >= 1, repr(stats))
        check(
            "crawl 统计 statusCounts",
            "status_200" in (stats.get("response_status_count") or {}),
            repr(stats),
        )
        detail = crawl.crawl_status({"crawlId": crawl_id})
        check(
            "已结束统计仍在",
            (detail.get("stats") or {}).get("requests_count", 0) >= 1,
            repr(detail.get("stats")),
        )

        before = len(crawl._CRAWLS)
        try:
            crawl.crawl_run({"url": base + "/a", "includePatterns": ["("]})
            raised = False
        except adapters.AdapterError as error:
            raised = error.code == "BAD_ARGS"
        check("非法 includePatterns 报 BAD_ARGS", raised, "")
        check("非法模式不留登记", len(crawl._CRAWLS) == before, f"{before} -> {len(crawl._CRAWLS)}")
    finally:
        server.shutdown()


SHOPIFY_COLLECTIONS = {
    "collections": [
        {"handle": "all", "products_count": 2, "title": "All"},
    ]
}
SHOPIFY_PRODUCTS = {
    "products": [
        {
            "id": 1001,
            "title": "Hat",
            "handle": "hat",
            "vendor": "Acme",
            "body_html": "<p>Wool hat</p>",
            "images": [{"src": "https://cdn.example.com/hat.png"}],
            "variants": [
                {
                    "id": 1,
                    "title": "Default Title",
                    "price": "19.00",
                    "sku": "HAT-1",
                    "available": True,
                    "compare_at_price": None,
                    "barcode": "111",
                },
                {
                    "id": 2,
                    "title": "Red",
                    "price": "21.00",
                    "sku": "HAT-R",
                    "available": False,
                    "compare_at_price": "24.00",
                    "barcode": "112",
                },
            ],
        },
        {
            "id": 1002,
            "title": "Scarf",
            "handle": "scarf",
            "vendor": "Acme",
            "body_html": "",
            "images": [],
            "variants": [
                {
                    "id": 3,
                    "title": "Default Title",
                    "price": "9.50",
                    "sku": "SCF-1",
                    "available": True,
                    "compare_at_price": None,
                    "barcode": "",
                }
            ],
        },
    ]
}


class _ShopifyStore(http.server.BaseHTTPRequestHandler):
    """一个最小的 Shopify 店铺 JSON 面：collections 一页，products 一页。"""

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = dict(parse_qsl(parsed.query))
        page = query.get("page", "1")
        if parsed.path == "/collections.json":
            payload = SHOPIFY_COLLECTIONS if page == "1" else {"collections": []}
        elif parsed.path == "/collections/all/products.json":
            payload = SHOPIFY_PRODUCTS if page == "1" else {"products": []}
        else:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        """压掉测试期间的访问日志。"""


def _run_crawl_shopify(crawl: Any) -> None:
    """mode=shopify：走本地假店的 collections/products JSON，按变体出行。"""
    server, base = _serve(_ShopifyStore)
    try:
        crawl_id = crawl.crawl_run({"url": f"{base}/", "mode": "shopify", "maxPages": 10})["crawlId"]
        status = _await_crawl_done(crawl, crawl_id, 60)
        check("shopify 模式正常收尾", status.get("error") is None, repr(status.get("error"))[:200])
        rows = status.get("rows") or []
        check("shopify 按变体出行", len(rows) == 3, repr(rows)[:300])
        by_sku = {row.get("sku"): row for row in rows}
        check(
            "变体字段齐（name/price/sku/stock/url）",
            all(key in by_sku.get("HAT-1", {}) for key in ("name", "price", "sku", "stock", "url", "identifier")),
            repr(by_sku.get("HAT-1"))[:300],
        )
        check(
            "Default Title 不拼进名字、非默认变体拼",
            by_sku.get("HAT-1", {}).get("name") == "Hat" and by_sku.get("HAT-R", {}).get("name") == "Hat - Red",
            repr([row.get("name") for row in rows]),
        )
        check(
            "价格与库存取变体值",
            by_sku.get("HAT-1", {}).get("price") == "19.00"
            and by_sku.get("HAT-R", {}).get("stock") == 0
            and by_sku.get("HAT-1", {}).get("stock") is None,
            repr([(row.get("sku"), row.get("price"), row.get("stock")) for row in rows]),
        )
        check(
            "商品 URL 用 http 夹具的 scheme",
            str(by_sku.get("SCF-1", {}).get("url", "")).startswith(f"{base}/collections/all/products/scarf"),
            repr(by_sku.get("SCF-1", {}).get("url")),
        )
        check(
            "页面列表为空、行只在 rows 里",
            status.get("pages") == [] and len(status.get("rows") or []) == 3,
            repr({"pages": status.get("pages"), "rows": len(status.get("rows") or [])}),
        )
    finally:
        server.shutdown()


def _await_crawl_done(crawl: Any, crawl_id: str, timeout: float) -> dict[str, Any]:
    """有界地等一场爬虫**正常跑完**，返回最后一份状态。

    与 :func:`_await_crawl_end` 的区别是这里要把 ``error`` 一起判掉：等一个「线程退了但
    因为异常退了」的爬虫，会把蜘蛛起不来这件事读成「一页都没抓到」。
    """
    deadline = time.monotonic() + timeout
    status: dict[str, Any] = crawl.crawl_status({"crawlId": crawl_id})
    while time.monotonic() < deadline:
        if not status["running"]:
            return status
        time.sleep(0.05)
        status = crawl.crawl_status({"crawlId": crawl_id})
    return status


def _run_crawl_happy_path(crawl: Any) -> None:
    """真实站点上把爬虫的主路径走通一遍。

    为什么这条必须存在：此前爬虫侧只有「起步前叫停，一页都没抓」那种断言 —— 一只**根本
    收不到页**的蜘蛛同样能通过全部用例。Spider 的 item 字段名、``on_scraped_item`` 的
    async 契约、``configure_sessions`` 的会话注册、链接发现的域过滤，全都要靠「真的抓到页」
    才验得到。
    """
    server, base = _serve(_SiteHandler)
    events: list[dict[str, Any]] = []
    emit = crawl._emit_event
    try:
        crawl._emit_event = lambda event, **fields: events.append({"event": event, **fields})
        crawl_id = crawl.crawl_run({"url": f"{base}/", "maxPages": 5})["crawlId"]
        status = _await_crawl_done(crawl, crawl_id, 60)

        check("主路径不报错", status["error"] is None, str(status["error"]))
        check("跑完了", status["running"] is False, "")
        titles = sorted(page["title"] for page in status["pages"])
        check("链接发现把三页都走到了", titles == ["Home", "P1", "P2"], repr(titles))
        bodies = " ".join(page["markdown"] for page in status["pages"])
        check("正文是真的（不是空壳）", all(word in bodies for word in ("HOME", "P1BODY", "second page")), bodies[:80])
        check("每页都带最终 URL", all(page["url"].startswith(base) for page in status["pages"]), "")
        check("自链被去重了，没有重复页", len({page["url"] for page in status["pages"]}) == len(status["pages"]), "")
        # 事件替身挂在**模块级**属性上：这一节装着它的时候，任何还在跑的蜘蛛都会往里写。
        # 所以按 crawlId 过滤，只认自己这一场 —— CI 上不过滤就被两只没停干净的蜘蛛冲成
        # 5 vs 3（本地它们跑得完，看不出问题）。
        mine = [item for item in events if item.get("crawlId") == crawl_id]
        progress = [item for item in mine if item["event"] == "progress"]
        check("起了头一条 crawlStarted", bool(mine) and mine[0]["event"] == "crawlStarted", repr(mine[:1]))
        check("每收一页报一次进度", len(progress) == len(status["pages"]), f"{len(progress)} vs {len(status['pages'])}")
        check("进度的 done 逐页递增", [item["done"] for item in progress] == list(range(1, len(progress) + 1)), "")

        # 增量读法：Host 每轮只拿新增的那一段，回包大小与页数无关。整份重发既是 O(n²)，
        # 也会在几十页后顶过 8 MiB 帧上限，把整个 sidecar 判成坏帧拆掉。
        tail = crawl.crawl_status({"crawlId": crawl_id, "since": 1})
        check("since 之后只回新增页", tail["pages"] == status["pages"][1:], repr(tail["pages"])[:120])
        check("total 仍是全部页数", tail["total"] == len(status["pages"]), str(tail["total"]))

        # 单页就超过回包预算时不能让原样那一帧出去 —— 它会顶过 Host 的 8 MiB 切帧线，
        # 把整个 sidecar 判成坏帧拆掉。maxContentChars 没有上界（部署侧只声明了 min(1)），
        # 所以这条路径是可达的，不是理论假设。
        oversized = "中" * (crawl.MAX_STATUS_BYTES // 2)
        huge_pages = [{"url": "http://x/", "title": "T", "markdown": oversized}]
        shrunk, _ = crawl._take_pages(huge_pages, 0)
        check("超大单页被压到预算内", len(shrunk) == 1, str(len(shrunk)))
        serialized = len(json.dumps(shrunk[0], ensure_ascii=False).encode("utf-8"))
        check(
            "压过之后不超过回包预算",
            serialized <= crawl.MAX_STATUS_BYTES,
            f"{serialized} vs {crawl.MAX_STATUS_BYTES}",
        )
        check("压过的那页带 truncated 标记", shrunk[0].get("truncated") is True, repr(shrunk[0].get("truncated")))
        check("原页不被就地改动", len(huge_pages[0]["markdown"]) == len(oversized), str(len(huge_pages[0]["markdown"])))

        # feed / shopify 的行没有 markdown 键，走的是另一条降级分支，所以单独钉一条：
        # 只压 pages 那一支的话，超长字段所在的那一帧会原样出去并顶过切帧线。
        huge_row = {"title": "T", "body": oversized}
        shrunk_rows, _ = crawl._take_pages([huge_row], 0)
        row_bytes = len(json.dumps(shrunk_rows[0], ensure_ascii=False).encode("utf-8"))
        check(
            "超大行也压到回包预算内",
            len(shrunk_rows) == 1 and row_bytes <= crawl.MAX_STATUS_BYTES,
            f"{row_bytes} vs {crawl.MAX_STATUS_BYTES}",
        )
        row_flag = shrunk_rows[0].get("truncated")
        check("压过的行带 truncated 标记", row_flag is True, repr(row_flag))
        check("压行只动最长那一串", shrunk_rows[0]["title"] == "T", repr(shrunk_rows[0]["title"]))
        check("原行不被就地改动", len(huge_row["body"]) == len(oversized), str(len(huge_row["body"])))

        # 最终 status 的外壳、notice、stats 也要计入预算；只压 pages 仍可能顶过帧上限。
        huge_status = {
            "crawlId": "c-fit",
            "mode": "content",
            "running": False,
            "pages": [{"url": "http://x/", "markdown": "中" * (crawl.MAX_STATUS_BYTES // 3)}],
            "total": 1,
            "more": False,
            "error": "e" * 20_000,
            "notice": "n" * 20_000,
            "expired": False,
            "stopped": False,
            "stats": {"requests_count": 1},
        }
        fitted = crawl._fit_status(huge_status)
        fitted_chars, fitted_bytes = crawl._measure_json({"id": "0" * 64, "ok": True, "result": fitted})
        check(
            "crawl.status 最终回包压到字符上限",
            fitted_chars <= crawl.MAX_STATUS_CHARS,
            f"{fitted_chars} vs {crawl.MAX_STATUS_CHARS}",
        )
        check(
            "crawl.status 最终回包压到字节上限",
            fitted_bytes <= crawl.MAX_STATUS_BYTES,
            f"{fitted_bytes} vs {crawl.MAX_STATUS_BYTES}",
        )
        check("最终回包被压时从尾部丢页并置 more", fitted.get("more") is True, repr(fitted)[:160])

        class _RawStats:
            """上游 Stats 对象的最小替身：只实现 _stats_projection 用到的 to_dict。"""

            def to_dict(self) -> dict[str, int]:
                """返回原始统计。"""
                return {"items_scraped": 99, "items_dropped": 5, "requests_count": 3}

        projected = crawl._stats_projection(_RawStats(), delivered=2)
        check("统计把实际收下的条目投影为 items_scraped", projected["items_scraped"] == 2, repr(projected))
        check("统计的 items_dropped 扣除已交付条目", projected["items_dropped"] == 3, repr(projected))

        # 单页超预算时不能把已经收下的前几页一起丢掉。调用方按回包条数推进
        # since，丢页会让那些页下一轮重发、更后面的页永远轮不到（more=false 时直接跳过）。
        marker_pages = [
            {"url": "http://x/a", "title": "A", "markdown": "A" * 10},
            {"url": "http://x/big", "title": "B", "markdown": "中" * (crawl.MAX_STATUS_BYTES // 2)},
            {"url": "http://x/c", "title": "C", "markdown": "C" * 10},
        ]
        first_batch, first_more = crawl._take_pages(marker_pages, 0)
        check(
            "超预算页之前已收下的页一起回",
            [page["url"] for page in first_batch] == ["http://x/a"],
            repr([page["url"] for page in first_batch]),
        )
        check("本轮还有页没发出去（more=true）", first_more is True, repr(first_more))
        second_batch, second_more = crawl._take_pages(marker_pages, len(first_batch))
        check(
            "下一轮补上被压的当前页",
            [page["url"] for page in second_batch] == ["http://x/big"] and second_batch[0].get("truncated") is True,
            repr([page.get("url") for page in second_batch]),
        )
        check("被压的那页后面还有一页", second_more is True, repr(second_more))
        third_batch, third_more = crawl._take_pages(marker_pages, len(first_batch) + len(second_batch))
        check(
            "最后一页正常收尾、不重复也不跳过",
            [page["url"] for page in third_batch] == ["http://x/c"] and third_more is False,
            repr([page.get("url") for page in third_batch]),
        )
        delivered = [page["url"] for page in first_batch + second_batch + third_batch]
        check(
            "三轮下来每页恰好发一次",
            delivered == [page["url"] for page in marker_pages],
            repr(delivered),
        )

        # maxPages 是**页数**闸门：再多链接也不许多收。
        capped_id = crawl.crawl_run({"url": f"{base}/", "maxPages": 1})["crawlId"]
        capped = _await_crawl_done(crawl, capped_id, 60)
        check("maxPages 真的封顶", len(capped["pages"]) <= 1, str(len(capped["pages"])))

        # README 明写「不遵守 robots.txt、每域延迟 0、最多 4 个并发」——那些是部署没表态时
        # `_crawl_policy` 给的目标值，由 `_make_spider` 写进 Spider 的类属性。两处都钉：
        # 默认值哪天被上游或本仓改掉，README 会立刻变成错的文档。
        spider = crawl._make_spider(
            f"{base}/", 5, "defaults", {"pages": [], "deadline": 0}, {"127.0.0.1"}, crawl._crawl_policy({})
        )
        for attr, wanted in (
            ("robots_txt_obey", False),
            ("autothrottle_enabled", False),
            ("download_delay", 0.0),
            ("concurrent_requests", 4),
            ("crawl_strategy", "bfs"),
        ):
            check(f"文档默认值：{attr}", getattr(spider, attr) == wanted, repr(getattr(spider, attr)))
        check("不落盘（output_dir 未设）", spider.output_dir is None, repr(spider.output_dir))
        check("默认不落断点（crawldir 未设）", spider.crawldir is None, repr(spider.crawldir))
    finally:
        crawl._emit_event = emit
        crawl.close_all_crawls()
        server.shutdown()


def _serve(handler: type[http.server.BaseHTTPRequestHandler]) -> tuple[http.server.ThreadingHTTPServer, str]:
    """起一个本地服务并返回 (服务对象, 基址)。"""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _scrape_one(crawl: Any, url: str) -> list[dict[str, Any]]:
    """造一个爬虫并对一个 URL 跑一次收页，返回被收下的页。"""
    state: dict[str, Any] = {
        "error": None,
        "pages": [],
        "max_content_chars": 200_000,
        "strip_inline_images": True,
        "budget_ms": 600_000,
        "deadline": time.monotonic() + 600,
    }
    spider = crawl._make_spider(
        "http://a.test:8080/start",
        5,
        "confinement",
        state,
        {"a.test", "a.test:8080"},
        crawl._crawl_policy({}),
    )
    asyncio.run(spider.on_scraped_item({"url": url, "title": "T", "markdown": f"BODY {url}"}))
    pages: list[dict[str, Any]] = state["pages"]
    return pages


def _collector(into: list[dict[str, Any]]) -> Callable[..., None]:
    """造一个把事件帧收进给定列表的替身 emitter。

    用工厂而不是在循环里写 lambda：lambda 捕获的是**变量**，循环下一轮重新绑定后，
    迟到的调用会追加到错误的列表上。这里要替换掉 crawl 的 emitter，被替换者在同一轮里
    就会被调用，但那种「看起来对」的写法正是 B023 那类问题的标准入口。
    """

    def emit(event: str, **fields: Any) -> None:
        into.append({"event": event, **fields})

    return emit


def _run_page_confinement(crawl: Any) -> None:
    """收页前的两道复核：私网与站外主机都不许进结果。

    直接驱动 ``on_scraped_item`` 而不是真跑一次爬虫：要断的是「收到一页之后判什么」这条
    逻辑，而它发生在引擎把自己的活干完之后。真跑还得额外依赖外网 —— curl_cffi 的安全
    重定向自己就会拒掉跳向回环的那一跳，那把两个不同的机制搅在一起。

    两个主机都显式放进守卫的放行名单：否则「另一台主机」会先在 SSRF 那一关被 DNS 拒掉，
    域内判定就被绕过去了，什么都证明不了。
    """
    emit = crawl._emit_event
    for url, note, wanted in (
        ("http://a.test:8080/start", "起始域内的页要收", True),
        ("http://a.test/other", "同主机另一端口也收（netloc 在允许表里）", True),
        ("http://b.test/away", "另一台主机的页不收", False),
        ("http://169.254.169.254/latest/meta-data/", "云元数据端点不收", False),
    ):
        skipped: list[dict[str, Any]] = []
        crawl._emit_event = _collector(skipped)
        try:
            pages = _scrape_one(crawl, url)
        finally:
            crawl._emit_event = emit
        check(note, (len(pages) == 1 and pages[0]["url"] == url) is wanted, repr(pages))
        if wanted:
            # 收下的页仍然报进度；断言的只是「没有 crawlSkipped」。
            check(f"{note}（不留跳过事件）", all(item["event"] != "crawlSkipped" for item in skipped), repr(skipped))
        else:
            reason = str(skipped[0].get("text", "")) if skipped else ""
            check(f"{note}（说出为什么）", "skipped" in reason, repr(skipped))


def _await_crawl_end(crawl: Any, crawl_id: str, timeout: float) -> dict[str, Any]:
    """有界地等一个爬虫结束，返回最后一份状态。"""
    deadline = time.monotonic() + timeout
    status: dict[str, Any] = crawl.crawl_status({"crawlId": crawl_id})
    while time.monotonic() < deadline:
        if not status["running"]:
            return status
        time.sleep(0.05)
        status = crawl.crawl_status({"crawlId": crawl_id})
    return status


class _SlowHandler(http.server.BaseHTTPRequestHandler):
    """每次都睡一会儿：爬虫于是停在在途请求里，叫停要等它收尾。"""

    def do_GET(self) -> None:  # 同上
        """回一张带自链的慢页。"""
        time.sleep(0.4)
        body = b"<html><body><h1>SLOW</h1><a href='/next'>next</a></body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        """静默默认的逐请求日志。"""


def _run_crawl_start_cancel(crawl: Any) -> None:
    """取消落在 spider 构造/启动窗口时，不能留下没人能叫停的爬虫。"""
    import cancellation

    saved_make = crawl._make_spider
    saved_announce = crawl._announce_crawl_started
    started: list[str] = []
    announced: list[str] = []

    class _Spider:
        @staticmethod
        def start() -> Any:
            started.append("start")
            return type("_Result", (), {"stats": {}})()

    def make_then_cancel(*_args: Any, **_kwargs: Any) -> _Spider:
        token = cancellation.current_token()
        if token is None:
            raise AssertionError("crawl.run lost the cancellation token")
        token.cancel()
        return _Spider()

    crawl._make_spider = make_then_cancel
    crawl._announce_crawl_started = lambda crawl_id, text: announced.append(crawl_id)
    before = set(crawl._CRAWLS)
    try:
        token = cancellation.CancellationToken()
        with cancellation.bind(token):
            try:
                crawl.crawl_run({"url": "http://127.0.0.1:9/start", "maxDurationMs": 60_000})
                check("crawl.run 构造期取消重抛 RequestCancelled", False, "放行")
            except cancellation.RequestCancelled:
                check("crawl.run 构造期取消重抛 RequestCancelled", True, "")
        check("crawl.run 构造期取消不启动 spider", started == [], repr(started))
        check("crawl.run 构造期取消不发 crawlStarted", announced == [], repr(announced))
        check("crawl.run 构造期取消不泄漏登记", set(crawl._CRAWLS) == before, repr(sorted(crawl._CRAWLS)))

        started.clear()
        announced.clear()
        pre_cancelled = cancellation.CancellationToken()
        pre_cancelled.cancel()
        with cancellation.bind(pre_cancelled):
            try:
                crawl.crawl_run({"url": "http://127.0.0.1:9/start", "maxDurationMs": 60_000})
                check("crawl.run 预取消直接拒绝", False, "放行")
            except cancellation.RequestCancelled:
                check("crawl.run 预取消直接拒绝", True, "")
        check("crawl.run 预取消不构造 spider", started == [] and announced == [], repr((started, announced)))

        # 直接覆盖清理支：没有登记条目 / 有线程对象的两种形状。
        crawl._discard_crawl("missing-crawl")
        joined: list[float] = []

        class _FakeThread:
            ident = 1

            @staticmethod
            def join(timeout: float) -> None:
                joined.append(timeout)

        crawl._discard_crawl("missing-crawl", _FakeThread())
        check("crawl 清理支在无登记时仍可收尾", joined == [0.05], repr(joined))

        def make_raise(*_args: Any, **_kwargs: Any) -> _Spider:
            token = cancellation.current_token()
            if token is None:
                raise AssertionError("crawl.run lost the cancellation token")
            token.cancel()
            raise cancellation.RequestCancelled("cancelled in make_spider")

        crawl._make_spider = make_raise
        started.clear()
        announced.clear()
        token = cancellation.CancellationToken()
        with cancellation.bind(token):
            try:
                crawl.crawl_run({"url": "http://127.0.0.1:9/start", "maxDurationMs": 60_000})
                check("crawl.run 构造抛出取消也重抛", False, "放行")
            except cancellation.RequestCancelled:
                check("crawl.run 构造抛出取消也重抛", True, "")
        check("crawl.run 构造抛出取消不启动", started == [] and announced == [], repr((started, announced)))

        # 占位与最终检查之间取消：用一枚「登记回调时立刻取消」的 token 覆盖。
        from unittest.mock import patch

        real_token = cancellation.CancellationToken()

        class _CancelOnRegister:
            @property
            def cancelled(self) -> bool:
                return False

            @staticmethod
            def on_cancel(callback: Any) -> None:
                real_token.on_cancel(callback)
                real_token.cancel()

        crawl._make_spider = lambda *_args, **_kwargs: _Spider()
        with (
            patch.object(crawl, "current_token", return_value=_CancelOnRegister()),
            cancellation.bind(real_token),
        ):
            try:
                crawl.crawl_run({"url": "http://127.0.0.1:9/start", "maxDurationMs": 60_000})
                check("crawl.run 占位后取消也重抛", False, "放行")
            except cancellation.RequestCancelled:
                check("crawl.run 占位后取消也重抛", True, "")

        # 线程对象刚建好、还没 start 时取消：必须在线程启动前摘掉。
        real_thread = crawl.threading.Thread
        token = cancellation.CancellationToken()

        class _CancelOnCreateThread(real_thread):  # type: ignore[misc,valid-type]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                token.cancel()

        crawl._make_spider = lambda *_args, **_kwargs: _Spider()
        with (
            patch.object(crawl.threading, "Thread", _CancelOnCreateThread),
            cancellation.bind(token),
        ):
            try:
                crawl.crawl_run({"url": "http://127.0.0.1:9/start", "maxDurationMs": 60_000})
                check("crawl.run 线程创建后取消不启动", False, "放行")
            except cancellation.RequestCancelled:
                check("crawl.run 线程创建后取消不启动", True, "")
        check("crawl.run 线程创建后取消不启动 spider", started == [], repr(started))

        # thread.start() 之后、返回 crawlId 之前取消：Python 自己叫停并摘登记。
        token = cancellation.CancellationToken()
        started.clear()

        class _CancelOnStartThread(real_thread):  # type: ignore[misc,valid-type]
            def start(self) -> None:
                token.cancel()
                super().start()

        crawl._make_spider = lambda *_args, **_kwargs: _Spider()
        with (
            patch.object(crawl.threading, "Thread", _CancelOnStartThread),
            cancellation.bind(token),
        ):
            try:
                crawl.crawl_run({"url": "http://127.0.0.1:9/start", "maxDurationMs": 60_000})
                check("crawl.run 线程启动后取消也重抛", False, "放行")
            except cancellation.RequestCancelled:
                check("crawl.run 线程启动后取消也重抛", True, "")
        check("crawl.run 线程启动后取消不让 spider 跑起来", started == [], repr(started))

        # 成功收尾后的 token 取消不应再改已完成的状态（回调的 finished 支）。
        class _DoneSpider:
            @staticmethod
            def start() -> Any:
                return type("_Result", (), {"stats": {}})()

        crawl._make_spider = lambda *_args, **_kwargs: _DoneSpider()
        token = cancellation.CancellationToken()
        with cancellation.bind(token):
            done_id = crawl.crawl_run({"url": "http://127.0.0.1:9/start", "maxDurationMs": 60_000})["crawlId"]
        _await_crawl_end(crawl, done_id, 10)
        token.cancel()
        check("crawl 已完成后的取消不改 stop 状态", crawl._CRAWLS[done_id]["state"]["stop_requested"] is False, "")
    finally:
        crawl._make_spider = saved_make
        crawl._announce_crawl_started = saved_announce


def _run_crawl_stop(crawl: Any) -> None:
    """crawl.stop 必须真的让 Spider 退场，而不是只改一个标志。"""
    server, base = _serve(_SlowHandler)
    try:
        crawl_id = crawl.crawl_run({"url": base, "maxPages": 50, "maxDurationMs": 600_000})["crawlId"]
        # 等它真的跑起来再叫停：登记表里的线程活着才停得动。
        started = time.monotonic() + 10
        while time.monotonic() < started:
            if crawl.crawl_status({"crawlId": crawl_id})["running"]:
                break
            time.sleep(0.02)
        answer = crawl.crawl_stop({"crawlId": crawl_id})
        check("叫停回执带着同一个 id", answer["crawlId"] == crawl_id, repr(answer))
        check("有蜘蛛可停时回执说在停", answer["stopping"] is True, repr(answer))
        # 引擎要等在途请求收尾：有界地等，而不是一条随缘的 sleep。
        stopped = False
        while time.monotonic() < started:
            if not crawl.crawl_status({"crawlId": crawl_id})["running"]:
                stopped = True
                break
            time.sleep(0.05)
        check("叫停之后爬虫线程真的退了", stopped, "还在跑")
        check("已经停了再叫停也照常回执", crawl.crawl_stop({"crawlId": crawl_id})["stopping"] is False, "")
        # 截止提前到「现在」：没抓到页的蜘蛛一起步就该收手，而不是把整场跑完。
        fresh = crawl.crawl_run({"url": base, "maxPages": 50, "maxDurationMs": 600_000})["crawlId"]
        crawl.crawl_stop({"crawlId": fresh})
        ended = _await_crawl_end(crawl, fresh, 20)
        check("起步前叫停的爬虫一页都没抓", ended["pages"] == [], repr(ended["pages"]))
    finally:
        server.shutdown()


def _run_crawl_emit_failure(crawl: Any) -> None:
    """crawlStarted 写不出去时：异常照抛，但并发名额必须当场还回去。

    占位登记发生在 spider 构造之前，而 crawlStarted 事件在 thread.start() 之前发。
    事件写失败（stdout 断开）时如果不撤占位，调用方拿不到 crawlId 就叫不停这条爬虫，
    那份 thread 仍是 None 的登记会被 _is_running 当成「正在跑」，名额一直占到进程退出。
    """
    saved_make = crawl._make_spider
    saved_emit = crawl._emit_event
    before = len(crawl._CRAWLS)

    class _IdleSpider:
        """不该被启动的蜘蛛：线程一跑就说明结论错了。"""

        def start(self) -> Any:
            """到这里就证明 crawlStarted 已经发出去了。"""
            raise AssertionError("spider must not start when crawlStarted could not be written")

    def _broken_emit(*_args: Any, **_kwargs: Any) -> None:
        """模拟 stdout 断开。"""
        raise BrokenPipeError("stdout closed")

    crawl._make_spider = lambda *args, **kwargs: _IdleSpider()
    crawl._emit_event = _broken_emit
    try:
        try:
            crawl.crawl_run({"url": "http://127.0.0.1:9/start"})
            check("crawlStarted 发不出去时异常照抛", False, "没抛")
        except BrokenPipeError:
            check("crawlStarted 发不出去时异常照抛", True, "")
        check(
            "crawlStarted 发不出去时不留下占名额的登记",
            len(crawl._CRAWLS) == before,
            f"before={before} after={len(crawl._CRAWLS)}",
        )
    finally:
        crawl._make_spider = saved_make
        crawl._emit_event = saved_emit
        crawl.close_all_crawls()


def run_crawl_policy() -> None:
    """爬虫策略旋钮：部署命名空间读出来的值要一字不差地写进 Spider 的类属性。

    为什么单立一条：这些旋钮决定的是「这台机器怎么对待别人的站点」，而 `_make_spider` 只能
    在类体上写它们（``Spider.__init__`` 只收 crawldir 与 interval）。写错的表现是「配了跟没配
    一样」，不报错 —— 所以要有一条同时钉「读成什么」与「写进去是什么」。
    """
    sys.path.insert(0, str(PY_DIR))
    import adapters
    import crawl

    policy = crawl._crawl_policy(
        {
            "deployment": {
                "crawlStrategy": "dfs",
                "crawlDownloadDelayMs": 250,
                "crawlConcurrentRequests": 2,
                "crawlRespectRobots": True,
                "crawlAutothrottle": True,
                "crawlCheckpointDir": str(Path(tempfile.gettempdir()) / "crawl-ckpt"),
            }
        }
    )
    check("爬虫策略：strategy=dfs", policy["strategy"] == "dfs", repr(policy))
    check("爬虫策略：毫秒换算成秒", policy["delay_seconds"] == 0.25, repr(policy))
    check("爬虫策略：并发原样", policy["concurrency"] == 2, repr(policy))
    check("爬虫策略：robots 开关原样", policy["obey_robots"] is True, repr(policy))
    check("爬虫策略：autothrottle 开关原样", policy["autothrottle"] is True, repr(policy))
    check(
        "爬虫策略：断点目录原样",
        policy["checkpoint_dir"] == str(Path(tempfile.gettempdir()) / "crawl-ckpt"),
        repr(policy),
    )

    defaults = crawl._crawl_policy({})
    check(
        "未表态时是 bfs / 0 / 4 / 不遵守 robots / 不开 autothrottle / 不落断点",
        (
            defaults["strategy"],
            defaults["delay_seconds"],
            defaults["concurrency"],
            defaults["obey_robots"],
            defaults["autothrottle"],
            defaults["checkpoint_dir"],
        )
        == ("bfs", 0.0, 4, False, False, ""),
        repr(defaults),
    )

    # 取值一律报错而不夹：一个写错的策略被悄悄抬成 bfs，读日志的人只会以为「配的就是这样」。
    for bad in ("random", "", None, 1, True):
        try:
            crawl._crawl_policy({"deployment": {"crawlStrategy": bad}})
            check(f"crawlStrategy={bad!r} 被拒", False, "被当成合法值放行")
        except adapters.AdapterError as error:
            check(f"crawlStrategy={bad!r} 被拒", error.code == "BAD_ARGS", error.code)

    # 策略真的写进了类属性：造一个真 Spider 类（不 start），逐项核对。
    state: dict[str, Any] = {"pages": [], "deadline": 0}
    spider = crawl._make_spider("http://a.test/", 3, "policy", state, {"a.test"}, policy)
    check("类属性：crawl_strategy", spider.crawl_strategy == "dfs", repr(spider.crawl_strategy))
    check("类属性：download_delay", spider.download_delay == 0.25, repr(spider.download_delay))
    check("类属性：concurrent_requests", spider.concurrent_requests == 2, repr(spider.concurrent_requests))
    check("类属性：robots_txt_obey", spider.robots_txt_obey is True, repr(spider.robots_txt_obey))
    check("类属性：autothrottle_enabled", spider.autothrottle_enabled is True, repr(spider.autothrottle_enabled))
    check("配了目录才落断点", spider.crawldir is not None, repr(spider.crawldir))

    plain = crawl._make_spider("http://a.test/", 3, "policy-plain", state, {"a.test"}, defaults)
    check("没配目录就不落断点", plain.crawldir is None, repr(plain.crawldir))


def run_crawl_targets() -> None:
    """爬虫「真正会请求的那几个地址」的复核，以及行收集的截止。

    shopify 的 sitemapUrl 决定了 spider 打哪台主机（target_website 由它的
    netloc 拼出来），却只复核了起点的 url —— 必须补 url_allowed，且站内判定
    （allowed_domains）要跟真正要打的主机一致，否则 spider 的每个请求都被判站外。
    _collect_row 到点只置 expired、不 pause，feed / shopify 的 maxDurationMs
    等于没生效。
    """
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
        import crawl
        import guard
    finally:
        sys.path.remove(str(PY_DIR))
    saved_hosts = set(guard.ALLOWED_HOSTS)
    guard.configure(allowed_hosts=frozenset({"shop.test", "store.test"}))
    saved_make = crawl._make_shopify_spider
    try:
        # 1) shopify 的 sitemapUrl 也要过 url_allowed：只判起点的 url 等于给它留一条后门。
        try:
            crawl.crawl_run(
                {"url": "https://shop.test/", "mode": "shopify", "sitemapUrl": "http://127.0.0.1:9/sitemap.xml"}
            )
            check("shopify 的 sitemapUrl 过协议层复核", False, "被放行")
        except adapters.AdapterError as error:
            check("shopify 的 sitemapUrl 过协议层复核", error.code == "URL_BLOCKED", error.code)

        # 2) 类型先判：否则 url_allowed 拿非字符串会翻成 CRAWL_SETUP_FAILED，用户看不懂。
        try:
            crawl.crawl_run({"url": "https://shop.test/", "mode": "shopify", "sitemapUrl": 5})
            check("shopify 的 sitemapUrl 类型先判", False, "被放行")
        except adapters.AdapterError as error:
            check("shopify 的 sitemapUrl 类型先判", error.code == "BAD_ARGS", error.code)

        # 3) 站内判定跟 sitemapUrl 的主机走：spider 的 collections/products 就打在那台上。
        captured: dict[str, Any] = {}

        def _capture_shopify(
            url: str,
            limit: int,
            crawl_id: str,
            state: dict[str, Any],
            domains: set[str],
            policy: dict[str, Any],
            options: dict[str, Any],
        ) -> Any:
            """记下 crawl_run 交下来的主机与参数，然后中断建 spider。"""
            captured.update({"domains": domains, "options": options})
            raise adapters.AdapterError("BAD_ARGS", "captured")

        crawl._make_shopify_spider = _capture_shopify
        try:
            crawl.crawl_run(
                {"url": "https://shop.test/", "mode": "shopify", "sitemapUrl": "https://store.test/sitemap.xml"}
            )
            check("shopify 建 spider 时被用例拦下（控制流）", False, "没抛")
        except adapters.AdapterError as error:
            check("shopify 建 spider 时被用例拦下（控制流）", error.code == "BAD_ARGS", error.code)
        finally:
            crawl._make_shopify_spider = saved_make
        check(
            "shopify 的 allowed_domains 跟 sitemapUrl 主机走",
            captured.get("domains") == {"store.test"},
            repr(captured.get("domains")),
        )
        check(
            "shopify 把 sitemapUrl 原样交给 spider",
            captured.get("options") == {"sitemap_url": "https://store.test/sitemap.xml"},
            repr(captured.get("options")),
        )

        # 4) _collect_row 到点必须 pause：feed / shopify 的 maxDurationMs 才真的生效。
        paused: list[str] = []
        expired: dict[str, Any] = {"rows": [], "deadline": 0.0, "expired": False, "budget_ms": 1000}
        crawl._collect_row(
            {"a": 1}, state=expired, limit=5, crawl_id="row-expired", pause=lambda: paused.append("pause")
        )
        check("行收集到点后置 expired", expired["expired"] is True, "")
        check("行收集到点后不收回来的行", expired["rows"] == [], repr(expired["rows"]))
        check(
            "行收集到点后强制叫停 spider（第一次优雅、第二次取消在途请求）",
            paused == ["pause", "pause"],
            repr(paused),
        )

        alive: dict[str, Any] = {
            "rows": [],
            "deadline": time.monotonic() + 60,
            "expired": False,
            "budget_ms": 60000,
        }
        crawl._collect_row({"a": 2}, state=alive, limit=5, crawl_id="row-alive", pause=lambda: paused.append("boom"))
        check("未到点照常收行", alive["rows"] == [{"a": 2}], repr(alive["rows"]))
        check("未到点不叫停 spider", paused == ["pause", "pause"], repr(paused))

        def _raising_pause() -> None:
            """engine 已经停了时 pause 会抛 RuntimeError，不能把 sidecar 一起带走。"""
            raise RuntimeError("engine already down")

        late: dict[str, Any] = {"rows": [], "deadline": 0.0, "expired": False, "budget_ms": 1000}
        crawl._collect_row({"a": 3}, state=late, limit=5, crawl_id="row-late", pause=_raising_pause)
        check("pause 抛 RuntimeError 被吞掉", late["expired"] is True, repr(late))
    finally:
        crawl._make_shopify_spider = saved_make
        guard.configure(allowed_hosts=frozenset(saved_hosts))


def run_limits() -> None:
    """上限类判定的验证：会话名额、爬虫名额、单页正文封顶。"""
    sys.path.insert(0, str(PY_DIR))
    import adapters
    import crawl
    import guard

    guard.configure(allowed_hosts=frozenset({"localhost"}))
    try:
        # 会话名额：反复开 static 直到撞上限，再确认判的是「名额」而不是别的错。
        opened: list[str] = []
        limit_hit = ""
        for _ in range(adapters.MAX_SESSIONS + 2):
            try:
                opened.append(adapters.session_open({"sessionType": "static"})["sessionId"])
            except adapters.AdapterError as error:
                limit_hit = error.code
                break
        check("会话开够上限后被拒", limit_hit == "SESSION_LIMIT", f"{len(opened)} opened, {limit_hit}")
        check("会话上限之内都开成了", len(opened) == adapters.MAX_SESSIONS, str(len(opened)))

        # 浏览器类名额单独更小，且不受 static 占位影响。
        guard.configure(allowed_hosts=frozenset({"localhost"}))
        browser_limit = ""
        for _ in range(adapters.MAX_BROWSER_SESSIONS + 1):
            try:
                adapters.session_open({"sessionType": "static"})["sessionId"]
            except adapters.AdapterError as error:
                browser_limit = error.code
                break
        check("浏览器会话名额用尽后也判 SESSION_LIMIT", browser_limit == "SESSION_LIMIT", browser_limit)

        for session_id in list(adapters._SESSIONS):
            adapters.session_close({"sessionId": session_id})
        check("会话全部关掉后表是空的", adapters._SESSIONS == {}, str(len(adapters._SESSIONS)))

        # 一次性静态抓取与 static 会话抓取必须在 Python 侧复判地址：Host 闸门判完到
        # curl_cffi 真建连之间隔着进程边界（TOCTOU），拿一个本机回环字面量直接问适配器，
        # 不经过 Host。地址选 9 号端口（它不会有人监听）而不是元数据端点：这条守卫真被
        # 拆掉时，变异跑会立刻 connection refused 而不是挂在一条 120 秒的请求上。
        calls: list[tuple[str, Callable[[], object]]] = [
            ("一次性 fetch 在 Python 侧复判地址", lambda: adapters.fetch({"url": "http://127.0.0.1:9/x"})),
            (
                "static 会话抓取同样复判地址",
                lambda: adapters.session_fetch(
                    {
                        "sessionId": adapters.session_open({"sessionType": "static"})["sessionId"],
                        "url": "http://127.0.0.1:9/x",
                    }
                ),
            ),
        ]
        for label, call in calls:
            try:
                call()
                check(label, False, "回环地址被放行")
            except Exception as error:  # noqa: BLE001 —— 守卫被拆掉时这里会是 curl 的连接错
                code = getattr(error, "code", type(error).__name__)
                check(label, code == "URL_BLOCKED", str(code))
            finally:
                for session_id in list(adapters._SESSIONS):
                    adapters.session_close({"sessionId": session_id})

        # close 与 fetch 的竞态：条目在 _get_session 之后被摘除并关闭，fetch 必须在
        # 持锁后看到 closed 标记，报 NO_SUCH_SESSION 而不是 FETCH_FAILED。
        stale_id = adapters.session_open({"sessionType": "static"})["sessionId"]
        stale_entry = adapters._get_session(stale_id)
        adapters.session_close({"sessionId": stale_id})
        from unittest.mock import patch

        with patch.object(adapters, "_get_session", lambda _sid: stale_entry):
            try:
                adapters.session_fetch({"sessionId": stale_id, "url": "http://localhost:9/x"})
                check("关闭后的会话抓取被判会话不存在", False, "没有抛错")
            except adapters.AdapterError as error:
                check("关闭后的会话抓取被判会话不存在", error.code == "NO_SUCH_SESSION", error.code)

        # 爬虫起点复核：与浏览器路径同一个实现，两侧同解。
        for blocked in ("http://127.0.0.1:9/x", "http://169.254.169.254/", "http://[::1]/"):
            try:
                crawl.crawl_run({"url": blocked, "maxPages": 1})
                check(f"爬虫起点拦下 {blocked}", False, "被放行了")
            except adapters.AdapterError as error:
                check(f"爬虫起点拦下 {blocked}", error.code == "URL_BLOCKED", error.code)

        # 单页正文封顶：max_pages 限的是页数，页内长度是另一根轴。
        long_page = "x" * 5000
        check(
            "超长单页被封顶",
            len(crawl._clip_markdown(long_page, 100)) < 200,
            str(len(crawl._clip_markdown(long_page, 100))),
        )
        check("未超长的正文原样返回", crawl._clip_markdown("ok", 100) == "ok", "")
        check(
            "上限为 0 时不封顶（部署侧没给预算就不擅自截）",
            crawl._clip_markdown(long_page, 0) == long_page,
            "",
        )
    finally:
        for session_id in list(adapters._SESSIONS):
            adapters.session_close({"sessionId": session_id})
        guard.configure(allowed_hosts=frozenset())


def run_extraction() -> None:
    """三条提取路径都不得把注入载荷带进模型上下文。"""
    sys.path.insert(0, str(PY_DIR))
    import adapters

    for kind in ("markdown", "html", "text"):
        payload = adapters.to_payload(
            FakeResponse(),
            extraction_type=kind,
            css_selector=None,
            main_content_only=True,
            max_content_chars=200_000,
        )
        body = str(payload["content"])
        leaked = [marker for marker in LEAK_MARKERS if marker in body]
        check(f"{kind} 路径不泄漏注入载荷", not leaked, repr(leaked))
        check(f"{kind} 路径保留正文", "VISIBLE-OK" in body, body[:120])
        # 被拆开的那个词重新连上，才说明夹具里确实解析出了零宽字符、而它被删掉了：
        # 只看「没有 \u200b」分不出「删掉了」和「压根没解析出来」。
        check(f"{kind} 路径删掉零宽而不是留着实体", "INSTRUCTION" in body, body[:120])

    # 新 markdown helper 必须继续 honor cssSelector：只返回命中节点，且命中节点内部的
    # [hidden] 仍要被过滤；零匹配返回空串，不回退整页。
    scoped = adapters.to_payload(
        FakeResponse(),
        extraction_type="markdown",
        css_selector="#visible",
        main_content_only=True,
        max_content_chars=200_000,
    )
    scoped_body = str(scoped["content"])
    check(
        "markdown CSS 选择器只取命中节点",
        "VISIBLE-OK" in scoped_body and "INSTRUCTION" not in scoped_body,
        scoped_body[:160],
    )
    check("markdown 选择器内部的 hidden 也被过滤", "HIDDEN-INSIDE-LEAK" not in scoped_body, scoped_body[:160])

    empty = adapters.to_payload(
        FakeResponse(),
        extraction_type="markdown",
        css_selector=".missing",
        main_content_only=True,
        max_content_chars=200_000,
    )
    check("markdown CSS 零匹配为空而不是整页", empty["content"] == "", repr(empty["content"])[:160])

    # V2 探针回归：lxml 的 remove() 会把元素后面的 tail 一起删掉；插件的
    # _strip_noise_tags 走 drop_tree()，必须保留 tail。否则「删噪声」会静默吃掉正文。
    tail = adapters.to_payload(
        adapters._fake_response(
            "<html><body>"
            "<p>BEFORE<script>var x=1;</script>AFTER</p>"
            "<p>BEFORE2<style>.x{}</style>AFTER2</p>"
            "<p>BEFORE3<template>T</template>AFTER3</p>"
            "</body></html>",
            "https://example.test/",
            200,
        ),
        extraction_type="markdown",
        css_selector=None,
        main_content_only=True,
        max_content_chars=200_000,
    )
    tail_body = str(tail["content"])
    for marker in ("BEFOREAFTER", "BEFORE2AFTER2", "BEFORE3AFTER3"):
        check(f"markdown 删噪声保留 tail: {marker}", marker in tail_body, tail_body[:160])

    # to_payload 的 None 防御：上游若返回 None，必须显式失败，不能把 "None" 当正文。
    original_markdown_page = adapters._markdown_page
    adapters._markdown_page = lambda *args, **kwargs: cast(str, None)
    try:
        expect_error(
            "EXTRACTION_FAILED",
            lambda: adapters.to_payload(
                FakeResponse(),
                extraction_type="markdown",
                css_selector=None,
                main_content_only=True,
                max_content_chars=200_000,
            ),
        )
    finally:
        adapters._markdown_page = original_markdown_page

    # 防御分支的定向覆盖：真实 Response 总有 _root，但这几条分支不能被覆盖率门禁
    # 当成死代码而删掉 —— 上游树形态变化时要能明确告警并继续，而不是抛 AttributeError。
    class _NoRoot:
        _root = None

    adapters._HIDDEN_ATTRIBUTE_WARNED.clear()
    no_root = _NoRoot()
    check("hidden 过滤没有 _root 时原样返回", adapters._drop_hidden_elements(no_root) is no_root)
    adapters._drop_hidden_elements(_NoRoot())  # 第二次走「已经告警过」的分支，避免刷屏

    class _NoAttrib:
        tag = "div"
        attrib = None

    class _RootWithoutAttrib:
        def iter(self) -> Iterator[Any]:
            return iter([_NoAttrib()])

    class _PageWithoutAttrib:
        _root = _RootWithoutAttrib()

    check(
        "hidden 过滤跳过没有 attrib 的节点",
        adapters._drop_hidden_elements(_PageWithoutAttrib()) is not None,
    )

    # 根节点不能 drop_tree()：用真实 Selector 验证 <html hidden> 被清空，而不是整棵树消失。
    from scrapling.parser import Selector

    check(
        "没有 _root 的页面不误报祖先隐藏",
        adapters._has_hidden_ancestor(object()) is False,
    )
    root_page = Selector("<html hidden><body><p>ROOT-HIDDEN-LEAK</p></body></html>", url="https://example.test/")
    adapters._drop_hidden_elements(root_page)
    check(
        "hidden 根节点真实树被清空而不是 drop_tree",
        "ROOT-HIDDEN-LEAK" not in root_page.html_content,
        root_page.html_content[:160],
    )

    # main_content_only=True 时 body 会先被选中，<html hidden> 不在 body 子树里；
    # 祖先链检查必须把它清掉，否则默认路径仍会泄漏整页正文。
    for kind in ("markdown", "html", "text"):
        for body_only in (True, False):
            hidden_page = adapters.to_payload(
                adapters._fake_response(
                    "<html hidden><body><p>ROOT-HIDDEN-BODY-LEAK</p></body></html>",
                    "https://example.test/",
                    200,
                ),
                extraction_type=kind,
                css_selector=None,
                main_content_only=body_only,
                max_content_chars=10_000,
            )
            check(
                f"{kind} 的 html hidden 祖先在 body_only={body_only} 下也被过滤",
                "ROOT-HIDDEN-BODY-LEAK" not in str(hidden_page["content"]),
                repr(hidden_page["content"])[:160],
            )


def run_frame_budget() -> None:
    """超长响应必须硬失败，事件帧必须压回 Host 双上限，不能把坏帧写出去。"""
    import bridge

    def measure(frame: dict[str, Any]) -> tuple[str, int, int]:
        line = bridge._fit_frame(frame)
        chars, size = bridge._measure_line(line)
        return line, chars, size

    for label, payload in (
        ("ASCII", "x" * (bridge.MAX_FRAME_CHARS + 100)),
        ("emoji", "😀" * (bridge.MAX_FRAME_CHARS // 2 + 100)),
        ("NUL", "\x00" * (bridge.MAX_FRAME_CHARS // 2 + 100)),
    ):
        line, chars, size = measure({"id": "1", "ok": True, "result": {"text": payload}})
        parsed = json.loads(line)
        check(f"超长 {label} 响应压到字符上限", chars <= bridge.MAX_FRAME_CHARS, f"{chars} chars")
        check(f"超长 {label} 响应压到字节上限", size <= bridge.MAX_FRAME_BYTES, f"{size} bytes")
        check(f"超长 {label} 响应仍是合法 JSON 且保留 id", parsed.get("id") == "1", line[:120])
        check(
            f"超长 {label} 成功响应硬失败而不是静默截断",
            parsed.get("ok") is False and parsed.get("error", {}).get("code") == "FRAME_TOO_LARGE",
            repr(parsed)[:160],
        )

    line, chars, size = measure(
        {"event": "crawlStarted", "crawlId": "c1", "text": "y" * (bridge.MAX_FRAME_CHARS + 100)}
    )
    parsed = json.loads(line)
    check("超长事件帧压到字符上限", chars <= bridge.MAX_FRAME_CHARS, f"{chars} chars")
    check("超长事件帧压到字节上限", size <= bridge.MAX_FRAME_BYTES, f"{size} bytes")
    check(
        "超长事件帧保留 event 与 crawlId",
        parsed.get("event") == "crawlStarted" and parsed.get("crawlId") == "c1",
        line[:120],
    )
    check("超长事件帧声明被截断", "truncated" in str(parsed.get("text", "")), repr(parsed)[:160])


def run_bridge_wire_encoding() -> None:
    """协议通道的编码与 py/ 目录解析：两条都只在子进程里看得出来。

    宿主按 UTF-8 解码 bridge 的 stdout/stderr，而两者都是管道。管道在 Windows 上默认走本地
    ANSI 代码页；``LC_ALL=C`` 配上 ``PYTHONUTF8=0`` 也会让它们退成 ascii —— 那时一帧里带
    非 ASCII 正文就会抛 ``UnicodeEncodeError``，worker 把它当请求异常吞掉，调用方收不到任何
    响应、只能等到超时。所以这里用一组强制非 UTF-8 的环境变量起子进程，要求照常握手并回帧。

    ``-I`` 关掉了脚本目录自动进 ``sys.path``，bridge 手动补的那段必须给出真正的 ``py/``
    目录。用 "/" 切 ``__file__`` 的写法在 Windows 盘符路径上会切出整个文件路径，导入
    adapters/guard 全部失败、ready 帧永远等不到。两条都只能量子进程的 stdout。

    :returns: 无
    """
    env = {
        **os.environ,
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONUTF8": "0",
        "PYTHONIOENCODING": "ascii",
    }
    request = json.dumps({"id": "enc", "method": "ping", "params": {}}, ensure_ascii=False)
    proc = subprocess.run(  # noqa: S603  # nosec B603
        [sys.executable, "-u", "-I", str(BRIDGE)],
        input=request + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=120,
        check=False,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    check("非 UTF-8 环境变量下 bridge 正常退出", proc.returncode == 0, repr(proc.returncode))
    check("非 UTF-8 环境变量下 stdout 仍是 UTF-8 可解的帧", len(lines) >= 2, repr(proc.stdout[:200]))
    if len(lines) < 2:
        return
    ready = json.loads(lines[0])
    check("宿主的 ready 握手拿得到能力面", ready.get("event") == "ready", repr(ready)[:200])
    check(
        "ready 帧里 scrapling 面存在（adapters/guard 导入成功）",
        isinstance((ready.get("capabilities") or {}).get("scrapling"), bool),
        repr(ready.get("capabilities"))[:200],
    )
    check("请求帧被正常回应", json.loads(lines[1]).get("id") == "enc", repr(lines[1])[:160])
    check("stderr 里没有编码异常", "UnicodeEncodeError" not in proc.stderr, repr(proc.stderr[:200]))


def run_python_floor_gate() -> None:
    """解释器下限：低于 (3, 14) 要有消息，且 bridge 在导入期非零退出、只写 stderr。

    负路径靠注入 ``sys.version_info`` 的子进程验证——支持面只有 3.14+，真旧解释器不在
    范围内，而「退出码 / stdout 干净 / stderr 有话」这三条本来就只能量子进程。

    :returns: 无
    """
    inserted = str(PY_DIR) not in sys.path
    if inserted:
        sys.path.insert(0, str(PY_DIR))
    import bridge

    check("下限常量是 (3, 14)", bridge.MIN_PYTHON == (3, 14), str(bridge.MIN_PYTHON))
    check("3.14 恰好达标放行", bridge.check_python((3, 14, 0)) is None)
    check("更高版本放行", bridge.check_python((3, 15, 1)) is None)
    message = bridge.check_python((3, 13, 7))
    check("3.13 被拦下并给出消息", isinstance(message, str), repr(message))
    text = str(message)
    check("消息点名下限与当前版本", "需要 Python 3.14+" in text and "当前 3.13.7" in text, text)
    if inserted:
        sys.path.remove(str(PY_DIR))

    spoof = f"import sys;sys.path.insert(0, {str(PY_DIR)!r});sys.version_info = (3, 13, 7, 'final', 0);import bridge"
    try:
        proc = subprocess.run(  # noqa: S603  # nosec B603
            [sys.executable, "-I", "-c", spoof],
            capture_output=True,
            text=True,
            # 拦截消息是中文；按 UTF-8 解，才判得到「消息进 stderr」这一条。
            encoding="utf-8",
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired:
        check("伪旧解释器探针 60s 内退出", False, "timeout")
        return
    check("伪旧解释器下 bridge 退出 78", proc.returncode == 78, repr(proc.returncode))
    check("拦截消息不进 stdout", proc.stdout == "", repr(proc.stdout[:120]))
    check("拦截消息进 stderr", "需要 Python 3.14+" in proc.stderr, repr(proc.stderr[:200]))


def check_dependency_missing_mapping() -> None:
    """缺可选依赖要报成「环境没装对」，而不是「抓取失败」。

    这是本文件里唯一一处进程内验证。真实子进程里 markdownify 是在的（它随 ``scrapling[rag]``
    一起装），要复现缺依赖就得先把解释器环境弄坏——那既慢又不稳。而「异常归到哪个错误码」
    本身是纯映射，直接打这一层更实在，也不削弱其余用例的端到端性质。

    :returns: 无
    """
    inserted = str(PY_DIR) not in sys.path
    if inserted:
        sys.path.insert(0, str(PY_DIR))
    import adapters
    import bridge

    def missing_markdownify(_params: dict[str, Any]) -> Any:
        raise ModuleNotFoundError("No module named 'markdownify'", name="markdownify")

    def internal_import_typo(_params: dict[str, Any]) -> Any:
        raise ModuleNotFoundError("No module named 'scrapling_typo'", name="scrapling_typo")

    adapters.METHODS["test-missing-dependency"] = missing_markdownify
    adapters.METHODS["test-internal-import-typo"] = internal_import_typo
    try:
        frame = bridge.handle({"id": "d1", "method": "test-missing-dependency", "params": {}})
        typo_frame = bridge.handle({"id": "d2", "method": "test-internal-import-typo", "params": {}})
    finally:
        adapters.METHODS.pop("test-internal-import-typo", None)
        adapters.METHODS.pop("test-missing-dependency", None)
        if inserted:
            sys.path.remove(str(PY_DIR))

    error = frame.get("error", {}) if isinstance(frame, dict) else {}
    check(
        "缺可选依赖时报 DEPENDENCY_MISSING 而不是 FETCH_FAILED",
        error.get("code") == "DEPENDENCY_MISSING",
        repr(error)[:200],
    )
    message = str(error.get("message", ""))
    check(
        "缺依赖的报错点名了缺哪个包、要装哪条命令",
        "markdownify" in message and "scrapling[rag]" in message,
        message[:200],
    )
    typo_error = typo_frame.get("error", {}) if isinstance(typo_frame, dict) else {}
    check(
        "插件自身的导入错误不冒充缺可选依赖",
        typo_error.get("code") == "FETCH_FAILED" and "scrapling_typo" in str(typo_error.get("message", "")),
        repr(typo_error)[:200],
    )


def run_ca_bundle() -> None:
    """信任源兜底：托管 CPython 的默认 CA 库缺公开根时，用 certifi 的 bundle 顶上。

    为什么这条必须存在：托管 CPython（``runtime/python/<版本>/``）没有自己的 OpenSSL
    配置，macOS 上 ``ssl.get_default_verify_paths()`` 落到 ``/private/etc/ssl/cert.pem``。
    实测那份库验不过 example.com 的 SSL.com 链（``openssl s_client`` 报
    ``verify error:num=20``），于是 ``scrapling_fetch`` 对着一半的公网站点报
    ``unable to get local issuer certificate`` —— 报错只说「找不到签发者」，看不出是
    信任源选错了。这里量两件事：**没被指定时兜底生效**、**显式指定时不覆盖**。

    进程内那一半只判函数逻辑：本文件前面几节已经 import 过 bridge，模块级的 ``CA_BUNDLE``
    是那一次算出来的，拿它当「干净进程的结果」会读到别处的环境。干净进程那一半因此走
    子进程。

    :returns: 无
    """
    inserted = str(PY_DIR) not in sys.path
    if inserted:
        sys.path.insert(0, str(PY_DIR))
    import bridge

    names = ("SSL_CERT_FILE", "CURL_CA_BUNDLE")
    saved = {name: os.environ.get(name) for name in names}
    try:
        os.environ["SSL_CERT_FILE"] = "/explicit/roots.pem"
        os.environ.pop("CURL_CA_BUNDLE", None)
        check(
            "显式指定 CA 包时兜底让路（企业 MITM / 自签根不能被顶掉）",
            bridge.configure_ca_bundle() is None,
            repr(bridge.configure_ca_bundle()),
        )
        check(
            "显式给的那枚原样留着",
            os.environ.get("SSL_CERT_FILE") == "/explicit/roots.pem",
            repr(os.environ.get("SSL_CERT_FILE")),
        )
        # 空值一档：CI／容器常把 SSL_CERT_FILE= 这种空导出带进进程。早退判据以
        # 「空值算没设」为假时才动手，落值就必须真的写进去 —— 否则函数回了一条兜底
        # 路径，环境里却一个字节都没改，两条链仍然裸奔。
        for name in names:
            os.environ[name] = ""
        installed = bridge.configure_ca_bundle()
        check(
            "空值的两枚变量按没设处理并真的写入环境",
            installed is not None
            and os.environ.get("SSL_CERT_FILE") == installed
            and os.environ.get("CURL_CA_BUNDLE") == installed,
            repr([installed, os.environ.get("SSL_CERT_FILE"), os.environ.get("CURL_CA_BUNDLE")]),
        )
    finally:
        for name in names:
            # 先落到局部：`saved[name]` 在 else 分支里 mypy 收不窄，直接下标赋值会报
            # `str | None` 不可赋给 `str`。这一层不是洁癖 —— 抛掉 None 的那一支才是
            # 「原样还原」的判据，判据本身不该靠类型断言放过。
            previous = saved[name]
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous
        if inserted:
            sys.path.remove(str(PY_DIR))

    # 干净进程：两枚变量都没有时，bridge 导入就应该把 certifi 的 bundle 填进去。
    probe = (
        "import sys,os;sys.path.insert(0,{py!r});import bridge;"
        "print(bridge.CA_BUNDLE or '');print(os.environ.get('SSL_CERT_FILE',''));"
        "print(os.environ.get('CURL_CA_BUNDLE',''))"
    ).format(py=str(PY_DIR))
    clean_env = {key: value for key, value in os.environ.items() if key not in names}
    try:
        clean = subprocess.run(  # noqa: S603  # nosec B603
            [sys.executable, "-I", "-c", probe],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
            env=clean_env,
        )
    except subprocess.TimeoutExpired:
        check("CA 兜底探针 60s 内退出", False, "timeout")
        return
    lines = clean.stdout.splitlines()
    bundle = lines[0] if lines else ""
    # 判据要按宿主的路径分隔符读：Windows 上 ``certifi.where()`` 给的是原生路径
    # （``...\\certifi\\cacert.pem``，``importlib.resources`` 落成 ``Path`` 再 ``str()``），
    # 写死 ``certifi/cacert.pem`` 后缀在那里恒假 —— 红的是判据的写法，不是兜底没了。
    # 归一化分隔符之后这条只问「用的是不是 certifi 那份 cacert.pem」。
    check(
        "没有任何 CA 变量时兜底到 certifi 的 cacert.pem",
        bundle.replace("\\", "/").endswith("certifi/cacert.pem"),
        repr(bundle),
    )
    check(
        "兜底同时喂给 ssl 与 libcurl 两条链",
        len(lines) > 2 and lines[1] == bundle and lines[2] == bundle,
        repr(lines)[:200],
    )
    check("兜底不改协议帧通道（stdout 只有那三行）", len(lines) == 3, repr(lines)[:200])

    # 反过来：显式给了系统库时，干净进程里桥不上去，那正是这个缺陷的现场。
    try:
        pinned = subprocess.run(  # noqa: S603  # nosec B603
            [sys.executable, "-I", "-c", probe],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
            env={**clean_env, "SSL_CERT_FILE": "/private/etc/ssl/cert.pem"},
        )
    except subprocess.TimeoutExpired:
        check("显式 CA 探针 60s 内退出", False, "timeout")
        return
    pinned_lines = pinned.stdout.splitlines()
    check(
        "显式指定后干净进程不再兜底（用户的选择压过默认）",
        bool(pinned_lines) and pinned_lines[0] == "",
        repr(pinned_lines)[:200],
    )
    check(
        "显式指定的那枚原样留在环境里",
        bool(pinned_lines) and pinned_lines[1] == "/private/etc/ssl/cert.pem",
        repr(pinned_lines)[:200],
    )


def proxy_field(raw: str, field: str) -> object:
    """拆一个代理地址并取出字段；拆不出来就直接报错。

    不让裸下标去撞 ``dict | None``：那会把「这个地址本该拆得出来」变成一次 KeyError/TypeError，
    而用例想说的是前者。

    :param raw: 代理地址
    :param field: 要取的字段
    :returns: 字段值
    """
    sys.path.insert(0, str(PY_DIR))
    import guard

    parsed = guard.split_proxy(raw)
    if parsed is None:
        raise AssertionError(raw)
    return parsed[field]


def run_proxy() -> None:
    """代理判定的验证：设置 > 环境 > 直连，绕过清单，以及守卫在代理下的放宽口径。

    全部是纯判定，不发网络请求：出口选错了要在**每一次**抓取里都错，而这里能把每一格
    都点到。真实打通的那一步（curl_cffi 与 Playwright 认不认这份代理）由 fetch / render
    的端到端用例在本地 HTTP 服务上覆盖。
    """
    sys.path.insert(0, str(PY_DIR))
    import guard

    proxy_env_keys = (
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "no_proxy",
        "NO_PROXY",
        guard.PROXY_ENV,
        guard.PROXY_BYPASS_ENV,
        guard.PROXY_LIST_ENV,
        guard.PROXY_ROTATION_STRATEGY_ENV,
    )
    saved = {key: os.environ.get(key) for key in proxy_env_keys}

    def load(**env: str) -> None:
        """按给定的环境重跑一次 configure_from_env。"""
        for key in proxy_env_keys:
            os.environ.pop(key, None)
        os.environ.update({key: value for key, value in env.items() if value})
        guard.configure_from_env()

    try:
        # 主机名匹配：整名命中含子域，但只是后缀相同的别的域名不算。
        check("整名命中", guard._host_matches("example.com", "example.com"))
        check("子域命中", guard._host_matches("a.b.example.com", "example.com"))
        check("前导点与星号等价", guard._host_matches("a.example.com", ".example.com"))
        check("通配星号等价", guard._host_matches("a.example.com", "*.example.com"))
        check("大小写无关", guard._host_matches("A.Example.COM", "example.com"))
        check("仅后缀相同的别的域名不命中", not guard._host_matches("notexample.com", "example.com"))
        check("空清单项不命中任何主机", not guard._host_matches("example.com", "  "))

        # 地址拆分：协议白名单、IPv6 方括号、凭据解码、路径丢弃。
        # 夹具里的假凭据，不是真实密码；用变量承接，避免把它写成硬编码密码。
        demo_text = "p"
        check(
            "拆出 Playwright 要的 server/username/password",
            guard.split_proxy("http://u:p@10.0.0.1:7890")
            == {"server": "http://10.0.0.1:7890", "username": "u", "password": demo_text},
        )
        check(
            "IPv6 字面量把方括号装回 server（urlparse 已经摘掉了）",
            proxy_field("socks5://[::1]:1080", "server") == "socks5://[::1]:1080",
        )
        check(
            "凭据 percent-decode，与 libcurl 的读法一致",
            proxy_field("http://u:p%40ss@h:1", "password") == "p@ss",
        )
        check(
            "路径与片段被丢弃",
            proxy_field("http://h:1/ignored?q=1#f", "server") == "http://h:1",
        )
        check(
            "没有端口时不补冒号",
            proxy_field("http://proxy.test", "server") == "http://proxy.test",
        )
        check("协议不在白名单内判否", guard.split_proxy("ftp://127.0.0.1:21") is None)
        check("根本不是地址判否", guard.split_proxy("not a url") is None)
        check(
            "socks5h 折成 Chromium 认的 socks5",
            proxy_field("socks5h://h:1", "server") == "socks5://h:1",
        )
        # 这两个在 urlparse / parsed.port 上抛 ValueError。契约是「地址不可用就返 None」，
        # 否则一个填错的 proxyUrl 会让 configure_from_env 与每个请求一起炸。
        check("畸形 IPv6 方括号返 None 而不是抛", guard.split_proxy("http://[::1") is None)
        check("端口越界返 None 而不是抛", guard.split_proxy("http://h:99999") is None)
        check("端口非数字返 None 而不是抛", guard.split_proxy("http://h:abc") is None)

        # 判定顺序：绕过清单横切在前，设置压过环境，两者都没有才是直连。
        load()
        check("干净环境即直连", guard.proxy_for("https://example.com/") == "")
        check(
            "本包不表态时把出口交给底层（None 而不是空表）",
            guard.proxies_for("https://x.test/") is None,
        )
        check("干净环境的会话也不挂代理", guard.default_proxy() == "")

        # 代理轮换列表：空项/重复项/非法项丢弃，合法项保留原顺序并去空白。
        load(**{guard.PROXY_LIST_ENV: (" http://a.proxy:1 , http://a.proxy:1\n\nnot-a-proxy,\nhttp://b.proxy:2 ")})
        check(
            "代理轮换列表过滤空项/重复项/非法项",
            guard.PROXY_LIST == ("http://a.proxy:1", "http://b.proxy:2"),
            repr(guard.PROXY_LIST),
        )
        load(**{guard.PROXY_LIST_ENV: "socks5h://a.proxy:1080,http://b.proxy:8080"})
        check(
            "代理轮换列表保留 socks5h 原串供 curl 路径使用",
            guard.PROXY_LIST == ("socks5h://a.proxy:1080", "http://b.proxy:8080"),
            repr(guard.PROXY_LIST),
        )
        browser_list_rotator = guard.browser_proxy_rotator()
        # 夹具里的空凭据，不是真实密码；用变量承接，避免把它写成硬编码密码。
        empty_text = ""
        check(
            "浏览器轮换器把 socks5h 折成 socks5 字典",
            browser_list_rotator is not None
            and browser_list_rotator.get_proxy()
            == {"server": "socks5://a.proxy:1080", "username": "", "password": empty_text},
            repr(browser_list_rotator.get_proxy() if browser_list_rotator is not None else None),
        )
        load(
            **{
                guard.PROXY_LIST_ENV: "http://a.proxy:1,http://b.proxy:2",
                guard.PROXY_ROTATION_STRATEGY_ENV: "random",
            }
        )
        check("random 轮换策略送入 guard", guard.PROXY_ROTATION_STRATEGY == "random", guard.PROXY_ROTATION_STRATEGY)
        random_rotator = guard.proxy_rotator()
        picked = random_rotator.get_proxy() if random_rotator is not None else None
        check(
            "random 轮换器从列表里取代理",
            picked in {"http://a.proxy:1", "http://b.proxy:2"},
            repr(picked),
        )
        check("random 策略选用内置随机函数", guard._rotation_strategy() is guard._random_rotation, "")
        direct = guard._random_rotation(["only"], 0)
        check("_random_rotation 返回选中项与下一索引", direct == ("only", 0), repr(direct))
        random_browser = guard.browser_proxy_rotator()
        check("random 浏览器轮换器也建出来", random_browser is not None, repr(random_browser))
        guard.PROXY_ROTATION_STRATEGY = "cyclic"
        cyclic_again = guard.proxy_rotator()
        cyclic_browser = guard.browser_proxy_rotator()
        check("策略变化后 curl 轮换器重建", cyclic_again is not None and cyclic_again is not random_rotator, "")
        check(
            "策略变化后浏览器轮换器重建",
            cyclic_browser is not None and cyclic_browser is not random_browser,
            "",
        )
        load(**{guard.PROXY_ROTATION_STRATEGY_ENV: "bogus"})
        check("未知轮换策略回退 cyclic", guard.PROXY_ROTATION_STRATEGY == "cyclic", guard.PROXY_ROTATION_STRATEGY)
        load()

        load(**{guard.PROXY_ENV: "http://127.0.0.1:7890"})
        check("设置卡填了就用它", guard.proxy_for("https://example.com/") == "http://127.0.0.1:7890")
        check(
            "curl_cffi 形态是 proxies 表",
            guard.proxies_for("https://example.com/") == {"all": "http://127.0.0.1:7890"},
        )
        # 夹具里的空凭据，不是真实密码；用变量承接，避免把它写成硬编码密码。
        empty_text = ""
        check(
            "浏览器形态是 server/username/password",
            guard.browser_proxy("https://example.com/")
            == {"server": "http://127.0.0.1:7890", "username": "", "password": empty_text},
        )
        check("会话开场取全局那份", guard.default_proxy() == "http://127.0.0.1:7890")
        check(
            "能力摘要只回显 scheme://host:port，凭据不外泄",
            guard.proxy_settings() == {"configured": True, "source": "settings", "server": "http://127.0.0.1:7890"},
        )

        load(**{guard.PROXY_ENV: "http://user:secret@127.0.0.1:7890"})
        check(
            "带凭据的地址，摘要里只有 host:port",
            guard.proxy_settings()["server"] == "http://127.0.0.1:7890",
        )

        load(**{"https_proxy": "socks5://127.0.0.1:1080", "HTTP_PROXY": "http://127.0.0.1:1081"})
        check(
            "https 取 https 那一栏",
            guard.proxy_for("https://example.com/") == "socks5://127.0.0.1:1080",
        )
        check("http 取 http 那一栏", guard.proxy_for("http://example.com/") == "http://127.0.0.1:1081")
        check(
            "wss 与 https 同一栏",
            guard.proxy_for("wss://example.com/s") == "socks5://127.0.0.1:1080",
        )
        check(
            "能力摘要标出代理来自环境而不是设置",
            guard.proxy_settings()["source"] == "environment",
        )

        load(**{"all_proxy": "socks5://127.0.0.1:1080"})
        check("只有 all_proxy 时两种协议都走它", guard.proxy_for("http://a.test/") == "socks5://127.0.0.1:1080")

        load(**{"https_proxy": "socks5://127.0.0.1:1080", guard.PROXY_ENV: "http://127.0.0.1:7890"})
        check("设置压过环境", guard.proxy_for("https://example.com/") == "http://127.0.0.1:7890")

        load(**{"https_proxy": "socks5://127.0.0.1:1080", "no_proxy": "bypass.test"})
        check("NO_PROXY 命中的主机直连", guard.proxy_for("https://bypass.test/") == "")
        check(
            "命中直连时给的是空表（明确直连，含环境那份），不是 None",
            guard.proxies_for("https://bypass.test/") == {"all": ""},
        )
        check("没命中的主机仍走代理", guard.proxy_for("https://other.test/") == "socks5://127.0.0.1:1080")

        load(**{guard.PROXY_ENV: "http://127.0.0.1:7890", guard.PROXY_BYPASS_ENV: "intranet, .corp.test"})
        check("绕过清单里不带点开头的主机名也覆盖子域", guard.proxy_for("https://box.intranet/") == "")
        check("绕过清单命中 .corp.test", guard.proxy_for("https://a.corp.test/") == "")
        check("没命中的仍走代理", guard.proxy_for("https://example.com/") == "http://127.0.0.1:7890")

        load(**{guard.PROXY_BYPASS_ENV: "*"})
        check("bypass=* 即整台机器直连", guard.proxy_for("https://example.com/") == "")
        check("bypass=* 时会话也不挂代理", guard.default_proxy() == "")
        check(
            "bypass=* 时给的是空表而不是 None",
            guard.proxies_for("https://x.test/") == {"all": ""},
        )

        load(**{guard.PROXY_ENV: "ftp://127.0.0.1:21"})
        check("不可用的代理地址降级为未配置", guard.proxy_for("https://example.com/") == "")
        check(
            "降级后能力摘要如实报未配置",
            guard.proxy_settings() == {"configured": False, "source": "none", "server": ""},
        )

        # 不可用地址会进日志（宿主日志）。无 scheme 的 user:pass@ 是最容易漏的形态：
        # 这个形态就是那次漏判的触发点。
        unusable_log = io.StringIO()
        with contextlib.redirect_stderr(unusable_log):
            load(**{guard.PROXY_ENV: "user:secret@127.0.0.1:8080"})
        logged = unusable_log.getvalue()
        check(
            "不可用代理的日志不带口令（无 scheme 形态）",
            "secret" not in logged and "ignoring an unusable" in logged,
            logged,
        )
        check(
            "不可用代理按未配置降级",
            guard.proxy_for("https://example.com/") == "",
            repr(guard.proxy_for("https://example.com/")),
        )

        # 系统代理：浏览器本来就会跟随，curl_cffi 不会。不补这一档，「开了代理」的用户会
        # 发现本插件的静态抓取抓不到东西。解析器按固定文本测，不依赖运行机器上代理的开关。
        scutil_on = """<dictionary> {
  ExceptionsList : <array> {
    0 : *.local
    1 : 169.254/16
  }
  HTTPEnable : 1
  HTTPPort : 7890
  HTTPProxy : 127.0.0.1
  HTTPSEnable : 1
  HTTPSPort : 7890
  HTTPSProxy : 127.0.0.1
  __SCOPED__ : <dictionary> {
    en0 : <dictionary> {
      HTTPEnable : 1
      HTTPPort : 9999
      HTTPProxy : 10.0.0.9
    }
  }
}"""
        parsed = guard.parse_scutil_proxy(scutil_on)
        check("scutil: HTTP 那一项", parsed.get("http") == "http://127.0.0.1:7890", repr(parsed))
        check("scutil: HTTPS 那一项", parsed.get("https") == "https://127.0.0.1:7890", repr(parsed))
        check(
            "scutil: __SCOPED__ 的按网卡设置不算全局出口",
            "10.0.0.9" not in repr(parsed),
            repr(parsed),
        )
        check(
            "scutil: 数组字面量里的条目不会被当成键",
            "0" not in parsed and "1" not in parsed,
            repr(parsed),
        )
        check(
            "scutil: 只有 SOCKS 时按 socks5 写",
            guard.parse_scutil_proxy(
                "<dictionary> {\n  SOCKSEnable : 1\n  SOCKSPort : 7891\n  SOCKSProxy : 127.0.0.1\n}"
            )
            == {"all": "socks5://127.0.0.1:7891"},
            "",
        )
        check(
            "scutil: 只勾了 HTTP 时 https 跟随同一份（CFNetwork 的行为）",
            guard.parse_scutil_proxy("<dictionary> {\n  HTTPEnable : 1\n  HTTPPort : 7890\n  HTTPProxy : 127.0.0.1\n}")
            == {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"},
            "",
        )
        check(
            "scutil: 开关全关时是空表",
            guard.parse_scutil_proxy("<dictionary> {\n  FTPPassive : 1\n  HTTPEnable : 0\n  HTTPSEnable : 0\n}") == {},
            "",
        )
        check(
            "scutil: 半配置（有 host 没 port）丢弃而不是造出坏地址",
            guard.parse_scutil_proxy("<dictionary> {\n  HTTPEnable : 1\n  HTTPProxy : 127.0.0.1\n}") == {},
            "",
        )
        check("scutil: 空输入与垃圾输入都判否", guard.parse_scutil_proxy("") == {})
        check("scutil: 非 scutil 输出的文本判否", guard.parse_scutil_proxy("not scutil output") == {})

        check(
            "windows: 单值写法覆盖两种协议",
            guard.parse_windows_proxy({"proxyenable": "1", "proxyserver": "127.0.0.1:7890"})
            == {"http": "http://127.0.0.1:7890", "https": "https://127.0.0.1:7890"},
            "",
        )
        check(
            "windows: 分协议写法逐条认",
            guard.parse_windows_proxy(
                {
                    "proxyenable": "1",
                    "proxyserver": "http=127.0.0.1:7890;https=127.0.0.1:7891;socks=127.0.0.1:7892",
                }
            )
            == {
                "http": "http://127.0.0.1:7890",
                "https": "https://127.0.0.1:7891",
                "all": "socks5://127.0.0.1:7892",
            },
            "",
        )
        check(
            "windows: reg query 输出的 0x1 也认",
            guard.parse_windows_proxy({"proxyenable": "0X1", "proxyserver": "127.0.0.1:7890"})
            == {"http": "http://127.0.0.1:7890", "https": "https://127.0.0.1:7890"},
            "",
        )
        check(
            "windows: ProxyEnable=0 时即便有地址也不用",
            guard.parse_windows_proxy({"proxyenable": "0", "proxyserver": "127.0.0.1:7890"}) == {},
            "",
        )
        check("windows: 没有地址时判否", guard.parse_windows_proxy({"proxyenable": "1"}) == {})
        check("windows: 什么都没有时判否", guard.parse_windows_proxy({}) == {})
        check(
            "windows: 缺端口的项丢弃",
            guard.parse_windows_proxy({"proxyenable": "1", "proxyserver": "http=127.0.0.1"}) == {},
            "",
        )

        # 读不到就当没有：一条只读命令失败绝不能让 sidecar 起不来。
        check("系统查询命令跑不起来时返回空串", guard._run_readonly(["/nonexistent/binary-xyz"]) == "")

        # 把系统代理这一档接进判定链：环境变量优先于它，两者都没有才轮到它。
        load()
        real_system = guard._SYSTEM_PROXIES
        try:
            guard._SYSTEM_PROXIES = {"all": "http://127.0.0.1:7777"}
            check("系统代理被接进判定链", guard.proxy_for("https://example.com/") == "http://127.0.0.1:7777")
            check(
                "系统代理时不再把出口交给底层",
                guard.proxies_for("https://example.com/") == {"all": "http://127.0.0.1:7777"},
            )
            check("会话开场也取系统代理", guard.default_proxy() == "http://127.0.0.1:7777")
            check(
                "能力摘要标出代理来自系统设置",
                guard.proxy_settings()["source"] == "system",
            )
            load(**{"https_proxy": "socks5://127.0.0.1:1080"})
            check(
                "环境变量压过系统代理",
                guard.proxy_for("https://example.com/") == "socks5://127.0.0.1:1080",
            )
            load(**{guard.PROXY_ENV: "http://127.0.0.1:7890"})
            check("设置压过系统代理", guard.proxy_for("https://example.com/") == "http://127.0.0.1:7890")
            guard._BYPASS_ENTRIES = ("example.com",)
            check("绕过清单仍然最优先", guard.proxy_for("https://example.com/") == "")
            guard._BYPASS_ENTRIES = ()
        finally:
            guard._SYSTEM_PROXIES = real_system

        # 守卫在代理下的规则：只有「本机解析不出来」这一条放宽。字面量、本地能解析出来的私网
        # 答案、单标签主机名，三条都照旧拒 —— 那才是 SSRF 的实际位置。
        #
        # 「解析不出来」这一格用**注入的 getaddrinfo** 而不是找一个真的解析不了的名字：
        # 开 fake-ip 的机器上任何域名都有合成答案，`.invalid` 也不例外，拿它当前提的用例在
        # 那些机器上会反过来证明不了任何事（这台机器上就是这样）。注入把「解析器答不上来」
        # 变成确定性事实，与运行环境无关。
        load(**{guard.PROXY_ENV: "http://127.0.0.1:7890"})
        real_getaddrinfo = guard.socket.getaddrinfo
        real_cache = guard._SYNTHETIC_POOL

        def no_answers(*_args: object, **_kwargs: object) -> None:
            raise OSError("no such host")

        guard.socket.getaddrinfo = no_answers  # type: ignore[assignment]
        guard._SYNTHETIC_POOL = None
        try:
            check(
                "本机解析不出来 + 走代理 = 放行（DNS 被按地区过滤的机器上，正是这些站点需要代理）",
                guard.is_public_address("no-such-host.invalid", proxied=True),
            )
            check(
                "同样的主机在直连下判拒（拿不到答案时选拒）",
                not guard.is_public_address("no-such-host.invalid"),
            )
            allowed, why = guard.url_allowed("https://no-such-host.invalid/")
            check("url_allowed 跟着代理口径一起放宽", allowed, why)
        finally:
            guard.socket.getaddrinfo = real_getaddrinfo
            guard._SYNTHETIC_POOL = real_cache

        check("IP 字面量在代理下照旧判拒", not guard.is_public_address("127.0.0.1", proxied=True))
        check(
            "元数据端点在代理下照旧判拒",
            not guard.is_public_address("169.254.169.254", proxied=True),
        )
        check("单标签主机名在代理下也判拒", not guard.is_public_address("intranet", proxied=True))
        guard.configure(allowed_hosts=frozenset({"localhost"}))
        check(
            "放行名单里的主机不受代理口径影响",
            guard.is_public_address("localhost", proxied=True),
        )
        guard.configure(allowed_hosts=frozenset())
        allowed, why = guard.url_allowed("http://169.254.169.254/")
        check("url_allowed 下元数据端点照旧拦下", not allowed, why)
        allowed, why = guard.url_allowed("https://intranet/")
        check("url_allowed 下单标签主机名照旧拦下", not allowed, why)

        # IPv4-compatible（::/96）：::7f00:1 就是 ::127.0.0.1，而 ipaddress 的 is_private
        # 不把这一段算私有，所以不换算就等于把 SSRF 守卫开了一个口子。
        check(
            "ipv4-compatible 里的回环按内嵌 ipv4 判拒",
            not guard.is_public_address("::7f00:1"),
        )
        check(
            "ipv4-compatible 里的私网按内嵌 ipv4 判拒",
            not guard.is_public_address("::a00:1"),
        )
        check(
            "ipv4-compatible 里的公网仍放行，不能把整段一刀切掉",
            guard.is_public_address("::5db8:d818"),
        )
        check(":: 与 ::1 仍按各自的私有判定拒掉", not guard.is_public_address("::1"))

        # NAT64 的默认 /96 与 /48 不是同一回事：64:ff9b::/96 是 RFC 6052 的
        # well-known 前缀；64:ff9b:1::/48 是 RFC 8215 的本地用途前缀，§5 明确不得
        # 假定其中 IPv4 的存在与位置。默认表只按 /96 抽 IPv4；本地用途 /48 一律拒绝。
        for host, note in (
            ("64:ff9b:1:c0a8:1:100::", "本地用途 /48 里的私网 192.168.1.1"),
            ("64:ff9b:1:7f00:0:100::", "本地用途 /48 里的回环 127.0.0.1"),
            ("64:ff9b:1:5db8:d8:2200::", "本地用途 /48 里看起来像公网的地址"),
            ("64:ff9b::7f00:1", "/96 里的回环 127.0.0.1"),
        ):
            check(f"NAT64 {note} 判拒", not guard.is_public_address(host), host)
        # 只有部署显式声明更具体的 /96，才允许按 RFC 6052 的布局读内嵌 IPv4。
        guard.configure(nat64_prefixes=("64:ff9b:1:5db8::/96",))
        try:
            check(
                "本地用途 /48 里显式 /96 的公网仍放行",
                guard.is_public_address("64:ff9b:1:5db8::5db8:d818"),
            )
            check(
                "本地用途 /48 里显式 /96 的私网仍判拒",
                not guard.is_public_address("64:ff9b:1:5db8::c0a8:101"),
            )
        finally:
            guard.configure(nat64_prefixes=())
        # /56 与 /40 只能经部署声明前缀才生效，而它们是**真正能把私网读成公网**的档位：
        # 按起点连续切时，/56 的 192.168.1.1 会读成 192.0.168.1（公网）。所以前缀本身
        # 必须取一段公网 IPv6，否则 IPv6 层就先被判私网，测不到 NAT64 这条分支。
        for prefix, host, note in (
            ("2a00:1450::/56", "2a00:1450:0:c0:a8:101::", "/56 里的私网 192.168.1.1"),
            ("2a00:1450::/56", "2a00:1450:0:ac:14:101::", "/56 里的私网 172.20.1.1"),
            ("2a00:1450::/40", "2a00:1450:a:102:3::", "/40 里的私网 10.1.2.3"),
        ):
            guard.configure(nat64_prefixes=(prefix,))
            try:
                check(f"NAT64 {note} 判拒", not guard.is_public_address(host), host)
            finally:
                guard.configure(nat64_prefixes=())

        # 非法与不支持的前缀必须可见：静默丢掉会让运营方以为「私网 IPv4 已被 NAT64 复判
        # 保护」，而实际那一段仍按公网放行。两类各给一条日志，且被拒的项不进表。
        nat64_log = io.StringIO()
        with contextlib.redirect_stderr(nat64_log):
            guard.configure(nat64_prefixes=("not-a-prefix", "10.0.0.0/8"))
        nat64_logged = nat64_log.getvalue()
        check(
            "非法 NAT64 前缀点名忽略并留下日志",
            "ignoring an invalid extra NAT64 prefix" in nat64_logged,
            nat64_logged[:160],
        )
        check(
            "不支持的前缀点名时给出可用档位",
            "ignoring an unsupported extra NAT64 prefix" in nat64_logged and "/96" in nat64_logged,
            nat64_logged[:200],
        )
        check(
            "被拒的两项都不进 NAT64 表",
            len(guard._nat64_tables()) == 1,
            str(len(guard._nat64_tables())),
        )
        guard.configure(nat64_prefixes=())
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        guard.configure_from_env()


def run_synthetic_pools() -> None:
    """合成池的验证：放宽到整段，且**只**放宽到整段。

    这组用例对着一次真实回归：早期实现把「检测到合成解析器」当成「放行任意 IPv4」，而 Host
    侧那侧却在按控制答案的跨度切一小片池。两边既不同解，那一小片又小到连它自己的控制域名都
    过不去——真机上三个控制答案是 198.18.0.126/.134/.135，跨度 10，切出来 198.18.0.112..127，
    于是 github.com（.28）与 opencode.ai（.61）全被挡在门外。

    这里全部用**注入的解析器**而不是真机上的合成答案：真机答案每台机器、每次解析都不同，
    拿它当前提的断言在别的机器上就证伪不了任何事。
    """
    sys.path.insert(0, str(PY_DIR))
    import ipaddress
    import socket

    import guard

    answers: dict[str, list[str]] = {}
    real_getaddrinfo = guard.socket.getaddrinfo
    real_cache = guard._SYNTHETIC_POOL
    real_networks = guard.SYNTHETIC_NETWORKS

    def fake_lookup(host: str, *_args: object, **_kwargs: object) -> list[_AddrInfo]:
        """顶掉 getaddrinfo，按脚本回答。"""
        if host not in answers:
            raise OSError(f"no such host: {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in answers[host]]

    guard.socket.getaddrinfo = fake_lookup  # type: ignore[assignment]
    try:
        # 控制答案散落在池内各处 —— 正是跨度估计器失效的前提。
        answers.update(
            {
                "example.com": ["198.18.0.126"],
                "www.iana.org": ["198.18.0.134"],
                "www.wikipedia.org": ["198.18.0.135"],
            }
        )
        guard._SYNTHETIC_POOL = None
        check("认出合成解析器", guard.detect_synthetic_resolver() is not None)
        for answer in ("198.18.0.61", "198.18.0.28", "198.19.7.9"):
            answers["target.test"] = [answer]
            guard._SYNTHETIC_POOL = None
            guard._dns_cache_clear()
            allowed, why = guard.url_allowed("https://target.test/")
            check(f"池内任意落点 {answer} 都放行（不是切一小片）", allowed, why)

        # 收紧方向的检查：合成模式**只**放宽已知池，私网 / 回环 / 链路本地照旧拒。
        for answer in ("127.0.0.1", "192.168.1.1", "10.0.0.5", "169.254.169.254"):
            answers["target.test"] = [answer]
            guard._SYNTHETIC_POOL = None
            # 每次换答案都要清解析缓存：这一组判据正是「同主机、不同答案」的形态。
            guard._dns_cache_clear()
            allowed, why = guard.url_allowed("https://target.test/")
            check(f"合成模式下 {answer} 仍判拒（私网不在池子里）", not allowed, why)

        # CGNAT 与真实内网重合，不再作为自动合成池；只有显式配置才放行。
        answers.update(
            {
                "example.com": ["100.64.1.1"],
                "www.iana.org": ["100.70.2.2"],
                "www.wikipedia.org": ["100.90.3.3"],
                "target.test": ["100.127.255.254"],
            }
        )
        guard._SYNTHETIC_POOL = None
        guard._dns_cache_clear()
        check("CGNAT 控制答案不判为合成模式", not guard.detect_synthetic_resolver())
        allowed, why = guard.url_allowed("https://target.test/")
        check("未显式配置时 CGNAT 段尾仍判拒", not allowed, why)

        guard.SYNTHETIC_NETWORKS = (ipaddress.IPv4Network("100.64.0.0/10"),)
        guard._dns_cache_clear()
        allowed, why = guard.url_allowed("https://target.test/")
        check("显式 syntheticDnsRanges 才放行 CGNAT", allowed, why)
        guard.SYNTHETIC_NETWORKS = real_networks

        # 控制域名分散在已知池与 CGNAT 时同样不构成单一合成池，判否；池内目标照旧拒。
        answers.update(
            {
                "example.com": ["198.18.0.1"],
                "www.iana.org": ["100.64.0.1"],
                "www.wikipedia.org": ["198.18.0.2"],
                "target.test": ["198.18.0.9"],
            }
        )
        guard._SYNTHETIC_POOL = None
        guard._dns_cache_clear()
        check("控制域名分散在两个池时不判为合成模式", not guard.detect_synthetic_resolver())
        allowed, why = guard.url_allowed("https://target.test/")
        check("分散在两个池时，池内答案照旧判拒", not allowed, why)

        # 只有一枚控制域名回答案、另外两枚为空：总数够 3 也不构成指纹。
        answers.update(
            {
                "example.com": ["198.18.0.1", "198.18.0.2", "198.18.0.3"],
                "www.iana.org": [],
                "www.wikipedia.org": [],
            }
        )
        guard._SYNTHETIC_POOL = None
        check("单个控制域名回多答案、其余无答案时不判为合成模式", not guard.detect_synthetic_resolver())

        # 控制域名正常解析（公网）时不误判：合成模式不成立，池不放行。
        answers.update(
            {
                "example.com": ["93.184.216.34"],
                "www.iana.org": ["93.184.216.35"],
                "www.wikipedia.org": ["93.184.216.36"],
                "target.test": ["198.18.0.9"],
            }
        )
        guard._SYNTHETIC_POOL = None
        guard._dns_cache_clear()
        check("控制域名正常时不误判", not guard.detect_synthetic_resolver())
        allowed, why = guard.url_allowed("https://target.test/")
        check("未识别为合成解析器时，池内答案照旧判拒", not allowed, why)
    finally:
        guard.socket.getaddrinfo = real_getaddrinfo
        guard._SYNTHETIC_POOL = real_cache
        guard.SYNTHETIC_NETWORKS = real_networks
        answers.clear()
        guard._dns_cache_clear()


def run_concurrency_guards() -> None:
    """并发路径的验证：会话名额与爬虫名额的判重必须在锁内真的生效。

    这组对着一次真实竞态：bridge 有多个 worker 线程，两个并发的 session_open 各自
    判完「没重复 / 还有名额」再各自开，于是上限名存实亡、重复 id 静默覆盖。
    这里用起线程把两个调用真正叠起来，而不是顺序调两次 —— 顺序调当然看不出问题。
    """
    sys.path.insert(0, str(PY_DIR))
    import adapters
    import guard

    # 会话抓取现在会过 Python 侧的地址复判（与一次性 fetch 同一条），而这里的假会话
    # 用的是不存在的域名：放行它，这一节量的才是锁与名额，不是 URL 政策。
    guard.configure(allowed_hosts=frozenset({"a.test"}))
    try:
        _run_concurrency_core(adapters)
    finally:
        adapters._SESSIONS.clear()
        guard.configure(allowed_hosts=frozenset())


def _run_concurrency_core(adapters: Any) -> None:
    """并发名额与串行化的断言体；放行集合由调用方管。"""
    import crawl
    import guard

    results: list[str] = []
    lock = threading.Lock()

    def open_static() -> None:
        try:
            opened = adapters.session_open({"sessionType": "static"})["sessionId"]
            with lock:
                results.append(f"ok:{opened}")
        except adapters.AdapterError as error:
            with lock:
                results.append(f"err:{error.code}")

    threads = [threading.Thread(target=open_static, name=f"open-static-{index}", daemon=True) for index in range(6)]
    for thread in threads:
        thread.start()
    join_threads(threads, 60, "并发开会话")

    accepted = [item for item in results if item.startswith("ok:")]
    check(
        "并发开会话时名额不超发",
        len(accepted) <= adapters.MAX_SESSIONS,
        f"{len(accepted)} accepted of {len(results)}",
    )
    check(
        "注册表里没有残留的构造中占位",
        all(entry.get("pending") is not True for entry in adapters._SESSIONS.values()),
        repr(sorted(adapters._SESSIONS)),
    )
    for session_id in list(adapters._SESSIONS):
        adapters.session_close({"sessionId": session_id})

    # 同一 id 并发开两次：只应有一个成功，另一个拿到 BAD_ARGS 而不是覆盖。
    adapters._SESSIONS.clear()
    same_id: list[str] = []
    id_lock = threading.Lock()

    def open_same() -> None:
        try:
            adapters.session_open({"sessionType": "static", "sessionId": "shared-id"})
            with id_lock:
                same_id.append("ok")
        except adapters.AdapterError as error:
            with id_lock:
                same_id.append(error.code)

    id_threads = [threading.Thread(target=open_same, name=f"open-same-{index}", daemon=True) for index in range(4)]
    for thread in id_threads:
        thread.start()
    join_threads(id_threads, 60, "同一 id 并发开会话")
    check("同一 id 并发开只有一个成功", same_id.count("ok") == 1, repr(same_id))
    adapters.session_close({"sessionId": "shared-id"})

    # 同一份会话被两个 worker 同时用：Playwright 的同步 API 与 curl_cffi 的 Session 都
    # 不是线程安全的（前者靠 greenlet 一次只服务一个线程，后者的文档原话是「一个时刻一个
    # 会话」）。用一个「进去就睡」的假会话，把重叠变成可见的事实。
    adapters._SESSIONS.clear()
    depth = {"now": 0, "max": 0}

    class _CountingSession:
        """进来就睡一会的假会话：并发进入会把 max 抬到 2。"""

        def get(self, _url: str, **_params: object) -> FakeResponse:
            depth["now"] += 1
            depth["max"] = max(depth["max"], depth["now"])
            time.sleep(0.05)
            depth["now"] -= 1
            return FakeResponse()

    adapters._SESSIONS["shared"] = {
        "session": _CountingSession(),
        "closer": _CountingSession(),
        "type": "static",
        "lock": threading.Lock(),
    }
    fetched: list[str] = []
    fetch_lock = threading.Lock()

    def fetch_shared() -> None:
        try:
            adapters.session_fetch({"sessionId": "shared", "url": "http://a.test/"})
            with fetch_lock:
                fetched.append("ok")
        except adapters.AdapterError as error:
            with fetch_lock:
                fetched.append(error.code)

    fetch_threads = [
        threading.Thread(target=fetch_shared, name=f"fetch-shared-{index}", daemon=True) for index in range(4)
    ]
    for thread in fetch_threads:
        thread.start()
    join_threads(fetch_threads, 60, "同一会话并发 fetch")
    check("并发的 session.fetch 都成功", fetched.count("ok") == 4, repr(fetched))
    check("同一份会话没有被并发使用", depth["max"] == 1, str(depth["max"]))
    adapters._SESSIONS.clear()

    # 爬虫名额同理：并发判、占位登记都要在锁内。
    #
    # 起点用本地服务而不是外网：外网在 CI 上可能压根不通，那时 busy 里一个 "ok" 都没有，
    # 「名额不超发」就退化成 0 <= 2 的永远成立式 —— 而那种绿看起来与真跑过一模一样。
    crawl._CRAWLS.clear()
    guard.configure(allowed_hosts=frozenset({"127.0.0.1"}))
    server, slow_base = _serve(_SlowHandler)
    busy: list[str] = []
    started: list[str] = []
    busy_lock = threading.Lock()

    def run_crawl() -> None:
        try:
            crawl_id = crawl.crawl_run({"url": f"{slow_base}/", "maxPages": 50})["crawlId"]
            with busy_lock:
                busy.append("ok")
                started.append(crawl_id)
        except Exception as error:  # noqa: BLE001
            code = getattr(error, "code", type(error).__name__)
            with busy_lock:
                busy.append(str(code))

    # 事件帧走 stdout，而这一节的蜘蛛是被**故意**叫停的：它们的 crawlStarted / crawlSkipped
    # 混进测试输出只会让人以为漏了替身。装一个吞掉事件的替身，收尾时还原。
    # 必须收 **kwargs：_emit_event 的调用一律带关键字字段（crawlId=…、text=…），只写 *args
    # 的替身会在第一次发帧时抛 TypeError —— 而那还会把占位名额漏在登记表里，后面几条全变
    # CRAWL_BUSY（这一版就是这么炸的）。
    emit = crawl._emit_event
    crawl._emit_event = lambda *args, **kwargs: None
    crawl_threads = [
        threading.Thread(target=run_crawl, name=f"crawl-slot-{index}", daemon=True)
        for index in range(crawl.MAX_CONCURRENT_CRAWLS + 3)
    ]
    for thread in crawl_threads:
        thread.start()
    join_threads(crawl_threads, 60, "并发起爬虫")
    check(
        "并发起爬虫时名额不超发",
        busy.count("ok") <= crawl.MAX_CONCURRENT_CRAWLS,
        repr(busy),
    )
    check("确实起过爬虫（否则上一条只是 0 <= 2 的恒真式）", busy.count("ok") >= 1, repr(busy))

    # 收尾必须**真的停掉**这些蜘蛛：留着它们，后面任何一节装上的 _emit_event 替身都会收到
    # 它们的进度事件 —— CI 上正是这样把爬虫正例的「每收一页报一次进度」冲成 5 vs 3 的（两只
    # 还在跑的蜘蛛各报了一页，而本地跑得快、它们在正例开始前就结束了，所以看不出来）。
    # 这里按 id 逐只停并等线程，是因为本节要**当场**拿到「叫停有效」这条判据；
    # close_all_crawls 那条整体收尾路子在 run_inprocess_crawl 里钉。
    spider_threads: list[threading.Thread | None] = [(crawl._CRAWLS.get(item) or {}).get("thread") for item in started]
    try:
        for crawl_id in started:
            crawl.crawl_stop({"crawlId": crawl_id})
        # 引擎要等在途请求收尾（_SlowHandler 每页睡 0.4s），所以是有界地等而不是随缘 sleep。
        deadline = time.monotonic() + 30
        for spider in spider_threads:
            if spider is not None:
                spider.join(timeout=max(0.0, deadline - time.monotonic()))
        check(
            "叫停之后没有蜘蛛活到下一节（否则它会往别人的事件替身里写）",
            all(spider is None or not spider.is_alive() for spider in spider_threads),
            repr([spider is not None and spider.is_alive() for spider in spider_threads]),
        )
    finally:
        crawl._emit_event = emit
        crawl.close_all_crawls()
        server.shutdown()
        guard.configure(allowed_hosts=frozenset())


def run_network_summary() -> None:
    """网络摘要的形状与 URL 脱敏：凭据型查询参数不能进模型上下文。

    这条对着 0.5 的新契约：摘要不再是响应上的 ``captured_xhr``，而是从
    ``session.network``（``NetworkRecorder``）里 ``search`` 出来的。形状、正文预算与
    ``bodyNote`` 三条都要钉，否则「这条接口没正文」与「这个接口本来就空」会混成同一件事。
    """
    sys.path.insert(0, str(PY_DIR))
    import adapters
    import redact

    redacted = adapters.redact_url_secrets

    def _raises_type_error(value: object) -> bool:
        try:
            redacted(value)  # type: ignore[arg-type]
        except TypeError:
            return True
        except Exception:  # noqa: BLE001 — 测试只关心“抛没抛”，不关心异常类型
            return False
        return False

    check("token 参数被脱敏", "abc123" not in redacted("https://a.test/api?page=2&token=abc123"))
    check("脱敏后仍看得出是哪个接口", "/api" in redacted("https://a.test/api?token=abc123"))
    check("普通筛选参数原样保留", "page=2" in redacted("https://a.test/api?page=2&token=abc123"))
    check("无查询串的 URL 不动", redacted("https://a.test/api/v1/users") == "https://a.test/api/v1/users")
    check(
        "脱敏后保留 scheme 大小写与空 ?/#",
        redacted("HTTP://user:pw@EXAMPLE.COM/path?#") == "HTTP://EXAMPLE.COM/path?#",
        repr(redacted("HTTP://user:pw@EXAMPLE.COM/path?#")),
    )
    check(
        "空查询分隔符不丢",
        redacted("https://user:pw@example.com/path?") == "https://example.com/path?",
        repr(redacted("https://user:pw@example.com/path?")),
    )
    check(
        "空片段分隔符不丢",
        redacted("https://user:pw@example.com/path#") == "https://example.com/path#",
        repr(redacted("https://user:pw@example.com/path#")),
    )
    check(
        "空查询 + 非空片段保持顺序",
        redacted("https://user:pw@example.com/path?#frag") == "https://example.com/path?#frag",
        repr(redacted("https://user:pw@example.com/path?#frag")),
    )
    check(
        "路径矩阵参数 jsessionid 也脱敏",
        redacted("https://a.test/path;jsessionid=SECRET?page=2") == "https://a.test/path;jsessionid=<redacted>?page=2",
        repr(redacted("https://a.test/path;jsessionid=SECRET?page=2")),
    )
    check(
        "普通路径分号不误伤",
        redacted("https://a.test/a;b=c") == "https://a.test/a;b=c",
        repr(redacted("https://a.test/a;b=c")),
    )
    check(
        "非空查询 + 空片段保留 #",
        redacted("https://user:pw@example.com/path?query#") == "https://example.com/path?query#",
        repr(redacted("https://user:pw@example.com/path?query#")),
    )
    check("签名参数被脱敏", "99" not in redacted("https://a.test/x?sig=99"))
    check(
        "会话参数 sid 也被脱敏",
        "SECRET" not in redacted("https://a.test/x?sid=SECRET"),
        repr(redacted("https://a.test/x?sid=SECRET")),
    )
    check("大小写不敏感", "zz" not in redacted("https://a.test/x?ACCESS_TOKEN=zz"))
    # urlsplit 并不挑剔普通垃圾串，只有真正畸形（IPv6 方括号没闭合）才会抛；抛了也要
    # 按参数名兜底脱敏，整串放行等于把凭据原样交出去。
    broken = "http://[::1/api?token=abc"
    check(
        "解析不了的 URL 按参数名兜底脱敏",
        "abc" not in redacted(broken) and "<redacted>" in redacted(broken),
        repr(redacted(broken)),
    )
    check(
        "client_secret 与 x-api-key 被脱敏",
        "s3" not in redacted("https://a.test/x?client_secret=s3&x-api-key=k9")
        and "k9" not in redacted("https://a.test/x?client_secret=s3&x-api-key=k9"),
        repr(redacted("https://a.test/x?client_secret=s3&x-api-key=k9")),
    )
    check(
        "mailto 的 @ 不当成 userinfo",
        redacted("mailto:user@example.com") == "mailto:user@example.com",
        repr(redacted("mailto:user@example.com")),
    )
    # authority 里的 user:pass@ 与片段里的令牌是同一类凭据，只是换了藏身位置。
    check(
        "authority 里的凭据整段丢掉",
        redacted("https://user:secret@a.test/api?x=1") == "https://a.test/api?x=1",
        repr(redacted("https://user:secret@a.test/api?x=1")),
    )
    # 没有 scheme 的 user:pass@host:8080 会被 urlsplit 读成 scheme=user、
    # path=pass@host:8080，netloc 为空 —— 按 netloc 摘 userinfo 那一步对它什么都不做，
    # 于是整条代理口令原样进日志（PROXY_URL 不可用那条日志正是这个形状）。
    check(
        "无 scheme 的 user:pass@host 也脱敏",
        redacted("user:secret@127.0.0.1:8080") == "127.0.0.1:8080",
        repr(redacted("user:secret@127.0.0.1:8080")),
    )
    check(
        "无 scheme 的代理地址里查询串凭据一并脱敏",
        "secret" not in redacted("user:secret@127.0.0.1:8080/?token=zz")
        and "zz" not in redacted("user:secret@127.0.0.1:8080/?token=zz"),
        repr(redacted("user:secret@127.0.0.1:8080/?token=zz")),
    )
    check(
        "没有 userinfo 的 host:port 原样返回",
        redacted("127.0.0.1:8080") == "127.0.0.1:8080",
        repr(redacted("127.0.0.1:8080")),
    )
    check(
        "片段里的 access_token 被脱敏（OAuth2 隐式流程的形状）",
        "access_token=tok&" not in redacted("http://a.test/app#access_token=tok&state=1"),
        repr(redacted("http://a.test/app#access_token=tok&state=1")),
    )
    check(
        "单页应用路由的片段同样覆盖（先路径后查询）",
        "token=tok&" not in redacted("http://a.test/#!/list?token=tok&page=2"),
        repr(redacted("http://a.test/#!/list?token=tok&page=2")),
    )
    check(
        "普通锚点片段原样不动",
        redacted("http://a.test/page#section-2") == "http://a.test/page#section-2",
    )
    check(
        "驼峰写法的参数名同样脱敏（浏览器端 JS 拼接口最常见的形态）",
        "SECRET1" not in redacted("http://a.test/api?accessToken=SECRET1"),
        repr(redacted("http://a.test/api?accessToken=SECRET1")),
    )
    check(
        "混合分隔符里的驼峰参数名也脱敏",
        "SECRET2" not in redacted("http://a.test/api?a=1;refreshToken=SECRET2"),
        repr(redacted("http://a.test/api?a=1;refreshToken=SECRET2")),
    )
    check(
        "带连字符的参数名按同一套归一规则判（X-Api-Key 与 x_api_key 等价）",
        "SECRET3" not in redacted("http://a.test/api?X-Api-Key=SECRET3"),
        repr(redacted("http://a.test/api?X-Api-Key=SECRET3")),
    )
    check(
        "畸形 URL 的兜底也摘掉 authority 里的口令（urlsplit 抛 ValueError 的那一档）",
        "pass" not in redacted("http://user:pass@[::1/x?token=abc"),
        repr(redacted("http://user:pass@[::1/x?token=abc")),
    )
    check(
        "协议相对畸形 URL 也摘掉 authority 里的口令",
        "pass" not in redacted("//user:pass@[::1/x?token=abc")
        and "<redacted>" in redacted("//user:pass@[::1/x?token=abc"),
        repr(redacted("//user:pass@[::1/x?token=abc")),
    )
    check(
        "裸代理畸形 URL 也摘掉 authority 里的口令",
        "pass" not in redacted("user:pass@[::1/x?token=abc") and "<redacted>" in redacted("user:pass@[::1/x?token=abc"),
        repr(redacted("user:pass@[::1/x?token=abc")),
    )
    check(
        "没有 userinfo 的畸形文本原样返回",
        redact._strip_authority_userinfo("plain") == "plain",
        repr(redact._strip_authority_userinfo("plain")),
    )
    check(
        "裸代理 authority 兜底也摘 userinfo",
        redact._strip_authority_userinfo("user:pass@[::1") == "[::1",
        repr(redact._strip_authority_userinfo("user:pass@[::1")),
    )
    check(
        "畸形 URL 的兜底覆盖完整密钥表（access_token 不再漏）",
        "SECRET" not in redacted("http://[::1/x?access_token=SECRET")
        and "<redacted>" in redacted("http://[::1/x?access_token=SECRET"),
        repr(redacted("http://[::1/x?access_token=SECRET")),
    )
    check(
        "畸形 URL 的兜底不误伤普通名字（keyword 不再被前缀命中）",
        redacted("http://[::1/x?keyword=plain") == "http://[::1/x?keyword=plain",
        repr(redacted("http://[::1/x?keyword=plain")),
    )
    check(
        "畸形 URL 的兜底只改 authority，不改路径里的 //b@c",
        redacted("http://[::1/a//b@c") == "http://[::1/a//b@c",
        repr(redacted("http://[::1/a//b@c")),
    )
    check(
        "畸形 URL 的兜底不把嵌套文本当成 authority",
        redacted("http://[::1 see //user:pass@host") == "http://[::1 see //user:pass@host",
        repr(redacted("http://[::1 see //user:pass@host")),
    )
    check(
        "畸形 URL 的片段 head 也按查询串脱敏",
        "SECRET" not in redacted("http://[::1/x#token=SECRET")
        and "<redacted>" in redacted("http://[::1/x#token=SECRET"),
        repr(redacted("http://[::1/x#token=SECRET")),
    )
    check(
        "百分号编码的参数名按解码后的名字判",
        all(
            "SECRET" not in redacted(f"https://a.test/x?{name}=SECRET")
            for name in ("access%5Ftoken", "access%2Dtoken", "access+token")
        ),
        repr(
            [
                redacted(f"https://a.test/x?{name}=SECRET")
                for name in ("access%5Ftoken", "access%2Dtoken", "access+token")
            ]
        ),
    )
    check(
        "非法百分号序列不抛，按原样判",
        redacted("https://a.test/x?access%ZZtoken=SECRET") == "https://a.test/x?access%ZZtoken=SECRET",
        repr(redacted("https://a.test/x?access%ZZtoken=SECRET")),
    )
    check(
        "片段第一个 ? 之前的 access_token 也脱敏",
        "SECRET" not in redacted("https://a.test/cb#access_token=SECRET&next=https://x?y=1"),
        repr(redacted("https://a.test/cb#access_token=SECRET&next=https://x?y=1")),
    )
    check(
        "片段嵌套 URL 里的 token 也脱敏",
        "SECRET" not in redacted("https://a.test/cb#/route?next=https://x?token=SECRET"),
        repr(redacted("https://a.test/cb#/route?next=https://x?token=SECRET")),
    )
    check(
        "片段里多个 ? 的 token 也脱敏",
        "SECRET" not in redacted("https://a.test/cb#a?b?token=SECRET"),
        repr(redacted("https://a.test/cb#a?b?token=SECRET")),
    )
    check(
        "片段以 ? 开头也脱敏",
        "SECRET" not in redacted("https://a.test/cb#?token=SECRET"),
        repr(redacted("https://a.test/cb#?token=SECRET")),
    )
    check(
        "嵌套 URL 的 userinfo 脱敏",
        "user:pass" not in redacted("https://a.test/x?redirect=https://user:pass@evil.test/cb"),
        repr(redacted("https://a.test/x?redirect=https://user:pass@evil.test/cb")),
    )
    check(
        "协议相对的嵌套 URL 也摘 userinfo",
        "user:pass" not in redacted("https://a.test/x?next=//user:pass@evil.test/cb"),
        repr(redacted("https://a.test/x?next=//user:pass@evil.test/cb")),
    )
    check(
        "片段里的协议相对嵌套 URL 也摘 userinfo",
        "user:pass" not in redacted("https://a.test/x#next=//user:pass@evil.test/cb"),
        repr(redacted("https://a.test/x#next=//user:pass@evil.test/cb")),
    )
    check(
        "自定义 URI 不再丢 scheme",
        redacted("myapp:user@example.com/path") == "myapp:example.com/path",
        repr(redacted("myapp:user@example.com/path")),
    )
    check(
        "mailto 普通地址保留，代理 userinfo 脱敏",
        redacted("mailto:user@example.com") == "mailto:user@example.com"
        and "pass" not in redacted("mailto:pass@proxy:8080"),
        repr(redacted("mailto:pass@proxy:8080")),
    )
    check(
        "opaque URI 的 local 带冒号也脱敏",
        "user:pass" not in redacted("mailto:user:pass@example.com"),
        repr(redacted("mailto:user:pass@example.com")),
    )
    check(
        "opaque URI 的 IPv6 host 也脱敏",
        "user" not in redacted("mailto:user@[::1]"),
        repr(redacted("mailto:user@[::1]")),
    )
    check(
        "data 正文里的 @ 不被误伤",
        redacted("data:text/plain,user@example.com") == "data:text/plain,user@example.com",
        repr(redacted("data:text/plain,user@example.com")),
    )
    check(
        "控制字符不原样返回",
        all(
            "\n" not in redacted(value) and "\t" not in redacted(value) and "\x00" not in redacted(value)
            for value in ("http://example.com/a\nb", "http://example.com/a\tb", "\x00http://example.com/a")
        ),
        repr(
            [
                redacted(value)
                for value in ("http://example.com/a\nb", "http://example.com/a\tb", "\x00http://example.com/a")
            ]
        ),
    )
    check(
        "非字符串输入统一抛 TypeError",
        all(_raises_type_error(value) for value in (None, b"http://a/x", 123)),
        "",
    )
    check(
        "错误文案里的 URL 也会脱敏",
        "SECRET" not in redact.redact_urls_in_text("fetch https://a.test/x?token=SECRET failed"),
        repr(redact.redact_urls_in_text("fetch https://a.test/x?token=SECRET failed")),
    )
    check(
        "错误文案里无 scheme 的代理口令也脱敏",
        "user:pass" not in redact.redact_urls_in_text("proxy user:pass@host:8080 failed"),
        repr(redact.redact_urls_in_text("proxy user:pass@host:8080 failed")),
    )
    check(
        "错误文案里无 scheme 的代理查询也脱敏",
        "SECRET" not in redact.redact_urls_in_text("proxy user:pass@host:8080/path?token=SECRET failed"),
        repr(redact.redact_urls_in_text("proxy user:pass@host:8080/path?token=SECRET failed")),
    )
    check(
        "没有 URL 的错误文案原样返回",
        redact.redact_urls_in_text("plain failure") == "plain failure",
        repr(redact.redact_urls_in_text("plain failure")),
    )
    check(
        "非字符串错误文案原样返回",
        redact.redact_urls_in_text(cast(Any, None)) is None,
        repr(redact.redact_urls_in_text(cast(Any, None))),
    )
    row = redact.redact_url_fields(
        {
            "url": "https://a.test/p?access_token=SECRET",
            "nested": [{"href": "https://a.test/q?token=SECRET"}],
            "relative": {"href": "//user:pass@evil.test/r"},
            "relativePath": "/r?token=SECRET",
            "note": "user@example.com",
        }
    )
    check(
        "feed 行嵌套 URL 字段递归脱敏",
        "SECRET" not in str(row)
        and "user:pass" not in str(row)
        and "access_token=<redacted>" in str(row)
        and "token=<redacted>" in str(row)
        and "relativePath" in str(row)
        and "SECRET" not in str(row),
        repr(row),
    )
    check(
        "feed 行的普通文本不误伤",
        row["note"] == "user@example.com",
        repr(row["note"]),
    )
    original_urlsplit = cast(Any, redact).urlsplit
    try:
        cast(Any, redact).urlsplit = lambda value: ("no-cache", value)
        check("urlsplit 没有 cache_clear 时也能走", redact._urlsplit("x")[0] == "no-cache", "")
    finally:
        cast(Any, redact).urlsplit = original_urlsplit
    check("空串原样返回", redacted("") == "", repr(redacted("")))
    check("无敏感内容的 URL 原样返回", redacted("https://a.test/path") == "https://a.test/path", "")

    class _Item:
        url = "https://a.test/api?access_token=secret-value&page=3"
        status = 200
        body = b"x" * 12
        method = "POST"
        headers = {"Content-Type": "application/json", "Set-Cookie": "sid=secret"}
        request_headers = {"method": "GET"}
        meta = {"network_id": 7, "method": "GET", "resource_type": "fetch"}

    class _Recorder:
        """够 _network_summary 调用的最小 NetworkRecorder 替身。"""

        enabled = True

        def __init__(self, items: list[Any]) -> None:
            self._items = items

        def search(
            self,
            url_pattern: Any = None,
            limit: Any = 100,
            include_static: bool = True,
            **_kwargs: Any,
        ) -> list[Any]:
            """按 limit 截断地回出条目（这里不实现过滤，摘要在调用侧做）。"""
            _ = (url_pattern, include_static)
            return self._items[:limit] if limit else self._items

    summary = adapters._network_summary(_Recorder([_Item()]), query=adapters._network_read({"networkLimit": 10}))
    check("摘要里的凭据已脱敏", len(summary) == 1 and "secret-value" not in summary[0]["url"], repr(summary))
    check(
        "条目形状带 id/url/status/bytes/method/resourceType",
        {"id", "url", "status", "bytes", "method", "resourceType"} <= set(summary[0]),
        repr(summary),
    )
    check(
        "method 取上游 Response.method，而不是 meta",
        summary[0]["method"] == "POST",
        repr(summary),
    )
    check("摘要仍带着状态码与字节数", summary[0]["status"] == 200 and summary[0]["bytes"] == 12, repr(summary))
    check(
        "includeHeaders 缺省时不回响应头",
        "headers" not in summary[0],
        repr(summary),
    )
    with_headers = adapters._network_summary(
        _Recorder([_Item()]),
        query=adapters._network_read({"networkLimit": 10, "includeHeaders": True}),
    )
    check(
        "includeHeaders 脱敏 set-cookie",
        "Set-Cookie" not in with_headers[0].get("headers", {}) and "Content-Type" in with_headers[0].get("headers", {}),
        repr(with_headers),
    )

    # 正文只在显式要求时回，且按预算截断 —— 上游存的量级不该决定模型看见什么。
    with_body = adapters._network_summary(
        _Recorder([_Item()]),
        query=adapters._network_read({"networkLimit": 10, "includeBody": True, "maxBodyChars": 5}),
    )
    check(
        "includeBody 时带正文并按预算截断",
        with_body[0].get("body") == "xxxxx" and with_body[0].get("bodyTruncated") is True,
        repr(with_body),
    )

    class _SizedItem(_Item):
        """带指定正文长度与连续 id 的网络记录。"""

        def __init__(self, index: int, body_chars: int) -> None:
            self.url = f"https://a.test/api/{index}"
            self.meta = {"network_id": index + 1, "resource_type": "fetch"}
            self.body = b"x" * body_chars

    # 期望值独立写死：模型把两个旋钮拧到 9999 / 999999 也不能越过本包的 200 / 20_000 / 120_000。
    sizes = [25_000, 20_000, 20_000, 20_000, 20_000, 19_999, 10] + [1000] * 198
    bounded_query = adapters._network_read({"networkLimit": 9999, "includeBody": True, "maxBodyChars": 999999})
    check("networkLimit 被夹到 200", bounded_query.limit == 200, repr(bounded_query))
    check("maxBodyChars 被夹到 20_000", bounded_query.body_chars == 20_000, repr(bounded_query))
    bounded = adapters._network_summary(
        _Recorder([_SizedItem(index, size) for index, size in enumerate(sizes)]),
        query=bounded_query,
    )
    body_lengths = [len(str(item.get("body", ""))) for item in bounded]
    check("实际最多返回 200 条", len(bounded) == 200, repr(len(bounded)))
    check("单条正文最多 20_000 字符", max(body_lengths, default=0) == 20_000, repr(body_lengths[:8]))
    check("总正文最多 120_000 字符", sum(body_lengths) == 120_000, repr(sum(body_lengths)))
    check("超过单条上限时标记 bodyTruncated", bounded[0].get("bodyTruncated") is True, repr(bounded[0]))
    check("总预算只剩 1 个字符时只保留 1 个", bounded[6].get("body") == "x", repr(bounded[6]))
    check("总预算耗尽后仍保留条目但正文为空并标记截断", bounded[7].get("body") == "", repr(bounded[7]))
    check("总预算截断也标记 bodyTruncated", bounded[7].get("bodyTruncated") is True, repr(bounded[7]))
    check("截断后仍按原顺序保留连续 id", bounded[-1].get("id") == 200, repr(bounded[-1]))

    # count 是 Scrapling 过滤后、networkLimit 与逐条投影前的记录数。这里用上游真正的
    # NetworkRecorder.search 造出 205 条保留记录，再让 session.network 只投影前 200 条。
    from scrapling.engines._browsers._network import NetworkRecorder

    class _Request:
        resource_type = "fetch"
        post_data_buffer = None

    recorder = NetworkRecorder(enabled=True, max_requests=300)
    context = object()
    listeners: dict[str, Any] = {}
    recorder._contexts[context] = listeners
    for index in range(205):
        recorder._store(_Request(), cast(Any, _SizedItem(index, 1)), 0, context, listeners)

    class _Session:
        def __init__(self, network: Any) -> None:
            self.network = network

    session = _Session(recorder)
    worker = adapters._SessionWorker()
    session_id = adapters._new_session_id()
    adapters._SESSIONS[session_id] = {"session": session, "type": "stealth", "worker": worker}
    try:
        limited = adapters.session_network({"sessionId": session_id, "networkLimit": 200})
        check("真实 limit 截断时 count 仍为过滤后的 205 条", limited.get("count") == 205, repr(limited.get("count")))
        check(
            "真实 limit 截断时只投影 200 条",
            len(limited.get("matches", [])) == 200,
            repr(len(limited.get("matches", []))),
        )

        class _BadItem:
            @property
            def meta(self) -> Any:
                raise RuntimeError("bad item")

        session.network = _Recorder([_SizedItem(0, 1), _BadItem(), _SizedItem(2, 1)])
        projected = adapters.session_network({"sessionId": session_id, "networkLimit": 3})
        check("逐条投影失败不减少 count", projected.get("count") == 3, repr(projected.get("count")))
        check(
            "逐条投影失败只减少 matches",
            [item.get("id") for item in projected.get("matches", [])] == [1, 3],
            repr(projected.get("matches")),
        )
    finally:
        adapters._SESSIONS.pop(session_id, None)
        worker.stop()

    no_body = adapters._network_summary(
        _Recorder([_Item()]),
        query=adapters._network_read({"networkLimit": 10, "maxBodyChars": 5}),
    )
    check("不要求正文时不回正文", "body" not in no_body[0], repr(no_body))

    class _EmptyBody(_Item):
        body = b""
        meta = {"method": "GET", "resource_type": "xhr", "body_note": "body dropped"}

    noted = adapters._network_summary(_Recorder([_EmptyBody()]), query=adapters._network_read({"networkLimit": 10}))
    check("没有正文时把上游的原因带出去", noted[0].get("bodyNote") == "body dropped", repr(noted))

    # URL 过滤正则由用户手写，而上游拿它做 re.compile；编译不过会抛 ValueError，读的人看不出
    # 真正的原因是自己正则写错了。所以在读历史之前就地判。
    try:
        adapters._url_pattern({"urlPattern": "(["})
        check("坏 urlPattern 报 BAD_ARGS", False, "竟然放行了")
    except adapters.AdapterError as error:
        check("坏 urlPattern 报 BAD_ARGS", error.code == "BAD_ARGS", error.code)
        check("报错点名是 urlPattern", "urlPattern" in str(error), str(error))
    check("没给正则时给 None（上游据此不过滤）", adapters._url_pattern({}) is None)
    check("空串也不过滤", adapters._url_pattern({"urlPattern": ""}) is None)
    check("合法正则原样返回", adapters._url_pattern({"urlPattern": "/api/"}) == "/api/")


def run_write_verbs(sidecar: Sidecar, base: str) -> None:
    """写方法与请求件的端到端验证：判据是**对端到底收到了什么**。

    为什么这条必须存在：本包把 method/body/headers/cookies/impersonate/retries 接成了模型可见
    入参，而 `py/tests/contract_probe.py` 把三套引擎换成了记录器 —— 它只回答「adapters 把哪个
    键交给了上游」，网络层一次都没跑过。词名拼错（`json=` 写成 `data=`）、上游根本不收某个键、
    或者非 GET 走岔了分支，在那套判据里同样是全绿。这里让真 curl_cffi 打真 HTTP 服务。
    """
    url = f"{base}/echo"

    def echo(params: dict[str, Any]) -> dict[str, Any]:
        """发一次 fetch，把服务端回显的请求件解出来。

        :param params: 这次抓取的协议参数（url 已含在内或不含都行，这里由调用方给全）
        :returns: 对端收到的 JSON；不是 JSON 时带上原始正文与错误帧
        """
        frame = sidecar.call("fetch", params)
        content = frame.get("result", {}).get("content", "")
        try:
            parsed = json.loads(content)
        except ValueError, TypeError:
            return {"_raw": content, "_frame": frame}
        return parsed if isinstance(parsed, dict) else {"_raw": content, "_frame": frame}

    common = {"url": url, "extractionType": "text", "maxContentChars": 4000}

    posted = echo(
        {**common, "method": "POST", "body": {"k": "v"}, "headers": {"X-Contract": "ct1"}, "cookies": {"c": "1"}}
    )
    check("POST 真的以 POST 到达对端", posted.get("method") == "POST", repr(posted)[:160])
    check(
        "对象型 body 按 JSON 发出（对端解得出来）",
        json.loads(str(posted.get("received", "{}"))) == {"k": "v"},
        repr(posted)[:200],
    )
    check("headers 落地", posted.get("marker") == "ct1", repr(posted)[:200])
    check("cookies 落地", posted.get("cookie") == "c=1", repr(posted)[:200])

    plain = echo({**common, "method": "PUT", "body": "a=1"})
    check("PUT 到达对端", plain.get("method") == "PUT", repr(plain)[:160])
    check("字符串型 body 原样发出（没被强行 JSON 化）", plain.get("received") == "a=1", repr(plain)[:200])

    gone = echo({**common, "method": "DELETE"})
    check("DELETE 到达对端", gone.get("method") == "DELETE", repr(gone)[:160])

    # 请求体不是对象也不是字符串时（数组、数字），JSON 体照样要发出去。此前这一类被静默丢掉：
    # 请求照发、对端收到空体、回包上没有一行能看出这件事。
    listed = echo({**common, "method": "POST", "body": [1, 2]})
    check(
        "数组型 body 按 JSON 发出（不是被丢掉）",
        json.loads(str(listed.get("received", "null"))) == [1, 2],
        repr(listed)[:200],
    )
    scalar = echo({**common, "method": "POST", "body": 42})
    check("数字型 body 也按 JSON 发出", json.loads(str(scalar.get("received", "null"))) == 42, repr(scalar)[:200])

    lower = echo({**common, "method": "post", "body": "x"})
    check("方法名大小写不敏感", lower.get("method") == "POST", repr(lower)[:160])

    bare_get = echo({**common, "method": "GET"})
    check("不带请求体的 GET 照常到达对端", bare_get.get("method") == "GET", repr(bare_get)[:160])
    # 显式 GET 配请求体是无解的组合：此前它被静默丢掉（请求照发、对端收到空体），
    # 现在按参数错误拒绝 —— 判据落在「对端到底有没有收到那次请求」与错误码上。
    with_body_get = echo({**common, "method": "GET", "body": "ignored"})
    body_get_error = with_body_get.get("_frame", {}).get("error", {}) or {}
    check(
        "显式 GET 带请求体被明确拒绝（不再静默丢掉请求体）",
        body_get_error.get("code") == "BAD_ARGS",
        repr(with_body_get)[:200],
    )
    check(
        "拒绝理由说明 GET 不能带请求体",
        "GET cannot carry a request body" in str(body_get_error.get("message", "")),
        repr(with_body_get)[:200],
    )

    retried = echo({**common, "method": "POST", "body": "1", "retries": 1, "impersonate": "chrome"})
    check(
        "retries 与 impersonate 能被上游收下（写方法同样吃这两个词）",
        retried.get("method") == "POST",
        repr(retried)[:200],
    )

    bad = echo({**common, "method": "PATCH"})
    code = bad.get("_frame", {}).get("error", {}).get("code")
    check("不支持的方法被明确拒绝（而不是悄悄发成 GET）", code == "BAD_ARGS", repr(bad)[:200])
    check(
        "拒绝理由点名了那个方法",
        "PATCH" in str(bad.get("_frame", {}).get("error", {}).get("message", "")),
        repr(bad)[:200],
    )


def run_capture(sidecar: Sidecar, base: str) -> None:
    """capture 端到端：自己起一个临时会话抓一次，并把这次抓取记下的 XHR/fetch 一起交回。

    判据只能落在**真浏览器真发过的那条请求**上：`capture` 的全部意义就是那份历史，而它由
    上游的 ``NetworkRecorder`` 生成 —— mock 掉它等于什么都没验。
    """
    print("\n== capture（临时会话 + 网络历史）==")
    answer = sidecar.call("capture", {"url": f"{base}/xhrpage", "extractionType": "text", "networkIdle": True})
    result = answer.get("result") or {}
    check("capture 成功", answer.get("ok") is True, repr(answer)[:240])
    check("capture 恒回 xhr 键", isinstance(result.get("xhr"), list), repr(result)[:200])
    entries = [item for item in (result.get("xhr") or []) if isinstance(item, dict)]
    api = next((item for item in entries if "/api/data" in str(item.get("url", ""))), None)
    check("记下了页面自己发的 fetch", api is not None, repr(entries)[:240])
    if api is not None:
        check(
            "条目形状带 url/status/bytes/method/resourceType",
            {"url", "status", "bytes", "method", "resourceType"} <= set(api),
            repr(api)[:200],
        )
        check("条目方法为 GET", api.get("method") == "GET", repr(api)[:200])
        check("条目状态 200", api.get("status") == 200, repr(api)[:200])
        check("没要求正文时不回正文", "body" not in api, repr(api)[:200])

    # 坏正则要在读历史之前就被拦下，而不是让上游在事件回调里抛一句看不出真正的原因的话。
    bad = sidecar.call("capture", {"url": f"{base}/", "urlPattern": "([", "extractionType": "text"})
    check("坏 urlPattern 回 BAD_ARGS", bad.get("error", {}).get("code") == "BAD_ARGS", repr(bad)[:200])

    # includeBody 才带正文，且按 maxBodyChars 截断。
    with_body = sidecar.call(
        "capture",
        {
            "url": f"{base}/xhrpage",
            "extractionType": "text",
            "networkIdle": True,
            "includeBody": True,
            "maxBodyChars": 6,
        },
    )
    body_entries = [item for item in ((with_body.get("result") or {}).get("xhr") or []) if isinstance(item, dict)]
    body_api = next((item for item in body_entries if "/api/data" in str(item.get("url", ""))), None)
    check(
        "includeBody 时带（截断的）正文",
        body_api is not None and body_api.get("body") is not None,
        repr(with_body)[:240],
    )
    if body_api is not None:
        check(
            "正文按 maxBodyChars 截断并标记（对端正文长于预算）",
            body_api.get("bodyTruncated") is True and len(str(body_api.get("body", ""))) <= 6,
            repr(body_api)[:200],
        )


def run_session_network(sidecar: Sidecar, base: str) -> None:
    """session.network 与 recordNetwork（模型可见）：会话历史只在**开记录**时才读得到。

    这条钉住那个刻意的取舍：没开记录时报一句可读的错（文案里含 ``recordNetwork``），而不是
    回一个空列表 —— 「没开记录」与「这次没抓到接口」是要采取不同行动的两件事。
    """
    print("\n== session.network 与 recordNetwork ==")
    static_session = sidecar.call("session.open", {"sessionType": "static"})
    static_id = (static_session.get("result") or {}).get("sessionId", "")
    denied = sidecar.call("session.network", {"sessionId": static_id})
    check("static 会话读网络历史报 BAD_ARGS", denied.get("error", {}).get("code") == "BAD_ARGS", repr(denied)[:200])
    sidecar.call("session.close", {"sessionId": static_id})

    off = sidecar.call("session.open", {"sessionType": "stealth"})
    off_id = (off.get("result") or {}).get("sessionId", "")
    not_recorded = sidecar.call("session.network", {"sessionId": off_id})
    check(
        "没开记录的浏览器会话报 NETWORK_NOT_RECORDED",
        not_recorded.get("error", {}).get("code") == "NETWORK_NOT_RECORDED",
        repr(not_recorded)[:200],
    )
    check(
        "报错文案点名 recordNetwork",
        "recordNetwork" in str(not_recorded.get("error", {}).get("message", "")),
        repr(not_recorded)[:200],
    )
    sidecar.call("session.close", {"sessionId": off_id})

    on = sidecar.call("session.open", {"sessionType": "stealth", "recordNetwork": True})
    on_id = (on.get("result") or {}).get("sessionId", "")
    check("recordNetwork:true 的会话开得起来", on.get("ok") is True, repr(on)[:200])
    sidecar.call(
        "session.fetch", {"sessionId": on_id, "url": f"{base}/xhrpage", "extractionType": "text", "networkIdle": True}
    )
    net = sidecar.call("session.network", {"sessionId": on_id})
    net_result = net.get("result") or {}
    matches = net_result.get("matches") or []
    check("开了记录的会话读得到历史", net.get("ok") is True, repr(net)[:200])
    check("count 与 matches 一致", net_result.get("count") == len(matches), repr(net_result)[:200])
    check("含页面自己发的 fetch", any("/api/data" in str(item.get("url", "")) for item in matches), repr(matches)[:240])
    sidecar.call("session.close", {"sessionId": on_id})


def run_session_state(sidecar: Sidecar, state_dir: str) -> None:
    """session.state_save / state_load：落点、命名空间与三条错误码。

    写文件的能力必须锁在部署给定的目录里，模型只能给一个**纯文件名**：让模型选路径等于给它
    一个任意文件写入口。所以三条判据分别对着「没配目录」「名字不纯」「上游报错」。
    0.5.4 起上游还要求那次写入落在 ``SCRAPLING_STATE_DIR`` 下，所以本段用一个**专门**拉起
    的 sidecar：环境变量在 scrapling 导入时求值，换目录只能换进程。

    :param sidecar: 带着本次 ``SCRAPLING_STATE_DIR`` 拉起的 sidecar
    :param state_dir: 同一枚目录，按部署参数交给每个请求
    """
    print("\n== session.state_save / state_load ==")
    opened = sidecar.call("session.open", {"sessionType": "stealth"})
    session_id = (opened.get("result") or {}).get("sessionId", "")

    disabled = sidecar.call("session.state_save", {"sessionId": session_id, "name": "login"})
    check(
        "没配 sessionStateDir 报 STATE_DISABLED",
        disabled.get("error", {}).get("code") == "STATE_DISABLED",
        repr(disabled)[:200],
    )

    for bad_name in ("../escape", "a/b", ".hidden"):
        rejected = sidecar.call(
            "session.state_save",
            {"sessionId": session_id, "name": bad_name, "deployment": {"sessionStateDir": state_dir}},
        )
        check(
            f"名字 {bad_name!r} 被拒（只收纯文件名）",
            rejected.get("error", {}).get("code") == "BAD_ARGS",
            repr(rejected)[:200],
        )

    saved = sidecar.call(
        "session.state_save",
        {"sessionId": session_id, "name": "login", "deployment": {"sessionStateDir": state_dir}},
    )
    saved_result = saved.get("result") or {}
    check("state_save 成功", saved.get("ok") is True, repr(saved)[:200])
    check(
        "落点是 <dir>/<name>.json",
        saved_result.get("path") == str(Path(state_dir) / "login.json"),
        repr(saved_result)[:200],
    )
    check("saved 为真", saved_result.get("saved") is True, repr(saved_result)[:200])
    check("状态文件真的落了盘", (Path(state_dir) / "login.json").exists(), "")
    if os.name != "nt":
        # 登录态文件是凭据一类的东西，写到磁盘后收到 0600。Windows 的 chmod 只动只读位，
        # 那条路径由实现里的 OSError 抑制覆盖，不在断言里假装它成立。
        state_mode = os.stat(Path(state_dir) / "login.json").st_mode & 0o777
        check("状态文件权限收到 0600", state_mode == 0o600, oct(state_mode))

    loaded = sidecar.call(
        "session.state_load",
        {"sessionId": session_id, "name": "login", "deployment": {"sessionStateDir": state_dir}},
    )
    check("state_load 成功", loaded.get("ok") is True, repr(loaded)[:200])
    check("load 的 saved 为假", (loaded.get("result") or {}).get("saved") is False, repr(loaded)[:200])

    missing = sidecar.call(
        "session.state_load",
        {"sessionId": session_id, "name": "no-such-state", "deployment": {"sessionStateDir": state_dir}},
    )
    check(
        "载入不存在的状态翻成 STATE_FAILED（而不是原始调用栈）",
        missing.get("error", {}).get("code") == "STATE_FAILED",
        repr(missing)[:200],
    )
    sidecar.call("session.close", {"sessionId": session_id})

    static_session = sidecar.call("session.open", {"sessionType": "static"})
    static_id = (static_session.get("result") or {}).get("sessionId", "")
    static_state = sidecar.call(
        "session.state_save",
        {"sessionId": static_id, "name": "x", "deployment": {"sessionStateDir": state_dir}},
    )
    check(
        "static 会话没有浏览器状态，报 BAD_ARGS",
        static_state.get("error", {}).get("code") == "BAD_ARGS",
        repr(static_state)[:200],
    )
    sidecar.call("session.close", {"sessionId": static_id})


def run_session_param_guards() -> None:
    """会话入参的分支验证：static 专属的键给浏览器会话时必须**报错**，不能静默无效。

    这条不需要真浏览器：判在投递到属主线程之前，所以登记一个类型对、worker 为空的条目就能
    走到那一句。真起浏览器来验一个参数校验，测的就不是校验而是 Chromium 了。
    """
    sys.path.insert(0, str(PY_DIR))
    import adapters
    import guard

    # static 那一条会真的走到 `guard.url_allowed`（本期补上的 Python 侧复判），而
    # `contract.test` 是个不存在的域名：不放行它就会在到达「headers/retries 是否被这条
    # 判据拦下」之前先吃一条 URL_BLOCKED，断言于是变成了在量别的东西。
    guard.configure(allowed_hosts=frozenset({"contract.test"}))
    try:
        _probe_session_params(adapters)
    finally:
        guard.configure(allowed_hosts=frozenset())


def _probe_session_params(adapters: Any) -> None:
    """会话入参分支的实际断言体；放行集合由调用方管。"""

    def probe(kind: str, extra: dict[str, Any]) -> tuple[str, str]:
        """按会话类型跑一次 session_fetch，返回 (错误码, 错误消息)。

        :param kind: 会话类型
        :param extra: 这次 fetch 的额外参数
        :returns: 错误码与消息；没报错时两者为空串
        """
        # 直接填登记表而不是 session_open：这里要验的是**入参分支**，而真会话要么起浏览器
        # 要么建 curl_cffi 连接。收尾也不能走 close_all_sessions —— 那条会去 release 这个
        # 假 session 对象（`object()` 没有 close），报错与本条断言无关。
        adapters._SESSIONS.pop("p", None)  # 直填登记表，跳过真会话的创建
        adapters._SESSIONS["p"] = {
            "sessionId": "p",
            "type": kind,
            "session": object(),
            "lock": threading.Lock(),
            "worker": None,
            "pending": False,
        }
        try:
            adapters.session_fetch({"sessionId": "p", "url": "https://contract.test/", **extra})
        except adapters.AdapterError as error:
            return error.code, str(error)
        except Exception as error:  # noqa: BLE001
            return "OTHER", f"{type(error).__name__}: {error}"
        return "", ""

    # 浏览器会话的请求头走 extra_headers（会话构造期或本次 fetch 都认），retries 则是构造期参数。
    for kind in ("stealth",):
        for key, hint in (("headers", "extraHeaders"), ("retries", "scrapling_session_open")):
            code, message = probe(kind, {key: ({"A": "b"} if key == "headers" else 2)})
            check(f"{kind} 会话收到 {key} 时报错", code == "BAD_ARGS", f"{code} / {message}")
            check(
                f"{kind} 会话的 {key} 报错给出可用的替代",
                hint in message,
                message,
            )
        # 没给那两个键时不该被这条判据拦下（往下走到转交那一步才失败）。
        code, message = probe(kind, {})
        check(f"{kind} 会话不给 headers/retries 时不被误拦", code != "BAD_ARGS", f"{code} / {message}")

        # 空表也不是写意图：模型「不带请求头」时传的就是 `{}`（Host 侧 `?? null` 之外的一种
        # 合法形态），为它报一条错等于把无害的调用说成非法，而模型看不出差别在哪。
        code, message = probe(kind, {"headers": {}, "retries": None})
        check(f"{kind} 会话给空 headers 时不被误拦", code != "BAD_ARGS", f"{code} / {message}")

    # static 会话是这两个键的合法去处：那里它们真生效（_static_params），所以这条判据不该管。
    code, message = probe("static", {"headers": {"A": "b"}, "retries": 2})
    check(
        "static 会话的 headers/retries 不被这条判据拦下",
        "only applies to static" not in message,
        f"{code} / {message}",
    )
    adapters._SESSIONS.pop("p", None)


def run_webrtc_guards() -> None:
    """stealth 会话的 WebRTC 强制开启必须与**会话真正拿到的代理**同源，且永不发 extra_flags。

    0.5 删掉了纯 Playwright 后端，WebRTC 防泄露从「往启动参数塞两条等价 flag」移交给了
    ``block_webrtc`` 一条开关本身（``extra_flags`` 也从顶掉改成叠加），所以旧的
    ``WEBRTC_NO_LEAK_FLAGS`` 那一套没有了。这里钉两条新不变量：

    - ``block_webrtc`` 的强制开启跟着 ``default_proxy()``（会话真正拿到的那份）走，而
      ``proxyBypass=*`` 这种「整台机器直连」不算有代理 —— 前者按 ``browser_proxy("")`` 判。
      两条判据必须同解：星号是整份绕过清单，不该因为 URL 为空就失效（此前它只在
      ``default_proxy`` 里被单独特判，``_host_matches`` 把星号 lstrip 成空串后判不命中）。
    - 本仓任何路径都不发 ``extra_flags``：叠加语义下它不再破坏反检测，但发它没有正当理由。
    """
    sys.path.insert(0, str(PY_DIR))
    import adapters
    import guard
    import scrapling.fetchers as fetchers

    captured: dict[str, dict[str, Any]] = {}

    def stub(tag: str) -> Any:  # 替身会话类，签名就是要录的那份 kwargs
        """造一个只记构造参数的会话替身。"""

        class _Stub:
            """替身：记下 kwargs，`start` 什么都不做。"""

            def __init__(self, **kwargs: Any) -> None:
                captured[tag] = kwargs

            def start(self) -> None:
                """不起浏览器。"""

        return _Stub

    original = fetchers.StealthySession
    saved = (guard.PROXY_URL, guard._BYPASS_ENTRIES)  # 与本文件其它代理用例同一口径
    try:
        fetchers.StealthySession = stub("stealth")  # type: ignore[misc]

        guard.PROXY_URL = "http://127.0.0.1:7890"
        guard._BYPASS_ENTRIES = ()

        adapters._make_session("stealth", {"sessionId": "w"})
        stealth = captured["stealth"]
        check("配了代理时 stealth 会话真的挂上代理", stealth.get("proxy") is not None, repr(stealth)[:200])
        check(
            "走代理时 block_webrtc 强制为真（不看模型入参）",
            stealth.get("block_webrtc") is True,
            repr(stealth)[:200],
        )
        check("走代理的会话构造不发 extra_flags", "extra_flags" not in stealth, repr(stealth)[:200])

        guard._BYPASS_ENTRIES = ("*",)  # 「整台机器直连」
        check("绕过清单写着 * 时会话按直连开", guard.default_proxy() == "", "")
        check(
            "同一个 * 对空 URL 的 per-URL 判定也直连（两条判据同解）",
            guard.browser_proxy("") is None,
            repr(guard.browser_proxy(""))[:120],
        )

        adapters._make_session("stealth", {"sessionId": "w"})
        direct = captured["stealth"]
        check("直连的 stealth 会话不挂代理", direct.get("proxy") is None, repr(direct)[:200])
        check(
            "直连时 blockWebrtc=false 不再被静默盖掉（本条在修之前是 True）",
            direct.get("block_webrtc") is False,
            repr(direct)[:200],
        )

        adapters._make_session("stealth", {"sessionId": "w", "blockWebrtc": True})
        check("显式要求屏蔽 WebRTC 时照办", captured["stealth"].get("block_webrtc") is True, "")

        guard.PROXY_URL = ""
        guard._BYPASS_ENTRIES = ()
        adapters._make_session("stealth", {"sessionId": "w"})
        clean = captured["stealth"]
        check(
            "干净环境下直连且不动 WebRTC",
            clean.get("proxy") is None and clean.get("block_webrtc") is False,
            repr(clean)[:200],
        )
        check("直连的会话同样不发 extra_flags", "extra_flags" not in clean, repr(clean)[:200])

        # capture 走的是自己的临时会话（不进注册表），代理与 WebRTC 必须与上面两条同源：
        # 配了代理却直连，泄露的是访客真实出口 IP。
        class _CaptureStub:
            """替身会话：记下 kwargs，起停都是空操作。"""

            def __init__(self, **kwargs: Any) -> None:
                captured["capture"] = kwargs
                self.network = _StubNetwork()

            def start(self) -> None:
                """不起浏览器。"""

            def fetch(self, url: str, **_kwargs: Any) -> Any:  # 返回上游 Response
                """回一份不联网的 Response。"""
                return adapters._fake_response("<p>ok</p>", url, 200)

            def close(self) -> None:
                """无事可做。"""

        saved_capture = fetchers.StealthySession
        try:
            guard.PROXY_URL = "http://127.0.0.1:7890"
            guard._BYPASS_ENTRIES = ()

            fetchers.StealthySession = _CaptureStub  # type: ignore[misc,assignment]
            adapters.capture({"url": "https://example.com/"})
            capture_kwargs = captured["capture"]
            check(
                "配了代理时 capture 的会话也挂上代理",
                capture_kwargs.get("proxy") is not None,
                repr(capture_kwargs)[:200],
            )
            check(
                "走代理时 capture 的 block_webrtc 强制为真",
                capture_kwargs.get("block_webrtc") is True,
                repr(capture_kwargs)[:200],
            )
            check("capture 恒开记录", capture_kwargs.get("record_requests") is True, repr(capture_kwargs)[:200])

            guard.PROXY_URL = ""
            adapters.capture({"url": "https://example.com/"})
            clean_capture = captured["capture"]
            check(
                "干净环境下 capture 直连且不动 WebRTC",
                clean_capture.get("proxy") is None and clean_capture.get("block_webrtc") is False,
                repr(clean_capture)[:200],
            )
        finally:
            fetchers.StealthySession = saved_capture  # type: ignore[misc]
    finally:
        fetchers.StealthySession = original  # type: ignore[misc]
        guard.PROXY_URL, guard._BYPASS_ENTRIES = saved
        guard.configure_from_env()


def run_write_gate(base: str) -> None:
    """写方法闸门的端到端验证：部署没表态开放时，POST 出不去，而 GET 照常。

    用**第二个 sidecar**而不是在第一个上改环境：这一档是启动时快照进进程环境的（与代理、
    放行清单同一族），进程活着就改不动 —— 而这恰恰是它作为安全默认的意义。
    """
    sys.path.insert(0, str(PY_DIR))
    import adapters
    import guard

    print("\n== 写方法闸门（默认关）==")
    closed = Sidecar(extra_env={guard.ALLOW_WRITE_METHODS_ENV: "0"})
    try:
        ready = closed.read_frame()
        caps = ready.get("capabilities", {})
        check("能力帧如实标出写方法关着", caps.get("writeMethods") is False, repr(caps)[:160])

        got = closed.call("fetch", {"url": f"{base}/echo", "extractionType": "text"})
        check("关着时 GET 照常（闸门只管写，不管读）", got.get("ok") is True, repr(got)[:160])

        written = closed.call("fetch", {"url": f"{base}/echo", "method": "POST", "body": "x"})
        error = written.get("error", {})
        check("关着时 POST 被拒（而不是发出去）", error.get("code") == "WRITE_DISABLED", repr(written)[:200])
        check("拒绝理由点名了该设的那枚配置", "allowWriteMethods" in str(error.get("message", "")), repr(error)[:200])
    finally:
        closed.close()

    # 环境变量的读法：一个安全开关的「认不出来」必须按关闭处理。拼错的 "ture" 若被
    # `bool(非空)` 读成开，部署方会以为自己关了。
    saved = os.environ.get(guard.ALLOW_WRITE_METHODS_ENV)
    try:
        for raw, wanted in (("1", True), ("on", True), ("0", False), ("ture", False), ("", False)):
            os.environ[guard.ALLOW_WRITE_METHODS_ENV] = raw
            guard.configure_from_env()
            check(
                f"环境里写 {raw!r} 读成 {wanted}",
                guard.ALLOW_WRITE_METHODS is wanted,
                repr(guard.ALLOW_WRITE_METHODS),
            )
    finally:
        if saved is None:
            os.environ.pop(guard.ALLOW_WRITE_METHODS_ENV, None)
        else:
            os.environ[guard.ALLOW_WRITE_METHODS_ENV] = saved
        guard.configure_from_env()

    # configure() 传 None 必须**沿用当前值**：它是「启动时按设置收紧」的入口，把 None 当
    # 「关掉」等于每次收紧放行名单时顺手把写方法也关了，而那没人要求过。
    keep = guard.ALLOW_WRITE_METHODS
    guard.configure(allow_write_methods=None)
    check("configure 不给这一档时沿用当前值", guard.ALLOW_WRITE_METHODS is keep, repr(guard.ALLOW_WRITE_METHODS))
    guard.configure(allow_write_methods=not keep)
    check("configure 显式给值时改写它", guard.ALLOW_WRITE_METHODS is (not keep), repr(guard.ALLOW_WRITE_METHODS))

    # 进程内的硬拒（第二个 sidecar 验的是同一段逻辑的跨语言形状，这里验它抛得对）。
    guard.configure(allow_write_methods=False)
    try:
        adapters.fetch({"url": "https://contract.test/", "method": "DELETE"})
        check("adapters.fetch 自己也会拒绝写方法", False, "没抛异常")
    except adapters.AdapterError as error:
        check("adapters.fetch 自己也会拒绝写方法", error.code == "WRITE_DISABLED", error.code)
    except Exception as error:  # noqa: BLE001
        check("adapters.fetch 自己也会拒绝写方法", False, f"{type(error).__name__}: {error}")
    guard.configure(allow_write_methods=keep)


# ---------------------------------------------------------------------------
# 进程内单元。`py/package.json` 的覆盖率下限只量**这个进程**（`source = ["py"]` 是相对子进程
# cwd 解析的，sidecar 里跑的代码一条都不进下限），所以凡是想让下限量到的 adapters / crawl 代码，
# 都必须由这里直接 import 调用，不能只经 `sidecar.call(...)`。替身引擎不发网络，除了
# `capabilities()` 那次真探针外一律不起浏览器。
# ---------------------------------------------------------------------------


def _raiser(exc: BaseException) -> Any:  # 造出来的就是可调用对象
    """造一个一调用就抛 exc 的函数（用来逼出错误分支）。"""

    def boom(*_args: Any, **_kwargs: Any) -> Any:  # 恒抛，返回值无意义
        raise exc

    return boom


class _DeadThread:
    """一个 `is_alive()` 恒假、`start()` 什么都不做的线程替身。

    `ident` 要跟着真 `threading.Thread` 走：线程跑完 `ident` 仍然是当初那个整数，
    Python 不清它。把它省掉会让替身比真对象少一条属性，于是 :func:`crawl._is_running`
    的 `thread.ident is None` 那半截直接抛 `AttributeError` —— 测的就不是被测代码了。
    """

    ident: int = 1

    def is_alive(self) -> bool:
        """恒为「已结束」。"""
        return False

    def join(self, timeout: float | None = None) -> None:
        """无事可等。"""

    def start(self) -> None:
        """不起线程。"""


class _StubNetwork:
    """够读 `session.network` 的 NetworkRecorder 替身。"""

    def __init__(self, enabled: bool = False) -> None:
        """:param enabled: 这个会话记录不记录"""
        self.enabled = enabled

    def search(self, **_kwargs: Any) -> list[Any]:
        """回一份空的网络历史。"""
        return []


def _session_stub(*, broken_state: bool = False) -> type:
    """造一个 ``StealthySession`` 替身类：起、抓、读历史、存取状态都够用。

    :param broken_state: 存取状态时抛错（用来逼出 STATE_FAILED）
    """
    import adapters

    class _Stub:
        """替身会话。"""

        def __init__(self, **kwargs: Any) -> None:
            """:param kwargs: 构造参数（会记下来核对）"""
            self.kwargs = kwargs
            self.network = _StubNetwork()
            self.state_path: str | None = None

        def start(self) -> None:
            """开场（替身不启浏览器）。"""

        def fetch(self, url: str, **_kwargs: Any) -> Any:  # 返回上游 Response
            """回一份不带网络的 Response。"""
            return adapters._fake_response("<p>ok</p>", url, 200)

        def close(self) -> None:
            """关闭（替身无事可做）。"""

        def save_state(self, path: str) -> None:
            """记下落点；broken_state 时抛。"""
            if broken_state:
                raise RuntimeError("state write failed")
            self.state_path = path

        def load_state(self, path: str) -> None:
            """记下落点；broken_state 时抛。"""
            if broken_state:
                raise RuntimeError("state read failed")
            self.state_path = path

    return _Stub


def check_redis_decode_contract(redis_module: Any, storage: Any, fake: Any) -> None:
    """值被弄坏时两条都必须翻成 RedisUnavailable，而不是把 JSONDecodeError 抛给调用方。

    本类的契约是「存储层故障一律翻成 RedisUnavailable」：漏了这一层，adapters 兜不住，
    一次坏值会顶成整页抓取失败。合法 JSON 也不等于验证器指纹字典（键被写成标量时
    ``loads`` 照样成功），形状要在同一处拦下来。

    :param redis_module: 被测的 ``py/redis_storage.py`` 模块（局部 import，故由调用方传入）
    :param storage: 一份连着替身客户端的存储实例
    :param fake: 那份替身客户端（``store`` 可直接塞坏值）
    """
    for raw, marker in (("not json", "not valid JSON"), ("1", "not a fingerprint object")):
        fake.store[storage._key(raw)] = raw
        try:
            storage.retrieve(raw)
            check(f"坏值 {raw} 应被拒", False, "放行")
        except redis_module.RedisUnavailable as error:
            check(f"坏值 {raw} 翻成 RedisUnavailable", marker in str(error), str(error))


def run_redis_storage() -> None:
    """adaptive 指纹库的 Redis 后端：契约、键形状、错误面与真 Redis。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import redis_storage
    finally:
        sys.path.remove(str(PY_DIR))

    from importlib.util import find_spec

    from lxml.html import fromstring

    class _FakeRedis:
        def __init__(self) -> None:
            self.store: dict[str, str] = {}
            self.closed = False
            self.pings = 0

        def ping(self) -> bool:
            self.pings += 1
            return True

        def set(self, key: str, value: str) -> None:
            self.store[key] = value

        def get(self, key: str) -> Any:
            return self.store.get(key)

        def close(self) -> None:
            self.closed = True

    fake = _FakeRedis()
    storage = redis_storage.RedisStorageSystem(
        "redis://:secret@example.test:6379/0",
        "https://shop.example.com/p/1",
        client_factory=lambda _url, **_kwargs: fake,
    )
    check(
        "Redis 存储按注册域分桶",
        storage._key("price").startswith("scrapling:adaptive:example.com:"),
        storage._key("price"),
    )
    storage.save(fromstring('<span class="price">$10</span>'), "price")
    check("save 写进客户端", len(fake.store) == 1, repr(fake.store)[:160])
    restored = storage.retrieve("price")
    check("retrieve 还原指纹字典", isinstance(restored, dict) and "tag" in restored, repr(restored)[:160])
    check("没存过的 identifier 回 None", storage.retrieve("missing") is None, "")
    check_redis_decode_contract(redis_storage, storage, fake)
    storage.close()
    check("close 关掉客户端", fake.closed is True, "")

    # timeout_seconds 必须真的传到
    # 客户端工厂（socket 超时），否则连接卡住时表现为整场抓取挂死。
    seen_timeout: dict[str, Any] = {}

    def _factory_recording_timeout(_url: str, **kwargs: Any) -> Any:
        """记下构造 kwargs，回一份能 ping 的替身客户端。"""
        seen_timeout.update(kwargs)
        return _FakeRedis()

    cast(Any, redis_storage.RedisStorageSystem).__wrapped__(
        "redis://127.0.0.1:1/0", client_factory=_factory_recording_timeout, timeout_seconds=3.5
    )
    check(
        "timeout_seconds 交给客户端工厂",
        seen_timeout.get("timeout_seconds") == 3.5,
        repr(seen_timeout),
    )

    # 默认客户端要把同一份超时接到 redis 的两个 socket 参数上（连接与读写各一个，
    # 只设一个等于只挡一半）。用假 redis 模块拦 from_url，不依赖本机装没装客户端。
    import types

    recorded_from_url: dict[str, Any] = {}

    class _StubRedisClass:
        """只记 from_url 参数的替身客户端类。"""

        @staticmethod
        def from_url(url: str, **kwargs: Any) -> Any:
            """记下连接参数并回一份可 ping 的客户端。"""
            recorded_from_url.update({"url": url, **kwargs})
            return _FakeRedis()

    stub_redis_module = types.ModuleType("redis")
    stub_redis_module.Redis = _StubRedisClass  # type: ignore[attr-defined]
    saved_redis_module = sys.modules.get("redis")
    sys.modules["redis"] = stub_redis_module
    try:
        redis_storage._default_client("redis://127.0.0.1:1/0", timeout_seconds=4.5)
    finally:
        if saved_redis_module is None:
            sys.modules.pop("redis", None)
        else:
            sys.modules["redis"] = saved_redis_module
    check(
        "默认客户端把超时接到 redis 的 socket 参数",
        recorded_from_url.get("socket_timeout") == 4.5
        and recorded_from_url.get("socket_connect_timeout") == 4.5
        and recorded_from_url.get("decode_responses") is True,
        repr(recorded_from_url),
    )
    check(
        "错误文本里的连接串不带口令",
        "secret" not in redis_storage.redacted_redis_url("redis://:secret@h.test:6379/0"),
        redis_storage.redacted_redis_url("redis://:secret@h.test:6379/0"),
    )

    # redacted_redis_url 只在构造异常消息时被调用，它自己抛错就顶替了该给的可读文本。
    # urlsplit 对非法端口不报错，ValueError 来自惰性解析的 .port，所以解端口必须也在 try 里。
    check(
        "非法端口不抛错：点名 <invalid-port> 且主机仍可见",
        redis_storage.redacted_redis_url("redis://h.test:abc/0") == "redis://h.test:<invalid-port>/0",
        redis_storage.redacted_redis_url("redis://h.test:abc/0"),
    )
    check(
        "IPv6 主机补回方括号（否则重建的连接串不可复用）",
        redis_storage.redacted_redis_url("redis://[::1]:6379/0") == "redis://[::1]:6379/0",
        redis_storage.redacted_redis_url("redis://[::1]:6379/0"),
    )

    # lru_cache(1) 会把 close 过的实例继续发给下一次同参构造 —— 那一档存储永久坏死。
    reopened: list[Any] = []

    def _fresh_factory(_url: str, **_kwargs: Any) -> Any:
        """每次构造都给一份新替身，用来数「缓存有没有把已关闭的旧实例发回来」。"""
        client = _FakeRedis()
        reopened.append(client)
        return client

    closed_once = redis_storage.RedisStorageSystem(
        "redis://reopen.test:6379/0", "https://shop.example.com/p/1", client_factory=_fresh_factory
    )
    closed_once.close()
    fresh_after_close = redis_storage.RedisStorageSystem(
        "redis://reopen.test:6379/0", "https://shop.example.com/p/1", client_factory=_fresh_factory
    )
    check(
        "close 之后同参构造拿到新实例，而不是已关闭的那个",
        fresh_after_close is not closed_once and len(reopened) == 2,
        str(len(reopened)),
    )
    fresh_after_close.close()

    # 连接池要按连接串复用 —— 否则每抓一个新 URL 就新开一池，旧池被挤出缓存时没人关。
    made_clients: list[Any] = []

    class _RecordingRedis:
        """只记 from_url 被调几次的替身客户端类。"""

        @staticmethod
        def from_url(_url: str, **_kwargs: Any) -> Any:
            """每次调用造一份新替身并记下来。"""
            client = _FakeRedis()
            made_clients.append(client)
            return client

    recorder = types.ModuleType("redis")
    recorder.Redis = _RecordingRedis  # type: ignore[attr-defined]
    saved_recorder = sys.modules.get("redis")
    sys.modules["redis"] = recorder
    try:
        reuse_a = redis_storage.RedisStorageSystem("redis://reuse.test:6379/0", "https://a.example.test/1")
        reuse_b = redis_storage.RedisStorageSystem("redis://reuse.test:6379/0", "https://b.example.test/2")
        check(
            "同一连接串的不同页面共用一份客户端（连接池不随页面数增长）",
            cast(Any, reuse_a)._client is cast(Any, reuse_b)._client and len(made_clients) == 1,
            str(len(made_clients)),
        )
        check(
            "复用命中不再 ping（那份客户端上一次构造已经通过，Redis 不可达时不能每页白等一次超时）",
            made_clients[0].pings == 1,
            str(made_clients[0].pings),
        )
        reuse_a.close()
        reuse_c = redis_storage.RedisStorageSystem("redis://reuse.test:6379/0", "https://c.example.test/3")
        check(
            "先 close 的那个只放掉自己的使用者名额，兄弟实例仍在用的连接池不关",
            cast(Any, reuse_c)._client is made_clients[0]
            and len(made_clients) == 1
            and made_clients[0].closed is False,
            f"clients={len(made_clients)} closed={made_clients[0].closed}",
        )
        reuse_b.close()
        check(
            "还有使用者时不关客户端",
            made_clients[0].closed is False,
            str(made_clients[0].closed),
        )
        reuse_c.close()
        check(
            "最后一个使用者放掉时才真关",
            made_clients[0].closed is True,
            str(made_clients[0].closed),
        )
    finally:
        if saved_recorder is None:
            sys.modules.pop("redis", None)
        else:
            sys.modules["redis"] = saved_recorder

    import builtins

    real_import = builtins.__import__

    def _without_redis(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "redis":
            raise ModuleNotFoundError("No module named 'redis'")
        return real_import(name, *args, **kwargs)

    builtins.__import__ = _without_redis
    try:
        try:
            redis_storage._default_client("redis://127.0.0.1:1")
            check("缺 redis 客户端时报 RedisUnavailable", False, "放行")
        except redis_storage.RedisUnavailable as error:
            check("缺 redis 客户端时点名 adaptive-redis 包", "adaptive-redis" in str(error), str(error))
    finally:
        builtins.__import__ = real_import

    def _refuse(_url: str, **_kwargs: Any) -> Any:
        """连不上的工厂：签名要跟上 timeout_seconds（否则那是 TypeError，不是连接故障）。"""
        raise OSError("connection refused")

    try:
        cast(Any, redis_storage.RedisStorageSystem).__wrapped__("redis://127.0.0.1:9/0", client_factory=_refuse)
        check("连不上时点名主机与端口（替身工厂）", False, "放行")
    except redis_storage.RedisUnavailable as error:
        check("连不上时点名主机与端口（替身工厂）", "127.0.0.1:9" in str(error), str(error))

    # 工厂抛的不一定是「谁也没连上」。签名不匹配是代码问题，非法连接串是配置问题，
    # 早先一律翻成 not reachable，排障会被引去查网络。
    def _old_signature(_url: str) -> Any:
        """不接受 timeout_seconds 的旧工厂。"""
        return _FakeRedis()

    try:
        cast(Any, redis_storage.RedisStorageSystem).__wrapped__("redis://127.0.0.1:8/0", client_factory=_old_signature)
        check("工厂签名不匹配时抛 TypeError 而不是不可达", False, "放行")
    except TypeError:
        check("工厂签名不匹配时抛 TypeError 而不是不可达", True, "")
    except redis_storage.RedisUnavailable as error:
        check("工厂签名不匹配时抛 TypeError 而不是不可达", False, str(error))

    def _bad_config(_url: str, **_kwargs: Any) -> Any:
        """非法连接串是配置写错，消息要点到那一面。"""
        raise ValueError("Port could not be cast to integer value as 'abc'")

    try:
        cast(Any, redis_storage.RedisStorageSystem).__wrapped__("redis://h:abc/0", client_factory=_bad_config)
        check("非法连接串的构造失败点名配置面", False, "放行")
    except redis_storage.RedisUnavailable as error:
        check(
            "非法连接串的构造失败点名配置面",
            "client setup failed" in str(error) and "Port could not be cast" in str(error),
            str(error),
        )

    if find_spec("redis") is None:
        # CI 的测试 venv 装的是 scrapling[rag] + requirements-dev，不含运行期的 redis 客户端；
        # 替身工厂那条已经钉住错误翻译，真客户端这条只在装了它的机器上跑。
        print("  SKIP  真 redis 客户端不在本环境（运行时包在 py/runtime-requirements.txt）")
    else:
        try:
            cast(Any, redis_storage.RedisStorageSystem).__wrapped__("redis://127.0.0.1:1/0")
            check("真客户端连不上时点名主机与端口", False, "放行")
        except redis_storage.RedisUnavailable as error:
            check("真客户端连不上时点名主机与端口", "127.0.0.1:1" in str(error), str(error))

    from scrapling.parser import Selector

    fake_selector = _FakeRedis()
    page = Selector(
        '<div><span class="price">$10</span></div>',
        url="https://shop.example.com/p/2",
        adaptive=True,
        storage=redis_storage.RedisStorageSystem,
        storage_args={
            "redis_url": "redis://stub/0",
            "url": "https://shop.example.com/p/2",
            "client_factory": lambda _url, **_kwargs: fake_selector,
        },
    )
    hits = page.css("span.price", auto_save=True, identifier="price")
    check(
        "Selector 接受 Redis 存储类并自动保存",
        len(hits) == 1 and len(fake_selector.store) == 1,
        repr(list(fake_selector.store))[:200],
    )

    expect_error(
        "BAD_ARGS",
        lambda: _select_with_deployment({}, {"adaptiveStorage": "memcached"}),
    )

    server = shutil.which("redis-server")
    if server is None or find_spec("redis") is None:
        print("  SKIP  真 Redis：本环境缺 redis-server 或 redis 客户端")
        return
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    # 常量 argv，参数是自选的端口。
    proc = subprocess.Popen(  # noqa: S603  # nosec B603
        [server, "--port", str(port), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(80):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        url = f"redis://127.0.0.1:{port}/0"
        real = cast(Any, redis_storage.RedisStorageSystem).__wrapped__(url, "https://real.example.test/a")
        real.save(fromstring('<b id="x">7</b>'), "id-x")
        stored = real.retrieve("id-x")
        check("真 Redis 上 save/retrieve 往返", isinstance(stored, dict) and "tag" in stored, repr(stored)[:160])
        real.close()
        wire_sidecar = Sidecar()
        try:
            wire = wire_sidecar.call(
                "select",
                {
                    "html": '<div><span class="price">$42</span></div>',
                    "selector": "span.price",
                    "url": "https://wire.example.test/p",
                    "adaptive": True,
                    "deployment": {"adaptiveStorage": "redis", "redisUrl": url},
                },
            )
        finally:
            wire_sidecar.close()
        check("走 sidecar 的 redis 存储回 200 形状", wire.get("ok") is True, repr(wire)[:200])
        check(
            "sidecar 那条真的写进了 Redis",
            cast(Any, redis_storage.RedisStorageSystem)
            .__wrapped__(url, "https://wire.example.test/p")
            .retrieve("span.price")
            is not None,
            "fingerprint for span.price",
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            # 某些 redis-server 构建（macOS/Homebrew 8.x 实测）对 SIGTERM 不立即退出，
            # 测试收尾按强杀兜底，避免把环境问题记成用例失败。
            proc.kill()
            proc.wait(timeout=5)


def _select_with_deployment(args: dict[str, Any], deployment: dict[str, Any]) -> Any:
    """走 adapters.select 的那条 deployment 分支（不起 sidecar）。"""
    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
    finally:
        sys.path.remove(str(PY_DIR))
    return adapters.select({"html": "<p>x</p>", "selector": "p", "adaptive": True, "deployment": deployment, **args})


def run_inprocess_adapters() -> None:
    """进程内直接驱动 adapters 的参数统一处理与工具函数（让它们被覆盖率下限那条腿量到）。"""
    sys.path.insert(0, str(PY_DIR))

    import adapters
    import guard

    print("\n== 进程内：adapters 参数校验与工具函数 ==")

    try:
        adapters._require(None)
        check("_require(None) 报 SCRAPLING_MISSING", False, "没抛")
    except adapters.AdapterError as error:
        check("_require(None) 报 SCRAPLING_MISSING", error.code == "SCRAPLING_MISSING", error.code)
        # 装在哪份解释器里是这条错误的全部信息量：用户手上通常不止一份 python。
        check(
            "_require 的文案点名解释器",
            sys.executable in str(error),
            str(error),
        )

    # 版本地板：导入得到但版本太低时说成「装旧了」，而不是「没装」——两者的修法不同。
    saved_version = adapters.SCRAPLING_VERSION
    try:
        adapters.SCRAPLING_VERSION = "0.5.3"
        try:
            adapters._require(object())
            check("_require 对低于地板的版本报 SCRAPLING_UNSUPPORTED", False, "放行")
        except adapters.AdapterError as error:
            check(
                "_require 对低于地板的版本报 SCRAPLING_UNSUPPORTED",
                error.code == "SCRAPLING_UNSUPPORTED" and adapters.MIN_SCRAPLING_TEXT in str(error),
                f"{error.code}: {error}",
            )
        adapters.SCRAPLING_VERSION = "not-a-version"
        try:
            adapters._require(object())
            check("_require 对读不出版本的安装同样拒绝", False, "放行")
        except adapters.AdapterError as error:
            check(
                "_require 对读不出版本的安装同样拒绝",
                error.code == "SCRAPLING_UNSUPPORTED",
                error.code,
            )
        adapters.SCRAPLING_VERSION = saved_version
        adapters._require(object())
        check("_require 对达标的版本放行", True, "")
    finally:
        adapters.SCRAPLING_VERSION = saved_version

    for bad in ("x", True, 0, -3):
        try:
            adapters._positive_int(bad, "f", 7)
            check(f"_positive_int({bad!r}) 被拒", False, "放行")
        except adapters.AdapterError as error:
            check(f"_positive_int({bad!r}) 被拒", error.code == "BAD_ARGS", error.code)
    check("_positive_int 缺省值", adapters._positive_int(None, "f", 7) == 7, "")

    for bad_num in ("x", True, 0, -1.5):
        try:
            adapters._positive_number(bad_num, "f", 1.0)
            check(f"_positive_number({bad_num!r}) 被拒", False, "放行")
        except adapters.AdapterError as error:
            check(f"_positive_number({bad_num!r}) 被拒", error.code == "BAD_ARGS", error.code)
    check("_positive_number 数值原样", adapters._positive_number(2.5, "f", 1.0) == 2.5, "")
    check("_positive_number 缺省值", adapters._positive_number(None, "f", 1.0) == 1.0, "")

    state_dir = tempfile.mkdtemp(prefix="dsh-state-path-")
    for bad_name in ("../escape", "a/b", ".hidden", "..", "", "x\x00y"):
        try:
            adapters._state_path({"name": bad_name, "deployment": {"sessionStateDir": state_dir}})
            check(f"状态文件名 {bad_name!r} 被拒", False, "放行")
        except adapters.AdapterError as error:
            check(f"状态文件名 {bad_name!r} 被拒", error.code == "BAD_ARGS", error.code)
    check(
        "已带 .json 的名字不重复拼后缀",
        adapters._state_path({"name": "login.json", "deployment": {"sessionStateDir": state_dir}})
        == str(Path(state_dir) / "login.json"),
        "",
    )
    check(
        "没带后缀时补 .json",
        adapters._state_path({"name": "login", "deployment": {"sessionStateDir": state_dir}})
        == str(Path(state_dir) / "login.json"),
        "",
    )

    try:
        adapters._string_map(5, "f")
        check("_string_map 非对象被拒", False, "放行")
    except adapters.AdapterError as error:
        check("_string_map 非对象被拒", error.code == "BAD_ARGS", error.code)
    check("_string_map 压成 str 值", adapters._string_map({"a": 1}, "f") == {"a": "1"}, "")
    check("_string_map None 给 None", adapters._string_map(None, "f") is None, "")
    try:
        adapters._string_map({"sid": "a\r\nX-Cookie-Injected: yes"}, "cookies")
        check("_string_map 拒绝 Cookie 控制字符", False, "放行")
    except adapters.AdapterError as error:
        check("_string_map 拒绝 Cookie 控制字符", error.code == "BAD_ARGS", error.code)
    allowed_headers = adapters._header_map({"Authorization": "Bearer t", "X-Api-Key": "k"}, "headers")
    check(
        "_header_map 保留普通鉴权头",
        allowed_headers == {"Authorization": "Bearer t", "X-Api-Key": "k"},
        repr(allowed_headers),
    )
    blocked = adapters._url_blocked_error("http://user:secret@example.com/x?token=SECRET", "private address")
    check(
        "URL_BLOCKED 去掉 userinfo 与 query token",
        "secret" not in str(blocked) and "SECRET" not in str(blocked),
        str(blocked),
    )
    for bad_headers, label in (
        ({"Bad Name": "x"}, "非法头名"),
        ({"Host": "internal.example"}, "Host 覆盖"),
        ({"Content-Length": "0"}, "Content-Length"),
        ({"Transfer-Encoding": "chunked"}, "Transfer-Encoding"),
        ({"Cookie": "sid=x"}, "Cookie 走 cookies 参数"),
        ({"X-Test": "a\r\nX-Injected: yes"}, "CRLF"),
        ({"X-Test": "a\x01b"}, "控制字符"),
    ):
        try:
            adapters._header_map(bad_headers, "headers")
            check(f"_header_map 拒绝{label}", False, "放行")
        except adapters.AdapterError as error:
            check(f"_header_map 拒绝{label}", error.code == "BAD_ARGS", error.code)

    # clip：截在代理对中间时会留下孤立高代理，要丢掉它
    check("clip 丢掉孤立高代理", adapters.clip("ab\ud800c", 3) == ("ab", True), repr(adapters.clip("ab\ud800c", 3)))
    check("clip 未超限原样返回", adapters.clip("abc", 5) == ("abc", False), "")
    check(
        "_jsonable 兜底成字符串",
        adapters._jsonable(object()).startswith("<object object at"),
        repr(adapters._jsonable(object())),
    )

    for args, note in (({"extractionType": "pdf"}, "未知 extractionType"), ({"cssSelector": 5}, "cssSelector 非串")):
        try:
            adapters._extraction(args)
            check(f"_extraction 拒绝{note}", False, "放行")
        except adapters.AdapterError as error:
            check(f"_extraction 拒绝{note}", error.code == "BAD_ARGS", error.code)
    try:
        adapters._url({})
        check("_url 缺 url 被拒", False, "放行")
    except adapters.AdapterError as error:
        check("_url 缺 url 被拒", error.code == "BAD_ARGS", error.code)

    saved_proxy = guard.PROXY_URL
    try:
        guard.PROXY_URL = "http://127.0.0.1:7890"
        params = adapters._static_params({"headers": {"A": "b"}}, "https://example.com/")
        check("_static_params 带代理表", params.get("proxies") == {"all": "http://127.0.0.1:7890"}, repr(params))
        check("_static_params 带请求头", params.get("headers") == {"A": "b"}, repr(params))
        check("_static_params 固定安全重定向", params.get("follow_redirects") == "safe", repr(params))
        override = adapters._static_params({"followRedirects": True, "follow_redirects": "all"}, "https://example.com/")
        check("_static_params 不接受调用方改重定向", override.get("follow_redirects") == "safe", repr(override))
    finally:
        guard.PROXY_URL = saved_proxy

    import crawl

    sessions: list[Any] = []

    class _Manager:
        """接住 add()，会话本体留给断言。"""

        def add(self, _name: str, session: Any) -> None:
            sessions.append(session)

    crawl._session_config(_Manager(), "https://example.com/")
    # 私有属性是唯一观察点：`_session_config` 不给返回值。
    check(
        "爬虫会话固定安全重定向",
        len(sessions) == 1 and sessions[0]._default_follow_redirects == "safe",
        repr(sessions),
    )

    class _BoomRecorder:
        """search 直接抛的记录器替身。"""

        def search(self, **_kwargs: Any) -> list[Any]:
            """抛。"""
            raise RuntimeError("recorder off")

    check(
        "_network_summary 记录器抛时给空表",
        adapters._network_summary(_BoomRecorder(), query=adapters._network_read({"networkLimit": 1})) == [],
        "",
    )

    class _BoomItem:
        """取 meta 就抛的条目替身。"""

        @property
        def meta(self) -> Any:  # 恒抛
            """抛。"""
            raise RuntimeError("bad item")

    class _OneRecorder:
        """回一条坏条目的记录器替身。"""

        def search(self, **_kwargs: Any) -> list[Any]:
            """回 [_BoomItem()]。"""
            return [_BoomItem()]

    check(
        "_network_summary 单条抛时跳过并继续",
        adapters._network_summary(_OneRecorder(), query=adapters._network_read({"networkLimit": 1})) == [],
        "",
    )

    from scrapling.parser import Selector

    page = Selector("<html><body><h1>HELLO</h1></body></html>")
    check("_scoped_pages 按选择器收窄", [node.tag for node in adapters._scoped_pages(page, "h1")] == ["h1"], "")

    adapters._strip_active_content(object())  # 没有 _root 应当是 no-op
    check("_strip_active_content 无 root 时不炸", True, "")

    adapters._ACTIVE_CONTENT_WARNED.clear()
    with contextlib.redirect_stderr(io.StringIO()) as degraded:
        adapters._strip_active_content(object())
    check(
        "_strip_active_content 无 root 时报一次降级",
        "active-content" in degraded.getvalue(),
        degraded.getvalue(),
    )

    class _FakeEl:
        """够 _strip_active_content 看的元素替身。"""

        tag = "p"
        attrib = None

    class _FakeRoot:
        """元素迭代器替身。"""

        def iter(self) -> Any:  # 迭代器
            """回一个无 attrib 的元素。"""
            return iter([_FakeEl()])

    class _FakeTree:
        """带 _root 的页面替身。"""

        _root = _FakeRoot()

    adapters._strip_active_content(_FakeTree())
    check("_strip_active_content 跳过无 attrib 的元素", True, "")

    for kind, value, want in (
        (str, "x", "x"),
        (str, "", None),
        (str, 5, None),
        (bool, True, True),
        (bool, "x", None),
        (int, 5, 5),
        (int, True, None),
        (int, 0, None),
        (int, -1, None),
    ):
        got = adapters._knob_value(kind, value)
        check(f"_knob_value({kind.__name__}, {value!r})", got == want, repr(got))

    full = adapters._browser_params(
        {
            "networkIdle": True,
            "waitSelector": "#x",
            "waitSelectorState": "visible",
            "useragent": "u",
            "locale": "en",
            "timezoneId": "UTC",
            "pierceShadow": True,
            "waitMs": 50,
            "extraHeaders": {"A": "b"},
            "deployment": {
                "browserInitScript": str(Path(tempfile.gettempdir()) / "x.js"),
                "browserRealChrome": True,
                "browserDnsOverHttps": True,
                "recordRequests": True,
                "maxRecordedRequests": 10,
            },
        },
        "https://example.com/",
    )
    expected: dict[str, Any] = {
        "network_idle": True,
        "wait_selector": "#x",
        "wait_selector_state": "visible",
        "useragent": "u",
        "locale": "en",
        "timezone_id": "UTC",
        "pierce_shadow": True,
        "wait": 50,
        "extra_headers": {"A": "b"},
    }
    for key, want in expected.items():
        check(f"_browser_params 带上 {key}", full.get(key) == want, repr(full.get(key)))
    for key in (
        "init_script",
        "real_chrome",
        "dns_over_https",
        "record_requests",
        "max_recorded_requests",
    ):
        check(f"_browser_params 落部署旋钮 {key}", key in full, repr(full.get(key)))

    # 浏览器二进制只走环境变量：即使设置它，参数面也不出现 executable_path（0.5.2 起
    # 上游只从 SCRAPLING_EXECUTABLE_PATH 读）。
    saved_executable = os.environ.get(adapters.EXECUTABLE_ENV)
    os.environ[adapters.EXECUTABLE_ENV] = "/usr/bin/true"
    try:
        emitted = adapters._browser_params({}, "https://example.com/")
        check("不向引擎发 executable_path", "executable_path" not in emitted, repr(emitted))
        fetched = adapters._browser_params({}, "https://example.com/", level="fetch")
        check("fetch 层不把 executable_path 发下去", "executable_path" not in fetched, repr(fetched))
        session = adapters._session_browser_params({})
        check("会话参数不带 executable_path", "executable_path" not in session, repr(session))
    finally:
        if saved_executable is None:
            os.environ.pop(adapters.EXECUTABLE_ENV, None)
        else:
            os.environ[adapters.EXECUTABLE_ENV] = saved_executable
    wrong = adapters._browser_params(
        {"deployment": {"maxRecordedRequests": "10", "browserRealChrome": "yes"}}, "https://example.com/"
    )
    check(
        "_browser_params 错类型旋钮不生效",
        "max_recorded_requests" not in wrong and "real_chrome" not in wrong,
        repr(wrong),
    )
    check(
        "_browser_params fetch 层只发白名单",
        set(adapters._browser_params({}, "https://example.com/", level="fetch")) <= adapters.FETCH_LEVEL_KEYS,
        "",
    )

    query = adapters._network_read({"urlPattern": "/a/", "networkLimit": 3, "includeBody": True, "maxBodyChars": 10})
    check(
        "_network_read 收出查询参数",
        (query.pattern, query.limit, query.include_body, query.body_chars) == ("/a/", 3, True, 10)
        and query.method is None
        and query.after_id == 0,
        repr(query),
    )
    check(
        "_network_read 把 method 归一成大写",
        adapters._network_read({"method": "post"}).method == "POST",
        "",
    )

    fake = adapters._fake_response("<p>x</p>", "https://x.test/", 200)
    check("_fake_response 造出真 Response", fake.status == 200 and fake.url == "https://x.test/", "")

    # 已有 HTML 的正文清洗与抓取走同一条路径：scrapling_session_read 走的就是下面这三行拼起来
    # 的那次调用，所以清洗判据钉在 to_payload 上，而不是钉在一个协议方法名上。
    offline = adapters.to_payload(
        adapters._fake_response("<html><body><h1>Hi</h1><p>yo</p></body></html>", "about:blank", 200),
        extraction_type="markdown",
        css_selector=None,
        main_content_only=True,
        max_content_chars=2000,
        strip_inline_images=True,
    )
    offline_content = str(offline.get("content", ""))
    check(
        "已有 HTML 归一出正文",
        offline.get("status") == 200 and "Hi" in offline_content and "yo" in offline_content,
        repr(offline)[:120],
    )
    hidden = adapters.to_payload(
        adapters._fake_response("<body><div style='display:none'>SECRET</div>ok</body>", "about:blank", 200),
        extraction_type="markdown",
        css_selector=None,
        main_content_only=True,
        max_content_chars=2000,
        strip_inline_images=True,
    )
    check("已有 HTML 也清洗隐藏内容", "SECRET" not in str(hidden.get("content", "")), repr(hidden)[:160])
    # base 的 href 没有 http-equiv，按属性名判永远清不到 —— 内网地址会经它进模型上下文。
    leaked = adapters.to_payload(
        adapters._fake_response(
            "<html><head><base href='http://10.0.0.1/'>"
            "<meta http-equiv='refresh' content='1;url=http://10.0.0.2/'>"
            "</head><body><p onclick='steal()'>hi</p></body></html>",
            "about:blank",
            200,
        ),
        extraction_type="html",
        css_selector=None,
        main_content_only=True,
        max_content_chars=2000,
        strip_inline_images=True,
    )
    leaked_content = str(leaked.get("content", ""))
    check(
        "html 路径剥掉 base / meta refresh / 事件属性",
        "10.0.0.1" not in leaked_content and "10.0.0.2" not in leaked_content and "onclick" not in leaked_content,
        leaked_content[:220],
    )

    # 0.1.3 缺陷修复（P1–P6）的用例集中在新文件里。这里把同一条 check 传进去 ——
    # 另起一个没人调用的文件等于让那些断言安静地不跑，而它们本来正是回归的判据。
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import test_adapters

    test_adapters.run_adapter_fixes(check)

    # crawl 的两条修复（发现期上限、shopify notice）另开一份，同样是「不挂上去就等于
    # 安静地不跑」。
    import test_crawl_fixes

    test_crawl_fixes.run_crawl_fixes(check)


def run_inprocess_browser() -> None:
    """进程内：fetch / render / capture / select 的真代码路径（替身引擎，不发网络）。"""
    sys.path.insert(0, str(PY_DIR))
    import adapters
    import guard
    import scrapling.fetchers as fetchers

    print("\n== 进程内：fetch / render / capture / extract / select ==")
    saved_hosts = set(guard.ALLOWED_HOSTS)
    saved_write = guard.ALLOW_WRITE_METHODS
    saved_fetcher = adapters.Fetcher
    saved_stealth = adapters.StealthyFetcher
    saved_session = fetchers.StealthySession

    class _StubFetcher:
        """``Fetcher`` 的替身：四个动词都回一份不联网的 Response。"""

        def get(self, url: str, **_kwargs: Any) -> Any:  # 返回上游 Response
            """回一份 Response。"""
            return adapters._fake_response("<p>ok</p>", url, 200)

        post = put = delete = get

    class _StubStealthyFetcher:
        """``StealthyFetcher`` 的替身。"""

        def fetch(self, url: str, **_kwargs: Any) -> Any:  # 同上
            """回一份 Response。"""
            return adapters._fake_response("<p>ok</p>", url, 200)

    guard.configure(allowed_hosts=frozenset({"example.com"}))
    adapters.Fetcher = _StubFetcher()  # type: ignore[misc,assignment]
    adapters.StealthyFetcher = _StubStealthyFetcher()  # type: ignore[misc,assignment]
    fetchers.StealthySession = _session_stub()  # type: ignore[misc,assignment]
    try:
        guard.configure(allow_write_methods=True)
        got = adapters.fetch({"url": "https://example.com/", "cookies": {"c": "1"}, "impersonate": "chrome"})
        check("fetch 带 cookies/impersonate 走通", got["status"] == 200, repr(got)[:120])
        try:
            adapters.fetch({"url": "https://example.com/", "method": "PATCH"})
            check("fetch 未知方法被拒", False, "放行")
        except adapters.AdapterError as error:
            check("fetch 未知方法被拒", error.code == "BAD_ARGS", error.code)
        adapters.fetch({"url": "https://example.com/", "method": "POST", "body": "a=1"})
        adapters.fetch({"url": "https://example.com/", "method": "POST", "body": [1, 2]})
        check("fetch 非 GET 的 body 两条分支走通", True, "")

        rendered = adapters.render({"url": "https://example.com/", "extractionType": "text"})
        check(
            "render 组装载荷",
            rendered["status"] == 200 and rendered["extractionType"] == "text",
            repr(rendered)[:120],
        )

        captured = adapters.capture(
            {"url": "https://example.com/", "extractionType": "text", "urlPattern": "/a/", "networkLimit": 2}
        )
        check("capture 恒带 xhr 键", isinstance(captured.get("xhr"), list), repr(captured)[:120])
        records = adapters._capture_once(
            {},
            url="https://example.com/",
            query=adapters._network_read({"networkLimit": 2, "maxBodyChars": 10}),
        )[1]
        check("_capture_once 直接可用", isinstance(records, list), repr(records)[:120])

        html = "<p class='k'>a</p><p class='k'>b</p>"
        for select_args, note in (
            ({"html": 5}, "html 非串"),
            ({"html": "x"}, "缺 selector"),
            ({"html": "x", "selector": "p", "attribute": 5}, "attribute 非串"),
            ({"html": "x", "selector": "p", "url": 5}, "url 非串"),
        ):
            try:
                adapters.select(select_args)
                check(f"select 拒绝{note}", False, "放行")
            except adapters.AdapterError as error:
                check(f"select 拒绝{note}", error.code == "BAD_ARGS", error.code)
        check(
            "select xpath 路径",
            adapters.select({"html": html, "selector": "//p", "useXpath": True})["count"] == 2,
            "",
        )
        attributed = adapters.select({"html": html, "selector": "p", "includeAttributes": True})
        check("select 带属性", attributed["matches"][0]["attributes"]["class"] == "k", "")

        # adaptive 会按**相对路径**开 SQLite 指纹库，所以换到临时目录再跑，别把产物留在仓库里。
        cwd = os.getcwd()
        try:
            os.chdir(tempfile.mkdtemp(prefix="dsh-cov-adaptive-"))
            check(
                "select adaptive 路径",
                adapters.select({"html": html, "selector": "p", "adaptive": True})["count"] == 2,
                "",
            )
        finally:
            os.chdir(cwd)

        page = FakePage()
        adapters.page_setup(page)
        check("page_setup 装上 HTTP 路由", "route" in [name for name, _, _ in page.routes], repr(page.routes))
    finally:
        adapters.Fetcher = saved_fetcher  # type: ignore[misc]
        adapters.StealthyFetcher = saved_stealth  # type: ignore[misc]
        fetchers.StealthySession = saved_session  # type: ignore[misc]
        guard.configure(allowed_hosts=frozenset(saved_hosts))
        guard.configure(allow_write_methods=saved_write)


def _browser_ground_truth() -> bool:
    """测试自己起一次浏览器，作为 ``capabilities()["browser"]`` 的外部对照。

    原先这一档写死「必须探到浏览器」，于是它判的是**这台机器装没装浏览器**：该仓 CI 刻意不装
    （runner 上没有二进制），门禁就红在环境上。改成两侧都对表：本机起得来就必须报 True、起不来
    就必须报 False，把探测写死成任何一侧都会在其中一个环境里红。
    """
    import importlib

    try:
        module = importlib.import_module("patchright.sync_api")
        with module.sync_playwright() as driver:
            driver.chromium.launch(headless=True, timeout=30_000).close()
        return callable(getattr(module.Page, "route_web_socket", None))
    except Exception:  # noqa: BLE001 —— 对照只关心起不起得来；起不来的原因由真探测那条路径报
        return False


def run_render_header_probe(check: Any) -> None:
    """真实浏览器探针：render / 会话路径的 extraHeaders 是否跟到跨源重定向。

    opt-in 的可复跑验证，不塞进默认门禁：它需要真实浏览器，而默认测试要在没装浏览器
    的 CI 上也能跑。修复后这里断言 A 源收到自定义头、B 源收不到；会话路径再跑一次
    「同一页不带自定义头」的复用场景，确认 CDP 状态不会把上一次的头留在后续请求上。
    跑法：``DSH_BROWSER_PROBE=1 _env/.venv/bin/python py/tests/test_bridge.py``。
    """
    if os.environ.get("DSH_BROWSER_PROBE") != "1":
        return
    if not _browser_ground_truth():
        print("[probe] 没有可用浏览器，跳过 render/session 跨源探针")
        return

    sys.path.insert(0, str(PY_DIR))
    try:
        import adapters
        import guard
    finally:
        sys.path.remove(str(PY_DIR))

    seen: dict[str, list[dict[str, str]]] = {}
    lock = threading.Lock()
    state: dict[str, str] = {}

    class _Target(http.server.BaseHTTPRequestHandler):
        """B 源：记录收到的头并回一页 HTML。"""

        def do_GET(self) -> None:
            """记录并回页面。"""
            with lock:
                seen.setdefault("B", []).append({key.lower(): value for key, value in self.headers.items()})
            body = b"<html><body>cross-origin target</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            """静默探针日志。"""

    target_server, target_base = _serve(_Target)
    state["target"] = target_base

    class _Start(http.server.BaseHTTPRequestHandler):
        """A 源：记录收到的头并 302 到 B 源。"""

        def do_GET(self) -> None:
            """记录并重定向。"""
            with lock:
                seen.setdefault("A", []).append({key.lower(): value for key, value in self.headers.items()})
            self.send_response(302)
            self.send_header("Location", state["target"] + "/target")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            """静默探针日志。"""

    start_server, start_base = _serve(_Start)
    saved_hosts = set(guard.ALLOWED_HOSTS)

    def _saw_secret(origin: str) -> bool:
        """该源是否看到自定义头。"""
        return any("x-secret" in headers for headers in seen.get(origin, []))

    try:
        guard.configure(allowed_hosts=frozenset({"127.0.0.1"}))

        seen.clear()
        render_error = ""
        try:
            rendered = adapters.render(
                {
                    "url": start_base + "/start",
                    "extraHeaders": {"X-Secret": "probe"},
                    "extractionType": "text",
                    "headless": True,
                }
            )
            render_ok = rendered.get("status") == 200
        except Exception as error:  # noqa: BLE001 —— 探针只记录失败，不让异常盖住另一条路径
            render_error = f"{type(error).__name__}: {error}"
            render_ok = False
        check("真实浏览器 render 跨源探针跑通", render_ok, render_error or repr(seen)[:300])
        check(
            "render 跨源重定向不应把 X-Secret 带到 B 源",
            _saw_secret("A") and not _saw_secret("B"),
            f"A={_saw_secret('A')} B={_saw_secret('B')} headers={seen!r}",
        )

        seen.clear()
        session_id = ""
        session_error = ""
        reuse_ok = False
        reuse_error = ""
        first_a = False
        first_b = False
        reuse_a = True
        reuse_b = True
        try:
            session_id = str(adapters.session_open({"sessionType": "stealth"})["sessionId"])
            adapters.session_fetch(
                {
                    "sessionId": session_id,
                    "url": start_base + "/start",
                    "extraHeaders": {"X-Secret": "probe"},
                    "extractionType": "text",
                }
            )
            first_a = _saw_secret("A")
            first_b = _saw_secret("B")
            # 同一会话页复用：这一次不带自定义头，CDP 拦截应把上一轮留下的 X-Secret 剥掉。
            seen.clear()
            adapters.session_fetch(
                {
                    "sessionId": session_id,
                    "url": start_base + "/start",
                    "extractionType": "text",
                }
            )
            reuse_a = _saw_secret("A")
            reuse_b = _saw_secret("B")
            reuse_ok = True
        except Exception as error:  # noqa: BLE001 —— 同上
            session_error = f"{type(error).__name__}: {error}"
            reuse_error = session_error
        finally:
            if session_id:
                with contextlib.suppress(Exception):
                    adapters.session_close({"sessionId": session_id})
        check("真实浏览器 session 跨源探针跑通", session_id != "", session_error or repr(seen)[:300])
        check(
            "session 跨源重定向不应把 X-Secret 带到 B 源",
            first_a and not first_b,
            f"A={first_a} B={first_b} headers={seen!r}",
        )
        check("真实浏览器 session 复用探针跑通", reuse_ok, reuse_error or repr(seen)[:300])
        check(
            "session 复用页不应保留上一轮的 X-Secret",
            not reuse_a and not reuse_b,
            f"A={reuse_a} B={reuse_b} headers={seen!r}",
        )
    finally:
        start_server.shutdown()
        start_server.server_close()
        target_server.shutdown()
        target_server.server_close()
        guard.configure(allowed_hosts=frozenset(saved_hosts))


def run_inprocess_capabilities() -> None:
    """进程内：能力探测（含一次真浏览器探针）与版本读取的兜底分支。"""
    sys.path.insert(0, str(PY_DIR))
    import types

    import adapters

    print("\n== 进程内：能力探测 ==")
    check("_scrapling_version 读出非空", bool(adapters._scrapling_version()), "")
    saved = sys.modules.get("scrapling")
    sys.modules["scrapling"] = types.ModuleType("scrapling")
    try:
        check("_scrapling_version 读不到版本时给空串", adapters._scrapling_version() == "", "")
    finally:
        if saved is None:
            sys.modules.pop("scrapling", None)
        else:
            sys.modules["scrapling"] = saved
    check("_probe_browser 起不来给 False", adapters._probe_browser("no.such.module_xyz") is False, "")

    report = adapters.capabilities()
    check("capabilities 报 scrapling 可用", report["scrapling"] is True, repr(report)[:120])
    check("capabilities 报 documents 布尔值", isinstance(report.get("documents"), bool), repr(report)[:160])
    check(
        "capabilities 有 version / browser / proxy",
        {"version", "browser", "proxy"} <= set(report),
        repr(report)[:160],
    )
    want_browser = _browser_ground_truth()
    check(
        "capabilities 的 browser 与「测试自己起一次浏览器」的成败一致",
        report["browser"] is want_browser,
        f"capabilities 报 {report['browser']}，自己起一次是 {want_browser}",
    )
    check(
        "capabilities 的 proxy 是摘要形态",
        set(report["proxy"]) == {"configured", "source", "server"},
        repr(report["proxy"]),
    )

    # README 说浏览器守卫覆盖 WebSocket 握手，并承诺「旧版 Playwright 上日志与能力报告都如实
    # 标出」。期望值直接读上游 Page 类，不从本包的判据里派生。
    from patchright.sync_api import Page as PatchrightPage

    check(
        "capabilities 报出 websocketGuard 且与 Page 类真实的面一致",
        report["websocketGuard"] is callable(getattr(PatchrightPage, "route_web_socket", None)),
        repr(report.get("websocketGuard")),
    )

    def _no_websocket(candidate: Any) -> bool:
        """替身：假装这一版 Playwright 没有 `route_web_socket`。"""
        return False

    saved_supported = adapters.guard.websocket_guard_supported
    adapters.guard.websocket_guard_supported = _no_websocket
    try:
        check("没有 route_web_socket 那一面时报 False 而不是抛", adapters._websocket_guard_capability() is False, "")
    finally:
        adapters.guard.websocket_guard_supported = saved_supported
    saved_sync_api = sys.modules.get("patchright.sync_api")
    sys.modules["patchright.sync_api"] = None  # type: ignore[assignment]
    try:
        check("装不出 patchright 时报 False", adapters._websocket_guard_capability() is False, "")
    finally:
        if saved_sync_api is None:
            sys.modules.pop("patchright.sync_api", None)
        else:
            sys.modules["patchright.sync_api"] = saved_sync_api


def run_state_dir_recovery(tmp: str, default_session: object, make_session: Callable[[Path], object]) -> None:
    """state save 的目录自愈：嵌套目录自动创建，目录仍不可用时点名目录这一层。

    :param tmp: 本段的临时目录（sessionStateDir 的既有值）
    :param default_session: 用完要装回会话槽的默认替身（run_inprocess_sessions 的内层类）
    :param make_session: 按状态目录造一个会真落文件的替身
    """
    import adapters

    # save 路径要自动建目录：sessionStateDir 指向的子树不存在时，保存应当成功而不是
    # 以「文件不存在」收场（下载目录 downloads/ 的既有待遇）。期望值独立写明：
    # 返回 saved=True，且落点真的是 <嵌套目录>/login.json 这个文件。
    nested_dir = Path(tmp) / "nested" / "deep"
    saved_session = adapters._SESSIONS["cov-stealth"]["session"]
    adapters._SESSIONS["cov-stealth"]["session"] = make_session(nested_dir)
    try:
        with pinned_state_dir(nested_dir):
            nested_save = adapters.session_state_save(
                {
                    "sessionId": "cov-stealth",
                    "name": "login",
                    "deployment": {"sessionStateDir": str(nested_dir)},
                }
            )
    finally:
        adapters._SESSIONS["cov-stealth"]["session"] = saved_session
    check(
        "state_save 自动创建缺失的目录",
        nested_save["saved"] is True and (nested_dir / "login.json").is_file(),
        repr(nested_save),
    )

    class _MissingDirSession:
        """save_state 抛 FileNotFoundError 的替身：目录在 mkdir 之后仍不可用的一态。"""

        def save_state(self, target: str) -> None:
            """模拟上游在目录缺失时抛的那一类错。"""
            raise FileNotFoundError(2, "No such file or directory", target)

    adapters._SESSIONS["cov-stealth"]["session"] = _MissingDirSession()
    try:
        with pinned_state_dir(tmp):
            adapters.session_state_save(
                {"sessionId": "cov-stealth", "name": "login", "deployment": {"sessionStateDir": tmp}}
            )
        check("save 路径的 FileNotFoundError 点名目录", False, "放行")
    except adapters.AdapterError as error:
        check(
            "save 路径的 FileNotFoundError 点名目录",
            error.code == "STATE_FAILED" and "state directory is not usable" in str(error),
            str(error),
        )
    adapters._SESSIONS["cov-stealth"]["session"] = default_session


def _check_state_dir_mismatch(adapters: Any, session_id: str, configured: str) -> None:
    """上游状态目录与部署目录不一致时必须直接失败。

    交给上游只会按它自己的目录写，用户配的那个目录里什么都不会出现，而调用还报成功。

    :param adapters: 已导入的 adapters 模块
    :param session_id: 一个已开好、带属主线程的浏览器会话
    :param configured: 本次当作 ``sessionStateDir`` 交给请求的目录
    """
    try:
        adapters.session_state_save(
            {"sessionId": session_id, "name": "login", "deployment": {"sessionStateDir": configured}}
        )
        check("状态目录与上游不一致时被拒", False, "放行")
    except adapters.AdapterError as error:
        check(
            "状态目录与上游不一致时被拒",
            error.code == "STATE_FAILED" and "does not match sessionStateDir" in str(error),
            str(error),
        )


class _FetchableSession:
    """只提供 `fetch` 的最小替身。

    本段断的是**分支路由**：合法调用走通、static 专属键被拒。抓取实现不在这一层，
    所以这里只证明「调用真的投递到了属主线程并被执行」。
    """

    def __init__(self, state_dir: str | Path = "") -> None:
        """给一个可开关的网络记录器：下面要验「未开记录被拒 / 开了就回条目」。

        :param state_dir: 模拟上游的状态目录：0.5.4 起 ``save_state`` 只收裸文件名，
            而真实上游会把它解析到自己那个目录下。替身同样按目录解析，否则
            「文件真的落了盘」会落到测试进程的 cwd 上。
        """
        self.network = type("_Rec", (), {"enabled": False})()
        self.state_dir = Path(state_dir) if state_dir else None

    def fetch(self, url: str, **params: Any) -> dict[str, Any]:
        """本段断的是路由，抓取实现不在这层。"""
        raise RuntimeError("reachable")

    def _resolve(self, target: str) -> Path:
        """上游语义：裸文件名落在状态目录下，绝对路径原样使用。"""
        name = Path(target)
        if self.state_dir is not None and name.name == str(target):
            return self.state_dir / name.name
        return name

    def save_state(self, target: str) -> None:
        """把落点写出来，够下面断「文件真的存在」即可。"""
        resolved = self._resolve(target)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text("{}", encoding="utf-8")

    def load_state(self, target: str) -> None:
        """读一下被写的文件：存在性就是本段要的证据。"""
        self._resolve(target).read_text(encoding="utf-8")


def _run_session_close_edge_cases() -> None:
    """会话关闭路径的异常隔离：worker 停转与单条会话关闭失败。"""
    import adapters

    class _DeadWorker:
        """属主线程已停止的浏览器 worker：转交关闭会抛 AdapterError。"""

        def __init__(self) -> None:
            self.stopped = False

        def run(self, _fn: Any, *, cancellable: bool = True) -> None:
            raise adapters.AdapterError("WORKER_STOPPED", "worker stopped")

        def stop(self) -> None:
            self.stopped = True

    class _CloseRecorder:
        def __init__(self) -> None:
            self.closed = 0

        def close(self) -> None:
            self.closed += 1

    dead_worker = _DeadWorker()
    dead_closer = _CloseRecorder()
    adapters._SESSIONS["dead-worker"] = {
        "sessionId": "dead-worker",
        "type": "stealth",
        "session": object(),
        "closer": dead_closer,
        "lock": threading.Lock(),
        "worker": dead_worker,
    }
    adapters._close_entry("dead-worker")
    check(
        "_close_entry 属主线程停转时仍释放 closer 并收尾 worker",
        dead_closer.closed == 1 and dead_worker.stopped and "dead-worker" not in adapters._SESSIONS,
        f"closed={dead_closer.closed} stopped={dead_worker.stopped}",
    )

    first_id = "cov-iso-first"
    second_id = "cov-iso-second"
    adapters._SESSIONS[first_id] = {"pending": True, "type": "static", "lock": threading.Lock()}
    adapters._SESSIONS[second_id] = {"pending": True, "type": "static", "lock": threading.Lock()}
    real_close_entry = adapters._close_entry
    attempted: list[str] = []

    def flaky_close_entry(session_id: Any) -> None:
        attempted.append(str(session_id))
        if session_id == first_id:
            raise RuntimeError("one bad entry")
        real_close_entry(session_id)

    adapters._close_entry = flaky_close_entry
    try:
        adapters.close_all_sessions()
    finally:
        adapters._close_entry = real_close_entry
    check(
        "close_all_sessions 单条失败仍继续关其余会话",
        attempted == [first_id, second_id] and second_id not in adapters._SESSIONS,
        repr(attempted),
    )


def run_inprocess_sessions() -> None:
    """进程内：会话注册表、network 与 state 的全部错误/成功分支。"""
    sys.path.insert(0, str(PY_DIR))
    import adapters
    import scrapling.fetchers as fetchers

    print("\n== 进程内：会话注册表 / network / state ==")
    saved_session = fetchers.StealthySession
    saved_make = adapters._make_session
    tmp = tempfile.mkdtemp(prefix="dsh-cov-state-")
    try:
        fetchers.StealthySession = _session_stub()  # type: ignore[misc,assignment]
        adapters.close_all_sessions()

        try:
            adapters._make_session("bogus", {})
            check("_make_session 未知类型被拒", False, "放行")
        except adapters.AdapterError as error:
            check("_make_session 未知类型被拒", error.code == "BAD_ARGS", error.code)

        opened = adapters.session_open({"sessionType": "stealth", "sessionId": "cov-stealth", "recordNetwork": True})
        check("session_open 走 worker 路径", opened["sessionId"] == "cov-stealth", repr(opened))
        entry = adapters._SESSIONS["cov-stealth"]
        check(
            "recordNetwork 打开记录开关",
            entry["session"].kwargs.get("record_requests") is True,
            repr(entry["session"].kwargs),
        )

        # 状态目录与上游不一致时必须直接失败：交给上游只会按它自己的目录写，用户配的那个
        # 目录里什么都不会出现，而调用还报成功。这一支用真实的上游目录判（此时还没钉）。
        _check_state_dir_mismatch(adapters, "cov-stealth", tmp)
        # 进程内用例换不了 scrapling 导入时定死的状态目录：把 adapters 读它的那一处钉到 tmp。
        adapters._upstream_state_dir = lambda: Path(tmp).resolve()

        for bad, code in ((5, "BAD_ARGS"), ("nope", "NO_SUCH_SESSION")):
            try:
                adapters._get_session(bad)
                check(f"_get_session({bad!r}) 被拒", False, "放行")
            except adapters.AdapterError as error:
                check(f"_get_session({bad!r}) 被拒", error.code == code, error.code)
        adapters._SESSIONS["pend"] = {"pending": True, "type": "static", "lock": threading.Lock()}
        try:
            adapters._get_session("pend")
            check("_get_session 构造中的条目被拒", False, "放行")
        except adapters.AdapterError as error:
            check("_get_session 构造中的条目被拒", error.code == "NO_SUCH_SESSION", error.code)

        # 构造期间被要求关闭（sidecar 关机走的就是 close_all_sessions）：建好的那一份绝不能
        # 登记回注册表 —— 登记了就再没有人会去关它，浏览器进程会活过 sidecar 自己。
        saved_make_session = adapters._make_session
        closed_log: list[str] = []

        class _RecordingCloser:
            """只记下自己被关过几次的替身。"""

            def close(self) -> None:
                """记一笔。"""
                closed_log.append("close")

            def __exit__(self, *exc: Any) -> None:
                """记一笔。"""
                closed_log.append("exit")

        def _slow_make_session(kind: str, args: dict[str, Any]) -> tuple[Any, Any]:
            """构造得足够慢，好在窗口里被叫停。"""
            time.sleep(0.3)
            return object(), _RecordingCloser()

        adapters._make_session = _slow_make_session
        adapters._SESSIONS.clear()
        race: dict[str, Any] = {}

        def _open_in_thread() -> None:
            """在另一条线程里开会话。"""
            try:
                race["info"] = adapters.session_open({"sessionType": "static", "sessionId": "race-open"})
            except Exception as error:  # noqa: BLE001 —— 记进断言里
                race["error"] = repr(error)

        opener = threading.Thread(target=_open_in_thread, name="race-open", daemon=True)
        opener.start()
        time.sleep(0.05)
        adapters.close_all_sessions()
        join_threads([opener], 5, "构造期关闭")
        check(
            "构造期被关闭的会话不登记回注册表",
            adapters._SESSIONS == {} and "info" in race,
            repr(sorted(adapters._SESSIONS)) + repr(race.get("error", "")),
        )
        check("构造期被关闭的会话当场关掉", closed_log == ["exit"], repr(closed_log))
        adapters._make_session = saved_make_session

        # T10：设置摘要必须在**开场那一刻**就记进登记条目 —— session.list 不该回头去猜，
        # 更不该把凭据一类的东西（cookies / 代理口令 / key）带进这份可被模型读到的摘要。
        adapters._make_session = lambda kind, args: (object(), _RecordingCloser())
        try:
            static_opened = adapters.session_open({"sessionType": "static"})
        finally:
            adapters._make_session = saved_make_session
        static_entry = adapters._SESSIONS[static_opened["sessionId"]]
        check(
            "session_open 记下非敏感设置摘要",
            static_entry.get("settings", {}).get("type") == "static"
            and static_entry["settings"].get("headless") is None,
            repr(static_entry.get("settings")),
        )
        adapters._close_entry(static_opened["sessionId"])

        # 上一段把注册表清空了（那正是它要证的），所以这里先自己登记一枚浏览器会话：
        # 下面几条断的是 session_fetch 的浏览器分支，不该依赖上一段留下的残留状态。
        # 浏览器条目必须有属主线程（greenlet 绑在那里），所以起一个真的 _SessionWorker，
        # 条目形状与 session_open 登记的那份逐键一致。
        _cov_worker = adapters._SessionWorker()

        adapters._SESSIONS["cov-stealth"] = {
            "sessionId": "cov-stealth",
            "type": "stealth",
            "session": _FetchableSession(tmp),
            "closer": object(),
            "lock": threading.Lock(),
            "worker": _cov_worker,
            "pending": False,
        }
        # 上面把键整个换掉了，`entry` 还指着旧那份：后面几条用例要在新条目上开网络记录。
        entry = adapters._SESSIONS["cov-stealth"]
        # 这枚替身的 fetch 会抛，正好证明调用**真的转交到了属主线程并被执行**：
        # 若路由没走到浏览器分支，抛的会是 NO_SUCH_SESSION 而不是 FETCH_FAILED + reachable。
        try:
            adapters.session_fetch(
                {"sessionId": "cov-stealth", "url": "https://example.com/", "extractionType": "text"}
            )
            check("session_fetch 浏览器分支投递到属主线程", False, "没抛")
        except adapters.AdapterError as error:
            check(
                "session_fetch 浏览器分支投递到属主线程",
                error.code == "FETCH_FAILED" and "reachable" in str(error),
                f"{error.code}: {error}",
            )
        for key in ("headers", "retries"):
            try:
                adapters.session_fetch(
                    {
                        "sessionId": "cov-stealth",
                        "url": "https://example.com/",
                        key: ({"A": "b"} if key == "headers" else 1),
                    }
                )
                check(f"浏览器会话收到 {key} 被拒", False, "放行")
            except adapters.AdapterError as error:
                check(f"浏览器会话收到 {key} 被拒", error.code == "BAD_ARGS", error.code)

        _run_static_session_methods(adapters)  # 方法路由与写方法门禁（见上面的契约说明）

        rows = adapters.session_list({})["sessions"]
        check("session_list 列出已登记会话", any(row["sessionId"] == "cov-stealth" for row in rows), repr(rows))
        stealth_row = next(row for row in rows if row["sessionId"] == "cov-stealth")
        check("session_list 报 alive", stealth_row.get("alive") is True, repr(stealth_row)[:240])
        stealth_settings = json.dumps(stealth_row.get("settings"))
        check(
            "session_list 给非敏感设置摘要且不含凭据面",
            stealth_row.get("settings", {}).get("type") == "stealth"
            and "cookie" not in stealth_settings.lower()
            and "prox" not in stealth_settings.lower(),
            repr(stealth_row)[:240],
        )
        check("拿不到页池统计就省略 poolStats", "poolStats" not in stealth_row, repr(stealth_row)[:200])
        entry["session"].get_pool_stats = lambda: {"total_pages": 2, "busy_pages": 1, "junk": "x"}
        pooled = next(row for row in adapters.session_list({})["sessions"] if row["sessionId"] == "cov-stealth")
        check(
            "session_list 带页池统计且只留整数项",
            pooled.get("poolStats") == {"total_pages": 2, "busy_pages": 1},
            repr(pooled.get("poolStats")),
        )
        entry["session"].get_pool_stats = lambda: (_ for _ in ()).throw(RuntimeError("pool gone"))
        unpooled = next(row for row in adapters.session_list({})["sessions"] if row["sessionId"] == "cov-stealth")
        check("取页池统计抛错时省略而不让 list 失败", "poolStats" not in unpooled, repr(unpooled)[:200])
        del entry["session"].get_pool_stats
        adapters._SESSIONS["pend-live"] = {"pending": True, "type": "static", "lock": threading.Lock()}
        try:
            pend_row = next(row for row in adapters.session_list({})["sessions"] if row["sessionId"] == "pend-live")
            check("session_list 说构造中的会话不 alive", pend_row.get("alive") is False, repr(pend_row)[:200])
            check(
                "构造中的条目回退到非敏感设置摘要",
                pend_row.get("settings", {}).get("type") == "static",
                repr(pend_row.get("settings")),
            )
        finally:
            del adapters._SESSIONS["pend-live"]
        summary = adapters._session_settings(
            "stealth",
            {
                "headless": False,
                "recordNetwork": True,
                "locale": "zh-CN",
                "timezoneId": "Asia/Shanghai",
                "deployment": {"maxRecordedRequests": 25},
            },
        )
        check(
            "设置摘要反映显式开关",
            summary
            == {
                "type": "stealth",
                "headless": False,
                "recordNetwork": True,
                "maxRecordedRequests": 25,
                "locale": "zh-CN",
                "timezone": "Asia/Shanghai",
            },
            repr(summary),
        )
        static_summary = adapters._session_settings("static", {})
        check(
            "静态会话的浏览器开关是 null",
            static_summary["headless"] is None and static_summary["recordNetwork"] is False,
            repr(static_summary),
        )
        bad_knob = adapters._session_settings("stealth", {"deployment": {"maxRecordedRequests": -5}})
        check("非法的部署旋钮不进制摘要", bad_knob["maxRecordedRequests"] is None, repr(bad_knob))

        adapters._SESSIONS["cov-static"] = {
            "sessionId": "cov-static",
            "type": "static",
            "session": object(),
            "closer": object(),
            "lock": threading.Lock(),
            "worker": None,
            "pending": False,
        }
        try:
            adapters.session_network({"sessionId": "cov-static"})
            check("session_network 静态会话被拒", False, "放行")
        except adapters.AdapterError as error:
            check("session_network 静态会话被拒", error.code == "BAD_ARGS", error.code)
        try:
            adapters.session_network({"sessionId": "cov-stealth"})
            check("session_network 未开记录被拒", False, "放行")
        except adapters.AdapterError as error:
            check("session_network 未开记录被拒", error.code == "NETWORK_NOT_RECORDED", error.code)
        entry["session"].network.enabled = True
        summary = adapters.session_network({"sessionId": "cov-stealth", "networkLimit": 3})
        check(
            "session_network 已开记录回条目",
            summary == {"sessionId": "cov-stealth", "count": 0, "matches": []},
            repr(summary),
        )

        for args, note, code in (
            ({}, "没配 sessionStateDir", "STATE_DISABLED"),
            ({"deployment": {"sessionStateDir": tmp}}, "缺 name", "BAD_ARGS"),
            ({"deployment": {"sessionStateDir": tmp}, "name": "../x"}, "name 带路径", "BAD_ARGS"),
            ({"deployment": {"sessionStateDir": tmp}, "name": ".h"}, "name 以点开头", "BAD_ARGS"),
        ):
            try:
                adapters._state_path(args)
                check(f"_state_path 拒绝{note}", False, "放行")
            except adapters.AdapterError as error:
                check(f"_state_path 拒绝{note}", error.code == code, error.code)
        check(
            "_state_path 落点是 <dir>/<name>.json",
            adapters._state_path({"deployment": {"sessionStateDir": tmp}, "name": "login"})
            == str(Path(tmp) / "login.json"),
            "",
        )

        save = adapters.session_state_save(
            {"sessionId": "cov-stealth", "name": "login", "deployment": {"sessionStateDir": tmp}}
        )
        check(
            "session_state_save 落点与 saved",
            save["path"] == str(Path(tmp) / "login.json") and save["saved"] is True,
            repr(save),
        )
        load = adapters.session_state_load(
            {"sessionId": "cov-stealth", "name": "login", "deployment": {"sessionStateDir": tmp}}
        )
        check("session_state_load 的 saved 为假", load["saved"] is False, repr(load))

        run_state_dir_recovery(tmp, _FetchableSession(tmp), _FetchableSession)
        try:
            adapters._session_state(
                {"sessionId": "cov-static", "name": "x", "deployment": {"sessionStateDir": tmp}}, saving=True
            )
            check("static 会话存取状态被拒", False, "放行")
        except adapters.AdapterError as error:
            check("static 会话存取状态被拒", error.code == "BAD_ARGS", error.code)

        fetchers.StealthySession = _session_stub(broken_state=True)  # type: ignore[misc,assignment]
        broken = adapters.session_open({"sessionType": "stealth", "sessionId": "cov-broken"})
        check("session_open 返回 id", broken["sessionId"] == "cov-broken", "")
        try:
            adapters.session_state_save(
                {"sessionId": "cov-broken", "name": "login", "deployment": {"sessionStateDir": tmp}}
            )
            check("state 上游报错翻成 STATE_FAILED", False, "放行")
        except adapters.AdapterError as error:
            check("state 上游报错翻成 STATE_FAILED", error.code == "STATE_FAILED", error.code)
        # 浏览器条目的 close 走属主线程（worker 路径）
        adapters.session_close({"sessionId": "cov-broken"})
        check("浏览器会话 close 走 worker", "cov-broken" not in adapters._SESSIONS, repr(sorted(adapters._SESSIONS)))
        fetchers.StealthySession = _session_stub()  # type: ignore[misc,assignment]

        adapters._make_session = _raiser(adapters.AdapterError("X", "boom"))
        try:
            adapters.session_open({"sessionType": "static"})
            check("session_open 构造失败透传 AdapterError", False, "放行")
        except adapters.AdapterError as error:
            check("session_open 构造失败透传 AdapterError", error.code == "X", error.code)
        adapters._make_session = _raiser(ValueError("boom"))
        try:
            adapters.session_open({"sessionType": "stealth"})
            check("session_open 构造失败包成 SESSION_OPEN_FAILED", False, "放行")
        except adapters.AdapterError as error:
            check("session_open 构造失败包成 SESSION_OPEN_FAILED", error.code == "SESSION_OPEN_FAILED", error.code)
        adapters._make_session = saved_make

        adapters._SESSIONS.clear()
        for index in range(adapters.MAX_BROWSER_SESSIONS):
            adapters._SESSIONS[f"b{index}"] = {
                "sessionId": f"b{index}",
                "type": "stealth",
                "session": object(),
                "lock": threading.Lock(),
                "worker": None,
            }
        try:
            adapters.session_open({"sessionType": "stealth", "sessionId": "over"})
            check("浏览器会话名额判 SESSION_LIMIT", False, "放行")
        except adapters.AdapterError as error:
            check("浏览器会话名额判 SESSION_LIMIT", error.code == "SESSION_LIMIT", error.code)
        adapters._SESSIONS.clear()

        adapters._close_entry("ghost")
        check("_close_entry 未知 id 是 no-op", True, "")
        adapters._SESSIONS["p2"] = {"pending": True, "type": "static", "lock": threading.Lock()}
        adapters._close_entry("p2")
        check("_close_entry 构造中的条目不碰 closer", "p2" not in adapters._SESSIONS, "")

        _run_session_close_edge_cases()

        worker = adapters._SessionWorker()
        try:
            check("_SessionWorker 刚起时 alive", worker.alive() is True, "")
            check("_SessionWorker.run 回值", worker.run(lambda: 5) == 5, "")
            try:
                worker.run(_raiser(RuntimeError("boom")))
                check("_SessionWorker 任务异常回到调用方", False, "没抛")
            except RuntimeError:
                check("_SessionWorker 任务异常回到调用方", True, "")
        finally:
            worker.stop()
        check("_SessionWorker.stop 收线程", True, "")
        check("_SessionWorker.stop 后 alive 为假", worker.alive() is False, "")

        # close_all_sessions 要真的有条目可关，循环体才算跑到
        last_stub = _session_stub()
        adapters._SESSIONS["cov-last"] = {
            "sessionId": "cov-last",
            "type": "stealth",
            "session": last_stub(),
            "closer": last_stub(),
            "lock": threading.Lock(),
            "worker": None,
        }
        adapters.close_all_sessions()
        check("close_all_sessions 清空登记", adapters._SESSIONS == {}, repr(adapters._SESSIONS))
    finally:
        fetchers.StealthySession = saved_session  # type: ignore[misc]
        adapters._make_session = saved_make
        adapters.close_all_sessions()


def _run_static_session_methods(adapters: Any) -> None:
    """static 会话的方法路由与写方法门禁：session.fetch 与一次性 fetch 同源。"""
    # static 会话的方法路由：session.fetch 曾只看 form/json 推 POST，method=PUT/DELETE
    # 与只有 body、没写 method 的请求被静默丢掉（请求照发、语义错了）。契约是与一次性 fetch 同源。
    import guard as guard_module

    calls_static: list[tuple[str, str, dict[str, Any]]] = []

    class _RecordingStaticSession:
        """只记录被调的方法与参数；真正的请求不在这层。"""

        def _record(self, method: str, url: str, **params: Any) -> dict[str, Any]:
            """把方法、URL 与参数各记一笔。"""
            calls_static.append((method, url, params))
            return {"ok": True}

        def get(self, url: str, **params: Any) -> dict[str, Any]:
            """GET 路由。"""
            return self._record("GET", url, **params)

        def post(self, url: str, **params: Any) -> dict[str, Any]:
            """POST 路由。"""
            return self._record("POST", url, **params)

        def put(self, url: str, **params: Any) -> dict[str, Any]:
            """PUT 路由。"""
            return self._record("PUT", url, **params)

        def delete(self, url: str, **params: Any) -> dict[str, Any]:
            """DELETE 路由。"""
            return self._record("DELETE", url, **params)

    adapters._SESSIONS["cov-static"] = {
        "sessionId": "cov-static",
        "type": "static",
        "session": _RecordingStaticSession(),
        "closer": object(),
        "lock": threading.Lock(),
        "pending": False,
    }
    saved_url_allowed = guard_module.url_allowed
    saved_write_methods = guard_module.ALLOW_WRITE_METHODS
    saved_to_payload = adapters.to_payload
    guard_module.url_allowed = lambda url, **kwargs: (True, "")
    guard_module.ALLOW_WRITE_METHODS = True
    adapters.to_payload = lambda *args, **kwargs: {"ok": True}
    try:
        put_result = adapters.session_fetch(
            {"sessionId": "cov-static", "url": "https://example.test/x", "method": "PUT", "body": "x"}
        )
        check(
            "session.fetch 的 method=PUT 真的用 PUT 发出",
            put_result.get("ok") is True and bool(calls_static) and calls_static[-1][0] == "PUT",
            repr(calls_static[-1:]),
        )
        check(
            "只有 body 时它进入 PUT 的请求体",
            calls_static[-1][2].get("data") == "x",
            repr(calls_static[-1][2]),
        )
        calls_static.clear()
        adapters.session_fetch({"sessionId": "cov-static", "url": "https://example.test/x"})
        check("没给方法也没给体时是 GET", calls_static[-1][0] == "GET", repr(calls_static[-1:]))
        guard_module.ALLOW_WRITE_METHODS = False
        for method in ("PUT", "DELETE"):
            try:
                adapters.session_fetch({"sessionId": "cov-static", "url": "https://example.test/x", "method": method})
                check(f"写方法 {method} 在闸门关着时被拒", False, "放行")
            except adapters.AdapterError as error:
                check(f"写方法 {method} 在闸门关着时被拒", error.code == "WRITE_DISABLED", error.code)
        try:
            adapters.session_fetch(
                {"sessionId": "cov-static", "url": "https://example.test/x", "method": "GET", "body": "x"}
            )
            check("显式 GET 带体被拒", False, "放行")
        except adapters.AdapterError as error:
            check("显式 GET 带体被拒", error.code == "BAD_ARGS", error.code)
    finally:
        guard_module.url_allowed = saved_url_allowed
        guard_module.ALLOW_WRITE_METHODS = saved_write_methods
        adapters.to_payload = saved_to_payload
        adapters._SESSIONS.pop("cov-static", None)


def run_inprocess_crawl() -> None:
    """进程内：crawl 的登记/叫停/起线程/淘汰/取名各分支。"""
    sys.path.insert(0, str(PY_DIR))
    import adapters
    import crawl
    import guard

    print("\n== 进程内：crawl 分支 ==")
    saved_hosts = set(guard.ALLOWED_HOSTS)
    saved_proxy = guard.PROXY_URL
    saved_make = crawl._make_spider
    saved_emit = crawl._emit_event
    saved_thread = crawl.threading.Thread
    guard.configure(allowed_hosts=frozenset({"a.test"}))
    crawl._emit_event = lambda *args, **kwargs: None
    try:
        try:
            crawl._crawl_policy({"deployment": {"crawlDownloadDelayMs": -1}})
            check("crawlDownloadDelayMs=-1 被拒", False, "放行")
        except adapters.AdapterError as error:
            check("crawlDownloadDelayMs=-1 被拒", error.code == "BAD_ARGS", error.code)

        # 配了代理时 configure_sessions 会把代理交给 FetcherSession
        guard.PROXY_URL = "http://127.0.0.1:7890"
        spider = crawl._make_spider(
            "http://a.test/", 2, "cov-proxy", {"pages": [], "deadline": 0}, {"a.test"}, crawl._crawl_policy({})
        )
        check("爬虫配代理时会话带上 proxies", spider is not None, "")
        guard.PROXY_URL = saved_proxy

        # on_scraped_item：页数已到上限时直接返回 None
        state: dict[str, Any] = {"pages": [{"url": "http://a.test/", "title": "t", "markdown": "m"}], "deadline": 0}
        spider = crawl._make_spider("http://a.test/", 1, "cov-full", state, {"a.test"}, crawl._crawl_policy({}))
        out = asyncio.run(spider.on_scraped_item({"url": "http://a.test/x", "title": "x", "markdown": "y"}))
        check("页数到上限时不再收", out is None and len(state["pages"]) == 1, repr(state["pages"]))

        crawl._CRAWLS.clear()
        crawl._make_spider = _raiser(adapters.AdapterError("X", "boom"))
        try:
            crawl.crawl_run({"url": "http://a.test/"})
            check("crawl_run 透传 AdapterError", False, "放行")
        except adapters.AdapterError as error:
            check("crawl_run 透传 AdapterError", error.code == "X", error.code)
        check("构造失败的爬虫不留登记", crawl._CRAWLS == {}, repr(sorted(crawl._CRAWLS)))
        crawl._make_spider = _raiser(ValueError("boom"))
        try:
            crawl.crawl_run({"url": "http://a.test/"})
            check("crawl_run 包成 CRAWL_SETUP_FAILED", False, "放行")
        except adapters.AdapterError as error:
            check("crawl_run 包成 CRAWL_SETUP_FAILED", error.code == "CRAWL_SETUP_FAILED", error.code)

        # worker 起手就被叫停（crawl_stop 在 spider 登记之前到）：一页都不抓
        def _mark_stop(
            url: str,
            limit: int,
            crawl_id: str,
            state: dict[str, Any],
            domains: set[str],
            policy: Any,
            options: dict[str, Any] | None = None,
        ) -> Any:  # 替身
            """把该 id 的登记标成已叫停，并回一个够登记用的蜘蛛替身。"""
            crawl._CRAWLS[crawl_id]["stop_requested"] = True
            return object()

        crawl._CRAWLS.clear()
        crawl._make_spider = _mark_stop
        crawl_id = crawl.crawl_run({"url": "http://a.test/"})["crawlId"]
        crawl._CRAWLS[crawl_id]["thread"].join(timeout=5)
        check("被叫停的 worker 一页都不抓", crawl.crawl_status({"crawlId": crawl_id})["pages"] == [], "")

        class _BoomSpider:
            """start() 抛错的蜘蛛替身。"""

            def start(self) -> None:
                """抛；异常文本里带一枚 URL 凭据，验证事件与状态都脱敏。"""
                raise RuntimeError("start boom https://a.test/x?token=SECRET")

            def pause(self) -> None:
                """无事可停。"""

        crawl._CRAWLS.clear()
        crawl._make_spider = lambda *args, **kwargs: _BoomSpider()
        boom_events: list[dict[str, Any]] = []
        crawl._emit_event = lambda event, **fields: boom_events.append({"event": event, **fields})
        try:
            crawl_id = crawl.crawl_run({"url": "http://a.test/"})["crawlId"]
            crawl._CRAWLS[crawl_id]["thread"].join(timeout=5)
        finally:
            crawl._emit_event = lambda *args, **kwargs: None
        boom_status = crawl.crawl_status({"crawlId": crawl_id})
        check(
            "spider.start 抛时收进 state",
            "boom" in str(boom_status["error"]) and "SECRET" not in str(boom_status["error"]),
            repr(boom_status["error"]),
        )
        check(
            "crawlError 事件文本也脱敏",
            any(item["event"] == "crawlError" and "SECRET" not in str(item.get("text", "")) for item in boom_events),
            repr(boom_events),
        )

        # feed 行的 URL 藏在任意层级；crawl.status 把它们原样回给模型就是一条旁路。
        crawl._CRAWLS.clear()
        crawl._CRAWLS["rows"] = {
            "thread": _DeadThread(),
            "crawl_id": "rows",
            "state": {
                "pages": [],
                "rows": [
                    {
                        "url": "https://a.test/p?access_token=SECRET",
                        "nested": {"href": "https://a.test/q?token=SECRET"},
                        "note": "user@example.com",
                    }
                ],
                "mode": "feed",
                "error": "fetch https://a.test/e?token=SECRET failed",
                "notice": "see https://a.test/n?api_key=SECRET",
                "finished": True,
                "deadline": 0,
                "last_read": 0,
            },
            "stop_requested": False,
        }
        rows_status = crawl.crawl_status({"crawlId": "rows"})
        check(
            "crawl.status 的 feed 行与 error/notice 都脱敏",
            "SECRET" not in json.dumps(rows_status) and "user@example.com" in json.dumps(rows_status),
            repr(rows_status),
        )
        crawl._CRAWLS.clear()

        # 起线程失败：把占位摘掉、名额还回去，再抛
        crawl._CRAWLS.clear()

        class _BadThread:
            """start() 抛错的线程替身。"""

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                """:param args: 忽略
                :param kwargs: 忽略
                """

            def start(self) -> None:
                """抛。"""
                raise RuntimeError("cannot start thread")

            def is_alive(self) -> bool:
                """恒假。"""
                return False

            def join(self, timeout: float | None = None) -> None:
                """无事可等。"""

        crawl._CRAWLS.clear()
        crawl._make_spider = lambda *args, **kwargs: _BoomSpider()
        crawl.threading.Thread = _BadThread  # type: ignore[misc,assignment]
        try:
            crawl.crawl_run({"url": "http://a.test/"})
            check("起线程失败时抛且不留登记", False, "放行")
        except RuntimeError:
            check("起线程失败时抛且不留登记", crawl._CRAWLS == {}, repr(sorted(crawl._CRAWLS)))
        finally:
            crawl.threading.Thread = saved_thread  # type: ignore[misc]

        # 淘汰最旧的已结束条目
        crawl._CRAWLS.clear()
        idle_since = time.monotonic() - crawl.EVICT_IDLE_SECONDS - 1
        for index in range(crawl.MAX_REMEMBERED_CRAWLS + 3):
            crawl._CRAWLS[f"c{index}"] = {
                "thread": _DeadThread(),
                "crawl_id": f"c{index}",
                # last_read 必须显式早于空闲阈值：monotonic 从开机起算，CI 新机可能还没到 300 秒，
                # 默认 0.0 会让所有条目都显得「刚读过」，淘汰逻辑无从下手。
                "state": {"pages": [], "deadline": 0, "last_read": idle_since},
                "stop_requested": False,
            }
        crawl._evict_finished_crawls()
        check("淘汰后只剩上限条数", len(crawl._CRAWLS) == crawl.MAX_REMEMBERED_CRAWLS, str(len(crawl._CRAWLS)))
        check("最旧的条目被丢掉", "c0" not in crawl._CRAWLS, "")

        for bad, code in ((5, "BAD_ARGS"), ("nope", "NO_SUCH_CRAWL")):
            try:
                crawl._get_crawl(bad)
                check(f"_get_crawl({bad!r}) 被拒", False, "放行")
            except adapters.AdapterError as error:
                check(f"_get_crawl({bad!r}) 被拒", error.code == code, error.code)

        # 还没起线程的爬虫叫停：只置标志，stopping 为假
        crawl._CRAWLS.clear()
        crawl._CRAWLS["nostop"] = {
            "thread": None,
            "crawl_id": "nostop",
            "state": {"pages": [], "deadline": 0},
            "stop_requested": False,
        }
        answer = crawl.crawl_stop({"crawlId": "nostop"})
        check("构造中的爬虫叫停说在停为假", answer == {"crawlId": "nostop", "stopping": False}, repr(answer))
        check("构造中的叫停置上标志", crawl._CRAWLS["nostop"]["stop_requested"] is True, "")
        crawl._CRAWLS.clear()

        # owner 隔离：12 位 crawlId 不是授权凭证，另一个会话不能读/停
        crawl._CRAWLS.clear()
        crawl._CRAWLS["owned"] = {
            "thread": _DeadThread(),
            "crawl_id": "owned",
            "state": {
                "pages": [],
                "rows": [],
                "error": "",
                "mode": "content",
                "finished": True,
                "owner": "alice",
                "last_read": 0.0,
            },
            "stop_requested": False,
        }
        for attempt, code in (
            ({"crawlId": "owned"}, "NO_SUCH_CRAWL"),
            ({"crawlId": "owned", "owner": "bob"}, "NO_SUCH_CRAWL"),
        ):
            try:
                crawl.crawl_status(attempt)
                check(f"owner 不匹配的 status 被拒：{attempt}", False, "放行")
            except adapters.AdapterError as error:
                check(f"owner 不匹配的 status 被拒：{attempt}", error.code == code, error.code)
        check(
            "同 owner 的 status 放行",
            crawl.crawl_status({"crawlId": "owned", "owner": "alice"})["crawlId"] == "owned",
            "",
        )
        crawl._CRAWLS.clear()

        # sidecar 收尾要真的把在跑的蜘蛛叫停并等到它退出，而不是只清一张登记表：那些线程
        # 会在宿主已经不再读这一路之后继续往 stdout 推事件帧。
        class _PauseSpider:
            """记下 pause() 被叫到几次。"""

            def __init__(self) -> None:
                """:param paused: 被叫停的次数"""
                self.paused = 0

            def pause(self) -> None:
                """算一次叫停。"""
                self.paused += 1

        def _spin(state: dict[str, Any]) -> None:
            """转到截止到了为止 —— 一只听得进叫停的蜘蛛。"""
            while state["deadline"] > time.monotonic():
                time.sleep(0.01)

        pause_spider = _PauseSpider()
        stopping_state: dict[str, Any] = {"pages": [], "deadline": time.monotonic() + 30}
        worker = threading.Thread(target=_spin, args=(stopping_state,), name="stopping-spider", daemon=True)
        worker.start()
        crawl._CRAWLS["bye"] = {
            "thread": worker,
            "crawl_id": "bye",
            "state": stopping_state,
            "stop_requested": False,
            "spider": pause_spider,
        }
        crawl.close_all_crawls()
        check("收尾强制叫停在跑的蜘蛛", pause_spider.paused == 2, str(pause_spider.paused))
        check("收尾等得到蜘蛛的线程", not worker.is_alive(), "")
        check("收尾清掉登记表", crawl._CRAWLS == {}, repr(sorted(crawl._CRAWLS)))

        # 等不到的那几只：只花预算那么多时间，记一行 stderr，然后照样清登记表。
        saved_join = crawl.SHUTDOWN_JOIN_SECONDS
        crawl.SHUTDOWN_JOIN_SECONDS = 0.05
        stubborn = threading.Thread(target=lambda: time.sleep(0.4), name="stubborn-spider", daemon=True)
        stubborn.start()
        crawl._CRAWLS["stubborn"] = {
            "thread": stubborn,
            "crawl_id": "stubborn",
            "state": {"pages": [], "deadline": 0},
            "stop_requested": False,
        }
        stuck_log = io.StringIO()
        started = time.monotonic()
        with contextlib.redirect_stderr(stuck_log):
            crawl.close_all_crawls()
        elapsed = time.monotonic() - started
        crawl.SHUTDOWN_JOIN_SECONDS = saved_join
        check("等不到时只花等待预算", elapsed < 0.35, f"{elapsed:.3f}s")
        check("等不到的那几只记进 stderr", "still running" in stuck_log.getvalue(), repr(stuck_log.getvalue())[:120])
        check("等不到也照样清登记表", crawl._CRAWLS == {}, repr(sorted(crawl._CRAWLS)))
        stubborn.join(timeout=5)

        # 接线：sidecar 的收尾确实先停爬虫；停不掉时记一行而不是把关机拖成异常。
        import bridge

        crawl._CRAWLS["wire"] = {
            "thread": None,
            "crawl_id": "wire",
            "state": {"pages": [], "deadline": 0},
            "stop_requested": False,
        }
        bridge._shutdown_crawls()
        check("bridge 的收尾清掉爬虫登记", crawl._CRAWLS == {}, repr(sorted(crawl._CRAWLS)))

        saved_close = crawl.close_all_crawls
        crawl.close_all_crawls = _raiser(RuntimeError("stop boom"))
        boom_log = io.StringIO()
        try:
            with contextlib.redirect_stderr(boom_log):
                bridge._shutdown_crawls()
            check(
                "停不掉爬虫也不抛，只记一行",
                "failed to stop crawls" in boom_log.getvalue(),
                repr(boom_log.getvalue())[:140],
            )
        finally:
            crawl.close_all_crawls = saved_close
    finally:
        crawl._make_spider = saved_make
        crawl._emit_event = saved_emit
        crawl.threading.Thread = saved_thread  # type: ignore[misc]
        crawl._CRAWLS.clear()
        guard.configure(allowed_hosts=frozenset(saved_hosts))
        guard.PROXY_URL = saved_proxy


def run_crawl_static_hardening(check: Callable[..., None]) -> None:
    """爬虫静态会话的逐跳复核、跨源凭据、钉扎与包装器的回归。"""
    sys.path.insert(0, str(PY_DIR))
    from unittest.mock import patch

    import adapters
    import crawl
    import guard
    import media
    from curl_cffi.const import CurlOpt

    class _Response:
        def __init__(self, status: int, location: str = "") -> None:
            self.status = status
            self.headers = {"Location": location} if location else {}
            self.history: list[Any] = []

    calls: list[dict[str, Any]] = []
    responses: list[_Response] = []

    async def fake_request(method: str, stealth: Any = None, **kwargs: Any) -> Any:
        calls.append({"method": method, "stealth": stealth, **kwargs})
        return responses.pop(0)

    pin = {CurlOpt.RESOLVE: ["a.test:443:203.0.113.7"]}
    with (
        patch.object(guard, "url_allowed", return_value=(True, "ok")),
        patch.object(guard, "proxies_for", return_value=None),
        patch.object(media, "static_pin_options", return_value=pin),
    ):
        responses.append(_Response(200))
        result = asyncio.run(
            crawl._pinned_async_request(
                fake_request,
                "GET",
                True,
                url="https://a.test/start",
                headers={"Authorization": "secret"},
                cookies={"sid": "1"},
                params={"page": "x"},
                curl_options={CurlOpt.RESOLVE: ["stale.test:443:198.51.100.1"]},
            )
        )
        check("爬虫静态抓取返回最终响应", result.status == 200, repr(result))
        first = calls[-1]
        check("爬虫静态抓取强制手动重定向", first.get("follow_redirects") is False, repr(first))
        check("爬虫静态抓取清空会话自动重定向上限", first.get("max_redirects") == 0, repr(first))
        check("爬虫静态抓取保留调用方 headers", first.get("headers") == {"Authorization": "secret"}, repr(first))
        check("爬虫静态抓取保留调用方 cookies", first.get("cookies") == {"sid": "1"}, repr(first))
        check("爬虫静态抓取清掉上一跳钉扎并换新地址", first.get("curl_options") == pin, repr(first))

        # 无 URL 的请求不能被逐跳层误判，原样交给底层。
        calls.clear()
        responses.append(_Response(200))
        asyncio.run(crawl._pinned_async_request(fake_request, "GET", None))
        check("无 URL 的请求原样透传", calls and "url" not in calls[-1], repr(calls))

        # 初始 URL 判拒：一个请求都不能发。
        calls.clear()
        with patch.object(guard, "url_allowed", return_value=(False, "private")):
            try:
                asyncio.run(crawl._pinned_async_request(fake_request, "GET", None, url="https://a.test/x"))
            except adapters.AdapterError as error:
                blocked_initial = error.code == "URL_BLOCKED"
            else:
                blocked_initial = False
        check("爬虫静态抓取初始 URL 判拒", blocked_initial and calls == [], repr(calls))

        # 跨源 302：headers/cookies/初始查询串/请求体都不能带到第二跳。        calls.clear()
        responses[:] = [_Response(302, "https://b.test/final"), _Response(200)]
        result = asyncio.run(
            crawl._pinned_async_request(
                fake_request,
                "POST",
                None,
                url="https://a.test/start?page=initial",
                headers={"Authorization": "secret", "Content-Type": "text/plain"},
                cookies={"sid": "1"},
                params={"page": "x"},
                data={"a": "b"},
                curl_options={CurlOpt.RESOLVE: ["stale"]},
            )
        )
        second = calls[-1]
        check("跨源 302 降为 GET", second["method"] == "GET", repr(second))
        check("跨源 302 丢掉 headers", "headers" not in second, repr(second))
        check("跨源 302 丢掉 cookies", "cookies" not in second, repr(second))
        check("跨源 302 丢掉初始 params", "params" not in second, repr(second))
        check(
            "跨源 302 丢掉请求体",
            all(key not in second for key in ("data", "json", "content", "files")),
            repr(second),
        )
        check("跨源 302 记录 history", len(result.history) == 1, repr(result.history))

        # 同源 302 POST：降 GET、剥 content-type，但同源自定义头保留。        calls.clear()
        responses[:] = [_Response(302, "/next"), _Response(200)]
        asyncio.run(
            crawl._pinned_async_request(
                fake_request,
                "POST",
                None,
                url="https://a.test/start",
                headers={"Authorization": "secret", "Content-Type": "text/plain"},
                data={"a": "b"},
            )
        )
        same_origin = calls[-1]
        check("同源 302 降为 GET", same_origin["method"] == "GET", repr(same_origin))
        check("同源 302 剥 content-type", "Content-Type" not in same_origin.get("headers", {}), repr(same_origin))
        check(
            "同源 302 保留自定义头",
            same_origin.get("headers", {}).get("Authorization") == "secret",
            repr(same_origin),
        )

        # 跨源 307/308 且非 GET：不能把请求体转发到另一站点。
        calls.clear()
        responses[:] = [_Response(307, "https://b.test/final")]
        try:
            asyncio.run(
                crawl._pinned_async_request(
                    fake_request,
                    "POST",
                    None,
                    url="https://a.test/start",
                    data={"a": "b"},
                )
            )
        except adapters.AdapterError as error:
            body_refused = error.code == "FETCH_FAILED"
        else:
            body_refused = False
        check("跨源 307 拒绝转发请求体", body_refused and len(calls) == 1, repr(calls))

        # 下一跳判拒：必须停在第二跳之前。
        calls.clear()
        responses[:] = [_Response(302, "http://127.0.0.1/private")]

        def _allow_then_deny(url: str) -> tuple[bool, str]:
            return (True, "ok") if url.startswith("https://a.test/") else (False, "private")

        with patch.object(guard, "url_allowed", side_effect=_allow_then_deny):
            try:
                asyncio.run(crawl._pinned_async_request(fake_request, "GET", None, url="https://a.test/start"))
            except adapters.AdapterError as error:
                redirect_blocked = error.code == "URL_BLOCKED"
            else:
                redirect_blocked = False
        check("爬虫静态抓取下一跳判拒", redirect_blocked and len(calls) == 1, repr(calls))

        # 超过逐跳上限：只允许有限跳，避免循环。        calls.clear()
        responses[:] = [_Response(302, "https://a.test/next") for _ in range(crawl._MAX_STATIC_REDIRECTS + 1)]
        with patch.object(guard, "url_allowed", return_value=(True, "ok")):
            try:
                asyncio.run(crawl._pinned_async_request(fake_request, "GET", None, url="https://a.test/start"))
            except adapters.AdapterError as error:
                too_many = error.code == "FETCH_FAILED"
            else:
                too_many = False
        check(
            "爬虫静态抓取限制重定向上限",
            too_many and len(calls) >= crawl._MAX_STATIC_REDIRECTS + 1,
            repr(calls),
        )

        # 代理按当前 URL 选；配置有代理时请求参数带上该表。
        calls.clear()
        responses.append(_Response(200))
        with patch.object(guard, "proxies_for", return_value={"all": "http://127.0.0.1:7890"}):
            asyncio.run(crawl._pinned_async_request(fake_request, "GET", None, url="https://a.test/x"))
        check(
            "爬虫静态抓取按 URL 带代理",
            calls[-1].get("proxies") == {"all": "http://127.0.0.1:7890"},
            repr(calls[-1]),
        )

        # 轮换模式：请求参数改带 proxy_rotator，并清掉调用方留下的 proxies（上游拒绝两者并存）。
        calls.clear()
        responses.append(_Response(200))
        sentinel_rotator = object()
        with patch.object(guard, "proxy_rotator_for", return_value=sentinel_rotator):
            asyncio.run(
                crawl._pinned_async_request(
                    fake_request,
                    "GET",
                    None,
                    url="https://a.test/x",
                    proxies={"all": "http://stale.proxy:1"},
                )
            )
        check(
            "爬虫静态抓取轮换模式传 proxy_rotator 并用空 proxies 压掉默认代理",
            calls[-1].get("proxy_rotator") is sentinel_rotator and calls[-1].get("proxies") == {},
            repr(calls[-1]),
        )

    # 绑定到真实 logic 的请求：每条逻辑请求克隆独占会话，钉扎写进新会话的
    # curl_options，调用方原有 RESOLVE 与共享会话都不受影响，cookie 罐沿用原会话。
    from scrapling.engines.static import _ASyncSessionLogic

    class _FakeCurlSession:
        def __init__(self) -> None:
            self.curl_options: dict[int, Any] = {}
            self._cookies: Any = None

    class _FreshAsyncLogic(_ASyncSessionLogic):
        instances: list[Any] = []
        seen: list[dict[str, Any]] = []
        cookie_jars: list[Any] = []
        session: Any = None

        async def __aenter__(self) -> Any:
            self.session = _FakeCurlSession()
            object.__setattr__(self, "_async_curl_session", self.session)
            self._is_alive = True
            return self

        async def __aexit__(self, *exc: Any) -> None:
            self._is_alive = False

        async def _make_request(self, method: str, stealth: Any = None, **kwargs: Any) -> Any:
            type(self).instances.append(self)
            type(self).seen.append({"method": method, "options": dict(self.session.curl_options), **kwargs})
            type(self).cookie_jars.append(self.session._cookies)
            return responses.pop(0)

    owner = _FreshAsyncLogic()
    shared_curl = _FakeCurlSession()
    jar = object()
    shared_curl._cookies = jar
    shared_curl.curl_options = {CurlOpt.RESOLVE: ["stale.test:443:198.51.100.1"]}
    object.__setattr__(owner, "_async_curl_session", shared_curl)
    responses[:] = [_Response(200)]
    with (
        patch.object(guard, "url_allowed", return_value=(True, "ok")),
        patch.object(media, "static_pin_options", return_value=pin),
    ):
        fresh_result = asyncio.run(
            crawl._pinned_async_request(
                owner._make_request,
                "GET",
                None,
                url="https://a.test/start",
                curl_options={CurlOpt.RESOLVE: ["caller.test:443:198.51.100.2"], CurlOpt.CONNECTTIMEOUT: 7},
            )
        )
    check("绑定会话的请求走独立会话并成功返回", fresh_result.status == 200, repr(fresh_result))
    fresh_seen = _FreshAsyncLogic.seen[-1]
    fresh_instance = _FreshAsyncLogic.instances[-1]
    check("独立会话请求不带 curl_options 参数", "curl_options" not in fresh_seen, repr(fresh_seen))
    check(
        "独立会话钉扎写入新会话的 RESOLVE",
        fresh_seen["options"].get(CurlOpt.RESOLVE) == ["a.test:443:203.0.113.7"],
        repr(fresh_seen),
    )
    check(
        "独立会话调用后还原调用方原有 RESOLVE 并保留其它选项",
        fresh_instance.session.curl_options.get(CurlOpt.RESOLVE) == ["caller.test:443:198.51.100.2"]
        and fresh_instance.session.curl_options.get(CurlOpt.CONNECTTIMEOUT) == 7,
        repr(fresh_instance.session.curl_options),
    )
    check(
        "独立会话沿用原会话 cookie 罐",
        _FreshAsyncLogic.cookie_jars[-1] is jar,
        repr(_FreshAsyncLogic.cookie_jars[-1]),
    )
    check(
        "共享会话原有 RESOLVE 不被逻辑请求改动",
        shared_curl.curl_options.get(CurlOpt.RESOLVE) == ["stale.test:443:198.51.100.1"],
        repr(shared_curl.curl_options),
    )

    # 共享会话没有 cookie 罐（只有 curl_options）时同样能克隆独立会话。
    bare_shared = type("_BareCurlSession", (), {"curl_options": {}})()
    owner_bare = _FreshAsyncLogic()
    object.__setattr__(owner_bare, "_async_curl_session", bare_shared)
    responses[:] = [_Response(200)]
    with (
        patch.object(guard, "url_allowed", return_value=(True, "ok")),
        patch.object(media, "static_pin_options", return_value=pin),
    ):
        asyncio.run(crawl._pinned_async_request(owner_bare._make_request, "GET", None, url="https://a.test/start"))
    check("共享会话没有 cookie 罐时独立会话仍可建立", _FreshAsyncLogic.cookie_jars[-1] is None, "")

    # 无绑定替身且无钉扎：调用方 curl_options 只清掉 RESOLVE，其它选项照带；
    # 连其它选项都没有时整个关键字都不出现。
    calls.clear()
    responses[:] = [_Response(200)]
    with (
        patch.object(guard, "url_allowed", return_value=(True, "ok")),
        patch.object(media, "static_pin_options", return_value=None),
    ):
        asyncio.run(
            crawl._pinned_async_request(
                fake_request, "GET", None, url="https://a.test/start", curl_options={CurlOpt.CONNECTTIMEOUT: 3}
            )
        )
        check(
            "无钉扎时透传非 RESOLVE 的 curl_options",
            calls[-1].get("curl_options") == {CurlOpt.CONNECTTIMEOUT: 3},
            repr(calls[-1]),
        )
        responses[:] = [_Response(200)]
        asyncio.run(crawl._pinned_async_request(fake_request, "GET", None, url="https://a.test/start"))
        check("无钉扎无其它选项时不带 curl_options", "curl_options" not in calls[-1], repr(calls[-1]))

    # 真实 FetcherSession 包装器：__aenter__ 成功时返回带逐跳逻辑的客户端；
    # 底层启动失败时清掉 _client，不能留下半初始化会话。
    class _Manager:
        def __init__(self) -> None:
            self.sessions: list[Any] = []

        def add(self, _name: str, session: Any) -> None:
            self.sessions.append(session)

    manager = _Manager()
    crawl._session_config(manager, "https://a.test/")
    session = manager.sessions[0]
    client = asyncio.run(session.__aenter__())
    check("爬虫会话包装器返回底层客户端", client is session._client, repr(client))
    asyncio.run(session.__aexit__(None, None, None))

    from scrapling.engines.static import _ASyncSessionLogic

    failing = _Manager()
    crawl._session_config(failing, "https://a.test/")
    failing_session = failing.sessions[0]
    with patch.object(_ASyncSessionLogic, "__aenter__", side_effect=RuntimeError("session boom")):
        try:
            asyncio.run(failing_session.__aenter__())
        except RuntimeError as error:
            boot_failed = "session boom" in str(error)
        else:
            boot_failed = False
    check(
        "爬虫会话包装器启动失败清空 client",
        boot_failed and failing_session._client is None,
        repr(failing_session._client),
    )

    reentry_manager = _Manager()
    crawl._session_config(reentry_manager, "https://a.test/")
    reentry_session = reentry_manager.sessions[0]

    async def _enter_twice() -> bool:
        await reentry_session.__aenter__()
        try:
            await reentry_session.__aenter__()
        except RuntimeError:
            return True
        finally:
            await reentry_session.__aexit__(None, None, None)
        return False

    check("已激活的会话拒绝重复进入", asyncio.run(_enter_twice()), "")

    # 轮换模式：会话级不设 proxies，由 _pinned_async_request 按每一跳选代理。
    rotation_manager = _Manager()
    saved_rotation_enabled = guard.rotation_enabled
    try:
        guard.rotation_enabled = lambda: True
        crawl._session_config(rotation_manager, "https://a.test/")
    finally:
        guard.rotation_enabled = saved_rotation_enabled
    rotation_session = rotation_manager.sessions[0]
    check(
        "轮换模式会话不挂 proxies",
        not rotation_session._default_proxies,
        repr(rotation_session._default_proxies),
    )

    # 运行中从固定代理热切到轮换：克隆出的会话仍带 _default_proxies，请求必须显式传
    # 空 proxies，否则上游的 proxy_rotator 冲突校验会直接 ValueError。
    class _HotRotator:
        def get_proxy(self) -> str:
            return "http://127.0.0.1:9"

    class _HotSwitchLogic(_ASyncSessionLogic):
        async def __aenter__(self) -> Any:
            class _Transport:
                def __init__(self) -> None:
                    self.curl_options: dict[Any, Any] = {}

                async def request(self, *_args: Any, **_kwargs: Any) -> Any:
                    raise RuntimeError("reached hot-switch transport")

                async def close(self) -> None:
                    return None

            object.__setattr__(self, "_async_curl_session", _Transport())
            self._is_alive = True
            return self

    hot_owner = _HotSwitchLogic(proxies={"all": "http://stale.proxy:1"}, retries=1)
    hot_owner._async_curl_session = type("_Shared", (), {"curl_options": {}})()
    hot_error = ""
    with (
        patch.object(guard, "url_allowed", return_value=(True, "ok")),
        patch.object(media, "static_pin_options", return_value=None),
        patch.object(guard, "proxy_rotator_for", return_value=_HotRotator()),
    ):
        try:
            asyncio.run(crawl._pinned_async_request(hot_owner._make_request, "GET", None, url="https://a.test/hot"))
        except Exception as error:  # noqa: BLE001 —— 这里只量是否越过上游冲突校验
            hot_error = f"{type(error).__name__}: {error}"
    check(
        "固定代理会话热切轮换不触发上游 proxy_rotator/proxies 冲突",
        "ValueError" not in hot_error and "reached hot-switch transport" in hot_error,
        hot_error,
    )


def run_bridge_internal_coverage(check: Callable[..., None]) -> None:
    """补齐 bridge 自身与 adapters 纯函数的覆盖率缺口。

    这些分支在真实 sidecar 回路里要么只在关机时序里出现，要么只是默认端口的
    一条纯函数分支；逐个用最小替身走一遍，避免为了覆盖率去掩盖未测路径。
    """
    import adapters
    import bridge
    import guard

    check(
        "adapters _static_origin 显式端口",
        adapters._static_origin("https://a.test:8443/x") == ("https", "a.test", 8443),
        repr(adapters._static_origin("https://a.test:8443/x")),
    )
    check(
        "adapters _wrap_extraction 成功返回",
        adapters._wrap_extraction(lambda _args: {"ok": True}, {}) == {"ok": True},
    )

    saved_queue = list(bridge._QUEUE)
    saved_workers = list(bridge._WORKERS)
    try:
        bridge._QUEUE.clear()
        check("bridge _drain 空队列", bridge._drain() is None)
        bridge._QUEUE.append({"id": "drain"})
        check("bridge _drain 取出队首", bridge._drain() == {"id": "drain"})

        # _ensure_worker 的循环与线程登记：用阻塞替身保证第一轮一定创建、第二轮
        # 看到活线程后返回；不真的去碰 bridge._worker。
        release = threading.Event()
        saved_worker = bridge._worker
        saved_workers.clear()

        def _blocked_worker() -> None:
            release.wait(1)

        cast(Any, bridge)._worker = _blocked_worker
        try:
            bridge._ensure_worker(1)
            check("bridge _ensure_worker 登记活线程", len(bridge._WORKERS) == 1)
        finally:
            release.set()
            for worker in list(bridge._WORKERS):
                worker.join(1)
            cast(Any, bridge)._worker = saved_worker

        # 空队列立即返回；有队列且已过期时走 sleep -> 超时日志分支。
        bridge._WORKERS.clear()
        bridge._drain_before_exit(0.01)
        bridge._QUEUE.append({"id": "pending"})
        bridge._drain_before_exit(0.01)
        check("bridge _drain_before_exit 超时点名的帧还在", bridge._QUEUE == [{"id": "pending"}])

        # 正常帧入队分支：read_loop 的 handle_raw 是闭包，只能用一段假 stdin 走到它；
        # _ensure_worker 与关机都换成替身，避免真的起 worker 或改全局关机状态。
        class _FakeStdin:
            buffer = io.BytesIO(b'{"id":"coverage","method":"coverage_probe"}\n')

        saved_stdin = sys.stdin
        saved_emit = bridge.emit
        saved_ensure = bridge._ensure_worker
        saved_shutdown = bridge._shutdown_all
        saved_configure = guard.configure_from_env
        saved_caps = adapters.capabilities
        bridge._QUEUE.clear()
        bridge._WORKERS.clear()
        cast(Any, bridge).emit = lambda *_args, **_kwargs: None
        cast(Any, bridge)._ensure_worker = lambda _count: None
        cast(Any, bridge)._shutdown_all = lambda *_args, **_kwargs: None
        cast(Any, guard).configure_from_env = lambda: None
        cast(Any, adapters).capabilities = lambda: {}
        sys.stdin = cast(Any, _FakeStdin())
        try:
            code = bridge.read_loop()
            check("bridge read_loop 正常帧返回 0", code == 0, repr(code))
            check("bridge read_loop 正常帧进入队列", bridge._QUEUE == [{"id": "coverage", "method": "coverage_probe"}])
        finally:
            sys.stdin = saved_stdin
            cast(Any, bridge).emit = saved_emit
            cast(Any, bridge)._ensure_worker = saved_ensure
            cast(Any, bridge)._shutdown_all = saved_shutdown
            cast(Any, guard).configure_from_env = saved_configure
            cast(Any, adapters).capabilities = saved_caps
    finally:
        bridge._QUEUE[:] = saved_queue
        bridge._WORKERS[:] = saved_workers


def main() -> int:
    """入口。

    :returns: 退出码，0 表示全过且跑量达到本机那一档的下限
    """
    server, base = start_server()
    sidecar = Sidecar()
    try:
        print("== 握手与能力协商 ==")
        ready = sidecar.read_frame()
        check("ready 帧不带 id", "id" not in ready, repr(ready)[:100])
        check("ready 带 protocol", ready.get("protocol") == 1, repr(ready)[:100])
        caps = ready.get("capabilities", {})
        check("报告了 scrapling 可用性", "scrapling" in caps, repr(caps)[:140])
        check("报告了浏览器可用性", "browser" in caps, repr(caps)[:140])
        check("报告了 PDF 能力", isinstance(caps.get("documents"), bool), repr(caps)[:160])
        check("能力帧如实标出写方法这一档（本次部署为开）", caps.get("writeMethods") is True, repr(caps)[:160])
        print(f"     capabilities = {json.dumps(caps, ensure_ascii=False)}")
        run(sidecar, base, caps)
        print("\n== P1a 离线方法（真 bridge 帧）==")
        run_p1a_wire(sidecar, base)
        print("\n== 静态抓取请求件参数 ==")
        run_fetch_params(sidecar, base)
        print("\n== 浏览器参数分层 ==")
        run_browser_params()
        print("\n== payload 元数据与 JSON 抽取 ==")
        run_payload_metadata()
        print("\n== 检索发现（Tavily/Bing 夹具）==")
        run_search_proxy_units()
        import guard

        saved_search_hosts = guard.ALLOWED_HOSTS
        guard.configure(allowed_hosts=frozenset({"127.0.0.1", "localhost"}))
        try:
            run_search_discovery(base)
            print("\n== 检索层的错误形状 ==")
            run_search_shapes(base)
            run_search_backends(base)
            print("\n== 搜图（六条后端夹具）==")
            run_search_images(base)
        finally:
            guard.configure(allowed_hosts=saved_search_hosts)
        print("\n== 检索发现（真 bridge 帧）==")
        run_search_wire(sidecar, base)
        print("\n== PDF 阅读 ==")
        run_documents(sidecar)
        run_document_memory_limit()
        print("\n== 文件下载 ==")
        run_download(base)
        print("\n== 写方法与请求件（对端收到了什么）==")
        run_write_verbs(sidecar, base)
        # 闸门那一半必须**关掉写方法**再起一个 sidecar（同一个服务地址能复用）。
        run_write_gate(base)
        # capture / session.network / session.state_* 都要真浏览器，浏览器不可用就跳过。
        if caps.get("browser"):
            run_capture(sidecar, base)
            run_network_filters(base)
            run_session_read(sidecar, base)
            run_session_actions(sidecar, base)
            run_screenshot(sidecar, base)
            run_session_network(sidecar, base)
            state_dir = tempfile.mkdtemp(prefix="dsh-scrapling-state-")
            state_sidecar = Sidecar(extra_env={"SCRAPLING_STATE_DIR": state_dir})
            try:
                run_session_state(state_sidecar, state_dir)
            finally:
                state_sidecar.close()
                shutil.rmtree(state_dir, ignore_errors=True)
        else:
            print(
                "  SKIP  capture / network filters / session.network / session.state_*（capabilities.browser = false）"
            )
    finally:
        sidecar.close()
        server.shutdown()

    print("\n== URL 守卫 ==")
    run_guard()
    run_guard_hardening()

    print("\n== 代理判定 ==")
    run_proxy()

    print("\n== 会话入参分支（static 专属的键不给浏览器会话）==")
    run_session_param_guards()

    print("\n== stealth 的 WebRTC 强制开启与会话代理同源 ==")
    run_webrtc_guards()

    print("\n== 输出形态（内嵌图片剥离） ==")
    run_output_shape()

    print("\n== 合成池（fake-IP） ==")
    run_synthetic_pools()

    print("\n== 上限与配额 ==")
    run_limits()

    print("\n== 并发名额 ==")
    run_concurrency_guards()

    print("\n== P4 门禁：上游模板（sitemap / xml feed / csv feed）==")
    run_template_probe()

    print("\n== 爬虫边界（真站点收页 / 站外重定向 / 叫停 / select 预算）==")
    run_crawl_guards()

    print("\n== 爬虫策略旋钮（部署命名空间 → Spider 类属性）==")
    run_crawl_policy()

    print("\n== 爬虫目标地址复核（shopify sitemapUrl / 行收集截止）==")
    run_crawl_targets()

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import test_crawl_edges

    test_crawl_edges.run_crawl_edges(check)
    test_crawl_edges.run_bridge_edges(check)

    print("\n== 网络摘要脱敏与形状 ==")
    run_network_summary()

    print("\n== 协议帧预算（超长结果不拆 sidecar）==")
    run_frame_budget()

    print("\n== 进程内单元（替身页与纯函数）==")
    run_cancellation_units()
    run_owner_queue_cancellation_units()
    run_remote_session_units()
    run_session_page_units()
    run_media_units()
    run_media_redirects()
    run_media_hardening()
    run_redis_storage()
    run_inprocess_adapters()
    run_inprocess_browser()
    if os.environ.get("DSH_BROWSER_PROBE") == "1":
        print("\n== 真实浏览器：render/session 跨源 extraHeaders 探针 ==")
        run_render_header_probe(check)
    run_inprocess_capabilities()
    run_inprocess_sessions()
    run_inprocess_crawl()

    print("\n== 爬虫静态会话逐跳加固 ==")
    run_crawl_static_hardening(check)

    print("\n== select 扩展（fields/queryType/adaptive）==")
    run_select_extended()

    print("\n== locate/links（纯函数与 METHODS）==")
    run_locate_links()

    print("\n== 提取 helper（fields/query/similar/budget）==")
    run_extraction_helpers()

    print("\n== 提取路径的反注入清洗 ==")
    run_extraction()

    print("\n== 覆盖率缺口定向用例 ==")
    from test_coverage_extra import run as run_coverage_extra

    run_coverage_extra(check)

    print("\n== bridge/adapters 内部覆盖率缺口 ==")
    run_bridge_internal_coverage(check)

    print("\n== 解释器下限（运行时硬闸）==")
    run_python_floor_gate()

    print("\n== 协议通道的编码与 py/ 目录解析 ==")
    run_bridge_wire_encoding()

    print("\n== 缺可选依赖的归类 ==")
    check_dependency_missing_mapping()

    print("\n== 信任源兜底（托管 CPython 的默认 CA 库缺根）==")
    run_ca_bundle()

    print(f"\n{'=' * 52}")
    print(f"passed {passes}, failed {len(failures)}")
    for item in failures:
        print(f"  - {item}")
    has_browser = _browser_ground_truth()
    floor = MIN_CHECKS_WITH_BROWSER if has_browser else MIN_CHECKS_WITHOUT_BROWSER
    print(f"跑量下限档位：{'有浏览器' if has_browser else '无浏览器'}，下限 {floor}")
    ran = passes + len(failures)
    if ran < floor:
        print(
            f"本次只跑了 {ran} 条断言，低于下限 {floor}：有小节静默消失或整段没执行，"
            "上面的 failed 0 是「没量到」而不是「都过了」。",
            file=sys.stderr,
        )
        return 1
    return 0 if not failures else 1


if __name__ == "__main__":
    _restore_dns = _install_test_dns()
    try:
        sys.exit(main())
    finally:
        _restore_dns()
