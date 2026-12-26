"""py/guard.py —— 浏览器路径的网络守卫。

Scrapling 自己**没有任何** SSRF 防护：Playwright 原生跟随重定向，也没有拦截层。
本模块用 Scrapling 的 `page_setup` 钩子注册一条 route handler，在每个请求真正发出前
判定目标地址，命中私网/元数据端点就 abort。

为什么不直接把守卫写在 Node 侧：浏览器侧的每一个子请求都发生在 Python 进程里，Host
侧看不到；而重定向是 Playwright 在 Python 内部跟进的，Node 侧更无从逐跳判定。

为什么能与上游的广告拦截叠加：Playwright 的 route 是「后注册的优先」。上游 0.5.3 起把
广告拦截与内部请求检查放进 `playwright_blocker`，它在 `page_setup` 之前注册；本模块在
`page_setup` 里注册的守卫后注册、因而先执行，放行时调用 `route.fallback()` 把请求交回
上游那条，所以本模块不要求关闭 `block_ads` / `blocked_domains`。

`page_setup` 的回调由本模块提供，**不接受任何模型入参** —— 沿用 Scrapling 官方 MCP
的 `_EXCLUDED_FETCH_KEYS` 原则：模型只传数据，不传可执行对象。
"""

from __future__ import annotations

import contextlib
import fnmatch
import inspect
import ipaddress
import secrets
import socket as socket  # 显式重导出：测试要注入 guard.socket.getaddrinfo
import threading
import time
import weakref
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from typing import Any
from urllib.parse import unquote, urlparse

from redact import redact_url_secrets, redact_urls_in_text

# 放行的额外主机名。默认空 —— 只有字面量公网 IP 与解析到公网的域名能过。
ALLOWED_HOSTS: frozenset[str] = frozenset()

# 允许额外放行主机名的环境变量。默认不设 ⇒ 放行集合为空 ⇒ 守卫最严。
#
# 这是一个**安全相关**开关：把它指到内网地址等于主动放弃对那些目标的 SSRF 防护。
# 存在的理由是抓自建/内网站点是真实需求（自建 CMS、内网 Git、预发环境），
# 而守卫默认拒绝会让这类目标直接不可抓。要求显式设置，并由部署方自行承担后果。
ALLOWED_HOSTS_ENV = "DSH_SCRAPLING_ALLOWED_HOSTS"

# 额外 NAT64 前缀的环境变量。与放行主机名同一个开关族：前缀不是"放行"，而是补齐
# 判定表——不声明时，藏在运营商自建前缀里的私网 IPv4 会被当成公网放行。
NAT64_PREFIXES_ENV = "DSH_SCRAPLING_NAT64_PREFIXES"

# 放行「代理软件合成的 DNS 答案」的环境变量。默认不设 ⇒ 自动判定，判定不出来时最严。
#
# fake-IP 模式的代理不返回真实地址：每个域名都落进 198.18.0.0/15（RFC 2544 基准测试段）。
# Python 的 ipaddress 把这一段算 is_private，于是守卫会把**每一个** URL 判否——开了代理反而
# 全都抓不了。自动识别认出这一类解析器后才放宽；列在环境变量里的是识别失灵时的手动兜底。
# 放宽只对**解析结果**生效：URL 里写死的 IP 字面量照旧严格判定。
SYNTHETIC_RANGES_ENV = "DSH_SCRAPLING_SYNTHETIC_RANGES"

# 抓取走的代理地址与它的绕过清单，逗号分隔的清单项形如 NO_PROXY。判定顺序是
# 「绕过清单 → 设置卡 proxyList（至少两项时轮换，取第一项定会话）→ 设置卡 proxyUrl →
# 环境里的代理变量 → 操作系统代理设置 → 直连」，详见 :func:`proxy_for`。
PROXY_ENV = "DSH_SCRAPLING_PROXY"
PROXY_BYPASS_ENV = "DSH_SCRAPLING_PROXY_BYPASS"
# 代理轮换列表（逗号或换行分隔）。至少两项时静态抓取与一次性浏览器抓取按请求轮流使用；
# 浏览器会话、登录态存取与流式下载的会话固定用第一项。非空时压过单代理 proxyUrl、环境
# 代理变量与系统代理。
PROXY_LIST_ENV = "DSH_SCRAPLING_PROXY_LIST"

# 代理轮换策略：cyclic 依次轮换（上游默认），random 每次请求随机选一个。取值只由 Host
# 的部署设置经环境变量送入，不进入任何工具 schema；未知值回退 cyclic。
PROXY_ROTATION_STRATEGY_ENV = "DSH_SCRAPLING_PROXY_ROTATION_STRATEGY"
PROXY_ROTATION_STRATEGY = "cyclic"

# 是否把 POST/PUT/DELETE 这类**写方法**开放给模型。默认不设 ⇒ 关 ⇒ 最严。
#
# 与放行清单那一族是不同的安全问题：闸门管的是请求**去哪里**，而写方法管的是它到了之后
# **干什么**。被注入的页面文字完全可以要求发一个改状态的请求，SSRF 判定会放行（地址是公网
# 白名单里的），而那次写入落在对端就收不回来。所以默认关，要开得部署方明确表态。
#
# 两侧各自判一次，不依赖对方：Host 侧按同一个设置决定要不要把 `method`/`body` 摆到模型可见前
# （关的时候模型根本看不见这两个入参），插件侧则是硬拒 —— 手搓一帧 stdin 也写不出去。
ALLOW_WRITE_METHODS_ENV = "DSH_SCRAPLING_ALLOW_WRITE_METHODS"

# 当前是否允许写方法；由 :func:`configure_from_env` 按上面那枚变量填。
ALLOW_WRITE_METHODS: bool = False

# 结构化浏览器动作与文件下载是两组独立的高风险能力：动作会改页面对端状态，下载会把
# 远端字节写进本机目录。两者都默认关，由部署方分别表态。
ALLOW_BROWSER_ACTIONS_ENV = "DSH_SCRAPLING_ALLOW_BROWSER_ACTIONS"
ALLOW_BROWSER_ACTIONS: bool = False
ALLOW_FILE_DOWNLOADS_ENV = "DSH_SCRAPLING_ALLOW_FILE_DOWNLOADS"
ALLOW_FILE_DOWNLOADS: bool = False

# 手动追加的合成段（CIDR）。默认空 —— 自动检测是主路径。
SYNTHETIC_NETWORKS: tuple[ipaddress.IPv4Network, ...] = ()

# 已知的 fake-IP 落池，检测到合成解析器时放宽到它的**整段**。与 Host 侧
# lib/url-policy.ts 的 SYNTHETIC_POOLS 是同一份清单，两边必须同解。
#
# 198.18.0.0/15 是 RFC 2544 基准测试段（clash / mihomo 默认）。100.64.0.0/10 与真实内网
# 重叠，不自动放宽；私网、回环、链路本地也一个都不在表内——那正是 SSRF 要打的。
SYNTHETIC_POOLS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (ipaddress.ip_network("198.18.0.0/15"),)

# 抓取走的代理（部署设置）。留空表示依次跟随环境里的代理变量与操作系统的代理设置。
PROXY_URL = ""

# 代理轮换列表（部署设置）。至少两项时启用轮换；curl 路径见 :func:`proxy_rotator_for`，
# 浏览器路径见 :func:`browser_proxy_rotator_for`。
PROXY_LIST: tuple[str, ...] = ()
_PROXY_ROTATOR_LOCK = threading.Lock()
_PROXY_ROTATOR: Any = None
_PROXY_ROTATOR_STRATEGY = ""
# 浏览器引擎不认 socks5h，也不接受本包给 curl 的原始 URL 形态；这一份轮换器存
# ``split_proxy`` 折好的 Playwright 字典，与 curl 用的原始字符串轮换器分开维护。
_BROWSER_PROXY_ROTATOR: Any = None
_BROWSER_PROXY_ROTATOR_SOURCE: tuple[str, ...] = ()
_BROWSER_PROXY_ROTATOR_STRATEGY = ""

# 不走代理的主机名（逗号分隔，对应 NO_PROXY）。命中时该请求直连。
PROXY_BYPASS = ""

# 环境里的代理变量与绕过清单，启动时快照一次。进程生命周期内环境不会变，而每次请求
# 都重新扫一遍 os.environ 在浏览器抓取（每个子资源都过一次守卫）下并不便宜。
_ENV_PROXIES: dict[str, str] = {}
_ENV_BYPASS: tuple[str, ...] = ()

# 操作系统「系统代理」设置里读出来的全局代理，同样只在启动时取一次。macOS 的代理软件
# （Clash Verge / Surge / Shadowrocket 等）默认就走这一档：它们把代理写进系统网络设置，
# 浏览器全部自动跟随，而 curl_cffi 只读环境变量、对它一无所知 —— 不补这一档，「开了
# 代理」的用户就会发现本插件的静态抓取在必须代理的网络上一个 URL 都抓不到。
_SYSTEM_PROXIES: dict[str, str] = {}

# 系统代理是 PAC（自动配置脚本）时记下这一条。PAC 要下载脚本并求值，各平台格式互不相同，
# 本包不猜；遇到它就在 stderr 点一句，让用户知道该手填 proxyUrl，而不是看到一个
# 「明明开了系统代理却不走」的静默行为。
_PAC_NOTICE = ""

# 设置与环境的绕过清单合并后的结果，在每次 configure_from_env 时重算（设置卡改动经
# guard.configure RPC 热更新，无需重启 sidecar）。
_BYPASS_ENTRIES: tuple[str, ...] = ()

# 系统代理配置里附带的绕过项（macOS ExceptionsList / Windows ProxyOverride），同样
# 随 configure_from_env 重算。
_SYSTEM_BYPASS: tuple[str, ...] = ()

# Playwright 认识的代理协议。与 Scrapling 的 construct_proxy_dict 取同一份清单。
# socks5h 是 libcurl 的写法（由代理去解析域名，不在本地泄漏 DNS）；Chromium 的 SOCKS5
# 本来就把解析放在代理侧，所以浏览器那份折成 socks5，curl 那份保留 socks5h。
_PROXY_SCHEMES = ("http", "https", "socks4", "socks5", "socks5h")
_BROWSER_PROXY_SCHEMES = ("http", "https", "socks4", "socks5")

# 额外的 NAT64 前缀（CIDR 字符串）。IPv6 地址命中其中之一时，会抽出内嵌 IPv4 复判；
# 运营商自建前缀必须在这里声明，否则藏在 IPv6 里的私网 IPv4 会被当成公网放行。
EXTRA_NAT64_PREFIXES: tuple[str, ...] = ()

# 内嵌 IPv4 在 16 字节里的起始下标，随前缀长度变化（RFC 6052 §2.2）。
_NAT64_EMBEDDED_OFFSET: dict[int, int] = {96: 12, 64: 9, 56: 7, 48: 6, 40: 5, 32: 4}

# RFC 8215 的本地用途前缀：技术无关，节点不得假定其中 IPv4 的存在与位置。
# 它不是 RFC 6052 的 /48，不能拿 /48 的偏移去抽 IPv4；默认表里必须排除。
LOCAL_USE_NAT64 = ipaddress.ip_network("64:ff9b:1::/48")


def _normalize_hostname(value: str) -> str:
    """ALLOWED_HOSTS 的归一形态：小写、去空白、去 IPv6 方括号。

    Host 侧的 ``URL.hostname`` 对 IPv6 带方括号；``urlparse`` 的 ``hostname`` 不带。
    两边都归一成无括号形式，同一台机器才不会因为写法不同而一边放行一边判拒。
    """
    value = value.strip().lower()
    if value.startswith("[") and value.endswith("]"):
        return value[1:-1]
    return value


# 守卫配置锁：configure / configure_from_env / apply_runtime_env 用它把整组模块级开关的
# 替换串起来，避免多 worker 线程同时改设置时互相覆盖；configure_from_env 先算完再集中写回，
# 避免把系统代理探测的阻塞窗口暴露成半更新状态。
_CONFIG_LOCK = threading.RLock()


def _log_nat64_prefix_issues(nat64_prefixes: tuple[str, ...]) -> None:
    """对不可用的额外 NAT64 前缀逐条留日志；表本身由调用方赋值。"""
    for raw in nat64_prefixes:
        try:
            network = ipaddress.ip_network(raw, strict=True)
        except ValueError:
            _log(f"ignoring an invalid extra NAT64 prefix {raw!r}")
            continue
        if not isinstance(network, ipaddress.IPv6Network) or network.prefixlen not in _NAT64_EMBEDDED_OFFSET:
            _log(f"ignoring an unsupported extra NAT64 prefix {raw!r} (need /32, /40, /48, /56, /64 or /96)")
            continue
        # RFC 8215 的 /48 是本地用途，不是 RFC 6052 的 /48。只有更具体的 /96 才能
        # 明确其 IPv4 位置；其余长度一律不按 RFC 6052 偏移去猜。
        if network.overlaps(LOCAL_USE_NAT64) and network.prefixlen != 96:
            _log(
                f"ignoring extra NAT64 prefix {raw!r}: {LOCAL_USE_NAT64} is RFC 8215 local-use; "
                "only an explicit /96 mapping can be classified"
            )


def configure(
    allowed_hosts: frozenset[str] | None = None,
    nat64_prefixes: tuple[str, ...] | None = None,
    allow_write_methods: bool | None = None,
    allow_browser_actions: bool | None = None,
    allow_file_downloads: bool | None = None,
) -> None:
    """按部署配置收紧或放宽放行集合。

    设置卡变更时宿主经 guard.configure RPC 重跑 :func:`configure_from_env`，参数来自
    用户显式设置，而不是模型入参。

    :param allowed_hosts: 额外放行的主机名；None 表示沿用当前值
    :param nat64_prefixes: 额外的 NAT64 前缀（CIDR）；None 表示沿用当前值
    :param allow_write_methods: 是否开放写方法；None 表示沿用当前值
    """
    global ALLOWED_HOSTS, EXTRA_NAT64_PREFIXES, ALLOW_WRITE_METHODS  # noqa: PLW0603 —— 模块级策略常量，需整体替换
    global ALLOW_BROWSER_ACTIONS, ALLOW_FILE_DOWNLOADS  # noqa: PLW0603
    with _CONFIG_LOCK:
        if allowed_hosts is not None:
            # Host 侧 createUrlPolicy 的 allowHosts 先 trim + lower + 去 IPv6 方括号，再按
            # URL.hostname 精确比。Python 这边必须同解：写法不同不能让一边放行一边拒绝。
            ALLOWED_HOSTS = frozenset(_normalize_hostname(item) for item in allowed_hosts if item.strip())
        if nat64_prefixes is not None:
            EXTRA_NAT64_PREFIXES = nat64_prefixes
            _log_nat64_prefix_issues(nat64_prefixes)
        if allow_write_methods is not None:
            ALLOW_WRITE_METHODS = allow_write_methods
        if allow_browser_actions is not None:
            ALLOW_BROWSER_ACTIONS = allow_browser_actions
        if allow_file_downloads is not None:
            ALLOW_FILE_DOWNLOADS = allow_file_downloads


def configure_from_env() -> None:
    """从环境变量读放行主机名、额外 NAT64 前缀、合成段、代理设置与写方法开关。

    启动时与设置卡变更后的 guard.configure RPC 都会调用，因此每个字段都必须能被
    空值覆写；环境里的代理变量、系统代理与 NO_PROXY 在这里快照成模块级状态
    （:func:`proxy_for` 每个请求都要读一次，不适合每次现扫环境）。

    读取、解析与集中写回都在 ``_CONFIG_LOCK`` 内完成（含系统代理探测的阻塞 I/O 与日志）；
    :func:`apply_runtime_env` 使用同一把可重入锁串行化环境变量更新与重载，避免并发的配置
    更新互相交错。
    """
    import os

    global ALLOWED_HOSTS, EXTRA_NAT64_PREFIXES  # noqa: PLW0603 —— 下面一次性整体替换
    global SYNTHETIC_NETWORKS, PROXY_URL, PROXY_BYPASS, ALLOW_WRITE_METHODS, _BYPASS_ENTRIES  # noqa: PLW0603
    global PROXY_LIST, _PROXY_ROTATOR, _PROXY_ROTATOR_STRATEGY  # noqa: PLW0603
    global _BROWSER_PROXY_ROTATOR, _BROWSER_PROXY_ROTATOR_SOURCE, _BROWSER_PROXY_ROTATOR_STRATEGY  # noqa: PLW0603
    global PROXY_ROTATION_STRATEGY  # noqa: PLW0603
    global ALLOW_BROWSER_ACTIONS, ALLOW_FILE_DOWNLOADS  # noqa: PLW0603
    global _ENV_PROXIES, _ENV_BYPASS, _SYSTEM_PROXIES, _PAC_NOTICE, _SYSTEM_BYPASS  # noqa: PLW0603
    with _CONFIG_LOCK:
        raw = os.environ.get(ALLOWED_HOSTS_ENV, "")
        # 空值也要写回：二次 configure_from_env 时，上一轮的环境名单不能继续留在
        # ALLOWED_HOSTS / EXTRA_NAT64_PREFIXES 里，否则撤掉一个白名单项后它仍然有效。
        allowed_hosts = frozenset(_normalize_hostname(item.strip()) for item in raw.split(",") if item.strip())

        raw_prefixes = os.environ.get(NAT64_PREFIXES_ENV, "")
        prefixes = tuple(item.strip() for item in raw_prefixes.split(",") if item.strip())
        _log_nat64_prefix_issues(prefixes)

        networks: list[ipaddress.IPv4Network] = []
        for item in os.environ.get(SYNTHETIC_RANGES_ENV, "").split(","):
            text = item.strip()
            if not text:
                continue
            try:
                network = ipaddress.ip_network(text)
            except ValueError:
                continue
            # 只收 IPv4：合成落池没有 IPv6 形态（与 Host 侧 parseSyntheticRange 同一种做法），
            # 而这一份表只与 IPv4Address 比。收一个 IPv6 段进去，它永远命中不了，还会让
            # 「配过了」的假象成立。
            if isinstance(network, ipaddress.IPv4Network):
                networks.append(network)

        proxy_url = os.environ.get(PROXY_ENV, "").strip()
        proxy_bypass = os.environ.get(PROXY_BYPASS_ENV, "").strip()
        parsed_list: list[str] = []
        for item in os.environ.get(PROXY_LIST_ENV, "").replace(",", "\n").splitlines():
            text = item.strip()
            if not text or text in parsed_list:
                continue
            if split_proxy(text) is None:
                _log(
                    f"ignoring an unusable {PROXY_LIST_ENV} entry: {redact_url_secrets(text)!r}"
                    f" (scheme must be one of {_PROXY_SCHEMES})"
                )
                continue
            parsed_list.append(text)
        proxy_list = tuple(parsed_list)
        raw_strategy = os.environ.get(PROXY_ROTATION_STRATEGY_ENV, "").strip().lower()
        if raw_strategy and raw_strategy not in ("cyclic", "random"):
            _log(f"ignoring unknown {PROXY_ROTATION_STRATEGY_ENV}: {raw_strategy!r} (expected cyclic or random)")
        proxy_strategy = raw_strategy if raw_strategy in ("cyclic", "random") else "cyclic"
        # 写方法开关只认那几种明确写法：拼错的值（"ture"）必须按关闭处理，而不是被
        # `bool("非空")` 读成开 —— 一个安全开关的默认失败方向是收紧。
        allow_write = os.environ.get(ALLOW_WRITE_METHODS_ENV, "").strip().lower() in ("1", "true", "yes", "on")
        allow_browser = os.environ.get(ALLOW_BROWSER_ACTIONS_ENV, "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        allow_file = os.environ.get(ALLOW_FILE_DOWNLOADS_ENV, "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        env_proxies, env_bypass = _snapshot_env_proxies()
        system_proxies, pac_notice, system_bypass = _read_system_proxies()
        bypass_entries = (
            *(item.strip() for item in proxy_bypass.split(",") if item.strip()),
            *env_bypass,
            *(system_bypass if system_proxies else ()),
        )
        if proxy_url and split_proxy(proxy_url) is None:
            # 不抛：抛出去 sidecar 直接起不来，用户看到的只是「插件加载失败」，看不出是自己
            # 填错了一个地址。记一行指向明确的日志，让侧栏里的能力摘要照实报成未配置。
            # 日志过 redact：代理地址常带 user:pass@，不能原样进宿主日志。
            _log(
                f"ignoring an unusable {PROXY_ENV}: {redact_url_secrets(proxy_url)!r}"
                f" (scheme must be one of {_PROXY_SCHEMES})"
            )
            proxy_url = ""
        if pac_notice:
            _log(
                f"system proxy is a PAC script ({redact_url_secrets(pac_notice)}); it is not evaluated here — "
                f"set {PROXY_ENV} (the settings card's proxy) to the proxy address you want"
            )
        if system_proxies and not (proxy_list or proxy_url or env_proxies):
            # 只在「本来要直连、却发现系统里开着代理」时记一行：这时候用户看到的现象是
            # 「浏览器能上，本插件抓不到」，这行日志就是他们要找的那条线索。
            _log(f"following the system proxy for fetches: {sorted(system_proxies.values())}")

        ALLOWED_HOSTS = allowed_hosts
        EXTRA_NAT64_PREFIXES = prefixes
        SYNTHETIC_NETWORKS = tuple(networks)
        PROXY_URL = proxy_url
        PROXY_BYPASS = proxy_bypass
        PROXY_LIST = proxy_list
        PROXY_ROTATION_STRATEGY = proxy_strategy
        with _PROXY_ROTATOR_LOCK:
            _PROXY_ROTATOR = None
            _PROXY_ROTATOR_STRATEGY = ""
            _BROWSER_PROXY_ROTATOR = None
            _BROWSER_PROXY_ROTATOR_SOURCE = ()
            _BROWSER_PROXY_ROTATOR_STRATEGY = ""
        ALLOW_WRITE_METHODS = allow_write
        ALLOW_BROWSER_ACTIONS = allow_browser
        ALLOW_FILE_DOWNLOADS = allow_file
        _ENV_PROXIES = env_proxies
        _ENV_BYPASS = env_bypass
        _SYSTEM_PROXIES = system_proxies
        _PAC_NOTICE = pac_notice
        _SYSTEM_BYPASS = system_bypass
        _BYPASS_ENTRIES = bypass_entries


def apply_runtime_env(updates: Mapping[str, str]) -> None:
    """原子更新环境变量并重跑 :func:`configure_from_env`。

    设置卡经 guard.configure RPC 热同步时调用：写环境变量与重载守卫配置必须处于同一把
    锁内，否则并发 worker 可能用另一份环境值覆盖或读到半更新的配置。

    :param updates: 要写进进程环境的键值对（只含已知守卫变量）
    """
    import os

    with _CONFIG_LOCK:
        os.environ.update(updates)
        configure_from_env()


def _snapshot_env_proxies() -> tuple[dict[str, str], tuple[str, ...]]:
    """从环境变量里读出代理表与绕过清单。

    这是 curl_cffi（静态抓取）**唯一**认的来源：它的 trust_env 只看环境变量，macOS /
    Windows 的「系统代理」开关对它完全不可见。操作系统的代理由 :func:`_read_system_proxies`
    单独读，两边合起来才是「这台机器当前要怎么出去」。

    :returns: (代理表, 绕过清单项)
    """
    import os

    table: dict[str, str] = {}
    for name in ("http", "https", "all"):
        value = (os.environ.get(f"{name}_proxy") or os.environ.get(f"{name.upper()}_PROXY") or "").strip()
        if value:
            table[name] = value
    raw_bypass = os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""
    return table, tuple(item.strip() for item in raw_bypass.split(",") if item.strip())


def parse_scutil_proxy(blob: str) -> dict[str, str]:
    """解析 ``scutil --proxy`` 的输出，取**全局**那几项。

    只取全局（``__SCOPED__`` 之外的顶层键）是有意的：按接口分别配代理的形态少见得多，
    而把带缩进的子字典一起扫进来会把某个网卡的局部设置误当成全局出口。

    macOS 的 SOCKS 项说的是 SOCKS5，所以统一写成 ``socks5://``。只有 HTTP 一项时也给 https
    补上同一份：CFNetwork 与浏览器都是这个行为，用户把「系统代理」只勾了 HTTP 时预期就是
    https 也走它。

    :param blob: ``scutil --proxy`` 的标准输出
    :returns: 形如 ``{"http": url, "https": url, "all": url}`` 的代理表
    """
    import re

    fields: dict[str, str] = {}
    scoped_indent: int | None = None
    for line in blob.splitlines():
        match = re.match(r"\A\s*([A-Za-z_]\w*)\s*:\s*(.*?)\s*\Z", line)
        if match is None:
            continue
        indent = len(line) - len(line.lstrip())
        if scoped_indent is None:
            if match.group(1) == "__SCOPED__":
                # 它的子树按接口分别配代理，比全局那几项缩进更深；记下这个深度，后面一律跳过。
                scoped_indent = indent
            else:
                fields[match.group(1)] = match.group(2)
        elif indent < scoped_indent:
            # 理论上不会有（__SCOPED__ 之后只有它的子树），留这条以免未来多一层时错位。
            fields[match.group(1)] = match.group(2)

    def endpoint(name: str, port_name: str) -> str:
        host = fields.get(name, "").strip()
        port = fields.get(port_name, "").strip()
        return f"{host}:{port}" if host and port else ""

    table: dict[str, str] = {}
    for key, prefix, scheme in (("http", "HTTP", "http"), ("https", "HTTPS", "https")):
        if fields.get(f"{prefix}Enable", "0") == "1":
            target = endpoint(f"{prefix}Proxy", f"{prefix}Port")
            if target:
                table[key] = f"{scheme}://{target}"
    if table and "https" not in table:
        table["https"] = table["http"]
    if fields.get("SOCKSEnable", "0") == "1":
        target = endpoint("SOCKSProxy", "SOCKSPort")
        if target:
            table["all"] = f"socks5://{target}"
    return table


def parse_scutil_bypass(blob: str) -> tuple[str, ...]:
    """解析 ``scutil --proxy`` 里的全局 ``ExceptionsList`` 数组。

    macOS 的绕过清单同样属于系统代理配置：浏览器按它直连内网，只看代理地址不看它，
    静态抓取就会把本该直连的地址送进代理。``ExceptionsList`` 是数组字面量，条目形如
    ``0 : *.local``，缩进比顶层字段深；``__SCOPED__`` 按网卡的子树不是全局配置，
    一并跳过。

    :param blob: ``scutil --proxy`` 的标准输出
    :returns: 绕过清单项；没有时为空元组
    """
    import re

    entries: list[str] = []
    in_list = False
    scoped_indent: int | None = None
    for line in blob.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip())
        if scoped_indent is not None and indent > scoped_indent:
            continue
        if scoped_indent is not None:
            scoped_indent = None
        if in_list:
            if stripped == "}":
                in_list = False
                continue
            match = re.match(r"\A\d+\s*:\s*(.+?)\s*\Z", stripped)
            if match is not None:
                value = match.group(1).strip().strip('"')
                if value:
                    entries.append(value)
            continue
        if stripped.startswith("ExceptionsList"):
            in_list = True
        elif stripped.startswith("__SCOPED__"):
            scoped_indent = indent
    return tuple(entries)


def parse_windows_proxy(entries: dict[str, str]) -> dict[str, str]:
    """解析 Windows Internet Settings 那三枚注册表值。

    ``ProxyServer`` 有两种写法：单个 ``host:port``（对所有协议生效），或者分协议的
    ``http=h:1;https=h:2;socks=h:3``。两种都认。

    ``AutoConfigURL``（PAC）不在这里处理：求值 PAC 要下载脚本、跑 JavaScript，各平台格式
    还不一样。见到它只报一声，让用户手填 proxyUrl。

    :param entries: 键是 ``ProxyEnable`` / ``ProxyServer`` / ``AutoConfigURL`` 的小写形式
    :returns: 代理表
    """
    # `reg query` 对 REG_DWORD 输出的就是十六进制（`0x1`），只有部分工具会写成十进制
    # `1`。只认后者的话这条探测在 Windows 上永远返回空表，整条系统代理路径静默失效。
    if entries.get("proxyenable", "").strip().lower() not in ("1", "0x1"):
        return {}
    raw = entries.get("proxyserver", "").strip()
    if not raw:
        return {}
    if "=" in raw:
        parts = dict(item.split("=", 1) for item in raw.split(";") if "=" in item)
    else:
        parts = {"http": raw, "https": raw}
    table: dict[str, str] = {}
    for key, scheme in (("http", "http"), ("https", "https"), ("socks", "socks5")):
        target = parts.get(key, "").strip()
        if target and ":" in target:
            table[key if key != "socks" else "all"] = f"{scheme}://{target}"
    return table


def parse_windows_bypass(raw: str) -> tuple[str, ...]:
    """解析 Windows ``ProxyOverride`` 注册表值（分号分隔）。

    ``<local>`` 是 Windows 的约定写法，表示不含点的主机名（本地 Intranet）；保留原样，
    由 :func:`_host_matches` 解释。空项与重复项丢弃。

    :param raw: ``ProxyOverride`` 的字符串值
    :returns: 绕过清单项
    """
    items: list[str] = []
    for item in raw.split(";"):
        text = item.strip()
        if text and text not in items:
            items.append(text)
    return tuple(items)


def _run_readonly(argv: list[str]) -> str:
    """跑一条只读的系统查询命令，拿它的标准输出。

    刻意不抛：读不到系统代理只意味着「按直连处理」，而让 sidecar 为此起不来是不可接受的。
    绝对路径而不是靠 PATH —— dsh 拉起 sidecar 时给的是一份裁剪过的环境变量，PATH 里未必
    还在。

    :param argv: 命令与参数
    :returns: 标准输出；任何失败都返回空串
    """
    # 只读系统命令，参数全是本文件常量。
    import subprocess  # nosec B404

    try:
        # 参数是本文件里的常量，没有外部输入。
        done = subprocess.run(  # noqa: S603  # nosec B603
            argv,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except OSError, ValueError, subprocess.SubprocessError:
        return ""
    return done.stdout


def _macos_system_proxies() -> tuple[dict[str, str], tuple[str, ...]]:
    """读 macOS 的全局系统代理。返回 (代理表, 绕过清单)。"""
    blob = _run_readonly(["/usr/sbin/scutil", "--proxy"])
    return parse_scutil_proxy(blob), parse_scutil_bypass(blob)


def _windows_system_proxies() -> tuple[dict[str, str], str, tuple[str, ...]]:
    """读 Windows 的用户级 Internet Settings。返回 (代理表, PAC 地址, 绕过清单)。"""
    import os
    import re

    root = os.environ.get("SYSTEMROOT", "C:\\Windows")
    blob = _run_readonly(
        [
            f"{root}\\System32\\reg.exe",
            "query",
            r"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ]
    )
    entries: dict[str, str] = {}
    for line in blob.splitlines():
        match = re.match(r"\s{4}(\w+)\s+REG_\w+\s+(.+?)\s*\Z", line)
        if match is not None:
            entries[match.group(1).lower()] = match.group(2)
    return (
        parse_windows_proxy(entries),
        entries.get("autoconfigurl", "").strip(),
        parse_windows_bypass(entries.get("proxyoverride", "")),
    )


def _read_system_proxies() -> tuple[dict[str, str], str, tuple[str, ...]]:
    """读操作系统设置里的全局代理。返回 (代理表, PAC 地址, 绕过清单)。

    只覆盖 macOS 与 Windows：这两边「系统代理」是代理软件的默认形态，也是 curl_cffi 唯一
    完全看不见的那种代理。Linux 上的代理几乎都用 TUN 或环境变量表达，那两条已经在别处
    覆盖；gsettings 的输出格式与前两者毫无共同之处，为它单开一套解析不值得。

    :returns: 代理表、PAC 地址（PAC 不为空时本包不求值它）与系统绕过清单
    """
    import sys

    if sys.platform == "darwin":
        table, bypass = _macos_system_proxies()
        return table, "", bypass
    if sys.platform == "win32":
        return _windows_system_proxies()
    return {}, "", ()


def _bare_host(value: str) -> str:
    """去掉方括号与 ``:port`` 后缀，留下小写主机名。

    NO_PROXY 里 ``[::1]``、``[::1]:8080``、``x.test:443`` 都是合法写法；主机侧也可能
    带端口或方括号。两侧都先归一再比，否则同一台机器写成不同形状就互不命中。
    """
    value = value.strip().lower()
    if value.startswith("["):
        close = value.find("]")
        if close != -1:
            return value[1:close].rstrip(".")
    if value.count(":") == 1:
        name, port = value.rsplit(":", 1)
        if port.isdigit():
            return name.rstrip(".")
    return value.rstrip(".")


def _host_matches(host: str, entry: str) -> bool:
    """NO_PROXY 口径的主机名匹配：整名命中，也覆盖该名下的全部子域。

    ``example.com`` 命中 ``example.com`` 与 ``a.b.example.com``，但不命中
    ``notexample.com`` —— 后缀相同而已，那不是同一台主机。用 ``.example.com`` /
    ``*.example.com`` 写也等价。单独一个 ``*`` 表示全部绕过（即整台机器直连）。

    :param host: 待判定的小写主机名
    :param entry: 清单里的一项（可能带前导 ``.`` 或 ``*``）
    :returns: 是否命中
    """
    entry_text = entry.strip().lower()
    if entry_text == "*":
        # 整条星号是「全部绕过」。不放这里认它，它会被 lstrip 成空串再落到
        # not item 那条假分支上 —— default_proxy 单独特判过它，两条路于是对同一份
        # 配置给出相反答案（会话直连、静态抓取仍走代理）。
        return True
    name = _bare_host(host)
    if entry_text == "<local>":
        # Windows ProxyOverride 的约定：不含点的主机名（本地 Intranet）绕过代理。
        # IPv6 字面量含冒号，不算简单主机名。
        return "." not in name and ":" not in name
    if "*" in entry_text:
        # Windows 的 ProxyOverride 与部分 NO_PROXY 客户端支持通配符（172.16.*、*.corp.test）。
        # 前导 * 仍按「含自身与全部子域」处理，其余按 fnmatch 匹配已归一的裸主机名。
        if entry_text.startswith("*."):
            base = _bare_host(entry_text[2:]).lstrip(".")
            return bool(base) and (name == base or name.endswith(f".{base}"))
        return fnmatch.fnmatchcase(name, _bare_host(entry_text))
    item = entry_text
    # 条目可能是 CIDR（10.0.0.0/8、fd00::/8），也可能是带端口的 host:port。
    # 先按网络判，避免 IPv6 里的冒号被后面的端口剥离误伤。
    try:
        network = ipaddress.ip_network(item, strict=False)
    except ValueError:
        pass
    else:
        try:
            return ipaddress.ip_address(host.strip("[]")) in network
        except ValueError:
            return False
    item = _bare_host(item)
    if not item:
        return False
    item = item.lstrip(".")
    return name == item or name.endswith(f".{item}")


def _is_bypassed(host: str) -> bool:
    """主机名是否命中绕过清单（设置与环境的并集）。

    :param host: 待判定的主机名
    :returns: 命中即直连
    """
    return any(_host_matches(host, entry) for entry in _BYPASS_ENTRIES)


def _proxy_scheme_key(url: str) -> str:
    """URL 该去环境表的哪一栏取代理。

    :param url: 待判定的完整 URL
    :returns: ``"https"`` 或 ``"http"``
    """
    return "https" if urlparse(url).scheme in ("https", "wss") else "http"


def proxy_for(url: str) -> str:
    """这次请求该走哪个代理；空串 = 直连。

    顺序是**绕过清单 → 设置卡 proxyList → 设置卡 proxyUrl → 环境里的代理变量 →
    操作系统的代理设置 → 直连**。绕过清单横切在最前（命中即直连，无论代理来自哪边）；
    轮换列表至少两项时，这里返回第一项（供不知道如何轮换的调用方与会话定档用），
    会轮换的路径走 :func:`proxy_rotator_for` 或 :func:`next_rotating_proxy`。显式设置
    压过后面所有隐式来源：否则「我明明填了 7890 却还在走 1080」这类问题无从查起。

    各档各有各的存在理由，少一档就有一类用户抓不到东西：设置卡是显式意图；环境变量覆盖
    CI、ssh 会话、docker exec 这类只在 shell 里 export 过的地方；系统代理是 macOS 与
    Windows 上代理软件的默认形态（Clash Verge、Surge 等把「系统代理」一勾浏览器立刻就上，
    而 curl_cffi 对它一无所知）。

    :param url: 待判定的完整 URL
    :returns: 代理地址；直连时为空串
    """
    if _is_bypassed(urlparse(url).hostname or ""):
        return ""
    if PROXY_LIST:
        return PROXY_LIST[0]
    if PROXY_URL:
        return PROXY_URL
    key = _proxy_scheme_key(url)
    return (
        _ENV_PROXIES.get(key) or _ENV_PROXIES.get("all") or _SYSTEM_PROXIES.get(key) or _SYSTEM_PROXIES.get("all", "")
    )


def proxies_for(url: str) -> dict[str, str] | None:
    """curl_cffi 形态的代理表。

    返回 None 表示「本包不表态」，由 curl_cffi 照它自己的 trust_env 去读环境 —— 那是
    设置、绕过清单与系统代理**都**为空时的路径，行为与本包不介入时逐字节一致。
    返回 ``{"all": ""}`` 才是「明确直连」：curl 会把空串当成 ``CURLOPT_PROXY=""``，即彻底
    关掉代理，包括环境里的那份。

    :param url: 待判定的完整 URL
    :returns: 代理表，或 None 表示交给底层自己判断
    """
    if not (PROXY_LIST or PROXY_URL or PROXY_BYPASS or _BYPASS_ENTRIES or _ENV_PROXIES or _SYSTEM_PROXIES):
        return None
    return {"all": proxy_for(url)}


def rotation_enabled() -> bool:
    """当前部署是否启用了多代理轮换（列表里至少两项合法地址）。

    :returns: 是否启用轮换
    """
    return len(PROXY_LIST) >= 2


def _random_rotation(proxies: list[Any], current_index: int) -> tuple[Any, int]:
    """随机选一个代理；返回值满足上游 ``ProxyRotator`` 的 strategy 签名。"""
    index = secrets.randbelow(len(proxies))
    return proxies[index], (current_index + 1) % len(proxies)


def _rotation_strategy() -> Any:
    """当前部署配置对应的轮换策略 callable。"""
    from scrapling.engines.toolbelt.proxy_rotation import cyclic_rotation

    if PROXY_ROTATION_STRATEGY == "random":
        return _random_rotation
    return cyclic_rotation


def proxy_rotator() -> Any:
    """当前部署供 curl 路径使用的共享 ``ProxyRotator``；列表不足两项时返回 None。

    上游的 ``ProxyRotator`` 自带锁并按循环策略发代理。实例在部署状态变化时重建：测试直接
    改 ``PROXY_LIST`` 后不需要手动清缓存。这里保留原始代理字符串，curl 能力原样交给
    libcurl（包括 ``socks5h://`` 的代理端解析 DNS 语义）。

    :returns: 共享轮换器，或 None
    """
    global _PROXY_ROTATOR, _PROXY_ROTATOR_STRATEGY  # noqa: PLW0603 —— 进程级缓存
    if len(PROXY_LIST) < 2:
        return None
    with _PROXY_ROTATOR_LOCK:
        if (
            _PROXY_ROTATOR is None
            or tuple(_PROXY_ROTATOR.proxies) != PROXY_LIST
            or _PROXY_ROTATOR_STRATEGY != PROXY_ROTATION_STRATEGY
        ):
            from scrapling.engines.toolbelt.proxy_rotation import ProxyRotator

            _PROXY_ROTATOR = ProxyRotator(list(PROXY_LIST), strategy=_rotation_strategy())
            _PROXY_ROTATOR_STRATEGY = PROXY_ROTATION_STRATEGY
        return _PROXY_ROTATOR


def browser_proxy_rotator() -> Any:
    """当前部署供浏览器引擎使用的共享 ``ProxyRotator``；每项已折成 Playwright 代理字典。

    上游 ``StealthySession`` 在轮换模式下对每次 fetch/重试取出的代理调用
    ``construct_proxy_dict``，只接受 ``http`` / ``https`` / ``socks4`` / ``socks5``；
    这里用 :func:`split_proxy` 把 ``socks5h`` 折成 ``socks5`` 并解掉凭据的
    percent-encoding，与单代理浏览器路径保持同一份转换。列表不足两项时返回 None。

    :returns: 浏览器形态的共享轮换器，或 None
    """
    global _BROWSER_PROXY_ROTATOR, _BROWSER_PROXY_ROTATOR_SOURCE, _BROWSER_PROXY_ROTATOR_STRATEGY  # noqa: PLW0603 —— 进程级缓存
    if len(PROXY_LIST) < 2:
        return None
    with _PROXY_ROTATOR_LOCK:
        if (
            _BROWSER_PROXY_ROTATOR is None
            or _BROWSER_PROXY_ROTATOR_SOURCE != PROXY_LIST
            or _BROWSER_PROXY_ROTATOR_STRATEGY != PROXY_ROTATION_STRATEGY
        ):
            entries: list[str | dict[str, str]] = []
            for raw in PROXY_LIST:
                entry = split_proxy(raw)
                if entry is not None:
                    entries.append(entry)
            if len(entries) < 2:
                return None
            from scrapling.engines.toolbelt.proxy_rotation import ProxyRotator

            _BROWSER_PROXY_ROTATOR = ProxyRotator(entries, strategy=_rotation_strategy())
            _BROWSER_PROXY_ROTATOR_SOURCE = PROXY_LIST
            _BROWSER_PROXY_ROTATOR_STRATEGY = PROXY_ROTATION_STRATEGY
        return _BROWSER_PROXY_ROTATOR


def proxy_rotator_for(url: str) -> Any:
    """这个 URL 该用的 curl 路径共享 ``ProxyRotator``；直连或未启用轮换时为 None。

    给支持 ``proxy_rotator`` 参数的 Scrapling 静态引擎路径（一次性静态抓取、动态静态会话、
    爬虫）用。浏览器引擎路径用 :func:`browser_proxy_rotator_for`。

    :param url: 待判定的完整 URL
    :returns: 轮换器，或 None
    """
    if not rotation_enabled():
        return None
    if _is_bypassed(urlparse(url).hostname or ""):
        return None
    return proxy_rotator()


def browser_proxy_rotator_for(url: str) -> Any:
    """这个 URL 该用的浏览器形态共享 ``ProxyRotator``；直连或未启用轮换时为 None。

    :param url: 待判定的完整 URL
    :returns: 浏览器形态轮换器，或 None
    """
    if not rotation_enabled():
        return None
    if _is_bypassed(urlparse(url).hostname or ""):
        return None
    return browser_proxy_rotator()


def next_rotating_proxy(url: str) -> str | None:
    """轮换模式下为这一次请求取下一个代理地址。

    给不认 ``proxy_rotator`` 参数的底层调用方（例如流式下载里的 curl_cffi 会话）用。

    :param url: 待判定的完整 URL
    :returns: 代理地址；未启用轮换或该 URL 直连时为 None
    """
    rotator = proxy_rotator_for(url)
    if rotator is None:
        return None
    return str(rotator.get_proxy())


def default_proxy() -> str:
    """不依赖具体主机的那个代理，供会话开场这类「还不知道 URL」的场合用。

    与 :func:`proxy_for` 的差别只有一处：不看绕过清单 —— 会话开在哪个主机上尚未可知，
    而浏览器会话的代理在 context 创建时就定死了（中途换 context 等于丢掉 cookie）。
    绕过清单里单独一个 ``*`` 是「整台机器直连」，那个要照认。

    :returns: 代理地址；没有配置代理时为空串
    """
    if any(entry.strip() == "*" for entry in _BYPASS_ENTRIES):
        return ""
    return (
        PROXY_LIST[0]
        if PROXY_LIST
        else PROXY_URL or next(iter(_ENV_PROXIES.values()), "") or next(iter(_SYSTEM_PROXIES.values()), "")
    )


def split_proxy(raw: str) -> dict[str, str] | None:
    """把代理地址拆成 Playwright 认的 ``{server, username, password}``。

    自己拆而不是交给 Scrapling 的 ``construct_proxy_dict``：上游 0.5.2 已补上 IPv6 方括号，
    但这里还要把 ``socks5h`` 折成 Chromium 认识的 ``socks5``、统一解掉凭据的 percent-encoding，
    并保证地址不可用时返回 None 而不是抛 —— 三条取舍放在一处。
    路径、查询串与片段一并丢掉 —— 代理地址里出现它们没有任何意义。

    :param raw: 代理地址
    :returns: 代理字典；地址不可用时为 None
    """
    try:
        parsed = urlparse(raw)
        # 提前取一次端口：越界（`:99999`）或非数字（`:abc`）的端口在这时才抛
        # ValueError，而下面还有几处要读 `parsed.port`。畸形方括号（`http://[::1`）
        # 在 urlparse 里就抛。两处一并按「地址不可用」处理 —— 本函数的契约是返回
        # None 而不是抛，调用方（configure_from_env / proxy_settings）据此如实报未配置。
        port = parsed.port
    except ValueError, UnicodeError:
        return None
    if port == 0:
        # 0 是保留端口，绝不能当成「没写端口」而静默回落到 80/443：填错端口时
        # 用户看到的是「代理配了但不生效」，而不是一句可纠正的配置错误。
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme == "socks5h":
        # curl / Chromium 都不认 socks5h；它只是「代理端解析 DNS」的语义，Chromium
        # 的 SOCKS5 本来就是远端解析。折成 socks5 才让这条配置真正生效。
        scheme = "socks5"
    if scheme not in _BROWSER_PROXY_SCHEMES or not parsed.hostname:
        return None
    # urlparse 已经把 IPv6 字面量的方括号摘掉了（hostname 是 `::1`），Playwright 要的
    # server 里得再装回去 —— 否则 `[::1]` 会被解析成端口。
    host = parsed.hostname if ":" not in parsed.hostname else f"[{parsed.hostname}]"
    server = f"{scheme}://{host}"
    if port is not None:
        server = f"{server}:{port}"
    return {
        "server": server,
        # 凭据要 percent-decode：urlparse 不解，而 Playwright 是把这对值原样塞进
        # Proxy-Authorization 的 Basic 段（不做解码），libcurl 则会解码。不在这里解开，
        # 含 `@` 或 `:` 的密码就会在两条路径上给出两个不同的密码。
        "username": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
    }


def browser_proxy(url: str) -> dict[str, str] | None:
    """浏览器引擎形态的代理。

    :param url: 待判定的完整 URL
    :returns: 代理字典；直连时为 None
    """
    return split_proxy(proxy_for(url))


def proxy_settings() -> dict[str, Any]:
    """当前代理配置的可展示摘要，供能力上报如实说明。

    **绝不含凭据**：只回显 ``scheme://host:port``，连用户名都不带 —— 这份摘要会进日志、
    进能力协商帧，而密码只应该待在环境变量与设置文件里。

    ``source`` 如实标出代理是从哪一档来的。用户报「抓不到东西」时，这一栏就是第一眼的
    答案：``system`` 表示跟着操作系统的代理设置走（浏览器能上、本插件静态抓取也能上，
    两侧一致），``none`` 表示这台机器压根没配代理。

    :returns: ``{configured, source, server}``
    """
    if PROXY_LIST:
        source, raw = "settings", PROXY_LIST[0]
    elif PROXY_URL:
        source, raw = "settings", PROXY_URL
    elif _ENV_PROXIES:
        source, raw = "environment", next(iter(_ENV_PROXIES.values()))
    elif _SYSTEM_PROXIES:
        source, raw = "system", next(iter(_SYSTEM_PROXIES.values()))
    else:
        source, raw = "none", ""
    parsed = split_proxy(raw)
    return {"configured": bool(parsed), "source": source, "server": parsed["server"] if parsed else ""}


def _nat64_tables() -> tuple[tuple[ipaddress.IPv6Network, int, int], ...]:
    """把 NAT64 前缀表预解析成 (网络, 前缀长度, 偏移)。"""
    tables: list[tuple[ipaddress.IPv6Network, int, int]] = []
    # 64:ff9b:1::/48 是 RFC 8215 的本地用途前缀，不是 RFC 6052 的 /48；不能放进这张
    # 按 RFC 6052 偏移抽 IPv4 的表。显式声明的更具体 /96 仍在 EXTRA_NAT64_PREFIXES 里，
    # 会按自己的偏移命中；没有声明的本地用途地址由 is_public_address 直接判拒。
    for raw in ("64:ff9b::/96", *EXTRA_NAT64_PREFIXES):
        try:
            network = ipaddress.ip_network(raw, strict=True)
        except ValueError:
            continue
        offset = _NAT64_EMBEDDED_OFFSET.get(network.prefixlen)
        if not isinstance(network, ipaddress.IPv6Network) or offset is None:
            continue
        if network.overlaps(LOCAL_USE_NAT64) and network.prefixlen != 96:
            continue
        tables.append((network, network.prefixlen, offset))
    return tuple(tables)


def _nat64_inner_bytes(packed: bytes, offset: int) -> bytes:
    """按 RFC 6052 §2.2 的布局从 16 字节里取出内嵌 IPv4。

    ``/40``、``/48``、``/56`` 这几档的 IPv4 被第 9 个字节（下标 8 的 u 字节）从中间切断：
    前半段在 u 之前，后半段在 u 之后，并不连续。按起点连续切 4 字节会把 u 字节当成 IPv4
    的一位读进来、同时漏掉最后一位 —— ``/48`` 下内嵌 192.0.2.33 的地址会被读成
    192.0.0.2，于是私网地址能被读成公网地址。

    ``/32`` 与 ``/64`` 的 4 字节恰好落在 u 的同一侧，按连续切本来就对；``/96`` 在最后
    4 字节，与 u 无关。统一写法：取 5 字节窗口再剔除 u 字节，六档共用一条路径。

    :param packed: IPv6 的 16 字节
    :param offset: 内嵌 IPv4 的起始下标
    :returns: 内嵌 IPv4 的 4 字节
    """
    window = packed[offset : offset + 5]
    return bytes(byte for index, byte in enumerate(window) if offset + index != 8)[:4]


def _embedded_ipv4(address: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """若地址落在某个 NAT64 前缀里，抽出内嵌的 IPv4。

    :param address: IPv6 地址
    :returns: 内嵌的 IPv4 地址；不落在任何前缀里时返回 ``None``
    """
    packed = address.packed
    for network, _prefixlen, offset in _nat64_tables():
        if address not in network:
            continue
        return ipaddress.IPv4Address(_nat64_inner_bytes(packed, offset))
    return None


def _is_local_use_nat64(address: ipaddress.IPv6Address) -> bool:
    """地址是否落在 RFC 8215 的本地用途 /48 里。

    RFC 8215 §5 要求节点不得假定该前缀里 IPv4 的存在与位置；没有显式配置的更具体
    /96 时，guard 无法安全地把它归约成某个 IPv4，只能按「不可分类」拒绝。
    """
    return address in LOCAL_USE_NAT64


def _ipv4_compatible(address: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """若地址落在 IPv4-compatible 段 ``::/96``，抽出内嵌的 IPv4。

    ``::7f00:1`` 就是 ``::127.0.0.1``，写法合法，不少系统按它连 IPv4 回环。而
    ``ipaddress`` 的 ``is_private`` 不把 ``::/96`` 算作私有段，所以 ``::127.0.0.1``
    在这里会被当成普通公网 IPv6 放行 —— 与 Host 侧 ``lib/url-policy.ts`` 是同一个洞，
    两边必须同解。

    ``::/96`` 覆盖前六组，也就是 16 字节里的前 12 字节；内嵌 IPv4 在最后 4 字节。
    ``::`` 与 ``::1`` 的前 12 字节同样全为 0，会分别抽出 ``0.0.0.0`` 与 ``0.0.0.1``，
    随后按内嵌 IPv4 的保留段规则判为不可外连。

    :param address: IPv6 地址
    :returns: 内嵌的 IPv4 地址；不落在该段时返回 ``None``
    """
    packed = address.packed
    if any(packed[:12]):
        return None
    return ipaddress.IPv4Address(packed[12:16])


def _ipv4_number(part: str) -> int | None:
    """按 WHATWG 的 IPv4-number 规则读一段：0x 前缀按十六进制，前导 0 按八进制，其余十进制。

    规格是 URL Standard 的「IPv4 number parser」：段为空记 0；出现不属于当前进制的
    字符即失败（``08``、``de`` 都失败）。``int()`` 自己比规格宽 —— 它吃下划线分隔、
    前后空白与非 ASCII 数字 —— 所以解析后还要回写比对，杜绝 ``1_0`` 这类溜进来。

    :param part: 主机名按点切开的一段
    :returns: 该段的数值；按 WHATWG 解析失败时为 None
    """
    if part[:2].lower() == "0x":
        digits, radix = part[2:], 16
    elif len(part) > 1 and part[0] == "0":
        digits, radix = part[1:], 8
    else:
        digits, radix = part, 10
    if not digits:
        return 0
    # int() 自己比规格宽：吃下划线分隔、前后空白与非 ASCII 数字。规格只要求「每个字符
    # 都属于当前进制的数字表」，按字符校验而不是回写规范化 —— 八进制段内的前导零是
    # 合法的（``00177`` 剥一个零后是 ``0177`` = 127），回写比对会把它错杀。
    allowed = "0123456789abcdef" if radix == 16 else "01234567" if radix == 8 else "0123456789"
    if any(char not in allowed for char in digits.lower()):
        return None
    return int(digits, radix)


def _whatwg_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """按 WHATWG（也就是 Chromium）的 host 规则把主机名解析成 IPv4 字面量；不是就给 None。

    这一改为的是「浏览器按什么连，守卫就按什么判」：``0177.0.0.1``（八进制）、
    ``2852039166``（整数）、``0x7f000001``（十六进制）Chromium 都按 IPv4 处理，而
    Python 的 ipaddress 只认点分十进制，getaddrinfo 又随平台而变。此前的字符形态
    正则虽能拦住这三类，但也会把 ``cafe.de``、``beef.be`` 这类**真实存在的纯十六进制
    字母域名**一起误杀 —— 且 Host 侧（ipaddr.js 真解析）会放行，两层判定因此不同解。
    规格见 URL Standard 的 host parser IPv4 分支：

    - 只有「以数字结尾」才尝试 IPv4：末段全数字，或带 0x 前缀。``cafe.de`` 的末段
      ``de`` 两者皆非，按域名走 DNS；
    - 按点分段，结尾的空段忽略，段数超过 4 失败；
    - 每段经 :func:`_ipv4_number` 读出，非末段 > 255 失败，末段 ≥ 256^(5-段数) 失败。

    :param host: 主机名（不含方括号；IPv6 字面量在调用方更早的一步就被 ipaddress 接住）
    :returns: 解析成功时给出 IPv4 地址；「不是 IPv4 字面量」或「以数字结尾但 WHATWG
        解析失败」时为 None —— 后一类浏览器会直接判 URL 无效、根本不发起连接，
        交回 DNS 路径只影响静态抓取对这类冷门名字的处理。
    """
    parts = host.split(".")
    if len(parts) > 1 and parts[-1] == "":
        parts.pop()
    if not parts:  # pragma: no cover —— str.split(".") 至少给一段，这里是防御性兜底
        return None
    last = parts[-1]
    ends_in_number = (last.isascii() and last.isdigit()) or (len(last) > 2 and last[:2].lower() == "0x")
    if not ends_in_number or len(parts) > 4:
        return None
    numbers: list[int] = []
    for part in parts:
        value = _ipv4_number(part)
        if value is None:
            return None
        numbers.append(value)
    if any(number > 255 for number in numbers[:-1]):
        return None
    if numbers[-1] >= 256 ** (5 - len(parts)):
        return None
    address = numbers[-1]
    for index, number in enumerate(numbers[:-1]):
        address += number * 256 ** (3 - index)
    return ipaddress.IPv4Address(address)


def effective_ip(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """把地址归约成「最终该按谁的属性判定」。

    IPv4-mapped（::ffff:a.b.c.d）、IPv4-compatible（::a.b.c.d）与 NAT64 藏着的 IPv4
    都要换成内嵌 IPv4 再判，否则这些写法会被当成普通 IPv6 公网放行。
    """
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped
        embedded = _embedded_ipv4(address)
        if embedded is not None:
            return embedded
        compatible = _ipv4_compatible(address)
        if compatible is not None:
            return compatible
    return address


# 检测合成解析器用的控制域名：与用户的目标无关，答案只反映解析器本身的行为。
CONTROL_HOSTS: tuple[str, ...] = ("example.com", "www.iana.org", "www.wikipedia.org")

# 检测结果：认出的那个合成池；只算一次并缓存。None = 没有认出（或控制答案不构成单一池）。
_SYNTHETIC_POOL: ipaddress.IPv4Network | None = None


def detect_synthetic_resolver() -> ipaddress.IPv4Network | None:
    """判断当前解析器是不是在合成地址，并给出要放宽到的那**一个**池。

    依据是 fake-ip 的指纹：**所有**主机名都被指到同一个非公网小池里。实测在一台开着 TUN +
    fake-ip 的机器上，example.com / github.com / wikipedia.org / echarts.apache.org /
    www.apple.com 全部落在 198.18.0.0/15 内且互不相同，而 IP 字面量原样不动。

    每个控制域名都要有答案，且全部答案落在**同一个**已知池里；跨池分流或有一枚落在池外都
    判否。100.64.0.0/10 同时是 Tailscale 等真实内网常用的 CGNAT 段，不能仅凭控制答案把
    这一整段放宽；需要时由部署方显式配置。判否只让守卫维持最严，不会误放行。

    :returns: 认出的合成池；判否时 None
    """
    global _SYNTHETIC_POOL  # noqa: PLW0603 —— 缓存一次即可
    if _SYNTHETIC_POOL is not None:
        return _SYNTHETIC_POOL
    resolved: list[str] = []
    for host in CONTROL_HOSTS:
        try:
            infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        except OSError:
            return None
        addresses = [str(info[4][0]) for info in infos]
        # 每个域名都要有答案：只校验总数时，一个域名回三条、另外两个解析失败也能凑够 3，
        # 那三条同源答案不构成「所有主机名都被指到同一个池」的指纹。
        if not addresses:
            return None
        # getaddrinfo 的答案元素是 str | int（sockaddr 的形状），而这里只要地址串。
        resolved.extend(addresses)
    # 全指向同一处（解析器坏了）不当成 fake-ip。
    if len(set(resolved)) < 2:
        return None
    parsed = []
    for item in resolved:
        try:
            parsed.append(ipaddress.ip_address(item))
        except ValueError:
            return None
    if not all(not item.is_global for item in parsed):
        return None
    if not all(isinstance(item, ipaddress.IPv4Address) for item in parsed):
        return None
    # 全部答案必须落在同一个池；命中不止一个池说明解析器跨池分流，判否。
    for pool in SYNTHETIC_POOLS:
        if isinstance(pool, ipaddress.IPv4Network) and all(item in pool for item in parsed):
            _SYNTHETIC_POOL = pool
            return _SYNTHETIC_POOL
    return None


def _acceptable_resolved(item: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """判定一个**解析得到**的地址能否放行。

    与字面量口径的唯一差别在这里：认出合成解析器时，**落在已知合成池整段内**的答案算通过
    （198.18.0.0/15，与 Host 侧 lib/url-policy.ts 是同一份清单）。
    字面量走 :func:`is_public_address` 里另一条分支，拿不到这份放宽。

    刻意**不**是「检测到就放行任意 IPv4」：私网、回环、链路本地一个都不在池子里，而那正是
    SSRF 要打的，放开它们等于把守卫自己拆了。

    :param item: 已做过内嵌 IPv4 复判的地址
    :returns: 是否放行
    """
    # is_global 对多播地址（224.0.0.0/4、ff00::/8）也返回 True；多播不是可路由的单播
    # 目标，Host 侧 ipaddr.js 已把它判非 unicast，这里必须同解。
    if getattr(item, "is_multicast", False):
        return False
    if isinstance(item, ipaddress.IPv6Address) and _is_local_use_nat64(item):
        return False
    if item.is_global:
        return True
    if not isinstance(item, ipaddress.IPv4Address):
        return False
    synthetic_pool = detect_synthetic_resolver()
    if synthetic_pool is not None and item in synthetic_pool:
        return True
    return bool(SYNTHETIC_NETWORKS) and any(item in network for network in SYNTHETIC_NETWORKS)


# 逐主机解析结果的小缓存。浏览器路径的每个子资源都要过一次守卫，而解析是同步的：
# 解析器变慢或故障时，每个子资源都要等满一次解析超时，整页加载被逐个资源放大。
# 正向答案按常见 DNS TTL 的量级缓存；负向（解析失败）只缓存一小拍，让恢复先于缓存过期。
# 缓存放大的是「校验通过到真正建连」之间的 TOCTOU 窗口，量级与 DNS 自身的记录缓存同阶。
_DNS_CACHE: dict[str, tuple[float, list[str] | None]] = {}
_DNS_CACHE_LOCK = threading.Lock()
_DNS_CACHE_LIMIT = 1024
_DNS_TTL_OK_SECONDS = 60.0
_DNS_TTL_FAIL_SECONDS = 10.0


def _resolve_cached(host: str) -> list[str] | None:
    """解析一个主机名，命中未过期的缓存就不出网。解析失败记 ``None``。

    :param host: 主机名
    :returns: 地址串列表；解析失败时为 None
    """
    now = time.monotonic()
    with _DNS_CACHE_LOCK:
        hit = _DNS_CACHE.get(host)
        if hit is not None and hit[0] > now:
            return hit[1]
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError, UnicodeError:
        answer = None
        ttl = _DNS_TTL_FAIL_SECONDS
    else:
        answer = [str(info[4][0]) for info in infos]
        ttl = _DNS_TTL_OK_SECONDS
    with _DNS_CACHE_LOCK:
        # 简单封顶：超限就先淘汰最早写入的条目。键数受「近期抓取的站点数」约束，
        # 到得了上限说明键在净增长，FIFO 足够。
        while len(_DNS_CACHE) >= _DNS_CACHE_LIMIT:
            _DNS_CACHE.pop(next(iter(_DNS_CACHE)), None)
        _DNS_CACHE[host] = (now + ttl, answer)
    return answer


def _dns_cache_clear() -> None:
    """清空解析缓存；测试换假解析器时用，生产路径不需要。"""
    with _DNS_CACHE_LOCK:
        _DNS_CACHE.clear()


def resolved_addresses(host: str) -> tuple[str, ...]:
    """返回 guard 刚刚用于判定的一批地址，供调用方钉扎到同一个解析结果。

    ``curl`` 若在 guard 判完之后自己再解析一次，两步之间就可能换一个地址（TOCTOU）。
    这里把缓存里的那批地址原样交出去；解析失败时返回空元组，让调用方按「没有可钉的
    答案」处理，而不是凭空补一个地址。字面量直接返回自身。
    """
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return (host,)
    answer = _resolve_cached(host)
    return tuple(answer) if answer else ()


def _host_verdict(host: str, *, proxied: bool = False) -> tuple[bool, tuple[str, ...]]:
    """判定主机并交回本次判定实际用到的地址。

    地址与判定必须来自**同一次**解析：调用方（下载）要把这批地址钉给 curl，
    如果判完再另取一次缓存，两次之间换答案就把「判的地址」与「连的地址」拆开了。
    返回的地址在字面量/显式放行分支里是规范化后的字面量，在 DNS 分支里是原始答案。
    """
    normalized_host = _normalize_hostname(host)
    if normalized_host in ALLOWED_HOSTS:
        # 显式放行只豁免「地址必须公网」，不豁免「必须能解析」：Host 侧 verify 在
        # allowed.has(...) 之前已经查过 DNS，解析失败直接 resolve-failed。这里先按
        # 字面量放行，否则要求名字至少有一个答案，避免名单项在 DNS 失败时被静默放行。
        try:
            ipaddress.ip_address(normalized_host)
        except ValueError:
            answer = _resolve_cached(normalized_host)
            return (answer is not None), tuple(answer or ())
        return True, (normalized_host,)
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        effective = effective_ip(parsed)
        if getattr(effective, "is_multicast", False):
            return False, ()
        if effective is parsed and isinstance(parsed, ipaddress.IPv6Address) and _is_local_use_nat64(parsed):
            return False, ()
        return effective.is_global, (str(effective),)

    # WHATWG（也就是 Chromium）认得的 IPv4 字面量在这里精确复刻：浏览器按它连，守卫就
    # 按它判 —— 八进制、整数与十六进制这些老写法解析出来的私网/回环地址在此现形
    # （0177.0.0.1 → 127.0.0.1，2852039166 → 169.254.169.254，0x7f000001 → 127.0.0.1），
    # 而纯十六进制字母的真实域名不再被误杀。以数字结尾但 WHATWG 解析失败的
    # （1.2.3.4.5、08.0.0.1）浏览器根本不会发起连接，交回 DNS 路径按域名处理。
    literal = _whatwg_ipv4(host)
    if literal is not None:
        effective = effective_ip(literal)
        if getattr(effective, "is_multicast", False):
            return False, ()
        return effective.is_global, (str(effective),)
    if "." not in host:
        return False, ()

    answer = _resolve_cached(host)
    if answer is None:
        if proxied:
            _log(f"local DNS has no answer for {host}; allowing it through the proxy")
            return True, ()
        return False, ()
    # 整张答案表都要是公网：混入一条私网即整体拒绝，避免 DNS 轮询绕过。
    addresses: Iterable[ipaddress.IPv4Address | ipaddress.IPv6Address] = (ipaddress.ip_address(item) for item in answer)
    resolved = [effective_ip(item) for item in addresses]
    return bool(resolved) and all(_acceptable_resolved(item) for item in resolved), tuple(answer)


def is_public_address(host: str, *, proxied: bool = False) -> bool:
    """判定一个主机名/字面量是否指向公网地址。

    没有代理时，解析失败一律按不可抓处理 —— 拿不到答案时选择拒，而不是选择放行。

    ``proxied`` 为真时**只有一条**判据放宽：本机解析失败改成放行。理由是那一刻请求根本
    不从本机网络命名空间出去，域名由代理去解析，本机解析器答不上来什么也说明不了 ——
    而在 DNS 被按地区过滤的网络里，恰恰是这些站点才需要代理才能访问。字面量与本地能解析
    出来的私网答案**照旧拒**（上面两条分支都不看 ``proxied``），单标签主机名也照旧拒：
    `intranet`、`router` 这类名字经代理去解析也没有公网含义，放开它等于把「猜一个内网名
    试试」重新变成一条可用路径。

    :param host: 主机名或 IP 字面量
    :param proxied: 这次请求是否经代理发出
    :returns: 是否放行
    """
    return _host_verdict(host, proxied=proxied)[0]


def url_allowed(url: str, *, websocket: bool = False) -> tuple[bool, str]:
    """判定一个 URL 是否允许发出。

    :param url: 待判定的完整 URL
    :param websocket: 按 WebSocket 握手的口径判（认 ws/wss）；发出请求的那几条路径都不传
    :returns: (是否允许, 原因)；允许时原因为空串
    """
    allowed, reason, _ = url_allowed_addresses(url, websocket=websocket)
    return allowed, reason


def url_allowed_addresses(url: str, *, websocket: bool = False) -> tuple[bool, str, tuple[str, ...]]:
    """判定一个 URL，并交回判定实际用到的地址（供调用方做 DNS 钉扎）。

    与 :func:`url_allowed` 共用同一段 scheme/凭据/端口检查；区别只在于把
    ``_host_verdict`` 的地址一并带出。返回的地址在拒绝时为空元组。
    """
    _LAST_ALLOWED.set(None)
    try:
        parsed = urlparse(url)
    except ValueError, UnicodeError:
        # 畸形 URL（如 http://[::1 缺少右括号）在 urlparse 里就抛 ValueError；
        # 非法 IDNA label 可能在更下层抛 UnicodeError。契约是「返回 (False, reason)」，
        # 让异常漏出去会把一个坏输入变成调用方的崩溃或 route handler 的挂起。
        return False, "URL is malformed", ()
    # ws/wss 与 http/https 走同一套地址判定。WebSocket 握手是独立路由，page.route 拦不到，
    # 这里不认它就等于把公网 WebSocket 一起杀了 —— 不少站点的实时数据就靠它。
    # 而真正**发出请求**的那几条路径（fetch/crawl/download/session）不认 ws：它们不会用
    # ws 取字节，认了就是给「scheme 判拒」留一条按调用方变化的缝。
    schemes = ("http", "https", "ws", "wss") if websocket else ("http", "https")
    if parsed.scheme not in schemes:
        return False, f"unsupported URL scheme: {parsed.scheme!r}", ()
    # 内嵌凭据一律判拒，Host 侧 url-policy 的同一条规则在这里也要成立：两道闸门一边严一边
    # 松时，弱的那道就是那条能走的路。放行名单只豁免「地址必须公网」，不豁免这一条。
    if parsed.username or parsed.password:
        return False, "URL embeds credentials", ()
    host = parsed.hostname or ""
    if not host:
        return False, "URL has no host", ()
    try:
        _ = parsed.port
    except ValueError:
        # 端口超界（如 :99999）时 urlparse 只在取 .port 那一刻才抛，hostname 本身是好的。
        return False, "URL has an invalid port", ()
    try:
        public, addresses = _host_verdict(host, proxied=bool(proxy_for(url)))
    except UnicodeError:
        return False, "URL has an invalid host encoding", ()
    if not public:
        return False, f"host does not resolve to a public address: {host}", ()
    _LAST_ALLOWED.set((_normalize_hostname(host), addresses))
    return True, "", addresses


def allowed_addresses_for(url: str) -> tuple[str, ...]:
    """取 :func:`url_allowed` 最近一次成功判定用到的地址；host 对不上则给空元组。

    静态抓取用它做连接钉扎，避免 ``url_allowed`` 与 ``_resolve_pin`` 各解析一次。
    这是一份**同上下文**的短暂记录，不是缓存；拒绝路径会清空，调用方拿不到旧答案。
    """
    record = _LAST_ALLOWED.get()
    if record is None:
        return ()
    try:
        host = _normalize_hostname(urlparse(url).hostname or "")
    except ValueError, UnicodeError:
        return ()
    return record[1] if record[0] == host else ()


# 一页/一个 context 只挂一次路由与 WebSocket 守卫。Scrapling 的 page.unroute_all()
# 只清 page 自己的路由，不会清 context 的；所以 context 这一份在会话重试之间一直有效。
_ROUTE_OWNERS: weakref.WeakSet[Any] = weakref.WeakSet()
_WEBSOCKET_OWNERS: weakref.WeakSet[Any] = weakref.WeakSet()

# 最近一次成功判定实际用到的地址。静态抓取要在「同一批地址」上做 CURLOPT_RESOLVE，
# 不能判完再解析一次：两次解析之间换答案正是 TOCTOU。这里按上下文保存，避免并发
# 请求互相覆盖；只保存归一后的 host 与地址，拒绝时立刻清空。
_LAST_ALLOWED: ContextVar[tuple[str, tuple[str, ...]] | None] = ContextVar("dsh_guard_last_allowed", default=None)


def _reject_async_playwright_methods(owner: Any, label: str) -> None:
    """拒绝 async Playwright owner 上的异步路由/会话方法。"""
    if owner is None:
        return
    for method_name in ("route", "route_web_socket", "new_cdp_session"):
        method = getattr(owner, method_name, None)
        if inspect.iscoroutinefunction(method):
            raise RuntimeError(
                f"{label}.{method_name} is async; async Playwright pages are not supported by the synchronous URL guard"
            )


def _require_sync_playwright_result(result: Any, operation: str) -> None:
    """同步守卫不接受 async Playwright 的 awaitable 返回值。

    本插件当前只使用 ``patchright.sync_api``。若未来的调用方把 async Page 交进来，
    ``route()`` / ``route_web_socket()`` / ``new_cdp_session()`` 的返回值是 coroutine：
    不 await 时路由根本没装上，旧代码会带着「看起来装好了、实际没有路由」的浏览器
    路径继续跑。这是 fail-open，必须在这里拒绝；真正的 async 适配不在当前同步 API 里
    假装支持。
    """
    if not inspect.isawaitable(result):
        return
    close = getattr(result, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close()
    raise RuntimeError(f"{operation} returned an awaitable; async Playwright pages are not supported")


def install(page: Any) -> None:
    """把守卫注册到 Playwright 的 page 上。

    用法是交给 Scrapling 的 ``page_setup=install``。选择器用 ``**/*`` 以覆盖主导航、
    子资源与 XHR；Scrapling 自己在 ``engines/_browsers/_base.py`` 的 ``_get_page`` 里会先
    ``page.unroute_all()`` 再注册它自带的 handler，而 ``page_setup`` 在那之后才跑（同仓
    ``_stealth.py`` 在 ``_page_generator`` 给出的页上调用它，仍在 ``goto`` 之前），所以我们的
    handler 不会被冲掉，且每次重试都会重新注册。

    放行时走 ``fallback()`` 而不是 ``continue_()``：Playwright 里多个匹配的 handler 逆序
    执行，而 ``continue_()`` 会**立刻**把请求放到网络上，跳过后面所有 handler。守卫排第一
    （page_setup 在后注册）所以 SSRF 判定永远最先跑，但用 ``continue_()`` 的话，Scrapling
    自己那个拦截 handler（广告/资源）就永远轮不到。``fallback()`` 把它交给下一个匹配者，
    没有下一个时才真的放行——于是 ``block_ads`` 之类的上游拦截能够叠加在守卫之上。
    Playwright 1.63 两种 API 都有；旧版本没有 ``fallback`` 时退回 ``continue_``，
    代价只是上游拦截失效，SSRF 判定不受影响（它本来就先跑完了）。

    WebSocket 握手走另一套路由，``page.route`` 拦不到，所以额外挂一个
    ``route_web_socket``。少了它，页面里一句 ``new WebSocket("ws://127.0.0.1:…")``
    就能连进内网并在 JS 里读帧，而页面内容本就是攻击者完全可控的。旧版没有这个方法时
    直接拒绝整条浏览器路径，而不是带着一个已知的 WebSocket 缺口继续跑。

    :param page: Playwright 的同步 Page 对象；async Page 会被显式拒绝
    """

    # 下面四个入参一律标 Any：Playwright 的对象形状只有运行期才知道，而本包刻意不依赖
    # 它的类型（那会把 playwright/patchright 提成硬依赖）。两个检查器因此都不需要
    # 逐行 ignore —— 一个类型决策写在一处，比散落的抑制标记好维护。
    def safe_url_allowed(target: str, *, websocket_mode: bool = False) -> tuple[bool, str]:
        """把判定异常收成 fail-closed 的拒绝，而不是让 route handler 挂住。

        64 字符的 IDNA label 会让 ``url_allowed`` 抛 ``UnicodeEncodeError``；旧 handler
        没有 try/except，Playwright 只打一行 “Error occurred in event listener”，请求既
        不 abort 也不 continue，``page.goto`` 一直等到超时。这里统一 abort/close。
        """
        try:
            return url_allowed(target, websocket=websocket_mode)
        except Exception as error:  # noqa: BLE001 —— 判定面必须失败关闭
            _log(f"URL guard failed for {redact_url_secrets(target)}: {type(error).__name__}: {error}")
            return False, f"URL guard failed: {type(error).__name__}"

    def handler(route: Any) -> None:
        request = getattr(route, "request", None)
        target = getattr(request, "url", "")
        allowed, reason = safe_url_allowed(target if isinstance(target, str) else "")
        if allowed:
            fallback = getattr(route, "fallback", None)
            if callable(fallback):
                fallback()
            else:
                route.continue_()
        else:
            _log(f"blocked {redact_url_secrets(target)}: {reason}")
            with contextlib.suppress(Exception):
                route.abort()

    def ws_handler(websocket: Any) -> None:
        target = getattr(websocket, "url", "")
        allowed, reason = safe_url_allowed(target if isinstance(target, str) else "", websocket_mode=True)
        if allowed:
            # 显式连一次而不是什么都不做：不连时 Playwright 自己放行，那条默认路径
            # 不经任何判定，显式连接才与 HTTP 侧摆在同一套逻辑里。
            with contextlib.suppress(Exception):
                websocket.connect_to_server()
        else:
            _log(f"blocked websocket {redact_url_secrets(target)}: {reason}")
            with contextlib.suppress(Exception):
                websocket.close()

    def install_route(owner: Any) -> None:
        """在一个 Page 或 BrowserContext 上惰性挂一次 HTTP 路由。"""
        route = getattr(owner, "route", None)
        if not callable(route):
            return
        if getattr(owner, "_dsh_guard_route_installed", False):
            return
        try:
            registered = owner in _ROUTE_OWNERS
        except TypeError:
            registered = False
        if registered:
            return
        result = route("**/*", handler)
        _require_sync_playwright_result(result, "route")
        try:
            _ROUTE_OWNERS.add(owner)
        except TypeError:
            with contextlib.suppress(Exception):
                owner._dsh_guard_route_installed = True

    def install_websocket(owner: Any) -> bool:
        """在一个 Page 或 BrowserContext 上惰性挂一次 WebSocket 路由。"""
        if not websocket_guard_supported(owner):
            return False
        if getattr(owner, "_dsh_guard_ws_installed", False):
            return True
        try:
            registered = owner in _WEBSOCKET_OWNERS
        except TypeError:
            registered = False
        if registered:
            return True
        result = owner.route_web_socket("**/*", ws_handler)
        _require_sync_playwright_result(result, "route_web_socket")
        try:
            _WEBSOCKET_OWNERS.add(owner)
        except TypeError:
            with contextlib.suppress(Exception):
                owner._dsh_guard_ws_installed = True
        return True

    # 优先挂在 context 上：page.route 不覆盖 popup 的首请求，也不覆盖 SW 主动发出的
    # fetch。context.route 一次覆盖整棵页面树；重定向仍由 media 的 CDP 逐跳补。
    context = getattr(page, "context", None)
    _reject_async_playwright_methods(context, "context")
    _reject_async_playwright_methods(page, "page")
    route_owner = context if callable(getattr(context, "route", None)) else page
    install_route(route_owner)
    websocket_owner = (
        context
        if callable(getattr(context, "route_web_socket", None))
        else page
        if websocket_guard_supported(page)
        else None
    )
    if websocket_owner is None or not install_websocket(websocket_owner):
        # 严格默认：没有 WebSocket 逐跳拦截就不允许浏览器路径继续。只记日志会让
        # 旧版 Playwright 带着一个已知的 SSRF 缺口运行，而调用方从返回值看不出区别。
        raise RuntimeError(
            "route_web_socket is unavailable; refusing browser requests because "
            "WebSocket handshakes would bypass the URL guard"
        )

    # 直接调用 install(page) 的路径（例如未来新增的宿主）也要有逐跳 CDP；Scrapling 的
    # 正常路径已由 media._browser_page_setup 先装好，这里只补缺失的那一层。
    if callable(getattr(context, "new_cdp_session", None)):
        try:
            from media import _guard_for_page, _install_browser_header_guard

            if _guard_for_page(page) is None and not _install_browser_header_guard(page, "", {}):
                _log("CDP is unavailable; HTTP redirects after the first hop are not covered by the URL guard")
        except Exception as error:  # noqa: BLE001 —— 守卫本身不能把浏览器路径炸掉
            _log(f"failed to install CDP redirect guard: {type(error).__name__}: {error}")


def websocket_guard_supported(candidate: Any) -> bool:
    """这一版 Playwright 拦不拦得住 WebSocket 握手；Page 类与 page 实例都收。

    能力报告在握手那一刻就要回答这一问题（那时还没有 page），而 :func:`install` 手上是
    真页面对象，所以两侧共用这一条判据，而不是各写一份 ``getattr``。

    :param candidate: Playwright / patchright 的 Page 类或其实例
    :returns: 是否支持拦截 WebSocket 握手
    """
    return callable(getattr(candidate, "route_web_socket", None))


def _log(message: str) -> None:
    """把守卫的判定写进 **stderr**。

    stdout 是与 Host 的协议通道，任何往那里写的东西都会破坏 JSON-lines 帧。
    URL 里的凭据不能跟着日志离开进程，统一在这里过一遍文本脱敏。
    """
    import sys

    print(f"[guard] {redact_urls_in_text(message)}", file=sys.stderr, flush=True)
