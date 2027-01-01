// lib/mcp-contract.ts —— MCP 模式里两侧必须逐字相同的几个名字。
//
// server 监听的 path、客户端认的 transport 名、profile 条目里的 serverName 与端口默认值，
// 一旦各写一处，setup 生成的条目就会指向一个 server 没在听的地方，而 doctor 查不出来。
//
// 本文件只导出**常量与纯函数**，不 import 任何运行期依赖：CLI 打成单文件时不能把 host.ts
// 那侧的宿主 peer 一起拖进去。放纯函数是允许的（`isMcpMode` / `mcpUrl` /
// `clientInstallCommand` 就是），只要它们不引外部模块——所以「这里能不能加逻辑」要判的是
// 有没有 import，不是有没有逻辑。

export const MCP_SERVER_NAME = "scrapling";

/** server 只认这一个路径；其余一律 `404`。 */
export const MCP_PATH = "/mcp";

/** 默认只绑回环：这一条路径不在宿主 `/api` 网关后面，没有宿主那道认证。 */
export const MCP_LISTEN_HOST = "127.0.0.1";

/** `mcpPort` 设置的默认值，也是 setup 生成 URL 时的默认端口。 */
export const DEFAULT_MCP_PORT = 39_217;

/** 宿主 mcpManager 与 dsh-mcp-client 共有的工具装载档位。 */
export const MCP_TOOL_LOADINGS = ["eager", "on-demand"] as const;
export type McpToolLoading = (typeof MCP_TOOL_LOADINGS)[number];
/** 旧配置没有这一项时保持既有行为：服务器工具直接进入工具列表。 */
export const DEFAULT_MCP_TOOL_LOADING: McpToolLoading = "eager";

/** 本插件 server 用的传输名；客户端与官方 server 的 stdio 条目靠它区分。 */
export const MCP_TRANSPORT_HTTP = "streamable-http";
export const MCP_TRANSPORT_STDIO = "stdio";

/**
 * 官方 stdio server 的启动预算。
 *
 * 宿主 mcpManager 的 schema 默认 30s（`ServerEntrySchema`），`dsh-mcp-client` 的
 * `startupTimeoutMs` 没有默认值（缺省交给底层连接）。官方 `scrapling-mcp` 是 Python 子进程：
 * 托管 venv 首次冷启要 import scrapling 与它的依赖链，慢机器上贴 30s 不是罕见事。
 * 这里给 60s，并且**动态注册与 setup 生成的手工条目用同一个值** —— 两条路各写一个数，
 * 「动态注册能用、手工条目起不来」就会成一条只有用户会遇到的差异。
 */
export const OFFICIAL_MCP_STARTUP_TIMEOUT_MS = 60_000;

/** token 只走环境变量：写进 profile 等于把它交给每个能读那个文件的人。 */
export const MCP_TOKEN_ENV = "DSH_SCRAPLING_MCP_TOKEN";

/** 宿主侧的 MCP 客户端包名；本插件不依赖它，只生成它的条目文本。 */
export const MCP_CLIENT_PACKAGE = "@deepseek-ai/dsh-mcp-client";

/**
 * 与宿主同版的那一支：安装命令与官方条目都钉它。
 *
 * npm 的 `latest` 不一定对应当前宿主支持窗口；客户端对宿主各包的 peer 是**逐字同版**。
 * 版本差一个预发布时可能出现安装完成但运行时不匹配，因此默认使用字面版本。
 *
 * 当前宿主支持窗口是 `^0.4.1-alpha.2`，默认钉版为 `0.4.1-alpha.2`，也是该范围的下界。
 * 旧预发布版本保留在放行名单中，供被 `allow-version` 显式放行的旧宿主使用。
 */
export const MCP_DEFAULT_CLIENT_PIN = "0.4.1-alpha.2";

/** 客户端允许的钉法：当前宿主线的同版客户端、获豁免旧宿主的同版客户端，或 npm 的 `next` 标签。
 *
 *  当前宿主窗口是 `^0.4.1-alpha.2`；默认值 `0.4.1-alpha.2` 是窗口下界。`0.4.1-alpha.1`、
 *  `0.4.0-rc.2`、
 *  `0.4.0-rc.1`、`0.4.0-alpha.3`、`0.4.0-alpha.2`、`0.4.0-alpha.1`、`0.3.0-rc.5`、
 *  `0.3.0-rc.4`、`0.3.0-rc.2`、
 *  `0.2.3-alpha.4`、`0.2.3-alpha.3`、`0.2.2-rc.5`、`0.2.2-rc.1` 留在名单里：旧 profile
 *  里的宿主被装载门拒掉之后，用户可以走显式风险授权 `dsh plugin allow-version` 把它放进来；
 *  放进来之后，这个宿主仍按字面 peer 拒绝装载不匹配的客户端，它要的就是同版客户端。
 *  名单为被豁免进来的旧宿主保留同版钉法；删掉对应版本，豁免路径会停在一个装不上的客户端版本上。
 *
 *  `next` 是刻意的例外：它随 npm dist-tag 漂移，可能偏离宿主线。放行它用于跟踪官方
 *  server 的 beta 线；稳定性优先的部署应使用默认的字面版本，doctor 也会在发现不匹配时点名。 */
const MCP_CLIENT_PIN_VALUES = [
  MCP_DEFAULT_CLIENT_PIN,
  "0.4.1-alpha.1",
  "0.4.0-rc.2",
  "0.4.0-rc.1",
  "0.4.0-alpha.3",
  "0.4.0-alpha.2",
  "0.4.0-alpha.1",
  "0.3.0-rc.5",
  "0.3.0-rc.4",
  "0.3.0-rc.2",
  "0.2.3-alpha.4",
  "0.2.3-alpha.3",
  "0.2.2-rc.5",
  "0.2.2-rc.1",
  "next",
] as const;
export type McpClientPin = (typeof MCP_CLIENT_PIN_VALUES)[number];

/**
 * 运行期白名单：**冻结副本**，不是 `MCP_CLIENT_PIN_VALUES` 的另一个名字。
 *
 * 早先直接写 `= MCP_CLIENT_PIN_VALUES`，两者是同一个数组对象，`readonly string[]` 只是
 * TS 层约束——运行期完全可变。而 `clientInstallCommand` 的放行判据与 `lib/mcp-profile.ts`
 * 的 doctor 判据都读这份数组：同进程任何一处执行 `MCP_CLIENT_PINS.push("latest")` 就能让
 * 两边同时放行一个宿主会拒绝装载的钉版，而这正是本文件注释里强调「JS 侧调用者拿不到联合
 * 类型」所要防的那类误用。所以这里另起一份冻结副本，与 `as const` 元组解耦。
 */
export const MCP_CLIENT_PINS: readonly string[] = Object.freeze([...MCP_CLIENT_PIN_VALUES]);

/** 生成的条目里这条 insert 的 id：一个给本插件的 server，一个给官方 server。 */
export const MCP_CLIENT_ENTRY_ID = "scrapling-mcp";
export const MCP_OFFICIAL_ENTRY_ID = "scrapling-official-mcp";

/** 三种互斥的接法；`integrationMode`、CLI 的 `--mode` 与 doctor 的判据共用这一份。 */
export const MCP_MODES = ["native", "mcp", "official-mcp"] as const;
export type McpMode = (typeof MCP_MODES)[number];

const MODE_NAMES: ReadonlySet<string> = new Set<string>(MCP_MODES);

export function isMcpMode(value: string): value is McpMode {
  return MODE_NAMES.has(value);
}

/** server 的 URL：与 {@link startMcpServer} 实际 listen 的那个串由同一份常量拼出来。
 *
 *  IPv6 字面量必须带方括号，否则 `http://::1:39217/mcp` 连主机的分界都没有；
 *  端口在这里也校验一次，避免把越界值拼进一条客户端永远连不上的 URL。
 *
 *  `host` 同样校验——它现在在生产路径上只来自常量 {@link MCP_LISTEN_HOST}，但这个函数对外
 *  承诺「拼出来的串一定可连」，那承诺得对任何入参成立才算数。三种坏形态都拒：
 *  - 空串 / 纯空白：拼出 `http://:39217/mcp`；
 *  - 带 `://`：拼出 `http://http://127.0.0.1:39217/mcp`；
 *  - 方括号不闭合（`[::1`）或带裸 `%`：前者拼出 `http://[::1:39217/mcp`，后者（IPv6 的
 *    zone id，`fe80::1%eth0`）按 RFC 6874 必须写成 `%25`，裸 `%` 会让 URL 解析直接抛。
 */
export function mcpUrl(port: number, host: string): string {
  if (!Number.isInteger(port) || port < 1 || port > 65_535) {
    throw new Error(`MCP port must be an integer in 1..65535, got ${String(port)}`);
  }
  if (host.trim().length === 0) {
    throw new Error("MCP host must not be blank");
  }
  if (host.includes("://")) {
    throw new Error(`MCP host must be a bare host, got ${JSON.stringify(host)}`);
  }
  if (host.startsWith("[") && !host.endsWith("]")) {
    throw new Error(`MCP host has an unterminated bracket, got ${JSON.stringify(host)}`);
  }
  if (host.includes("%")) {
    throw new Error(
      `MCP host must percent-encode its zone id as %25 (RFC 6874), got ${JSON.stringify(host)}`,
    );
  }
  const bracketed = host.includes(":") && !host.startsWith("[") ? `[${host}]` : host;
  return `http://${bracketed}:${String(port)}${MCP_PATH}`;
}

/** 给用户的安装命令；profile 名留成占位符，CLI 不知道用户在用哪个 profile。 */
export function clientInstallCommand(pin: McpClientPin = MCP_DEFAULT_CLIENT_PIN): string {
  // JS 侧调用者（打包后的 CLI）拿不到联合类型；钉版越界会生成一条宿主拒绝装载的命令。
  if (!MCP_CLIENT_PINS.includes(pin)) {
    throw new Error(`unsupported MCP client pin: ${JSON.stringify(pin)}`);
  }
  return `dsh plugin --profile <profile> add ${MCP_CLIENT_PACKAGE}@${pin}`;
}
