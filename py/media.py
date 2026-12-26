"""下载落盘与截图字节。两者都不经过正文清洗：字节就是字节。"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import ipaddress
import os
import struct
import time
import uuid
import weakref
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from cancellation import RequestCancelled, current_token, raise_if_cancelled
from redact import redact_url_secrets, redact_urls_in_text

DEFAULT_DOWNLOAD_MAX_BYTES = 10 * 1024 * 1024
# Host 的 JSONL 帧上限是 8 MiB，base64 按 4/3 膨胀：6 MiB 原始字节正好 8 MiB，
# 再加 JSON 外壳就会超帧，而超帧会拆掉整个 sidecar（在途请求一起 SIDECAR_CRASHED）。
# 6 MiB 是配置上限；base64 之后还要再过一道帧预算，留 1 KiB 外壳余量。
DEFAULT_SCREENSHOT_MAX_BYTES = 6 * 1024 * 1024


def _error(code: str, message: str, *, details: dict[str, Any] | None = None) -> Exception:
    from adapters import AdapterError

    return AdapterError(code, message, details=details)


_WINDOWS_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", "clock$"} | {f"com{i}" for i in range(1, 10)} | {f"lpt{i}" for i in range(1, 10)}
)


def _windows_name_error(name: str) -> str | None:
    """Windows 上这个文件名会不会落到调用方没指定的位置。

    ``CON`` / ``PRN`` / ``AUX`` / ``NUL`` / ``COM1``… / ``LPT1``… 是设备名（带扩展名
    也算）；``:`` 是 NTFS 的备用数据流分隔符；尾随点或空格会被 Win32 规范化掉，于是
    ``a.`` 与 ``a`` 落到同一个文件。这些都不是路径穿越，但同样能让写入落到别的目标。
    非 Windows 平台不调用这条：POSIX 里 ``:`` 与尾随点是合法文件名。
    """
    stem = name.split(".", 1)[0].lower()
    if stem in _WINDOWS_RESERVED_NAMES:
        return f"filename is a reserved Windows device name: {name!r}"
    if ":" in name:
        return f"filename contains a Windows alternate data stream separator: {name!r}"
    if name != name.rstrip(" ."):
        return f"filename has a trailing dot or space: {name!r}"
    return None


def _safe_name(raw: Any, url: str) -> str:
    """把调用方给的文件名收成目录内的纯文件名；任何路径成分都拒绝。"""
    name = raw if isinstance(raw, str) and raw else Path(urlparse(url).path).name
    if not name:
        name = "download.bin"
    if "\x00" in name or "/" in name or "\\" in name:
        raise _error("DOWNLOAD_PATH", "filename must not contain path separators or NUL")
    if name in (".", "..") or os.path.isabs(name):
        raise _error("DOWNLOAD_PATH", "filename must be a plain file name")
    if os.name == "nt":
        problem = _windows_name_error(name)
        if problem is not None:
            raise _error("DOWNLOAD_PATH", problem)
    return name


def _claim_path(directory: Path, name: str) -> Path:
    """占住一个当前不存在的目标名并创建空文件；占不住就按 -1、-2… 往后找。

    「探测」与「占位」必须是同一原子操作：O_EXCL 的创建语义保证了两个并发下载不可能
    各自都以为拿到了同一个名字——而先 ``exists()`` 再写的那两步之间，另一路可以整个
    走完，后落盘的 ``os.replace`` 就把先到的那份覆盖掉了。占位本身产生一个空文件，
    正常路径随后会被 ``os.replace`` 原子覆盖成正文。
    """
    candidate = directory / name
    stem = candidate.stem
    suffix = candidate.suffix
    index = 0
    while True:
        try:
            handle = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            index += 1
            candidate = directory / f"{stem}-{index}{suffix}"
            continue
        os.close(handle)
        return candidate


def _release_claim(target: Path) -> None:
    """撤掉一个尚未被正文覆盖的占位空文件；占位可能已被覆盖或已被撤，缺席不算错。"""
    try:
        if target.stat().st_size == 0:
            target.unlink()
    except OSError:
        return


def _temp_path(directory: Path, name: str) -> Path:
    """一次落盘的临时文件名：点前缀 + uuid，让「写到一半」的文件不会撞上任何正名。"""
    return directory / f".{name}.{uuid.uuid4().hex}.part"


def _header_value(headers: Any, name: str) -> str:
    """按大小写不敏感读一个响应头；读不到给空串。dict 与 curl_cffi 的 Headers 都适用。"""
    try:
        items = list(headers.items())
    except Exception:  # noqa: BLE001 —— 形状不对就当没有这个头
        return ""
    for key, value in items:
        if str(key).lower() == name.lower():
            return str(value)
    return ""


def _discard_committed_on_cancel(target: Path) -> None:
    """提交后最后一次取消检查：已取消就删掉这次请求刚写出的目标文件。

    ``_commit_temp`` 的占位与替换是原子的，但“替换完成”与“调用方收到结果”之间
    仍有一个窗口；宿主在这个窗口里取消时已经丢弃响应，磁盘上不能留下一个没人认领
    的下载文件。
    """
    try:
        raise_if_cancelled()
    except RequestCancelled:
        with contextlib.suppress(OSError):
            target.unlink(missing_ok=True)
        raise


def _commit_temp(directory: Path, name: str, temporary: Path) -> Path:
    """把已写完的临时文件落成正式名：占位 + 原子替换，不覆盖任何已存在的文件。"""
    raise_if_cancelled()
    target = _claim_path(directory, name)
    try:
        raise_if_cancelled()
        os.replace(temporary, target)
    except BaseException:
        _release_claim(target)
        raise
    return target


def _download_dir(args: dict[str, Any]) -> Path:
    deployment = args.get("deployment")
    configured = deployment.get("downloadDir") if isinstance(deployment, dict) else None
    if isinstance(configured, str) and configured:
        # 部署项必须是绝对路径：相对路径会按 sidecar 的 cwd 解析，而 cwd 是宿主安装目录，
        # 不是用户以为的那个目录；``~`` 也在这里展开，免得把字面量 ``~`` 当成目录名。
        return Path(configured).expanduser().resolve()
    return Path.home() / ".dsh-scrapling" / "downloads"


def _max_bytes(args: dict[str, Any]) -> int:
    """下载字节上限。

    部署侧的 ``downloadMaxBytes`` 是**硬上限**：模型给的 ``maxBytes`` 只能在它下面
    往下收，不能把它顶掉。早先只在 ``maxBytes`` 缺席时才读部署项，于是模型随手写一个
    大数就绕过了运维定的那道闸。
    """
    deployment = args.get("deployment")
    configured = deployment.get("downloadMaxBytes") if isinstance(deployment, dict) else None
    if configured is not None and (not isinstance(configured, int) or isinstance(configured, bool) or configured <= 0):
        # 部署项写坏不悄悄回落默认值：那会让人以为「上限是默认的那一档」，而实际配置没生效。
        raise _error("BAD_ARGS", "deployment.downloadMaxBytes must be a positive integer")
    ceiling = configured if isinstance(configured, int) else DEFAULT_DOWNLOAD_MAX_BYTES
    raw = args.get("maxBytes")
    if raw is None:
        return ceiling
    if not isinstance(raw, int) or isinstance(raw, bool) or raw <= 0:
        raise _error("BAD_ARGS", "maxBytes must be a positive integer")
    return min(raw, ceiling)


_DOWNLOAD_CHUNK_BYTES = 64 * 1024
_MAX_REDIRECTS = 10


def _origin(raw: str) -> tuple[str, str, int]:
    """返回 URL 的 ``(scheme, host, port)``，用于判断重定向是否跨源。"""
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, (parsed.hostname or "").lower(), port


def _pin_for_addresses(raw: str, addresses: tuple[str, ...]) -> list[str] | None:
    """把一批已判定过的地址转成 ``CURLOPT_RESOLVE`` 记录。

    调用方必须先走 ``guard.url_allowed``，并把同一次判定交回来的地址传进来；这里
    不再解析第二次，否则「判的地址」与「连的地址」之间又出现 TOCTOU。真正走代理时
    curl 把解析交给代理，钉扎没有意义；命中 NO_PROXY 的直连仍会钉扎；fake-ip
    解析器给出的合成地址不钉，否则会把 curl 指向一个不存在的本地地址。
    """
    import guard

    if not addresses or guard.proxy_for(raw):
        return None
    parsed = urlparse(raw)
    host = parsed.hostname
    if not host:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return None  # 字面 IP 不需要再解析，curl 直接用
    # fake-ip 解析器把域名指到 198.18.0.0/15 这类本地合成池；把合成地址钉给 curl
    # 会让它去连一个不存在的地址（真正的目标由代理/TUN 按域名转发）。这类答案只用于
    # 安全判定，不能用于连接钉扎；有显式合成段时同理。
    parsed_addresses = [ipaddress.ip_address(address) for address in addresses]
    synthetic_pool = guard.detect_synthetic_resolver()
    if (synthetic_pool is not None and any(item in synthetic_pool for item in parsed_addresses)) or any(
        any(item in network for network in guard.SYNTHETIC_NETWORKS) for item in parsed_addresses
    ):
        return None
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    # libcurl 对同一 host:port 的多条 RESOLVE 只保留最后一条（实测 last-wins）：
    # 把整批地址都写成记录不会得到「多地址轮询」，只会把连接钉到最后一条，
    # 双栈站点最后一条是 IPv6 而机器没有 IPv6 时整次抓取就失败。这里只钉一个
    # 确定的地址，优先 IPv4（双栈机器的 IPv6 不一定可达），否则退回第一条。
    chosen = next((address for address in addresses if ipaddress.ip_address(address).version == 4), addresses[0])
    rendered = f"[{chosen}]" if ipaddress.ip_address(chosen).version == 6 else chosen
    return [f"{host}:{port}:{rendered}"]


def static_pin_options(raw: str) -> dict[int, list[str]] | None:
    """给静态抓取取一份「与刚才判定同源」的钉扎选项。

    只读 :func:`guard.allowed_addresses_for` 的同上下文记录，不重新解析；调用方若
    没有先调 ``url_allowed``，或 host 对不上，就没有记录，宁可不钉也不拿旧地址。
    """
    import guard

    if guard.proxy_for(raw):
        return None
    addresses = guard.allowed_addresses_for(raw)
    pin = _pin_for_addresses(raw, addresses)
    if pin is None:
        return None
    from curl_cffi.const import CurlOpt

    return {CurlOpt.RESOLVE: pin}


def _resolve_pin(raw: str) -> list[str] | None:
    """给 curl 的 ``CURLOPT_RESOLVE`` 造一条钉扎记录（下载路径）。

    初始 URL 与每一跳都先由 guard 解析、再由 curl 自己解析一次，两步之间是 TOCTOU
    窗口。这里把 guard 刚刚判过的那批地址钉给 curl，让「判的地址」与「连的地址」是
    同一批；真正走代理时 curl 把解析交给代理，钉扎没有意义，直接不生成。
    """
    import guard

    if guard.proxy_for(raw):
        return None
    parsed = urlparse(raw)
    host = parsed.hostname
    if not host:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return None  # 字面 IP 不需要再解析，curl 直接用；初始 guard 已判过是否放行
    allowed, reason, addresses = guard.url_allowed_addresses(raw)
    if not allowed:
        # 第二次判定拒绝时绝不能退回「不钉扎、让 curl 自己解析」：那等于把刚才
        # 判过的地址又交回解析器，正是这里要关掉的 TOCTOU。直接按 URL_BLOCKED 失败。
        from adapters import _url_blocked_error

        raise _url_blocked_error(raw, reason)
    return _pin_for_addresses(raw, addresses)


def download(args: dict[str, Any]) -> dict[str, Any]:
    """取一个 URL 的字节并写进下载目录；流式落盘，不覆盖、不越界。"""
    import guard

    raise_if_cancelled()
    if not guard.ALLOW_FILE_DOWNLOADS:
        raise _error(
            "DOWNLOAD_DISABLED",
            f"file downloads are disabled; the deployment must set {guard.ALLOW_FILE_DOWNLOADS_ENV}",
        )
    from adapters import _cookie_map, _header_map, _url, _url_blocked_error

    url = _url(args)
    allowed, reason = guard.url_allowed(url)
    if not allowed:
        raise _url_blocked_error(url, reason)
    name = _safe_name(args.get("filename"), url)
    limit = _max_bytes(args)
    # 参数校验全部放这里：非法头/Cookie 在 mkdir 之前就要报，不能先建一个空目录；
    # 目录只在真正要落盘时才创建。
    headers = _header_map(args.get("headers"), "headers")
    cookies = _cookie_map(args.get("cookies"), "cookies")
    timeout = args.get("timeoutSeconds", 120.0)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
        raise _error("BAD_ARGS", "timeoutSeconds must be a positive number")
    if args.get("useBrowser") is True and cookies is not None:
        raise _error("BAD_ARGS", "cookies need a session; use useBrowser:false for a one-off download")
    directory = _download_dir(args)
    directory.mkdir(parents=True, exist_ok=True)
    if args.get("useBrowser") is True:
        return _download_via_browser(url, name=name, directory=directory, limit=limit, timeout=timeout, headers=headers)
    impersonate = args.get("impersonate")
    return _download_via_stream(
        url,
        name=name,
        directory=directory,
        limit=limit,
        timeout=timeout,
        headers=headers,
        cookies=cookies,
        impersonate=impersonate if isinstance(impersonate, str) and impersonate else "chrome",
    )


def _download_via_stream(  # noqa: C901 —— 逐跳重定向/取消/错误映射平铺，拆开反而看不清顺序
    url: str,
    *,
    name: str,
    directory: Path,
    limit: int,
    timeout: float,
    headers: dict[str, str] | None,
    cookies: dict[str, str] | None,
    impersonate: str,
    too_large_code: str = "DOWNLOAD_TOO_LARGE",
) -> dict[str, Any]:
    """流式下载：逐块落盘并计哈希，内存占用与块同阶，与响应体大小无关。

    重定向不交给 curl 的 ``allow_redirects="safe"``：那一档只拦「私网」与部分协议，
    不认 ``ALLOWED_HOSTS``、不逐跳复核、也不会在跨源时收走自定义鉴权头。这里手动
    跟随每一跳：先用同一份 guard 复判、只允许 HTTP(S)、跨源丢弃 headers/cookies、
    限制跳数，并把 guard 刚解析出的地址钉给 curl（``CURLOPT_RESOLVE``），把
    「判的地址」与「连的地址」合成同一次选择。
    """
    import guard
    from adapters import _url_blocked_error
    from curl_cffi import requests as curl_requests
    from curl_cffi.const import CurlOpt

    raise_if_cancelled()
    session_kwargs: dict[str, Any] = {"impersonate": impersonate}
    # 代理按每一跳的 URL 选（见循环里的 request_kwargs）。若在这里先按初始 URL 定死，
    # 重定向到 NO_PROXY 里的目标时仍会走代理，反过来也会把该走代理的目标直连。
    initial_pin = _resolve_pin(url)
    if initial_pin is not None:
        session_kwargs["curl_options"] = {CurlOpt.RESOLVE: initial_pin}
    try:
        session = curl_requests.Session(**session_kwargs)
    except Exception as error:
        detail = redact_urls_in_text(str(error).replace(url, redact_url_secrets(url)))
        raise _error("DOWNLOAD_FAILED", f"download failed: {type(error).__name__}: {detail}") from error
    current_url = url
    current_headers = headers
    current_cookies = cookies
    first_origin = _origin(url)
    redirects = 0
    deadline = time.monotonic() + float(timeout)
    token = current_token()
    active_response: dict[str, Any] = {"response": None}

    def close_active_response() -> None:
        """取消线程里关掉正在读的响应，打断阻塞中的 ``iter_content``。"""
        response = active_response.get("response")
        if response is not None:
            with contextlib.suppress(Exception):
                response.close()

    if token is not None:
        token.on_cancel(close_active_response)
    try:
        while True:
            raise_if_cancelled()
            # 每一跳在钉扎之前重新判一次：上一次判定与这一次解析之间可能换答案，
            # 不能把「上一跳放行」当成「这一跳仍放行」。判拒就 fail closed。
            allowed_here, reason_here = guard.url_allowed(current_url)
            if not allowed_here:
                raise _url_blocked_error(current_url, reason_here)
            pin = _resolve_pin(current_url)
            options = getattr(session, "curl_options", None)
            if isinstance(options, dict):
                if pin is None:
                    options.pop(CurlOpt.RESOLVE, None)
                else:
                    options[CurlOpt.RESOLVE] = pin
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _error("DOWNLOAD_FAILED", "download exceeded requestTimeoutSeconds")
            request_kwargs: dict[str, Any] = {
                # 每一跳只拿到整条链剩余的时间：重定向链不能把每跳的 timeout 叠加成
                # 数倍于调用方预算的总时长。
                "timeout": remaining,
                # 手动跟随：每一跳都要在 guard 里过一遍，不能把整条链交给 curl。
                "allow_redirects": False,
                "stream": True,
            }
            rotated = guard.next_rotating_proxy(current_url)
            if rotated is not None:
                # 轮换模式：curl_cffi 会话不认 proxy_rotator，这里按跳现取一个代理。
                request_kwargs["proxies"] = {"all": rotated}
            else:
                hop_proxies = guard.proxies_for(current_url)
                if hop_proxies is not None:
                    # 显式 {"all": ""} 也在这里传：它表示「这个 URL 直连」，必须压掉
                    # 上一跳可能留在会话/环境里的代理设置。
                    request_kwargs["proxies"] = hop_proxies
            if current_headers is not None:
                request_kwargs["headers"] = current_headers
            if current_cookies is not None:
                request_kwargs["cookies"] = current_cookies
            try:
                response = session.request("GET", current_url, **request_kwargs)
            except Exception as error:
                if type(error).__name__ == "ImpersonateError":
                    raise _error(
                        "BAD_ARGS",
                        f"impersonate {impersonate!r} is not supported by curl_cffi; "
                        "use one of its supported browser presets",
                    ) from error
                if token is not None and token.cancelled:
                    raise RequestCancelled("request was cancelled") from error
                detail = redact_urls_in_text(str(error).replace(current_url, redact_url_secrets(current_url)))
                raise _error("DOWNLOAD_FAILED", f"download failed: {type(error).__name__}: {detail}") from error
            active_response["response"] = response
            try:
                status = int(getattr(response, "status_code", 0))
                location = _header_value(response.headers, "Location")
                if 300 <= status < 400 and location:
                    if redirects >= _MAX_REDIRECTS:
                        raise _error("DOWNLOAD_FAILED", f"download exceeded {_MAX_REDIRECTS} redirects")
                    next_url = urljoin(current_url, location)
                    allowed, reason = guard.url_allowed(next_url)
                    if not allowed:
                        raise _url_blocked_error(next_url, reason)
                    if _origin(next_url) != first_origin:
                        # 跨源后不再转发调用方给的头与 Cookie：自定义 X-API-Key /
                        # Proxy-Authorization 这类头 curl 自己不会剥，必须由这里收走。
                        current_headers = None
                        current_cookies = None
                    current_url = next_url
                    redirects += 1
                    continue
                if not 200 <= status < 300:
                    raise _error("DOWNLOAD_FAILED", f"download answered HTTP {status}")
                declared = _header_value(response.headers, "Content-Length")
                # 头部预检在正文传输之前给出结论；谎报长度的服务端由流式循环里的复核拦下。
                if declared.isdigit() and int(declared) > limit:
                    raise _error(
                        too_large_code,
                        f"download is {int(declared)} bytes by Content-Length, over the {limit}-byte cap",
                    )
                digest = hashlib.sha256()
                total = 0
                temporary = _temp_path(directory, name)
                target: Path | None = None
                try:
                    with open(temporary, "wb") as sink:
                        for chunk in response.iter_content(chunk_size=_DOWNLOAD_CHUNK_BYTES):
                            raise_if_cancelled()
                            # 先判后写：写盘再判会让写到磁盘字节超过上限最多一个块（64 KiB）。
                            if total + len(chunk) > limit:
                                raise _error(
                                    too_large_code,
                                    f"download is over the {limit}-byte cap"
                                    + (f" (Content-Length declared {int(declared)})" if declared.isdigit() else ""),
                                )
                            sink.write(chunk)
                            digest.update(chunk)
                            total += len(chunk)
                    raise_if_cancelled()
                    target = _commit_temp(directory, name, temporary)
                    _discard_committed_on_cancel(target)
                except BaseException as error:
                    with contextlib.suppress(OSError):
                        temporary.unlink(missing_ok=True)
                    if target is not None:
                        with contextlib.suppress(OSError):
                            target.unlink(missing_ok=True)
                    if token is not None and token.cancelled:
                        raise RequestCancelled("request was cancelled") from error
                    if not isinstance(error, Exception):
                        # KeyboardInterrupt / SystemExit / GeneratorExit / asyncio 取消
                        # 不是「下载失败」：包装会吞掉 Ctrl-C 与进程退出。
                        raise
                    if isinstance(error, MemoryError):
                        raise
                    curl_code = getattr(error, "code", None)
                    if isinstance(error, Exception) and isinstance(curl_code, str):
                        # 本协议自己的字符串错误码（AdapterError）原样放行；
                        # CurlError.code 是 libcurl 的整数码，直接放行会被 bridge 兜底成
                        # FETCH_FAILED，下载失败就挂到了抓取名下。整数码收进 details。
                        raise
                    detail = str(error).replace(str(temporary), "<temporary download>")
                    detail = detail.replace(current_url, redact_url_secrets(current_url))
                    detail = redact_urls_in_text(detail)
                    raise _error(
                        "DOWNLOAD_FAILED",
                        f"download failed: {type(error).__name__}: {detail}",
                        details={"curlCode": int(curl_code)} if isinstance(curl_code, int) else None,
                    ) from error
                return {
                    "path": str(target),
                    "bytes": total,
                    "sha256": digest.hexdigest(),
                    "contentType": _header_value(response.headers, "Content-Type"),
                    "status": status,
                }
            finally:
                active_response["response"] = None
                response.close()
    finally:
        session.close()


def _commit_bytes(directory: Path, name: str, body: bytes) -> Path:
    """把一段已在内存里的字节落成正式名（浏览器路径）：临时文件 + 占位 + 原子替换。"""
    raise_if_cancelled()
    temporary = _temp_path(directory, name)
    try:
        temporary.write_bytes(body)
        return _commit_temp(directory, name, temporary)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise


def _headers_for_origin(
    request_url: str,
    request_headers: dict[str, str],
    initial_origin: tuple[str, str, int],
    custom_headers: dict[str, str],
    known_names: frozenset[str],
) -> dict[str, str]:
    """按请求 origin 决定是否带上调用方的自定义头。

    浏览器路径不能用 ``page.set_extra_http_headers``：那是页面级全局设置，重定向到
    另一个 origin 后 Chromium 仍会把 ``X-API-Key`` / ``Authorization`` 带过去。这里
    改成逐请求过滤：先从浏览器现有头里删掉曾经出现过的同名项，只有请求 origin 与初始
    URL 一致时才重新加上本次调用给的值。

    删的是**本页历次调用用过的全部自定义头名**，不是只看本次的键：同一个会话页会被
    反复复用，上一次的 ``X-API-Key`` 可能还留在浏览器层；只看本次键会把它当成普通
    浏览器头放过去。

    :param request_url - 当前请求 URL
    :param request_headers - Playwright 给出的现有请求头
    :param initial_origin - 初始 URL 的 ``(scheme, host, port)``
    :param custom_headers - 本次调用传入的自定义头
    :param known_names - 本页历次自定义头名的小写集合
    :returns: 交给 ``Fetch.continueRequest`` 的头表
    """
    filtered = {name: value for name, value in request_headers.items() if name.lower() not in known_names}
    if custom_headers and _origin(request_url) == initial_origin:
        filtered.update(custom_headers)
    return filtered


class _BrowserHeaderGuard:
    """一页一份的 CDP 头拦截状态。

    会话页会在多次 ``session.fetch`` 之间复用，而上游每次都先调用
    ``page.set_extra_http_headers`` 再进 ``page_setup``。这里保存当前这次的目标 origin
    与头表，并记住该页用过的全部头名；下一次 fetch 只更新状态，不再新建 CDP 会话，
    避免同一页堆叠多个 ``Fetch.requestPaused`` handler。
    """

    __slots__ = ("headers", "initial_origin", "known_names", "session")

    def __init__(self, session: Any) -> None:
        """保存 CDP 会话并初始化空的头状态。"""
        self.session = session
        self.initial_origin: tuple[str, str, int] = ("", "", 0)
        self.headers: dict[str, str] = {}
        self.known_names: frozenset[str] = frozenset()


# 页对象通常可弱引用；不可弱引用时退化为每次都新建 CDP 会话（调用方仍会按失败关闭
# 处理无法安装的情况）。用弱引用键，页面关掉后状态不会把浏览器对象留在内存里。
_PAGE_HEADER_GUARDS: weakref.WeakKeyDictionary[Any, _BrowserHeaderGuard] = weakref.WeakKeyDictionary()


def _guard_for_page(page: Any) -> _BrowserHeaderGuard | None:
    """读一页已装的 CDP 头拦截状态；页不可弱引用时按没有处理。"""
    try:
        return _PAGE_HEADER_GUARDS.get(page)
    except TypeError:
        return None


def _remember_guard(page: Any, guard_state: _BrowserHeaderGuard) -> None:
    """记下一页的 CDP 头拦截状态；页不可弱引用时安静跳过。"""
    try:
        _PAGE_HEADER_GUARDS[page] = guard_state
    except TypeError:
        return


# 每个 BrowserContext 只挂一次 page 事件：popup 是新的 Page，主 page 的 CDP 会话覆盖
# 不到它的首请求与后续重定向。context.route 能拦 popup 的第一跳，但拦不住第二跳；
# 新 page 一出现就给它补 CDP，才能把 popup 的整条重定向链也纳入逐跳判定。
_CONTEXT_PAGE_GUARDS: weakref.WeakSet[Any] = weakref.WeakSet()


def _install_page_event_guard(context: Any) -> None:
    """给 context 注册一次 ``page`` 事件，为每个新页安装同一套 CDP 守卫。

    事件回调只负责补装；装不上时不能把异常抛回 Playwright 的事件循环（那会变成
    未捕获异常），也不能静默放过。strict 默认下 popup 拿不到 CDP 就直接关页：
    context.route 只能覆盖首请求，第二跳及之后的重定向会绕过逐跳判定；关页让这条
    导航失败，而不是留下一条只判了第一跳的路径。
    """
    on = getattr(context, "on", None)
    if not callable(on):
        return
    added = False
    try:
        if context in _CONTEXT_PAGE_GUARDS:
            return
        _CONTEXT_PAGE_GUARDS.add(context)
        added = True
    except TypeError:
        # context 不可弱引用：用一个私有标记避免重复注册；Playwright 的真实 context
        # 可弱引用，这里只服务测试替身。
        if getattr(context, "_dsh_page_guard_installed", False):
            return
        with contextlib.suppress(Exception):
            context._dsh_page_guard_installed = True

    def on_page(new_page: Any) -> None:
        # strict 默认：popup 装不上 CDP 就关掉它，不能只靠 context.route 的首跳。
        # 关页会中断这条导航；比起让第二跳及之后的重定向绕过逐跳判定，这是可接受的失败。
        try:
            installed = _install_browser_header_guard(new_page, "", {})
        except Exception:  # noqa: BLE001 —— 新页的失败不能炸掉事件循环
            installed = False
        if not installed:
            _close_browser_page(new_page)

    try:
        on("page", on_page)
    except Exception:  # noqa: BLE001 —— 注册失败必须回滚标记，否则下一次会被当成已装
        if added:
            with contextlib.suppress(Exception):
                _CONTEXT_PAGE_GUARDS.discard(context)


def _reset_browser_header_guard(page: Any) -> None:
    """页归还前清掉本次 fetch 的头状态。

    会话语义允许复用同一个页面：旧文档的后台请求在新一次 fetch 开始后仍可能被
    CDP handler 看到，协议层无法区分它属于哪一次调用。这里至少把「本次调用结束
    到下一次 fetch 开始」这段空闲窗口关掉，不让旧头挂在已归还的页上。
    """
    state = _guard_for_page(page)
    if state is not None:
        state.initial_origin = ("", "", 0)
        state.headers = {}


def _close_browser_page(page: Any) -> None:
    """安全失败关闭：把页关掉，后续导航不会再发出任何请求。

    Scrapling 的 ``page_setup`` 回调会把异常记进日志后继续 ``page.goto``
    （``_stealth.py`` 的 ``Error executing page_setup`` 分支）。只在回调里 raise
    挡不住请求；关页是不依赖上游异常传播的失败关闭手段。
    """
    close = getattr(page, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close()


def _install_browser_header_guard(
    page: Any,
    url: str,
    headers: dict[str, str] | None,
) -> bool:
    """给浏览器页装一层按 origin 收放自定义头的 CDP 拦截。

    为什么不用 ``page.route``：Playwright 的路由只拦第一跳，302 之后的请求不再经过
    它（``fallback(headers=...)`` 的覆盖还会被浏览器沿重定向链带下去）。实测
    ``http://A/start`` 302 到 ``http://B/target`` 时，路由层只看到 A，B 仍收到
    ``X-Secret``。CDP 的 ``Fetch.requestPaused`` 会在每一跳各发一次事件，
    ``Fetch.continueRequest`` 才能逐跳改头。

    **CDP 这里不能只改头**：``Fetch.continueRequest`` 会把请求直接放出去，
    Playwright 的 ``page.route`` handler 不会先跑（实测 CDP 继续后 B 仍收到请求）。
    所以 handler 自己也要调 ``guard.url_allowed``，拒绝时 ``Fetch.failRequest``；
    这是浏览器下载路径唯一可靠的逐跳 SSRF 判据。``page_setup`` 仍要装，它负责
    WebSocket 握手与上游资源拦截，也是 HTTP 侧的纵深防御。

    同一个会话页会被 ``session.fetch`` 反复使用：已有拦截时只更新本次的目标 origin
    与头表，并复用同一个 CDP 会话；不重复注册 handler，也不让上一次的头留在新请求上。

    :param page - Playwright 的 Page 对象
    :param url - 本次抓取的初始 URL
    :param headers - 已通过 ``_header_map`` 校验的自定义头
    :returns: 是否成功装上；False 表示调用方不能安全地携带这些头
    """
    custom_headers = dict(headers or {})
    custom_names = frozenset(name.lower() for name in custom_headers)
    state = _guard_for_page(page)
    if state is None:
        # 没有自定义头也必须装 CDP：header 只是这一层的副产物，逐跳 SSRF 判定才是主职。
        # page.route 只看第一跳，302 之后的地址不会经过它；CDP 的 Fetch.requestPaused
        # 每一跳都会触发，才能把「判的地址」与「连的地址」对齐。
        context = getattr(page, "context", None)
        new_cdp_session = getattr(context, "new_cdp_session", None)
        if not callable(new_cdp_session):
            return False
        try:
            session = new_cdp_session(page)
        except Exception:  # noqa: BLE001 —— 浏览器实现不支持 CDP 时由调用方决定降级
            return False
        state = _BrowserHeaderGuard(session)
        _install_page_event_guard(context)

        def handler(event: Any) -> None:
            import guard

            request = event.get("request") or {}
            request_url = str(request.get("url") or "")
            request_id = event.get("requestId")
            try:
                allowed, _reason = guard.url_allowed(request_url)
            except Exception:  # noqa: BLE001 —— 判不了就失败关闭
                allowed = False
            if not allowed:
                with contextlib.suppress(Exception):
                    state.session.send(
                        "Fetch.failRequest",
                        {"requestId": request_id, "errorReason": "Failed"},
                    )
                return
            merged = _headers_for_origin(
                request_url,
                dict(request.get("headers") or {}),
                state.initial_origin,
                state.headers,
                state.known_names,
            )
            try:
                state.session.send(
                    "Fetch.continueRequest",
                    {
                        "requestId": request_id,
                        "headers": [{"name": name, "value": value} for name, value in merged.items()],
                    },
                )
            except Exception:  # noqa: BLE001 —— 改头失败必须失败关闭，不能把原请求放出去
                with contextlib.suppress(Exception):
                    state.session.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "Failed"})

        try:
            state.session.on("Fetch.requestPaused", handler)
        except Exception:  # noqa: BLE001 —— 注册失败按「装不上」处理，让调用方走失败关闭
            return False

    # 每次 fetch 都更新状态。会话页复用期间上游会先换掉页面级 extra headers，随后才进
    # page_setup；本次没有头时也要把状态清空，让 handler 继续剥掉上一次留下的头名。
    state.initial_origin = _origin(url)
    state.headers = custom_headers
    state.known_names = state.known_names | custom_names
    try:
        state.session.send("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})
    except Exception:  # noqa: BLE001 —— 同上：装不上就返回 False，调用方拒绝自定义头
        return False
    _remember_guard(page, state)
    return True


def _download_via_browser(
    url: str,
    *,
    name: str,
    directory: Path,
    limit: int,
    timeout: float,
    headers: dict[str, str] | None,
) -> dict[str, Any]:
    """浏览器路径的下载：Scrapling 的响应整体缓冲，没有流式出口。

    内存上界因此由 requestTimeoutSeconds 与链路吞吐共同决定；这一档是给「要 JS 才拿
    得到文件」的少数场景用的，静态路径（默认）已经是流式。
    """
    import guard

    raise_if_cancelled()
    # 与 :func:`adapters.render` 同一条判据：浏览器路径必须显式挂上网络守卫与部署代理。
    # Scrapling 会吞掉 ``page_setup`` 的异常；setup 失败必须先关页，再在 fetch
    # 返回或抛错时拒绝落盘。HTTP 请求的 SSRF 判据在 CDP handler 里
    # 逐跳执行（CDP 继续请求会绕过 Playwright 路由）；``page_setup`` 仍负责 WebSocket
    # 与资源拦截。少了 ``proxy``，配了代理的机器上这条路径直连（Chromium 不读 HTTP_PROXY）。
    from adapters import AdapterError, page_setup
    from scrapling.fetchers import StealthyFetcher

    setup_failure: list[Exception] = []

    def setup(page: Any) -> None:
        """先装逐跳 CDP 守卫（无自定义头也要装），再挂 page_setup。"""
        if not _install_browser_header_guard(page, url, headers):
            error = _error(
                "BAD_ARGS",
                "browser download cannot safely apply the per-request SSRF guard without CDP support",
            )
            setup_failure.append(error)
            _close_browser_page(page)
            raise error
        try:
            page_setup(page)
        except Exception as error:
            # page_setup 自己抛 AdapterError（例如 URL_BLOCKED）时保留 code；
            # 其它异常包成 DOWNLOAD_FAILED，但仍先关页，避免上游吞异常后继续导航。
            wrapped = (
                error
                if isinstance(error, AdapterError)
                else _error("DOWNLOAD_FAILED", f"browser page setup failed: {type(error).__name__}: {error}")
            )
            setup_failure.append(wrapped)
            _close_browser_page(page)
            raise wrapped from error

    browser_params: dict[str, Any] = {
        "timeout": int(timeout * 1000),
        "page_setup": setup,
        # 下载页也会执行 JS；代理模式下不关 WebRTC 会泄露真实出口 IP。
        "block_webrtc": True,
        # service_workers 必须显式 block：Scrapling 的 StealthySessionMixin 把
        # service_workers 固定成 allow，而 page.route 不拦 SW 接管的请求。这里通过
        # additional_args 覆盖上游默认值；context.route 仍作为主动出网的第二道。
        "additional_args": {"service_workers": "block"},
    }
    rotator = guard.browser_proxy_rotator_for(url)
    if rotator is not None:
        browser_params["proxy_rotator"] = rotator
    else:
        proxy = guard.browser_proxy(url)
        if proxy is not None:
            browser_params["proxy"] = proxy
    try:
        response = StealthyFetcher.fetch(url, **browser_params)
    except Exception as error:
        raise_if_cancelled()
        # page_setup 里的安全拒绝（例如没有 CDP 不能安全带自定义头）必须原样保留
        # BAD_ARGS，不能被下面的 DOWNLOAD_FAILED 包一层。Scrapling 会吞掉
        # page_setup 的异常并继续 goto，所以还要看记录下来的 setup_failure。
        if setup_failure:
            raise setup_failure[0] from error
        if getattr(error, "code", None):
            raise
        # 「Page.goto: Download is starting」：Chromium 不能把「触发下载的响应」当成一次
        # 导航，fetch 这条路对附件/二进制响应天然走不通。换成等真实的 download 事件再把它
        # 写到磁盘。其它异常（超时、网络错误、路由拒绝）仍按失败上报：这里再导航一次会重复请求，
        # 还会把真实原因盖成附件路径的异常类名。
        if "download is starting" not in str(error).lower():
            raise _error("DOWNLOAD_FAILED", f"download failed: {type(error).__name__}: {error}") from error
        return _download_via_browser_attachment(
            url,
            name=name,
            directory=directory,
            limit=limit,
            timeout=timeout,
            headers=headers,
            cause=error,
        )
    raise_if_cancelled()
    if setup_failure:
        # 上游吞掉 setup 异常却仍然返回了响应：绝不能把没有按 origin 收头的响应落盘。
        raise setup_failure[0]
    status = int(getattr(response, "status", 0))
    if not 200 <= status < 300:
        raise _error("DOWNLOAD_FAILED", f"download answered HTTP {status}")
    body = response.body
    if not isinstance(body, (bytes, bytearray)):
        raise _error("DOWNLOAD_FAILED", "download response had no byte body")
    raise_if_cancelled()
    if len(body) > limit:
        raise _error("DOWNLOAD_TOO_LARGE", f"download is {len(body)} bytes, over the {limit}-byte cap")
    target = _commit_bytes(directory, name, bytes(body))
    _discard_committed_on_cancel(target)
    return {
        "path": str(target),
        "bytes": len(body),
        "sha256": hashlib.sha256(bytes(body)).hexdigest(),
        "contentType": _header_value(getattr(response, "headers", {}), "Content-Type"),
        "status": status,
    }


def _body_from_download(source: Any, limit: int) -> bytes:
    """读浏览器交出的下载临时文件；先量大小再读，超限时不把整份内容读进内存。

    Download.path() 给的是本地临时文件，所以体积在打开之前就知道。先 read_bytes
    再判上限意味着一个几 GB 的附件会先被整份读进内存、然后才被拒绝。
    """
    if source is None:
        raise _error("DOWNLOAD_FAILED", "download produced no local file")
    path = Path(source)
    size = path.stat().st_size
    if size > limit:
        raise _error("DOWNLOAD_TOO_LARGE", f"download is {size} bytes, over the {limit}-byte cap")
    return path.read_bytes()


def _download_via_browser_attachment(
    url: str,
    *,
    name: str,
    directory: Path,
    limit: int,
    timeout: float,
    headers: dict[str, str] | None,
    cause: BaseException,
) -> dict[str, Any]:
    """浏览器路径的附件下载：等 ``download`` 事件，而不是等一次导航。

    ``StealthyFetcher.fetch`` 走的是 ``page.goto``，而触发下载的响应在 Chromium 里不算
    导航，于是它只回一句 ``Page.goto: Download is starting``。这里直接开一个会话、挂上
    与一次性路径同一套网络守卫，然后等 Playwright 的 ``expect_download`` 把附件交出来。
    """
    import guard
    from adapters import AdapterError, page_setup
    from scrapling.fetchers import StealthySession

    raise_if_cancelled()
    timeout_ms = int(timeout * 1000)
    session_params: dict[str, Any] = {
        "timeout": timeout_ms,
        # 下载页也会执行 JS；不能把真实出口 IP 经 WebRTC 漏出去。
        "block_webrtc": True,
        # 与一次性 fetch 同一条：Scrapling 默认 allow SW；下载路径也必须关掉。
        "additional_args": {"service_workers": "block"},
    }
    # 附件回退会话要直接拿 session.context，不能用上游的轮换模式（轮换模式下 context
    # 为 None，每次 fetch 新建 context）；browser_proxy 取的是固定单代理（轮换列表第一项）。
    proxy = guard.browser_proxy(url)
    if proxy is not None:
        session_params["proxy"] = proxy
    session = StealthySession(**session_params)
    page = None
    try:
        session.start()
        page = session.context.new_page()
        page.set_default_timeout(timeout_ms)
        if not _install_browser_header_guard(page, url, headers):
            raise _error(
                "BAD_ARGS",
                "browser download cannot safely apply the per-request SSRF guard without CDP support",
            )
        page_setup(page)
        # 一触发下载这次导航就会失败，失败本身是预期的一部分（理由见上）。
        with page.expect_download(timeout=timeout_ms) as pending, contextlib.suppress(Exception):
            page.goto(url, wait_until="commit")
        download = pending.value
        body = _body_from_download(download.path(), limit)
    except AdapterError:
        # 超限是 caller 可读的结论（DOWNLOAD_TOO_LARGE），别再包成 DOWNLOAD_FAILED。
        raise
    except Exception as error:
        raise _error(
            "DOWNLOAD_FAILED",
            f"download failed: {type(cause).__name__}: {cause}; attachment fallback: {type(error).__name__}: {error}",
        ) from error
    finally:
        if page is not None:
            with contextlib.suppress(Exception):
                page.close()
        with contextlib.suppress(Exception):
            session.close()  # type: ignore[no-untyped-call]  # 上游会话的 close 没有类型注解
    raise_if_cancelled()
    if len(body) > limit:
        raise _error("DOWNLOAD_TOO_LARGE", f"download is {len(body)} bytes, over the {limit}-byte cap")
    target = _commit_bytes(directory, name, body)
    _discard_committed_on_cancel(target)
    return {
        "path": str(target),
        "bytes": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
        # Host 的下载工具契约要求 contentType 是字符串（textOf 只认 typeof === "string"）；
        # 附件落盘拿不到响应头，空串表示「未知」，不能写 None——那会让整条成功路径在
        # Host 侧被 SIDECAR_REQUEST_FAILED 拦下，文件却已经落盘。
        "contentType": "",
        "status": 200,
    }


def _image_size(data: bytes, image_type: str) -> tuple[int, int]:
    """从 PNG/JPEG 字节里读固有尺寸；读不出时给 (0, 0)。"""
    if image_type == "png" and data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return int(width), int(height)
    if image_type == "jpeg":
        index = 2
        while index + 9 < len(data):
            if data[index] != 0xFF:
                index += 1
                continue
            marker = data[index + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3):
                height, width = struct.unpack(">HH", data[index + 5 : index + 9])
                return int(width), int(height)
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                index += 2
                continue
            length = struct.unpack(">H", data[index + 2 : index + 4])[0]
            index += 2 + length
    return 0, 0


def screenshot(
    session: Any,
    *,
    image_type: str,
    full_page: bool,
    quality: Any,
    selector: str | None,
    timeout_ms: int,
    max_bytes: int = DEFAULT_SCREENSHOT_MAX_BYTES,
) -> dict[str, Any]:
    """对会话当前页或页内单个元素截图，返回 base64 与固有尺寸。"""
    from session_page import _closed_page_error, _finish_page, _ready_page

    raise_if_cancelled()
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes <= 0:
        raise _error("BAD_ARGS", "maxBytes must be a positive integer")
    if image_type not in ("png", "jpeg"):
        raise _error("BAD_ARGS", "imageType must be png or jpeg")
    if quality is not None and (not isinstance(quality, int) or isinstance(quality, bool) or not 1 <= quality <= 100):
        raise _error("BAD_ARGS", "quality must be an integer from 1 to 100")
    if quality is not None and image_type != "jpeg":
        raise _error("BAD_ARGS", "quality only applies to jpeg screenshots")
    if full_page and selector is not None:
        raise _error("BAD_ARGS", "fullPage and selector cannot be combined")

    page_info = _ready_page(session)
    page = page_info.page
    try:
        if page.is_closed():
            raise _closed_page_error()
        if selector is not None:
            locator = page.locator(selector)
            matches = locator.count()
            if matches != 1:
                raise _error("BAD_ARGS", f"selector must match exactly one element, matched {matches}")
            # timeout 与整页那支同源：参数表声明了 timeoutMs，两条路径都得真生效。
            data = locator.screenshot(
                type=image_type,
                timeout=timeout_ms,
                **({"quality": quality} if quality else {}),
            )
        else:
            data = page.screenshot(
                type=image_type,
                full_page=full_page,
                **({"quality": quality} if quality else {}),
                timeout=timeout_ms,
            )
        encoded = bytes(data)
        raise_if_cancelled()
        if len(encoded) > max_bytes:
            raise _error(
                "SCREENSHOT_TOO_LARGE",
                f"screenshot is {len(encoded)} bytes, over the {max_bytes}-byte cap",
            )
        encoded_b64 = base64.b64encode(encoded).decode("ascii")
        from frame_budget import MAX_FRAME_BYTES

        # 原始字节没超配置上限，但 base64 之后可能超 Host 的 8 MiB 帧：超帧走
        # pumpFrames 的 onError → #teardown，会把整个 sidecar 拆掉，所有在途请求
        # 一起失败。留 1 KiB 给 JSON 外壳（id/result/mediaType/url 等）。
        if len(encoded_b64) + 1024 > MAX_FRAME_BYTES:
            raise _error(
                "SCREENSHOT_TOO_LARGE",
                f"screenshot base64 is {len(encoded_b64)} bytes, over the frame budget",
            )
        width, height = _image_size(encoded, image_type)
        return {
            "base64": encoded_b64,
            "mediaType": "image/png" if image_type == "png" else "image/jpeg",
            "width": width,
            "height": height,
            "url": str(page.url),
        }
    finally:
        _reset_browser_header_guard(page)
        _finish_page(session.page_pool, page_info)
