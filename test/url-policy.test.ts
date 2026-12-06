// dsh-scrapling/test/url-policy.test.ts —— URL 安全策略。
//
// 这是安全边界，所以用例按「攻击面」组织而不是按函数组织：每一类绕过手法都要有一条
// 钉死的用例。DNS 全部走注入的假解析器，不碰真实网络。

import { describe, expect, it } from "vitest";
import { createUrlPolicy, redactUrlSecrets } from "../lib/url-policy.ts";
import type { BlockReason, ResolveAddresses, UrlPolicy, UrlVerdict } from "../lib/url-policy.ts";

/** 用例里反复用到的主机名与目标 URL。 */
const HOST = "example.com";
const HOME_URL = `https://${HOST}/`;

/** 公网示例地址。 */
const PUBLIC_V4 = "93.184.216.34";

/** 上面那份策略用的 URL 长度上限；与部署默认值一致，避免与 NAT64 判定混在一起看。 */
const NAT64_MAX_URL_LENGTH = 2048;

/**
 * 造一份只改 NAT64 前缀表的策略。
 *
 * 提在模块级而不是用例内：它不捕获任何东西，写在用例体里会被
 * consistent-function-scoping 判成该外移。
 *
 * @param prefixes - 声明为 NAT64 的 IPv6 前缀
 * @returns 策略实例
 */
function withPrefixes(prefixes: readonly string[]): UrlPolicy {
  return createUrlPolicy({ maxUrlLength: NAT64_MAX_URL_LENGTH, nat64Prefixes: [...prefixes] });
}

/** 一段公网 IPv6 前缀：NAT64 的 /40、/56 两档只能经部署声明的前缀生效。 */
const PUBLIC_V6_PREFIX = "2a00:1450::/56";

/** 命中私网判定时的原因码，出现多次故抽常量。 */
const PRIVATE = "private-address";

/** 命中 scheme 判定时的原因码，出现多次故抽常量。 */
const SCHEME = "scheme-not-allowed";

/** IPv6 文档段（RFC 3849）：用来试「白名单里的 IPv6 条目」这一类不参与判定的前缀。 */
const DOC_V6_CIDR = "2001:db8::/32";

/** authority 歧义判定时的原因码，出现多次故抽常量。 */
const AMBIGUOUS_AUTHORITY = "ambiguous-authority";

/**
 * 取被拒时的原因码；结论是放行就直接让用例炸掉。
 *
 * @param verdict - 策略判定结论
 * @returns 被拒原因码
 */
function reasonOf(verdict: UrlVerdict): BlockReason {
  if (verdict.ok) {
    throw new Error(`expected a blocked verdict, but ${verdict.url.href} was allowed`);
  }
  return verdict.reason;
}

/**
 * 取放行时的 URL；被拒就直接炸掉。
 *
 * @param verdict - 策略判定结论
 * @returns 放行的 URL
 */
function allowedUrl(verdict: UrlVerdict): URL {
  if (!verdict.ok) {
    throw new Error(`expected an allowed verdict, but got ${verdict.reason}`);
  }
  return verdict.url;
}

/**
 * 按给定地址表造一个假解析器；表里没有的主机名按解析失败处理。
 *
 * @param answers - 地址表，键是主机名
 * @returns 解析器
 */
function resolverFrom(answers: Record<string, readonly string[]>): ResolveAddresses {
  return async (hostname) => {
    const found = answers[hostname];
    if (found === undefined) {
      throw new Error(`ENOTFOUND ${hostname}`);
    }
    return found;
  };
}

/**
 * 建一个走假 DNS 的策略。
 *
 * @param answers - 假解析器返回的地址表；键是主机名
 * @returns 策略对象
 */
function policyWith(answers: Record<string, readonly string[]>): UrlPolicy {
  const resolve = resolverFrom(answers);
  return createUrlPolicy({
    maxUrlLength: 2048,
    resolve,
  });
}

/** 默认策略：example.com 解析到公网 IPv4。 */
function defaultPolicy(): UrlPolicy {
  return policyWith({ [HOST]: [PUBLIC_V4] });
}

describe("无需 DNS 的检查", () => {
  it("放行正常 http/https", () => {
    const policy = defaultPolicy();

    expect(allowedUrl(policy.screen("http://example.com/a")).pathname).toBe("/a");
    expect(policy.screen("https://example.com/a?b=1").ok).toBe(true);
  });

  it("拒绝非 http/https scheme（file/ftp/gopher）", () => {
    const policy = defaultPolicy();
    for (const input of ["file:///etc/passwd", "ftp://example.com/x", "gopher://example.com"]) {
      expect(reasonOf(policy.screen(input))).toBe(SCHEME);
    }
  });

  it("拒绝 URL 内嵌凭据", () => {
    expect(reasonOf(defaultPolicy().screen("http://user:pass@example.com/"))).toBe(
      "credentials-not-allowed",
    );
  });

  it("拒绝无法解析的 URL", () => {
    expect(reasonOf(defaultPolicy().screen("not a url"))).toBe("invalid-url");
  });

  it("拒绝超长 URL", () => {
    const long = `http://example.com/${"a".repeat(2048)}`;

    expect(reasonOf(defaultPolicy().screen(long))).toBe("too-long");
  });

  it("authority 里的反斜杠、C0 控制字符与 DEL 三类歧义都拒", () => {
    // Node 的 WHATWG 解析把 `\` 当路径分隔符、把控制字符直接删掉，libcurl 按 RFC 3986 两者都
    // 保留 —— 同一个串在两侧落到不同主机上，`@` 前成了 userinfo 而建连的是后面那个内网地址。
    // host.test.ts 从工具入口钉过反斜杠那一类；这三枚字符本身归策略层判，逐类钉在这里。
    const observed = (
      [
        ["反斜杠", String.raw`http://a.example\@127.0.0.1/x`],
        ["C0 控制字符", "http://a.example\u0001@127.0.0.1/x"],
        ["DEL", "http://a.example\u007F@127.0.0.1/x"],
      ] as const
    ).map(([label, sneaky]) => [label, reasonOf(defaultPolicy().screen(sneaky))]);

    expect(observed).toStrictEqual([
      ["反斜杠", AMBIGUOUS_AUTHORITY],
      ["C0 控制字符", AMBIGUOUS_AUTHORITY],
      ["DEL", AMBIGUOUS_AUTHORITY],
    ]);
  });

  it("任何端口都放行（与 dsh 内置同取舍，本插件不提供端口白名单）", () => {
    const policy = defaultPolicy();

    expect(policy.screen("https://example.com:443/x").ok).toBe(true);
    expect(policy.screen("http://example.com:8080/x").ok).toBe(true);
    expect(policy.screen("http://example.com:6379/x").ok).toBe(true);
  });
});

/** 非公网但**不在**已知合成池里的答案：合成模式下也必须照旧判拒。 */
const NON_POOL_PRIVATE: readonly string[] = [
  "127.0.0.1",
  "10.0.0.5",
  "192.168.1.1",
  "169.254.169.254",
];

/** 检测场景里用的目标主机名（控制域名之外）。 */
const TARGET_HOST = "target.test";

describe("地址判定", () => {
  it("放行公网 ipv4", () => {
    expect(defaultPolicy().isPublicAddress(PUBLIC_V4)).toBe(true);
  });

  it("拒绝各类私网与保留地址", () => {
    const policy = defaultPolicy();
    for (const address of [
      ...NON_POOL_PRIVATE,
      "172.16.0.1",
      "0.0.0.0",
      "100.64.0.1",
      "224.0.0.1",
      "255.255.255.255",
    ]) {
      expect(policy.isPublicAddress(address)).toBe(false);
    }
  });

  it("拒绝 ipv6 回环 / 唯一本地 / 链路本地", () => {
    const policy = defaultPolicy();
    for (const address of ["::1", "fc00::1", "fe80::1", "::"]) {
      expect(policy.isPublicAddress(address)).toBe(false);
    }
  });

  it("ipv4-mapped ipv6 按内嵌 ipv4 重判（::ffff:127.0.0.1 必须拒）", () => {
    const policy = defaultPolicy();

    expect(policy.isPublicAddress("::ffff:127.0.0.1")).toBe(false);
    expect(policy.isPublicAddress(`::ffff:${PUBLIC_V4}`)).toBe(true);
  });

  it("nat64 里藏的非公网地址必须拒（::ffff 之外的绕过手法）", () => {
    const policy = defaultPolicy();

    // /96：内嵌 IPv4 就是最后四个字节，这里是 127.0.0.1。
    expect(policy.isPublicAddress("64:ff9b::7f00:1")).toBe(false);
    // RFC 8215 的 64:ff9b:1::/48 是本地用途前缀，明确不得假定其中 IPv4 的存在与
    // 位置：默认表不能按 /48 抽 IPv4，只能整体判拒——哪怕内嵌位看起来像公网。
    expect(policy.isPublicAddress("64:ff9b:1:a00:0:100::")).toBe(false);
    expect(policy.isPublicAddress("64:ff9b:1:808:8:800::")).toBe(false);
  });

  it("nat64 里藏的公网地址放行", () => {
    expect(defaultPolicy().isPublicAddress("64:ff9b::5db8:d818")).toBe(true);
  });

  it("本地用途 /48 只有显式 /96 才能归约", () => {
    const policy = createUrlPolicy({
      maxUrlLength: NAT64_MAX_URL_LENGTH,
      nat64Prefixes: ["64:ff9b:1:5db8::/96"],
    });

    // 显式 /96 的布局是 RFC 6052 的最后一组四字节：5.184.216.24 是公网。
    expect(policy.isPublicAddress("64:ff9b:1:5db8::5db8:d818")).toBe(true);
    expect(policy.isPublicAddress("64:ff9b:1:5db8::c0a8:101")).toBe(false);
  });

  it("显式声明本地用途 /48 时被忽略而不是按 RFC 6052 误解析", () => {
    const policy = createUrlPolicy({
      maxUrlLength: NAT64_MAX_URL_LENGTH,
      nat64Prefixes: ["64:ff9b:1::/48"],
    });

    expect(policy.isPublicAddress("64:ff9b:1:a00:0:100::")).toBe(false);
  });

  it("nat64 的 /40 /56 两档按 RFC 6052 的 u 字节布局取内嵌 ipv4", () => {
    // 这两档的内嵌 IPv4 被下标 8 的 u 字节从中间切成两段：前半段在 u 之前、后半段在 u
    // 之后。按起点连续切 4 字节会把 u 当成 IPv4 的一位、并漏掉最后一位 —— /56 下
    // 192.168.1.1 会被读成 192.0.168.1（公网），那正是 SSRF 的绕过路子。
    // 期望值按 RFC 6052 §2.2 的布局独立算出，不从实现派生。

    // /56 与 /40 只能经部署声明的前缀生效，所以前缀取一段公网 IPv6 —— 否则 IPv6 层就先
    // 被判私网，根本走不到 NAT64 这条分支。
    expect(withPrefixes([PUBLIC_V6_PREFIX]).isPublicAddress("2a00:1450:0:c0:a8:101::")).toBe(false);
    expect(withPrefixes([PUBLIC_V6_PREFIX]).isPublicAddress("2a00:1450:0:ac:14:101::")).toBe(false);
    expect(withPrefixes(["2a00:1450::/40"]).isPublicAddress("2a00:1450:a:102:3::")).toBe(false);

    // 内嵌公网 IPv4 时照旧放行，不能把整段一刀切掉。
    expect(withPrefixes([PUBLIC_V6_PREFIX]).isPublicAddress("2a00:1450:0:5d:b8:d822::")).toBe(true);
  });

  it("ipv4-compatible（::/96）按内嵌 ipv4 重判，ipaddr 对这一段报的是 unicast", () => {
    const policy = defaultPolicy();

    // ::7f00:1 就是 ::127.0.0.1。不换算的话 ipaddr.js 把它当普通公网 IPv6，SSRF 直接绕过。
    expect(policy.isPublicAddress("::7f00:1")).toBe(false);
    expect(policy.isPublicAddress("::a00:1")).toBe(false);
    expect(policy.isPublicAddress("::7f00:2")).toBe(false);
    // 内嵌公网 IPv4 时仍然放行，不能把整段一刀切掉。
    expect(policy.isPublicAddress("::5db8:d818")).toBe(true);
  });

  it(":: 与 ::1 仍按它们自己的 range 拒掉，换算不该误伤", () => {
    const policy = defaultPolicy();

    expect(policy.isPublicAddress("::")).toBe(false);
    expect(policy.isPublicAddress("::1")).toBe(false);
  });

  it("解析不了的字面量按不可抓处理", () => {
    expect(defaultPolicy().isPublicAddress("not-an-ip")).toBe(false);
  });
});

describe("带 DNS 的整体判定", () => {
  it("公网主机放行", async () => {
    const verdict = await defaultPolicy().verify("https://example.com/page");

    expect(allowedUrl(verdict).hostname).toBe(HOST);
  });

  it("整张答案表都在公网时放行", async () => {
    const policy = policyWith({ [HOST]: [PUBLIC_V4, "2606:2800:220:1::1"] });
    const verdict = await policy.verify(HOME_URL);

    expect(verdict.ok).toBe(true);
  });

  it("答案表里混入一条私网就整体拒绝（防 DNS 轮询绕过）", async () => {
    const policy = policyWith({ [HOST]: [PUBLIC_V4, "127.0.0.1"] });
    const verdict = await policy.verify(HOME_URL);

    expect(reasonOf(verdict)).toBe(PRIVATE);
  });

  it("解析失败按拒绝处理", async () => {
    const verdict = await policyWith({}).verify("https://nope.invalid/");

    expect(reasonOf(verdict)).toBe("resolve-failed");
  });

  it("解析挂起时按超时拒绝，不等到调用方的工具超时", async () => {
    // 系统解析器停摆时 lookup 永不返回：策略要在自己的超时点上给出 resolve-failed，
    // 而不是让宿主侧的工具超时（默认 120s）来收场。期望值独立写明：原因码
    // resolve-failed，消息里带着「timed out after 20ms」与本策略配置的超时值。
    const policy = createUrlPolicy({
      maxUrlLength: NAT64_MAX_URL_LENGTH,
      resolve: () => Promise.withResolvers<readonly string[]>().promise,
      resolveTimeoutMs: 20,
    });
    const verdict = await policy.verify(HOME_URL);

    expect(reasonOf(verdict)).toBe("resolve-failed");

    const detail = verdict.ok ? "(allowed)" : verdict.message;

    expect(detail).toContain("timed out after 20ms");
  });

  it("解析器正常返回时超时包装不误伤", async () => {
    // 成功臂也要走到：race 由解析结果先落定，计时器被清掉，判定照常放行。
    const policy = createUrlPolicy({
      maxUrlLength: NAT64_MAX_URL_LENGTH,
      resolve: async (hostname) => (hostname === HOST ? [PUBLIC_V4] : []),
      resolveTimeoutMs: 2000,
    });
    const verdict = await policy.verify(HOME_URL);

    expect(verdict.ok).toBe(true);
  });

  it("解析出空表按拒绝处理", async () => {
    const verdict = await policyWith({ "empty.test": [] }).verify("https://empty.test/");

    expect(reasonOf(verdict)).toBe("no-address");
  });

  it("ip 字面量不查 dns 直接判（127.0.0.1 与 ::1 都要拒）", async () => {
    const policy = policyWith({});

    expect(reasonOf(await policy.verify("http://127.0.0.1:8080/admin"))).toBe(PRIVATE);
    expect(reasonOf(await policy.verify("http://[::1]:8080/admin"))).toBe(PRIVATE);

    const meta = await policy.verify("http://169.254.169.254/latest/meta-data/");

    expect(reasonOf(meta)).toBe(PRIVATE);
  });

  it("公网 ip 字面量直接放行", async () => {
    const policy = policyWith({});
    const verdict = await policy.verify(`http://${PUBLIC_V4}/x`);

    expect(verdict.ok).toBe(true);
  });

  it("先跑 screen 的检查，不再往下走 dns", async () => {
    const verdict = await policyWith({}).verify("file:///etc/passwd");

    expect(reasonOf(verdict)).toBe(SCHEME);
  });
});

describe("默认 dns 解析器", () => {
  it("不注入 resolve 时走 node:dns，实际解析 localhost 并据此判定", async () => {
    const policy = createUrlPolicy({ maxUrlLength: 2048 });
    // localhost 在任何机器上都解析得到回环地址，因此这条用例不依赖外网：
    // 它验证的是「默认解析器确实被调用且结果被接住」，而不是解析结果是否公网。
    const verdict = await policy.verify("http://localhost:8080/");

    expect(reasonOf(verdict)).toBe(PRIVATE);
  });

  it("不注入 resolve 时走 node:dns，解析不了的主机也给得出结论且主机名原样保留", async () => {
    const policy = createUrlPolicy({ maxUrlLength: 2048 });
    // 判据只到「能给出结论」为止，刻意不断言放行与否：这台机器开着 fake-ip，解析器给**所有**
    // 主机名都回一个合成地址，连 .invalid 也解析得出来，于是走不放行那条路是正确行为。
    // 断言「解析不了就拒」等于把用例绑死在运行它的网络形状上——带通配解析器的网络里没有
    // 「解析不了」这回事；被拒时也不能钉 reason，同一个域名会落到 private-address 而不是
    // resolve-failed。resolve-failed 那条由注入 reject 的 resolve 确定性覆盖，不碰真实 DNS。
    const verdict = await policy.verify("http://this-host-does-not-exist.invalid/");
    // 放行时主机名必须原样保留（没有被悄悄换成别处）。
    const hostWhenAllowed = verdict.ok
      ? allowedUrl(verdict).hostname
      : "this-host-does-not-exist.invalid";

    expect(hostWhenAllowed).toBe("this-host-does-not-exist.invalid");
  });
});

describe("自定义 nat64 前缀", () => {
  it("把运营商自建前缀传进来后，里面的私网 ipv4 会被拒（默认前缀表挡不住）", () => {
    const noCustom = createUrlPolicy({ maxUrlLength: 2048 });
    const withCustom = createUrlPolicy({
      maxUrlLength: 2048,
      nat64Prefixes: ["2001:4860:4860::/96"],
    });
    // 2001:4860:4860::/96 + 127.0.0.1 —— 哨兵段 + 回环地址
    const crafted = "2001:4860:4860::7f00:1";

    // 默认表里没有这条前缀，ipaddr 把它当普通 IPv6 unicast，于是放行 ——
    // 这正是我们要求部署显式声明自定义前缀的原因。
    expect(noCustom.isPublicAddress(crafted)).toBe(true);
    expect(withCustom.isPublicAddress(crafted)).toBe(false);
  });

  it("自定义前缀里藏的公网 ipv4 仍然放行", () => {
    const policy = createUrlPolicy({
      maxUrlLength: 2048,
      nat64Prefixes: ["2001:4860:4860::/96"],
    });

    // + 93.184.216.34
    expect(policy.isPublicAddress("2001:4860:4860::5db8:d818")).toBe(true);
  });

  it("前缀串写坏时在构造期就抛，不留到运行期静默判错", () => {
    expect(() => createUrlPolicy({ maxUrlLength: 2048, nat64Prefixes: ["not-an-ip/96"] })).toThrow(
      /malformed NAT64 prefix/u,
    );
    expect(() => createUrlPolicy({ maxUrlLength: 2048, nat64Prefixes: ["2001:db8::/99"] })).toThrow(
      /malformed NAT64 prefix/u,
    );
    expect(() =>
      createUrlPolicy({ maxUrlLength: 2048, nat64Prefixes: ["2001:db8::/32", "10.0.0.1"] }),
    ).toThrow(/malformed NAT64 prefix/u);
  });
});

/** 放行用例的假解析器：任何主机名都解析到同一枚私网地址。 */
const privateResolve: ResolveAddresses = async () => ["10.0.0.7"];

describe("显式放行的主机名", () => {
  const resolve = privateResolve;

  it("allowHosts 的 IPv6 方括号写法与 URL.hostname 同解", async () => {
    const policy = createUrlPolicy({
      maxUrlLength: 2048,
      resolve: async () => ["127.0.0.1"],
      allowHosts: ["[::1]"],
    });

    const verdict = await policy.verify("http://[::1]/");

    expect(verdict.ok).toBe(true);
  });

  it("命中 allowHosts 时私网地址放行（与 Python 侧 ALLOWED_HOSTS 同解）", async () => {
    const policy = createUrlPolicy({ maxUrlLength: 2048, resolve, allowHosts: ["Intranet.Local"] });
    const verdict = await policy.verify("http://intranet.local/page");

    expect(verdict.ok).toBe(true);
  });

  it("主机名匹配忽略大小写", async () => {
    const policy = createUrlPolicy({ maxUrlLength: 2048, resolve, allowHosts: ["intranet.local"] });
    const verdict = await policy.verify("http://INTRANET.LOCAL/page");

    expect(verdict.ok).toBe(true);
  });

  it("名单外的私网目标照旧被拒", async () => {
    const policy = createUrlPolicy({ maxUrlLength: 2048, resolve, allowHosts: ["other.test"] });

    expect(reasonOf(await policy.verify("http://intranet.local/page"))).toBe(PRIVATE);
  });

  it("放行只跳过地址判定，scheme 与内嵌凭据照旧检查", async () => {
    const policy = createUrlPolicy({
      maxUrlLength: 2048,
      resolve,
      allowHosts: ["intranet.local"],
    });

    expect(reasonOf(await policy.verify("ftp://intranet.local/x"))).toBe(SCHEME);
    expect(reasonOf(await policy.verify("http://u:p@intranet.local/x"))).toBe(
      "credentials-not-allowed",
    );

    const withPort = await policy.verify("http://intranet.local:8080/x");

    expect(withPort.ok).toBe(true);
  });
});

/** fake-IP 的默认位置（RFC 2544 基准测试段）。 */
const FAKE_IP = "198.18.0.2";

/** TUN 客户端常见的位置（CGNAT 段）。 */
const CGNAT = "100.64.0.1";

/**
 * 建一个放行合成段的策略：解析器与 {@link policyWith} 同构，只是多打开那个开关。
 *
 * @param answers - 假解析器返回的地址表
 * @returns 策略对象
 */
function proxyPolicy(answers: Record<string, readonly string[]>): UrlPolicy {
  return createUrlPolicy({
    maxUrlLength: 2048,
    resolve: resolverFrom(answers),
    syntheticRanges: ["198.18.0.0/15", "100.64.0.0/10"],
  });
}

describe("代理合成的 DNS 答案", () => {
  it("默认关闭：合成段照旧判私网", async () => {
    const fake = await policyWith({ [HOST]: [FAKE_IP] }).verify(HOME_URL);

    expect(reasonOf(fake)).toBe(PRIVATE);

    const cgnat = await policyWith({ [HOST]: [CGNAT] }).verify(HOME_URL);

    expect(reasonOf(cgnat)).toBe(PRIVATE);
  });

  it("打开后 fake-IP 与 CGNAT 都放行", async () => {
    const fake = await proxyPolicy({ [HOST]: [FAKE_IP] }).verify(HOME_URL);

    expect(allowedUrl(fake).hostname).toBe(HOST);

    const cgnat = await proxyPolicy({ [HOST]: [CGNAT] }).verify(HOME_URL);

    expect(allowedUrl(cgnat).hostname).toBe(HOST);
  });

  it("打开后回环与私网仍然被拒——放宽只针对合成段", async () => {
    const loop = await proxyPolicy({ [HOST]: ["127.0.0.1"] }).verify(HOME_URL);

    expect(reasonOf(loop)).toBe(PRIVATE);

    const priv = await proxyPolicy({ [HOST]: ["192.168.1.1"] }).verify(HOME_URL);

    expect(reasonOf(priv)).toBe(PRIVATE);

    const meta = await proxyPolicy({ [HOST]: ["169.254.169.254"] }).verify(HOME_URL);

    expect(reasonOf(meta)).toBe(PRIVATE);
  });

  it("字面量拿不到这份放宽：URL 里写死合成段地址仍被拒", async () => {
    const verdict = await proxyPolicy({}).verify(`http://${FAKE_IP}/x`);

    expect(reasonOf(verdict)).toBe(PRIVATE);
  });

  it("合成段与公网混在一张答案表里整体放行", async () => {
    const verdict = await proxyPolicy({ [HOST]: [PUBLIC_V4, FAKE_IP] }).verify(HOME_URL);

    expect(allowedUrl(verdict).hostname).toBe(HOST);
  });
});

/** 控制域名解析出来的合成地址。真机上这三个答案是散落在池内各处的，不是挨着的。 */
const POOL: Record<string, readonly string[]> = {
  "example.com": ["198.18.0.12"],
  "www.iana.org": ["198.18.0.34"],
  "www.wikipedia.org": ["198.18.0.128"],
};

/**
 * 建一个走指定地址表、且不注入合成段白名单的策略。
 *
 * @param answers - 地址表
 * @returns 策略对象
 */
const TARGET_URL = "http://target.test/";

function detectingPolicy(answers: Record<string, readonly string[]>): UrlPolicy {
  return createUrlPolicy({ maxUrlLength: 2048, resolve: resolverFrom(answers) });
}

describe("自动识别合成解析器", () => {
  it("从控制域名学出假地址池，池内的主机名放行", async () => {
    const policy = detectingPolicy({ ...POOL, [TARGET_HOST]: ["198.18.0.77"] });
    const verdict = await policy.verify("https://target.test/");

    expect(allowedUrl(verdict).hostname).toBe(TARGET_HOST);
  });

  it("池外的私网地址照旧被拒——学出来的池不能拿来放行 localhost", async () => {
    // 这是本条防线存在的理由：代理的假地址只覆盖公网域名，本机名在同一个解析器下照样解析
    // 正确。若按「检测到就整段放行」实现，开了代理的机器上 http://localhost/ 会被一起放开。
    const policy = detectingPolicy({ ...POOL, [TARGET_HOST]: ["127.0.0.1"] });
    const verdict = await policy.verify(TARGET_URL);

    expect(reasonOf(verdict)).toBe(PRIVATE);
  });

  it("控制域名解析正常时不误判，目标解析到私网仍被拒", async () => {
    const policy = detectingPolicy({
      "example.com": [PUBLIC_V4],
      "www.iana.org": ["2606:2800:220:1::1"],
      "www.wikipedia.org": [PUBLIC_V4],
      [TARGET_HOST]: ["10.0.0.1"],
    });
    const verdict = await policy.verify(TARGET_URL);

    expect(reasonOf(verdict)).toBe(PRIVATE);
  });

  it("控制域名非公网但不落在已知池里时不误判", async () => {
    // 同样是非公网且互不相同的答案，但位置不在 198.18.0.0/15 —— 那就不是已知的合成池。
    const policy = detectingPolicy({
      "example.com": ["192.168.2.1"],
      "www.iana.org": ["192.168.2.2"],
      "www.wikipedia.org": ["192.168.2.3"],
      [TARGET_HOST]: ["198.18.0.9"],
    });

    expect(reasonOf(await policy.verify(TARGET_URL))).toBe(PRIVATE);
  });

  it("全公网答案不触发控制域名探测", async () => {
    // 探测要额外解析三个控制域名，控制域名不可达时会把首个请求拖到 DNS 超时；答案全公网
    // 时不需要这份放宽。
    const called: string[] = [];
    const policy = createUrlPolicy({
      maxUrlLength: 2048,
      resolve: async (hostname) => {
        called.push(hostname);
        if (hostname === TARGET_HOST) {
          return [PUBLIC_V4];
        }
        throw new Error(`ENOTFOUND ${hostname}`);
      },
    });

    expect(allowedUrl(await policy.verify(TARGET_URL)).hostname).toBe(TARGET_HOST);
    expect(called).toStrictEqual([TARGET_HOST]);
  });

  it("手动合成段已覆盖时同样不触发自动探测", async () => {
    const called: string[] = [];
    const policy = createUrlPolicy({
      maxUrlLength: 2048,
      syntheticRanges: ["198.18.0.0/15"],
      resolve: async (hostname) => {
        called.push(hostname);
        if (hostname === TARGET_HOST) {
          return [FAKE_IP];
        }
        throw new Error(`ENOTFOUND ${hostname}`);
      },
    });

    expect(allowedUrl(await policy.verify(TARGET_URL)).hostname).toBe(TARGET_HOST);
    expect(called).toStrictEqual([TARGET_HOST]);
  });

  it("控制域名解析不了时不误判", async () => {
    const policy = createUrlPolicy({
      maxUrlLength: 2048,
      resolve: async (hostname) => {
        if (hostname === TARGET_HOST) {
          return ["198.18.0.5"];
        }
        throw new Error(`ENOTFOUND ${hostname}`);
      },
    });
    const verdict = await policy.verify(TARGET_URL);

    expect(reasonOf(verdict)).toBe(PRIVATE);
  });

  it("只有一个控制域名回多答案、其余无答案时不误判", async () => {
    // 只校验答案总数时，一枚域名回三条、另外两枚空着也能凑够 3——同源答案不构成
    // 「所有主机名都被指到同一个池」的指纹。
    const policy = createUrlPolicy({
      maxUrlLength: 2048,
      resolve: async (hostname) => {
        if (hostname === "example.com") {
          return ["198.18.0.1", "198.18.0.2", "198.18.0.3"];
        }
        if (hostname === TARGET_HOST) {
          return ["198.18.0.9"];
        }
        return [];
      },
    });

    expect(reasonOf(await policy.verify(TARGET_URL))).toBe(PRIVATE);
  });

  it("控制答案只落在 CGNAT 时不判为合成解析器", async () => {
    // 100.64.0.0/10 同时是 Tailscale 等真实内网常用的 CGNAT 段，不能仅凭控制答案自动放宽。
    const policy = detectingPolicy({
      "example.com": ["100.64.1.1"],
      "www.iana.org": ["100.70.2.2"],
      "www.wikipedia.org": ["100.90.3.3"],
      [TARGET_HOST]: ["100.127.255.254"],
    });

    expect(reasonOf(await policy.verify(TARGET_URL))).toBe(PRIVATE);
  });

  // ↓ 下面三条是**回归用例**：早期实现按「覆盖控制答案的最小 2 的幂对齐块」切池，
  // 而控制答案是按名字哈希散列的，跨度纯属偶然。真机上三个答案是 .126/.134/.135，
  // 跨度 10 → 切出 198.18.0.112..127 这么个 /28。于是 www.iana.org 与 www.wikipedia.org
  // **自己都过不去**，github.com（.28）、opencode.ai（.61）更被挡在门外。三个样本不含任何
  // 池大小信息，拿它估大小必然得到一个碰运气的小切片。
  it("控制答案散落池内各处时，放宽到整段而不是切出一小片", async () => {
    const policy = detectingPolicy({
      "example.com": ["198.18.0.126"],
      "www.iana.org": ["198.18.0.134"],
      "www.wikipedia.org": ["198.18.0.135"],
      [TARGET_HOST]: ["198.18.0.61"],
    });

    expect(allowedUrl(await policy.verify(TARGET_URL)).hostname).toBe(TARGET_HOST);
  });

  it("散落场景下 198.19 段也放行（放宽到整段，不是到样本的最小覆盖块）", async () => {
    const policy = detectingPolicy({
      ...POOL,
      [TARGET_HOST]: ["198.19.7.9"],
    });

    expect(allowedUrl(await policy.verify(TARGET_URL)).hostname).toBe(TARGET_HOST);
  });

  it("散落场景下私网与回环仍然被拒——放宽的是已知合成池，不是所有非公网地址", async () => {
    const scattered = {
      "example.com": ["198.18.0.126"],
      "www.iana.org": ["198.18.0.134"],
      "www.wikipedia.org": ["198.18.0.135"],
    };
    const reasons = await Promise.all(
      NON_POOL_PRIVATE.map(async (answer) =>
        reasonOf(
          await detectingPolicy({ ...scattered, [TARGET_HOST]: [answer] }).verify(TARGET_URL),
        ),
      ),
    );

    expect(reasons).toStrictEqual(NON_POOL_PRIVATE.map(() => PRIVATE));
  });
});

/**
 * 建一个带着给定白名单的策略，目标主机名解析到指定地址。
 *
 * @param ranges - 合成段白名单（CIDR 文本）
 * @param targetAddress - 目标主机解析到的地址；缺省是一条**白名单之外**的私网地址
 * @returns 策略对象
 */
function withRanges(ranges: readonly string[], targetAddress = "10.0.0.1"): UrlPolicy {
  return createUrlPolicy({
    maxUrlLength: 2048,
    // 目标必须是**控制域名之外**的另一个主机：把目标地址放进控制集会让学出来的池
    // 横跨整个地址空间，测试就变成了在验证别的东西。
    resolve: resolverFrom({ ...POOL, [TARGET_HOST]: [targetAddress] }),
    syntheticRanges: ranges,
  });
}

describe("合成段白名单的解析容错", () => {
  it("写不成 CIDR 的项被丢掉，其余照常生效", async () => {
    // 目标落在**有效那一条**里面：坏项若让整张表失效（或直接抛），这句就会红。
    // 只对一条白名单之外的地址判拒，证的是「不崩溃」，不是「其余照常生效」。
    const policy = withRanges(["这不是一个 CIDR", "10.20.0.0/16"], "10.20.30.40");

    expect(allowedUrl(await policy.verify(TARGET_URL)).hostname).toBe(TARGET_HOST);
  });

  it("ipv6 的段被忽略（合成位置不会落在 IPv6 上）", async () => {
    // 两半各钉一条：IPv6 段本身不该把 IPv6 位置放宽（它不参与判定，位置仍是保留段→拒），
    // 也不该因为它前面的位置就把同表里的 IPv4 条目一起丢掉。
    const v6Only = withRanges([DOC_V6_CIDR], "2001:db8::5");

    expect(reasonOf(await v6Only.verify(TARGET_URL))).toBe(PRIVATE);

    const afterV6 = withRanges([DOC_V6_CIDR, "10.20.0.0/16"], "10.20.30.40");

    expect(allowedUrl(await afterV6.verify(TARGET_URL)).hostname).toBe(TARGET_HOST);
  });

  it("白名单全是无效项时退化成维持最严，而不是崩溃", async () => {
    const policy = withRanges(["10.0.0.0/8/8", "300.1.1.1/16"]);
    const verdict = await policy.verify(TARGET_URL);

    expect(reasonOf(verdict)).toBe(PRIVATE);
  });

  it("带主机位的 CIDR 按网络地址算，不把放行范围悄悄放大", async () => {
    // 区间按网络地址算：`10.0.0.1/16` 的意思是 10.0.0.0–10.0.255.255。不对齐时它变成
    // 10.0.0.1–10.1.0.0（按实现里那套 first + span - 1 实测），下界抬走头一个地址、上界
    // 越出整段。所以两侧各取一条**只有按网络地址算才判对**的边界地址，光比「写出来的那个
    // 地址」两种算法都放行，测不出这条判据。
    const networkStart = withRanges(["10.0.0.1/16"], "10.0.0.0");

    expect(allowedUrl(await networkStart.verify(TARGET_URL)).hostname).toBe(TARGET_HOST);

    const pastNetwork = withRanges(["10.0.0.1/16"], "10.1.0.0");

    expect(reasonOf(await pastNetwork.verify(TARGET_URL))).toBe(PRIVATE);

    // /24 那一档同理：`10.1.2.3/24` 的真实块是 10.1.2.0–10.1.2.255，不对齐是
    // 10.1.2.3–10.1.3.2。
    const blockStart = withRanges(["10.1.2.3/24"], "10.1.2.1");

    expect(allowedUrl(await blockStart.verify(TARGET_URL)).hostname).toBe(TARGET_HOST);

    const pastBlock = withRanges(["10.1.2.3/24"], "10.1.3.1");

    expect(reasonOf(await pastBlock.verify(TARGET_URL))).toBe(PRIVATE);
  });

  it("控制域名里出现 IPv6 时不学池，避免拿 IPv6 地址去比 IPv4 区间", async () => {
    const policy = createUrlPolicy({
      maxUrlLength: 2048,
      resolve: resolverFrom({
        "example.com": ["198.18.0.12"],
        "www.iana.org": ["fd00::1"],
        "www.wikipedia.org": ["198.18.0.128"],
      }),
    });
    const verdict = await policy.verify(HOME_URL);

    expect(reasonOf(verdict)).toBe(PRIVATE);
  });
});

describe("redactUrlSecrets：展示层脱敏", () => {
  it("带 scheme 的 userinfo 整段抹掉，保留 host/path", () => {
    expect(redactUrlSecrets("https://user:pw@example.com/a?b=1")).toBe(
      "https://***@example.com/a?b=1",
    );
  });

  it("只有用户名没有口令也要抹：用户名本身就是身份信息", () => {
    expect(redactUrlSecrets("http://alice@example.com/")).toBe("http://***@example.com/");
  });

  it("无 scheme 的 user:pass@host 形态（urlsplit 会读成 scheme 的那一类）", () => {
    // 与 py/redact.py 同解：没有端口时保留被误读的 scheme（`user:`），只摘 userinfo。
    expect(redactUrlSecrets("user:pass@93.184.216.34/:8080/x")).toBe("user:93.184.216.34/:8080/x");
    expect(redactUrlSecrets("user:pass@host:8080/x")).toBe("host:8080/x");
  });

  it("没有 userinfo 时原样返回", () => {
    expect(redactUrlSecrets("https://example.com/path")).toBe("https://example.com/path");
  });

  it("路径里的 @ 不当 userinfo：抹掉反而让文案失真", () => {
    expect(redactUrlSecrets("https://example.com/users/@me/profile")).toBe(
      "https://example.com/users/@me/profile",
    );
  });

  it("scheme 大小写不影响识别", () => {
    expect(redactUrlSecrets("HTTPS://u:p@example.com/")).toBe("HTTPS://***@example.com/");
  });

  it("协议相对形态 //user:pass@host 也要抹（原实现要求 scheme://，会原样放过）", () => {
    expect(redactUrlSecrets("//user:pw@example.com/a")).toBe("//***@example.com/a");
  });

  it("前导空白不挡住识别，且空白原样保留", () => {
    expect(redactUrlSecrets("  https://user:pw@example.com/")).toBe("  https://***@example.com/");
    expect(redactUrlSecrets("  //user:pw@example.com/")).toBe("  //***@example.com/");
    expect(redactUrlSecrets("  user:pw@example.com/")).toBe("  user:example.com/");
  });

  it("opaque URI 的普通邮件地址保留，像代理 userinfo 的那一段才遮", () => {
    expect(redactUrlSecrets("mailto:user@example.com")).toBe("mailto:user@example.com");
    expect(redactUrlSecrets("mailto:pass@proxy:8080")).toBe("mailto:***@proxy:8080");
    expect(redactUrlSecrets("mailto:user:pass@example.com")).toBe("mailto:***@example.com");
    expect(redactUrlSecrets("data:text/plain,user@example.com")).toBe(
      "data:text/plain,user@example.com",
    );
  });

  it("路径矩阵参数 jsessionid 也脱敏", () => {
    expect(redactUrlSecrets("https://a.test/path;jsessionid=SECRET?page=2")).toBe(
      "https://a.test/path;jsessionid=<redacted>?page=2",
    );
    expect(redactUrlSecrets("https://a.test/a;b=c")).toBe("https://a.test/a;b=c");
  });

  it("控制字符与 DEL 不原样返回", () => {
    for (const raw of [
      "http://example.com/a\nb",
      "http://example.com/a\tb",
      "\u0000http://a.test/",
    ]) {
      const out = redactUrlSecrets(raw);

      // oxlint-disable-next-line eslint/no-control-regex
      expect(out).not.toMatch(/[\u0000-\u001F\u007F]/u);
    }
  });

  it("没有 `//` 的自定义 scheme 也按同一套 authority 规则摘 userinfo", () => {
    expect(redactUrlSecrets("myapp:user@example.com/path")).toBe("myapp:example.com/path");
    expect(redactUrlSecrets("myapp:user@example.com")).toBe("myapp:example.com");
    expect(redactUrlSecrets("file:user@example.com/path")).toBe("file:example.com/path");
  });

  it("协议相对但 @ 前有路径分隔的是普通路径，不动", () => {
    expect(redactUrlSecrets("//example.com/users/@me")).toBe("//example.com/users/@me");
  });

  it("查询串里的凭据按参数名脱敏，普通参数与原分隔符保留", () => {
    expect(redactUrlSecrets("https://example.test/api?page=2&access_token=secret-value;ok=1")).toBe(
      "https://example.test/api?page=2&access_token=<redacted>;ok=1",
    );
    expect(redactUrlSecrets("https://example.test/api?token=&page=2")).toBe(
      "https://example.test/api?token=<redacted>&page=2",
    );
    expect(redactUrlSecrets("https://example.test/api?token&page=2")).toBe(
      "https://example.test/api?token&page=2",
    );
  });

  it("片段里的 OAuth 令牌与路由查询串都脱敏", () => {
    expect(redactUrlSecrets("https://example.test/cb#access_token=secret-value&state=ok")).toBe(
      "https://example.test/cb#access_token=<redacted>&state=ok",
    );
    expect(redactUrlSecrets("https://example.test/#!/list?api_key=secret-value&page=2")).toBe(
      "https://example.test/#!/list?api_key=<redacted>&page=2",
    );
  });

  it("片段第一个 ? 之前的令牌也脱敏", () => {
    expect(
      redactUrlSecrets("https://example.test/cb#access_token=secret-value&next=https://x?y=1"),
    ).toBe("https://example.test/cb#access_token=<redacted>&next=https://x?y=1");
  });

  it("片段里嵌套的 ?token 也脱敏", () => {
    expect(
      redactUrlSecrets("https://example.test/cb#/route?next=https://x?token=secret-value"),
    ).toBe("https://example.test/cb#/route?next=https://x?token=<redacted>");
    expect(redactUrlSecrets("https://example.test/cb#a?b?token=secret-value")).toBe(
      "https://example.test/cb#a?b?token=<redacted>",
    );
    expect(redactUrlSecrets("https://example.test/cb#?token=secret-value")).toBe(
      "https://example.test/cb#?token=<redacted>",
    );
  });

  it("百分号编码与加号的参数名也按同一套归一规则判", () => {
    expect(redactUrlSecrets("https://example.test/x?access%5Ftoken=secret-value")).toBe(
      "https://example.test/x?access%5Ftoken=<redacted>",
    );
    expect(redactUrlSecrets("https://example.test/x?access%2Dtoken=secret-value")).toBe(
      "https://example.test/x?access%2Dtoken=<redacted>",
    );
    expect(redactUrlSecrets("https://example.test/x?access+token=secret-value")).toBe(
      "https://example.test/x?access+token=<redacted>",
    );
  });

  it("参数名归一与 Python 侧一致：大小写、连字符、下划线与驼峰都命中", () => {
    expect(
      redactUrlSecrets(
        "https://example.test/?X-API-Key=a&clientSecret=b&sessionId=c&xAmzSecurityToken=d&sid=e",
      ),
    ).toBe(
      "https://example.test/?X-API-Key=<redacted>&clientSecret=<redacted>&sessionId=<redacted>&xAmzSecurityToken=<redacted>&sid=<redacted>",
    );
  });

  it("userinfo 与查询凭据同时出现时两处都脱敏", () => {
    expect(redactUrlSecrets("https://user:pw@example.test/api?refresh_token=secret-value")).toBe(
      "https://***@example.test/api?refresh_token=<redacted>",
    );
  });

  it("日志句子里的 URL 与畸形 URL 也不会漏掉查询凭据", () => {
    expect(redactUrlSecrets('failed: "https://example.test/api?password=secret-value" retry')).toBe(
      'failed: "https://example.test/api?password=<redacted>" retry',
    );
    expect(redactUrlSecrets("http://user:pw@[::1/x?token=secret-value")).toBe(
      "http://***@[::1/x?token=<redacted>",
    );
    expect(redactUrlSecrets("https://a.test/x?next=//user:pass@evil.test/cb")).toBe(
      "https://a.test/x?next=//***@evil.test/cb",
    );
    expect(redactUrlSecrets("https://a.test/x#next=//user:pass@evil.test/cb")).toBe(
      "https://a.test/x#next=//***@evil.test/cb",
    );
  });
});
