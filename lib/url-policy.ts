// dsh-scrapling/lib/url-policy.ts —— 抓取前的 URL 安全策略（SSRF 防线）。
//
// 为什么需要它：Scrapling 自身**没有任何** SSRF 防护 —— `follow_redirects="safe"`
// 只是转交给 curl_cffi 处理重定向，浏览器引擎那侧连这个都没有。一个「让模型自由填
// URL」的抓取工具，没有这层就是内网探测器与云凭据窃取器。
//
// 判据移植自 dsh 内置的 `web-fetch-http`：scheme 白名单 → 拒绝 URL 内嵌凭据 →
// 长度上限 → DNS 解析后**整个答案集**都要是公网（混入一条私网即整体拒绝）→
// IPv4-mapped 与 NAT64 地址按内嵌 IPv4 重判。
// 之所以是移植而不是复用：`@deepseek-ai/dsh-web-fetch-http` 的 npm 产物不带
// `src/policy.ts` 的实现源码，判据读不到原件。
//
// **已知缺口（README 必须同步写明）**：本模块只做「解析前的地址校验」，不做连接钉扎。
// 校验通过到 Python 真正建连之间存在 TOCTOU 窗口。静态抓取侧由 curl_cffi 的
// `follow_redirects="safe"` 拒绝跳向私网的重定向，浏览器侧由 py/guard.py 的 route handler 拦截。

import ipaddr from "ipaddr.js";
import { raceTimeout } from "@jayyuen66/dsh-plugin-shared/tool";

/** authority 的终点字符与 URL 内嵌凭据形态。 */
const AUTHORITY_END = /[/?#]/u;
/**
 * `scheme://userinfo@` 的形态；**不锚定行首**。
 *
 * 锚定的版本只认「整串就是一个 URL」，而真正会泄漏的地方恰恰是夹在句子中间的 URL：
 * `pip` 把索引地址原样回显成 `Looking in indexes: https://user:token@mirror/simple`
 * 与 `WARNING: The index url "…" seems invalid`，`curl` 的同名诊断也是这样。这些行
 * 进入 `InstallError` 的消息、再进作业输出与模型上下文，锚定正则一个都盖不到。
 *
 * scheme 字符集刻意容忍 `!` 这类非法字符：`pip` 在索引地址写坏时把原始串连错一起回显，
 * 而那正是最需要遮住的一档。多遮一点点 `foo://bar@baz` 的代价远小于漏掉一枚真 token。
 */
const URL_USERINFO = /(?<scheme>[a-z][a-z0-9+.!-]*:\/\/)[^\s/?#]*@/giu;
/**
 * 协议相对的嵌套 URL（`?next=//user:pass@host`）没有 scheme 可锚；只在分隔符之后认
 * `//`，避免把路径里的 `//b@c` 当成 authority。
 */
const PROTOCOL_RELATIVE_USERINFO = /(?<prefix>^|[=(&#])\/\/[^\s/?#]*@/gu;

/** 与 py/redact.py 同源的凭据参数名；归一后再比较，驼峰与连字符写法都能命中。 */
const SECRET_QUERY_KEYS: ReadonlySet<string> = new Set(
  [
    "access_token",
    "api_key",
    "apikey",
    "client_secret",
    "csrf_token",
    "jsessionid",
    "phpsessid",
    "session_token",
    "sid",
    "x-api-key",
    "x-amz-credential",
    "x-amz-signature",
    "x-amz-security-token",
    "x-goog-signature",
    "private_key",
    "jwt",
    "auth",
    "auth_token",
    "authorization",
    "code",
    "credential",
    "id_token",
    "key",
    "password",
    "pwd",
    "refresh_token",
    "secret",
    "session",
    "sessionid",
    "session_id",
    "sig",
    "signature",
    "sign",
    "token",
  ].map((key) => key.replaceAll("-", "").replaceAll("_", "")),
);

/** 查询串与片段都容许的两种分隔符；split 的捕获组让分隔符原样留在奇数位。 */
const QUERY_SEPARATOR = /(?<separator>[&;])/u;
/** 路径矩阵参数（Java 的 `;jsessionid=…`）不是查询串，但同样是会话凭据。 */
const PATH_PARAM = /;(?<name>[^;=?#/]+)=(?<value>[^;?#/]*)/gu;
/** 片段额外把 `?` 当分隔符：嵌套 URL 的查询起点也要继续判。 */
const FRAGMENT_SEPARATOR = /(?<separator>[&;?])/u;
/** 没有 `//` 的 opaque URI：只处理 mailto/data/file 三种。 */
const OPAQUE_URI = /\b(?<scheme>mailto|data|file):(?<rest>\S+)/giu;
/** 这些 scheme 的 `@` 属于地址本身，不是 `user:pass@host` 的 authority。 */
const NON_AUTHORITY_SCHEMES: ReadonlySet<string> = new Set([
  "mailto",
  "tel",
  "data",
  "javascript",
  "urn",
  "about",
  "blob",
]);
/** 串首的 scheme；用来区分 opaque URI、普通 `scheme://` 与裸代理。 */
const URI_SCHEME = /^(?<scheme>[a-z][a-z0-9+.-]*):/iu;
/** 从第一个 `?` 或 `#` 起，吃到日志里的空白或引号为止。 */
const QUERY_OR_FRAGMENT = /[?#][^\s"'<>]*/gu;
/** C0 控制字符与 DEL 会伪造日志行或把一段 URL 截成两段；输出前一律剔除。 */
// oxlint-disable-next-line eslint/no-control-regex
const CONTROL_CHARS = /[\u0000-\u001F\u007F]/gu;

function normalizedSecretKey(name: string): string {
  let decoded = name;
  try {
    decoded = decodeURIComponent(name);
  } catch {
    // gates-allow: 非法百分号序列按原文判；坏名字不能让整个脱敏函数打挂。
  }
  return decoded.replaceAll("+", "_").trim().toLowerCase().replaceAll("-", "").replaceAll("_", "");
}

/** 按 Python 侧同一组参数名脱敏一段查询串，保留原顺序与分隔符。 */
function redactQueryText(text: string, separator: RegExp = QUERY_SEPARATOR): string {
  const pieces = text.split(separator);
  let changed = false;
  for (let index = 0; index < pieces.length; index += 2) {
    /* v8 ignore next -- split 按步长 2 遍历，索引恒在界内 */
    const token = pieces[index] ?? "";
    const equals = token.indexOf("=");
    const name = equals === -1 ? "" : token.slice(0, equals);
    if (equals !== -1 && SECRET_QUERY_KEYS.has(normalizedSecretKey(name))) {
      pieces[index] = `${name}=<redacted>`;
      changed = true;
    }
  }
  return changed ? pieces.join("") : text;
}

/** 按 Python 侧同一组参数名脱敏路径矩阵参数（`;jsessionid=…`）。 */
function redactPathParams(text: string): string {
  return text.replaceAll(PATH_PARAM, (whole: string, name: string) =>
    SECRET_QUERY_KEYS.has(normalizedSecretKey(name)) ? `;${name}=<redacted>` : whole,
  );
}

/** 片段既可能是 OAuth 查询串，也可能是「路由 + 查询串」。 */
function redactFragment(fragment: string): string {
  const head = fragment.indexOf("?");
  const before = head === -1 ? fragment : fragment.slice(0, head);
  // 第一个 `?` 之前也可能是 `access_token=...&next=...`：不能因为后面还有 `?` 就整段放过。
  const redactedHead = before.includes("=") ? redactQueryText(before, FRAGMENT_SEPARATOR) : before;
  if (head === -1) {
    return redactedHead;
  }
  return `${redactedHead}?${redactQueryText(fragment.slice(head + 1), FRAGMENT_SEPARATOR)}`;
}

/**
 * 遮掉 `mailto`/`data`/`file` 里像代理 userinfo 的那一段。
 *
 * `mailto:user@example.com` 是普通地址，保留；`mailto:pass@proxy:8080` 的 host
 * 带端口，按 userinfo 处理；`mailto:user:pass@example.com` 的 local 带冒号，也处理。
 * `data:` 的正文可能包含逗号/分号与 `@`，这类内容不碰，避免把正文改坏。
 *
 * @param text - 原始 URL 或包含 URL 的文本
 * @returns 已遮掉 opaque userinfo 的文本
 */
function redactOpaqueUserinfo(text: string): string {
  return text.replaceAll(OPAQUE_URI, (whole: string, scheme: string, rest: string) => {
    if (rest.includes(",") || rest.includes(";") || !rest.includes("@")) {
      return whole;
    }
    const at = rest.lastIndexOf("@");
    const local = rest.slice(0, at);
    const host = rest.slice(at + 1);
    return local.includes(":") || host.includes(":") || host.startsWith("[")
      ? `${scheme}:***@${host}`
      : whole;
  });
}

/** 同时处理日志句子里夹着的 URL 与畸形 URL，不要求整串能被 URL 解析。 */
function redactQueryFragments(text: string): string {
  return text.replaceAll(QUERY_OR_FRAGMENT, (match) => {
    const hash = match.indexOf("#");
    const beforeHash = hash === -1 ? match : match.slice(0, hash);
    const fragment = hash === -1 ? undefined : match.slice(hash + 1);
    const question = beforeHash.indexOf("?");
    const head = question === -1 ? beforeHash : beforeHash.slice(0, question);
    const query = question === -1 ? undefined : beforeHash.slice(question + 1);
    return `${head}${query === undefined ? "" : `?${redactQueryText(query)}`}${
      fragment === undefined ? "" : `#${redactFragment(fragment)}`
    }`;
  });
}

/** 策略判定被拒的原因；用机器可读码，便于测试与错误文案分离。 */
export type BlockReason =
  | "invalid-url"
  | "scheme-not-allowed"
  | "credentials-not-allowed"
  | "too-long"
  | "ambiguous-authority"
  | "no-address"
  | "private-address"
  | "resolve-failed";

/** 策略判定结果。`ok` 为 false 时 `reason`/`message` 一定存在。 */
export type UrlVerdict =
  | { ok: true; url: URL }
  | { ok: false; reason: BlockReason; message: string };

/** DNS 解析器签名。注入它是为了让测试不碰真实网络。 */
export type ResolveAddresses = (hostname: string) => Promise<readonly string[]>;

/**
 * DNS 解析的默认超时（毫秒）。
 *
 * 解析没有内建的超时：系统解析器间歇停摆时，`node:dns/promises` 的 lookup 会一直挂着，
 * 而每个带 URL 的调用都要先过这一步 —— 不设上限的话，一次停摆就表现为「每个抓取都
 * 挂到宿主的工具超时（默认 120s）」，从错误文本看不出成因在 DNS。到点按「解析失败」
 * 处理，让调用方立刻拿到可重试的错误。
 */
const RESOLVE_TIMEOUT_MS = 5000;

/** 策略参数。 */
export interface UrlPolicyOptions {
  /** URL 最大字符数；与 dsh 内置 web_fetch 的 2048 对齐。 */
  readonly maxUrlLength: number;
  /** DNS 解析器；不传则用 `node:dns/promises` 的 lookup。 */
  readonly resolve?: ResolveAddresses;
  /** 单次 DNS 解析的超时（毫秒）；到点按解析失败处理。 */
  readonly resolveTimeoutMs?: number;
  /**
   * 额外的 NAT64 前缀（如运营商自建前缀）。默认只含 `64:ff9b::/96`；RFC 8215 的
   * 本地用途 `/48` 默认整体判拒，只有显式给出更具体的 `/96` 才按 RFC 6052 归约。
   * 用自建前缀的网络必须把该前缀传进来，否则藏在里面的私网 IPv4 会被当成普通 IPv6 放行。
   */
  readonly nat64Prefixes?: readonly string[];
  /**
   * 显式放行的主机名。命中即跳过「答案集必须全是公网」那一条，其余检查（scheme、内嵌
   * 凭据、长度）照旧。
   *
   * 这是给「抓自建/内网站点」用的，与 Python 侧 guard.py 的 `ALLOWED_HOSTS` 同一份部署
   * 设置：两边必须同解，否则 Host 侧会先把用户明确放行的目标拦掉，Python 侧的放行集合
   * 就永远没机会生效。指向内网等于主动放弃那些目标的 SSRF 防护，由部署方自行承担。
   */
  readonly allowHosts?: readonly string[];
  /**
   * 手动追加的「代理合成地址段」（CIDR）。默认空。
   *
   * 自动检测已经能认出绝大多数 fake-ip 解析器（见 `detectSyntheticResolver`）；这一项是
   * 检测失灵时的手动兜底，比如解析器把合成地址混着真地址一起返回、检测因而判否。
   *
   * 列进来的段等于放弃对它们的 SSRF 防护，指向内网段时请自行承担后果。
   */
  readonly syntheticRanges?: readonly string[];
}

/** 策略对象。 */
export interface UrlPolicy {
  /** 只做**不需要 DNS** 的检查：解析、scheme、凭据、长度。端口不在白名单里（与 dsh 内置
   *  fetch provider 的取舍一致），见 README 的「没有端口白名单」。 */
  readonly screen: (input: string) => UrlVerdict;
  /** 补做 DNS 与地址判定，产出最终结论。 */
  readonly verify: (input: string) => Promise<UrlVerdict>;
  /** 判定单个地址字面量是否可抓。 */
  readonly isPublicAddress: (address: string) => boolean;
}

/**
 * 解析地址字面量，失败给判别式的 false 分支而不是抛。
 *
 * @param address - 地址字面量
 * @returns 解析结果
 */
function tryParse(address: string): ParseResult {
  try {
    return { ok: true, value: ipaddr.parse(address) };
  } catch {
    return { ok: false };
  }
}

/** 无法解析的地址所用的哨兵 range：与 "unicast" 不同即可，判等只看是否等于。 */
const UNPARSABLE = "unparsable";

/** 公网判定所用的 range 字面量，出现多次故抽常量。 */
const UNICAST = "unicast";

/**
 * NAT64 里剥出来的内嵌 IPv4 及其判定用 range；未命中给 `null`。
 *
 * 同 ParseResult：用 `null` 而不是 `undefined` 做「没找到」的哨兵。
 */
interface Nat64Match {
  /** 内嵌的 IPv4 字面量。 */
  readonly address: string;
  /** 内嵌 IPv4 的判定用 range。 */
  readonly range: string;
}

/** 只允许的 scheme。与 dsh 内置一致：file:/ftp:/gopher: 一律拒绝。 */
const ALLOWED_PROTOCOLS: ReadonlySet<string> = new Set(["http:", "https:"]);

/**
 * NAT64 的**默认**前缀表。
 *
 * 只收 RFC 6052 的 `64:ff9b::/96`。RFC 8215 的 `64:ff9b:1::/48` 是本地用途前缀，
 * 节点不得假定其中 IPv4 的存在与位置；把它按 RFC 6052 的 `/48` 偏移解析会把
 * `64:ff9b:1:a00:0:100::` 这类地址误判成公网。默认表因此排除它，`effectiveRange`
 * 对未显式声明更具体 `/96` 的本地用途地址返回不可分类哨兵，由 `isPublicAddress` 判拒。
 *
 * **已知缺口**：dsh 内置会用 `ipv4only.arpa` 与 `192.0.0.170/171` 哨兵**动态探测**
 * 当前网络真正生效的 NAT64 前缀，从而覆盖运营商自建前缀。本移植只覆盖 `64:ff9b::/96`；
 * 用自建前缀的网络需要把该前缀经 `nat64Prefixes` 传进来，否则藏在里面的私网
 * IPv4 会被当作普通 IPv6 unicast 放行。README 的安全章节同步写明这条。
 */
const DEFAULT_NAT64_PREFIXES: readonly string[] = ["64:ff9b::/96"];

/**
 * RFC 8215 的本地用途前缀：技术无关，节点不得假定其中 IPv4 的存在与位置。
 *
 * 它不是 RFC 6052 的 `/48`，不能按 `/48` 的偏移抽 IPv4；默认表里必须排除。只有部署
 * 显式声明更具体的 `/96` 时，才允许按 RFC 6052 的布局读内嵌 IPv4。
 */
const LOCAL_USE_NAT64_PREFIX = "64:ff9b:1::";
const LOCAL_USE_NAT64_BITS = 48;

/** 前缀的已解析形态；用 IPv6.parse 而不是 parse + 断言，类型收窄不靠 as。 */
const LOCAL_USE_NAT64 = ipaddr.IPv6.parse(LOCAL_USE_NAT64_PREFIX);

/** 预解析好的一个 NAT64 前缀条目。 */
interface Nat64Prefix {
  /** 前缀网络。 */
  readonly network: ipaddr.IPv6;
  /** 前缀长度（位）。 */
  readonly bits: number;
  /** 内嵌 IPv4 在 16 字节里的起始下标。 */
  readonly offset: number;
}

/**
 * NAT64 前缀长度 → 内嵌 IPv4 在 16 字节里的起始下标（RFC 6052 §2.2）。
 * 前缀越长，u 字节越靠前。
 */
const NAT64_EMBEDDED_OFFSETS: Readonly<Record<number, number>> = {
  96: 12,
  64: 9,
  56: 7,
  48: 6,
  40: 5,
  32: 4,
};

/**
 * 去掉 IPv6 字面量在 URL 里的方括号。
 *
 * @param hostname - URL 的 hostname
 * @returns 不带方括号的地址串
 */
function stripBrackets(hostname: string): string {
  return hostname.startsWith("[") && hostname.endsWith("]") ? hostname.slice(1, -1) : hostname;
}

/**
 * 解析地址的结果。用判别式字段而不是 `undefined` 表达失败。
 *
 * 为什么不用 `T | undefined`：`consistent-return` 默认把 `return undefined;` 当成
 * 「无返回值」，于是同一个函数里混着 `return 值` 就会报。返回对象字面量即可绕开。
 */
interface ParseResult {
  /** 是否解析成功。 */
  readonly ok: boolean;
  /** 解析成功时的地址对象；失败时缺席。 */
  readonly value?: ipaddr.IPv4 | ipaddr.IPv6;
}

/**
 * 把前缀表解析成定型条目。写坏的前缀在构造期就抛，不留到运行期静默判错。
 *
 * @param prefixes - 形如 `64:ff9b::/96` 的前缀串
 * @returns 定型后的前缀表
 */
function buildNat64Table(prefixes: readonly string[]): readonly Nat64Prefix[] {
  const entries: Nat64Prefix[] = [];
  for (const prefix of prefixes) {
    // split 的第一个元素恒为字符串，用解构默认值代替 `=== undefined` 三元 ——
    // 后者那条分支永远走不到，还会把分支覆盖率拉低。
    const [netHex = "", bitsText = ""] = prefix.split("/");
    const { value } = tryParse(netHex);
    const bits = Math.trunc(Number(bitsText));
    const offset = NAT64_EMBEDDED_OFFSETS[bits];
    if (!(value instanceof ipaddr.IPv6) || offset === undefined) {
      throw new Error(`malformed NAT64 prefix: ${prefix}`);
    }
    // RFC 8215 §5：本地用途 /48 不得假定其中 IPv4 的存在与位置。只有显式声明
    // 更具体的 /96 才能归约；其余长度静默丢弃，与 Python guard.py 的 configure 同解。
    if (!(value.match(LOCAL_USE_NAT64, LOCAL_USE_NAT64_BITS) && bits !== 96)) {
      entries.push({ network: value, bits, offset });
    }
  }
  return entries;
}

/**
 * 从 IPv6 的 16 字节里按 RFC 6052 §2.2 的布局取出内嵌 IPv4。
 *
 * `/40`、`/48`、`/56` 这几档的 IPv4 被第 9 个字节（下标 8 的 u 字节）从中间**切断**：
 * 前半段在 u 之前，后半段在 u 之后，并不连续。按起点连续切 4 字节会把 u 字节当成 IPv4 的
 * 一位读进来、同时漏掉最后一位 —— `/48` 下内嵌 192.0.2.33 的地址会被读成 192.0.0.2，
 * 于是私网地址也能被读成公网地址。
 *
 * `/32` 与 `/64` 的 4 字节恰好落在 u 的同一侧，按连续切本来就对；`/96` 在最后 4 字节，
 * 与 u 无关。统一写法：取 5 字节窗口再剔除 u 字节，六档共用一条路径。
 *
 * @param packed - IPv6 的 16 字节
 * @param offset - 内嵌 IPv4 的起始下标
 * @returns 内嵌 IPv4 的 4 字节
 */
function nat64InnerBytes(packed: readonly number[], offset: number): number[] {
  const window = packed.slice(offset, offset + 5);
  // u 字节固定在总第 9 字节（下标 8）。它落在窗口里才需要剔，窗口不含它时这行是空操作。
  const withoutU = window.filter((_byte, index) => offset + index !== 8);
  return withoutU.slice(0, 4);
}

/**
 * 按单个 NAT64 前缀抽出内嵌 IPv4。
 *
 * @param parsed - 已解析的 IPv6
 * @param entry - 已解析好的前缀条目
 * @returns 命中的内嵌 IPv4 及其 range；未命中给 null
 */
function extractNat64(parsed: ipaddr.IPv6, entry: Nat64Prefix): Nat64Match | null {
  if (!parsed.match(entry.network, entry.bits)) {
    return null;
  }
  // nat64InnerBytes 恒返 4 字节，故 fromByteArray 恒返回 IPv4；统一走 toIPv4Address() 归一，
  // 免掉一条永远为假的 instanceof 分支。
  const inner = ipaddr.fromByteArray(nat64InnerBytes(parsed.toByteArray(), entry.offset));
  // 4 字节输入恒为 IPv4，所以 else 臂只为让 TS 从联合类型收窄而存在，运行期不可达。
  /* v8 ignore next 1 */
  const ipv4 = inner instanceof ipaddr.IPv4 ? inner : inner.toIPv4Address();
  return { address: ipv4.toString(), range: ipv4.range() };
}

/**
 * 剥出 NAT64 里藏着的 IPv4。
 *
 * @param parsed - 已确认是 IPv6 的地址
 * @returns 藏有 IPv4 时给出其地址与 range，否则 null
 */
function embeddedV4(parsed: ipaddr.IPv6, table: readonly Nat64Prefix[]): Nat64Match | null {
  const found = table.map((entry) => extractNat64(parsed, entry)).find((hit) => hit !== null);
  return found ?? null;
}

/**
 * 剥出 IPv4-compatible（`::/96`）里藏着的 IPv4。
 *
 * `::7f00:1` 就是 `::127.0.0.1`，写法合法、不少系统按它连 IPv4 回环。ipaddr.js 的
 * SpecialRanges 里没有这一段，所以它对这些地址报 `unicast` —— 不换算就是直接放行。
 *
 * `::` 与 `::1` 不在内嵌 IPv4 判定的范围内：前六组不全是 0，落在段外，它们各自另有
 * range 名称（`unspecified` / `loopback`），照样被拒。
 *
 * @param parsed - 已确认是 IPv6 的地址
 * @returns 藏有 IPv4 时给出其地址与 range，否则 null
 */
function ipv4Compatible(parsed: ipaddr.IPv6): Nat64Match | null {
  const packed = parsed.toByteArray();
  // `::/96` 覆盖的是**前六组**，也就是 16 字节里的前 12 字节；内嵌 IPv4 在最后 4 字节。
  // 偏移取错会让 `::5db8:d818` 读成 0.0.93.184 —— 仍然是私网，于是真正的公网地址被误拒。
  if (packed.slice(0, 12).some((byte) => byte !== 0)) {
    return null;
  }
  const inner = ipaddr.fromByteArray(packed.slice(12, 16));
  /* v8 ignore next 1 —— 4 字节输入恒为 IPv4，这一支只为让 TS 从联合类型收窄 */
  const ipv4 = inner instanceof ipaddr.IPv4 ? inner : inner.toIPv4Address();
  return { address: ipv4.toString(), range: ipv4.range() };
}

/**
 * 把地址归约成「最终按谁的 range 判定」。
 *
 * ipaddr.js 对 IPv4-mapped 与 NAT64 地址报的 range 分别是 `ipv4Mapped` 与 `rfc6052`，
 * 都不是 `unicast`。若先判 `range() !== "unicast"`，就会把 `::ffff:93.184.216.34`
 * （内嵌的是公网地址）连同 `::ffff:127.0.0.1` 一起拒掉 —— 所以「按内嵌 IPv4 重判」
 * 必须做成**换算**而不是**附加检查**：先剥出内嵌 IPv4，再拿它的 range 去判。
 *
 * @param address - 地址字面量
 * @returns 用于判定的 range；无法解析时给一个必然被拒的哨兵
 */
function effectiveRange(address: string, table: readonly Nat64Prefix[]): string {
  const { value } = tryParse(address);
  if (value === undefined) {
    return UNPARSABLE;
  }
  if (value instanceof ipaddr.IPv6 && value.range() === "ipv4Mapped") {
    return value.toIPv4Address().range();
  }
  // 关键：不能只对 ipaddr 标成 rfc6052 的地址查前缀表。标准化前缀恰好落在 rfc6052 段里，
  // 但**运营商自建前缀通常落在 unicast 段**（例如 2001:4860:4860::/96）。只按 range 筛就会
  // 完全跳过它们，藏在里面的私网 IPv4 会被当成普通公网 IPv6 放行。所以这里对**所有** IPv6
  // 都查一次前缀表，命中就改用内嵌 IPv4 的 range。
  if (value instanceof ipaddr.IPv6) {
    const inner = embeddedV4(value, table);
    if (inner !== null) {
      return inner.range;
    }
    const compat = ipv4Compatible(value);
    if (compat !== null) {
      return compat.range;
    }
    // 没有命中显式 /96 的本地用途地址不可分类；ipaddr.js 对它报 unicast，直接
    // 返回会让 64:ff9b:1::/48 里的地址按普通公网 IPv6 放行。
    if (value.match(LOCAL_USE_NAT64, LOCAL_USE_NAT64_BITS)) {
      return "rfc8215-local-use";
    }
  }
  return value.range();
}

/**
 * 判定一个地址是否可抓。解析失败一律按不可抓处理。
 *
 * @param address - 地址字面量
 * @returns 是否为公网地址
 */
function isPublicAddress(address: string, table: readonly Nat64Prefix[]): boolean {
  return effectiveRange(address, table) === UNICAST;
}

/**
 * 把 IPv4 点分地址折成一个整数，便于做区间比较。
 *
 * @param parsed - 已解析的 IPv4 地址
 * @returns 32 位无符号值
 */
function ipv4ToLong(parsed: ipaddr.IPv4): number {
  return parsed.toByteArray().reduce((accumulator, byte) => accumulator * 256 + byte, 0);
}

/**
 * 判定一个 DNS 答案能否放行。
 *
 * 与 {@link isPublicAddress} 的差别只有一处：处在「解析结果不可信」的状态时，主机名的答案
 * 不再参与公网判定。该放宽**只作用于这里**——字面量不走这条路径，`isPublicAddress` 始终
 * 按严格规则判。
 *
 * @param address - 解析得到的地址
 * @param table - NAT64 前缀表
 * @param pools - 本次可用于放宽的合成池（手动段 ∪ 自动检测命中的那一池）
 * @returns 是否放行
 */
function isAcceptableAnswer(
  address: string,
  table: readonly Nat64Prefix[],
  pools: readonly SyntheticRange[],
): boolean {
  if (isPublicAddress(address, table)) {
    return true;
  }
  const parsed = tryParse(address).value;
  if (!(parsed instanceof ipaddr.IPv4)) {
    return false;
  }
  const value = ipv4ToLong(parsed);
  return pools.some(({ first, last }) => value >= first && value <= last);
}

/** 一段 IPv4 的闭区间；合成段判定只在这一层做数值比较，不碰 ipaddr 的网络类型。 */
interface SyntheticRange {
  readonly first: number;
  readonly last: number;
}

/**
 * 已知的 fake-IP 落池，放宽到它的**整段**。
 *
 * 只列**不可能是真实公网目标**的段：私网、回环、链路本地一个都不在表内——那正是 SSRF 要打的，
 * 放进表里等于把闸门自己拆了。
 *
 * 198.18.0.0/15 是 RFC 2544 的基准测试段（clash / mihomo 的 fake-ip 默认位置），在公网上
 * 不可路由。100.64.0.0/10 与真实内网重叠，不能自动放宽；需要时由部署方显式写进
 * `syntheticDnsRanges`。
 */
const SYNTHETIC_POOLS: readonly SyntheticRange[] = [
  {
    first: ipv4ToLong(ipaddr.IPv4.parse("198.18.0.0")),
    last: ipv4ToLong(ipaddr.IPv4.parse("198.19.255.255")),
  },
];

/**
 * 解析一条合成段 CIDR。只支持 IPv4 —— IPv6 的合成位置本就不存在，写出来也是误导。
 *
 * @param entry - CIDR 文本
 * @returns 区间；不是合法 IPv4 CIDR 时给 null
 */
function parseSyntheticRange(entry: string): SyntheticRange | null {
  let parsed: ipaddr.IPv4 | ipaddr.IPv6;
  let bits: number;
  try {
    [parsed, bits] = ipaddr.parseCIDR(entry.trim());
  } catch {
    return null;
  }
  if (!(parsed instanceof ipaddr.IPv4) || bits > 32) {
    return null;
  }
  // 区间按**网络地址**算，不按写出来的那个地址算：parseCIDR 原样返回 `10.1.2.3`，
  // 于是 `10.1.2.3/24` 会被算成 10.1.2.3–10.1.3.2（照本函数那式 `first + span - 1` 算出的
  // 终值），下界抬走块首、上界越出整段。用户写 CIDR 的意思是那一段，边界就该是那一段。
  const span = 2 ** (32 - bits);
  const first = Math.floor(ipv4ToLong(parsed) / span) * span;
  return { first, last: first + span - 1 };
}

/** 检测合成解析器时用的控制域名：与用户的目标无关，答案只反映解析器本身的行为。 */
const CONTROL_HOSTS: readonly string[] = ["example.com", "www.iana.org", "www.wikipedia.org"];

/**
 * 判断当前解析器是不是在合成地址，并给出要放宽到的那**一个**池。
 *
 * 依据是 fake-ip 的指纹：**所有**主机名都被指到同一个非公网段里。实测在一台开着 TUN +
 * fake-ip 的机器上，example.com / github.com / wikipedia.org / echarts.apache.org /
 * www.apple.com 全部落在 198.18.0.0/15 内且互不相同，而 IP 字面量原样不动。
 *
 * 三个控制域名只用来**判定模式**，**不用来推断池的大小**。它们是按名字哈希散列的答案，
 * 跨度纯属偶然：实测三个样本落在 .126/.134/.135，跨度 10——按「覆盖样本的最小 2 的幂块」
 * 切出来是 198.18.0.112..127 这么个 /28，于是 `www.iana.org`、`www.wikipedia.org`、
 * `github.com`、`opencode.ai` 全被挡在门外，**连自己的控制域名都过不去**。三个样本不含
 * 任何池大小的信息，拿它估大小必然得到一个碰运气的小切片。
 *
 * 所以改成：每个控制域名都至少有一个答案，全部答案都落在**同一个**已知合成池里，就放宽到
 * 那个池的**整段**。clash/mihomo 默认落 198.18.0.0/15（RFC 2544 基准测试段）；自建配置
 * 可以是别的段——那种由 `syntheticDnsRanges` 兜底。
 *
 * 100.64.0.0/10 同时是 Tailscale 等真实内网常用的 CGNAT 段，不能仅凭控制答案自动放宽；
 * 部署方确有需要时必须显式写进 `syntheticDnsRanges`。
 *
 * 放宽到整段是安全的，因为 198.18.0.0/15 不是公网可路由段，也不是 SSRF 的常见目标段；
 * 私网、回环与链路本地都不在表里。
 *
 * @param resolve - 解析器
 * @param table - NAT64 前缀表
 * @returns 要放宽到的池；判否时为空数组
 */
async function detectSyntheticResolver(
  resolve: ResolveAddresses,
  table: readonly Nat64Prefix[],
): Promise<readonly SyntheticRange[]> {
  const answers = await Promise.all(
    CONTROL_HOSTS.map(async (host) => {
      try {
        return await resolve(host);
      } catch {
        return [] as readonly string[];
      }
    }),
  );
  // 每个控制域名都要有答案：只校验总数时，一个域名回三条、另外两个解析失败也能凑够 3，
  // 那三条同源答案不构成「所有主机名都被指到同一个池」的指纹。
  if (answers.some((addresses) => addresses.length === 0)) {
    return [];
  }
  const flat = answers.flat();
  // 全指向同一处（解析器坏了）不当成 fake-ip：判否只让闸门维持最严，不会误放行。
  if (new Set(flat).size < 2) {
    return [];
  }
  if (!flat.every((address) => !isPublicAddress(address, table))) {
    return [];
  }
  const longs: number[] = [];
  for (const address of flat) {
    const parsed = tryParse(address).value;
    if (!(parsed instanceof ipaddr.IPv4)) {
      return [];
    }
    longs.push(ipv4ToLong(parsed));
  }
  // 全部答案必须落在**同一个**池：跨池分流（或有一部分落在池外）都不构成单一合成池的指纹。
  const pool = SYNTHETIC_POOLS.find((candidate) =>
    longs.every((value) => value >= candidate.first && value <= candidate.last),
  );
  return pool === undefined ? [] : [pool];
}

/**
 * 判断 hostname 是否是 IP 字面量（而非需要 DNS 的名字）。
 *
 * @param hostname - URL 的 hostname
 * @returns 是否为 IP 字面量
 */
function isIpLiteral(hostname: string): boolean {
  return tryParse(stripBrackets(hostname)).ok;
}

/**
 * authority 里不该出现的字符：反斜杠与 C0 控制字符。
 *
 * WHATWG URL 把 http/https 的 `\` 当路径分隔符，libcurl 按 RFC 3986 不当。对
 * `http://a.example\@127.0.0.1/` 这类串，两边读出的 host 完全不同：闸门看到的是
 * `a.example`，真正建连的却是 `127.0.0.1`。authority 里本来就不该有反斜杠或控制字符，
 * 整类拒掉比逐个枚举差分形态省事，也不用担心以后 WHATWG 或 curl 改规则时又冒出新形态。
 */
function isAuthorityAmbiguity(char: string): boolean {
  /* v8 ignore next -- 调用方是 split("") 的结果，不会产出空串，这个兜底到不了 */
  const code = char.codePointAt(0) ?? 0;
  // 31 是最后一个 C0 控制字符（空格是 32），127 是 DEL。用十进制是因为十六进制大小写
  // 在 formatter 与 lint 之间来回翻。
  return char === "\\" || code <= 31 || code === 127;
}

/**
 * 取原始串里的 authority 段（scheme 之后、path/query/fragment 之前）。
 *
 * 必须切原始串而不是 `new URL` 的结果 —— 后者已经按 WHATWG 规则重写过了，那正是差分
 * 的来源。
 *
 * @param input - 原始 URL
 * @returns authority 文本；没有 `://` 时返回整串
 */
function authorityOf(input: string): string {
  const schemeEnd = input.indexOf("://");
  const rest = schemeEnd === -1 ? input : input.slice(schemeEnd + 3);
  const end = rest.search(AUTHORITY_END);
  return end === -1 ? rest : rest.slice(0, end);
}

/**
 * 摘掉串首 authority 里的 userinfo；没有 scheme 的裸代理也按同一套规则处理。
 *
 * @param text - 已去掉嵌套 URL userinfo 与 opaque userinfo 的文本
 * @returns 已摘掉 authority userinfo 的文本
 */
function redactStandaloneAuthority(text: string): string {
  const scheme = URI_SCHEME.exec(text);
  const schemeName = scheme?.groups?.["scheme"]?.toLowerCase();
  if (scheme !== null && (schemeName === undefined || !NON_AUTHORITY_SCHEMES.has(schemeName))) {
    // `scheme:user@host` 会被解析器读成 scheme + path；authority 落在 path 的第一段。
    // 带端口的代理丢掉被误读的 scheme；没有端口的自定义 URI 保留 scheme。
    const rest = text.slice(scheme[0].length);
    const slash = rest.indexOf("/");
    const authority = slash === -1 ? rest : rest.slice(0, slash);
    const at = authority.lastIndexOf("@");
    if (at === -1) {
      return text;
    }
    const host = authority.slice(at + 1);
    const tail = slash === -1 ? "" : rest.slice(slash);
    const keepScheme = !host.includes(":") && !host.startsWith("[");
    return `${keepScheme ? scheme[0] : ""}${host}${tail}`;
  }
  if (scheme !== null) {
    // `mailto:` 这类 opaque URI 的 `@` 是地址本身，不能按 authority 处理。
    return text;
  }
  // 无 scheme：`user:pass@host/path` 与协议相对 `//user:pass@host/path`。
  // `@` 之前没有 `/` 才按 userinfo 处理，否则那是路径里的普通 `@`，抹掉反而让文案失真。
  const at = text.indexOf("@");
  const authorityStart = text.startsWith("//") ? 2 : 0;
  if (at > authorityStart && !text.slice(authorityStart, at).includes("/")) {
    return `${text.slice(0, authorityStart)}***@${text.slice(at + 1)}`;
  }
  return text;
}

/**
 * 给模型看的 URL：抹掉 userinfo、查询串与片段里的凭据。
 *
 * 报错文本会被写进会话日志与模型上下文，而 `https://user:pass@host` 里的口令、
 * `?access_token=…` 与 `#id_token=…` 都会跟着泄露。查询串与片段的参数名判据和
 * py/redact.py 同源；无 scheme 的 `user:pass@host` 形态也要盖到 —— `new URL` 会把它
 * 读成 scheme，按 `://` 写的正则抓不到那一段。
 *
 * @param input - 原始 URL 或包含 URL 的日志文本
 * @returns 脱敏后的串；没有凭据时原样返回
 */
export function redactUrlSecrets(input: string): string {
  // 前导空白先去掉再判：`^` 锚点的正则对「  https://user:pw@…」不命中，口令会原样进文案。
  const trimmed = input.trimStart();
  const lead = input.slice(0, input.length - trimmed.length);
  const stripped = trimmed
    .replaceAll(URL_USERINFO, "$<scheme>***@")
    .replaceAll(PROTOCOL_RELATIVE_USERINFO, (_whole: string, prefix: string) => `${prefix}//***@`);
  const redacted = redactStandaloneAuthority(redactOpaqueUserinfo(stripped));
  return `${lead}${redactQueryFragments(redactPathParams(redacted))}`.replaceAll(CONTROL_CHARS, "");
}

/**
 * 默认 DNS 解析器：一次 lookup 取齐 A 与 AAAA。
 *
 * 为什么一次取全而不是先 A 后 AAAA：只查 A 会漏掉「A 记录是公网、AAAA 指向 NAT64
 * 内网」这种把流量导到私网的配置；一次拿全再整体判定更严。
 *
 * @param hostname - 主机名
 * @returns 解析到的地址字面量
 */
async function resolveWithNodeDns(hostname: string): Promise<readonly string[]> {
  const { lookup } = await import("node:dns/promises");
  const found = await lookup(hostname, { all: true });
  return found.map((entry) => entry.address);
}

/**
 * 给一个 Promise 加超时；到点以带说明的 Error 拒绝。
 *
 * 底层操作（getaddrinfo）不可中止：到点后它仍在后台跑完，这里只是不再等它。
 * 竞速骨架（计时器两端都清、`Promise.withResolvers` 落笔）由 shared
 * `./tool` 的 `raceTimeout` 提供；拒绝文案（label 拼串）是本仓自己的措辞，留在回调里。
 *
 * @param promise - 要等的那次操作
 * @param timeoutMs - 超时毫秒数
 * @param label - 超时消息开头的操作名
 * @returns 带超时保护的同一个结果
 */
async function withTimeout<Value>(
  promise: Promise<Value>,
  timeoutMs: number,
  label: string,
): Promise<Value> {
  return raceTimeout(
    promise,
    timeoutMs,
    () => new Error(`${label} timed out after ${timeoutMs}ms`),
  );
}

/**
 * 建一个 URL 策略。
 *
 * @param options - 策略参数
 * @returns 带 `screen` / `verify` / `isPublicAddress` 的策略对象
 */
export function createUrlPolicy(options: UrlPolicyOptions): UrlPolicy {
  const { maxUrlLength } = options;
  const resolveTimeoutMs = options.resolveTimeoutMs ?? RESOLVE_TIMEOUT_MS;
  const resolve: ResolveAddresses = (hostname) =>
    withTimeout(
      (options.resolve ?? resolveWithNodeDns)(hostname),
      resolveTimeoutMs,
      `DNS lookup for ${hostname}`,
    );
  const table = buildNat64Table([...DEFAULT_NAT64_PREFIXES, ...(options.nat64Prefixes ?? [])]);
  const allowed = new Set(
    (options.allowHosts ?? []).map((host) => stripBrackets(host.trim().toLowerCase())),
  );
  // 合成段的手动兜底；自动检测才是主路径，见 detectSyntheticResolver。
  // 写错的段直接丢掉而不是让插件起不来：它只是兜底，坏了退化成「维持最严」而不是崩溃。
  const manualRanges = (options.syntheticRanges ?? [])
    .map((entry) => parseSyntheticRange(entry))
    .filter((range) => range !== null);
  // 检测只做一次并缓存：它要额外解析三个控制域名，而每个 URL 都会走到这里。
  let detected: Promise<readonly SyntheticRange[]> | undefined;

  /**
   * 只做不需要 DNS 的检查。
   *
   * @param input - 原始 URL
   * @returns 判定结论
   */
  const screen = (input: string): UrlVerdict => {
    if (input.length > maxUrlLength) {
      return {
        ok: false,
        reason: "too-long",
        message: `URL exceeds the maximum length of ${maxUrlLength}`,
      };
    }
    if (
      authorityOf(input)
        .split("")
        .some((char) => isAuthorityAmbiguity(char))
    ) {
      return {
        ok: false,
        reason: "ambiguous-authority",
        message: "URL authority contains a backslash or a control character",
      };
    }
    let url: URL;
    try {
      url = new URL(input);
    } catch {
      return {
        ok: false,
        reason: "invalid-url",
        message: `invalid URL: ${redactUrlSecrets(input)}`,
      };
    }
    if (!ALLOWED_PROTOCOLS.has(url.protocol)) {
      return {
        ok: false,
        reason: "scheme-not-allowed",
        message: `unsupported URL scheme "${url.protocol}" (only http and https are allowed)`,
      };
    }
    if (url.username.length > 0 || url.password.length > 0) {
      return {
        ok: false,
        reason: "credentials-not-allowed",
        message: "credentials in URLs are not allowed",
      };
    }
    return { ok: true, url };
  };

  /**
   * 补做 DNS 与地址判定。
   *
   * @param input - 原始 URL
   * @returns 判定结论
   */
  const verify = async (input: string): Promise<UrlVerdict> => {
    const screened = screen(input);
    if (!screened.ok) {
      return screened;
    }
    const { url } = screened;
    const literal = isIpLiteral(url.hostname);
    let addresses: readonly string[];
    if (literal) {
      addresses = [stripBrackets(url.hostname)];
    } else {
      try {
        addresses = await resolve(url.hostname);
      } catch (error) {
        return {
          ok: false,
          reason: "resolve-failed",
          message: `failed to resolve host: ${url.hostname} (${String(error)})`,
        };
      }
    }
    if (addresses.length === 0) {
      return {
        ok: false,
        reason: "no-address",
        message: `host resolved to no addresses: ${url.hostname}`,
      };
    }
    // 显式放行的主机名：跳过公网判定。与 Python 侧 guard.py 的 ALLOWED_HOSTS 同一份配置，
    // 两边同解——否则 Host 侧会先把用户明确放行的目标拦掉。
    if (allowed.has(stripBrackets(url.hostname.toLowerCase()))) {
      return screened;
    }
    // 合成解析下，主机名的答案不是任何真实目标——按它判公网等于判了个不存在的东西。
    // 检测到就放宽（IP 字面量不走这条路，`literal` 一票否决）。手动白名单是兜底。
    // 先用手动白名单判一遍：全公网或已被手动段覆盖时直接返回，不为一个普通 URL
    // 额外解析三个控制域名（控制域名不可达时还会把首个请求拖到 DNS 超时）。
    const rejectPrivate = (offender: string): UrlVerdict => ({
      ok: false,
      reason: "private-address",
      message: `host resolves to a non-public address (${offender}): ${url.hostname}`,
    });
    if (literal || addresses.every((address) => isAcceptableAnswer(address, table, manualRanges))) {
      const offender = literal
        ? addresses.find((address) => !isAcceptableAnswer(address, table, []))
        : undefined;
      return offender === undefined ? screened : rejectPrivate(offender);
    }
    const detectedPools = await (detected ??= detectSyntheticResolver(resolve, table));
    const pools = [...manualRanges, ...detectedPools];
    const offender = addresses.find((address) => !isAcceptableAnswer(address, table, pools));
    return offender === undefined ? screened : rejectPrivate(offender);
  };

  return { screen, verify, isPublicAddress: (address: string) => isPublicAddress(address, table) };
}
