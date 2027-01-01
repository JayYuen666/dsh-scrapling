// dsh-scrapling/host.ts —— Scrapling 网页抓取插件的 Host 半。
//
// 架构：Host 侧不碰网络，只负责（1）探测 Python 与浏览器可用性，（2）用
// ctx.subprocess 拉起一个常驻 Python 进程，（3）通过 stdin/stdout 的 JSON-lines
// 协议把模型请求转成对端调用，（4）做 URL 安全校验与输出封顶。
//
// 为什么走常驻进程而不是每次拉起：Scrapling 的三大增量（浏览器会话、adaptive
// 选择器存储、Spider 断点）都跨请求有状态；每次新进程会把 cookie、SQLite 指纹库
// 和浏览器实例全部丢掉，等于只用了 Scrapling 的静态部分。
//
// 安全不变量（不要在后续 PR 里绕过）：page_action / page_setup / selector_config /
// proxy **绝不**进任何模型可见 schema。浏览器侧的 SSRF 守卫由 Python 侧用自己写的
// 回调注册（见 py/guard.py），模型只能传数据，不能传代码。

import { mkdir } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import type { Context, Volatile } from "@deepseek-ai/cordis";
import type { JobOutcome } from "@deepseek-ai/dsh-jobs";
import type { ToolDefinition, ToolGuidance } from "@deepseek-ai/dsh-tools";
import type { WebFetchBody, WebSearchProvider } from "@deepseek-ai/dsh-web";
import Schema from "@deepseek-ai/schemastery";
import { createSidecar, sidecarErrorWithCode } from "./lib/sidecar.ts";
import { SidecarError } from "./lib/sidecar-error.ts";
import { resolveRuntime } from "./lib/runtime.ts";
import { installRuntimeRemote } from "./lib/runtime-remote.ts";
import type { RuntimeJobs } from "./lib/runtime-remote.ts";
import { defaultInstallerIO, installCapabilityPack } from "./lib/installer.ts";
import { createUrlPolicy, redactUrlSecrets } from "./lib/url-policy.ts";
import type { UrlPolicyOptions } from "./lib/url-policy.ts";
import type { WebFetchStrategy } from "./lib/fetch-strategy.ts";
import { DEEPSEEK_SEARCH_ENDPOINT, isDeepSeekAuth } from "./lib/deepseek-search.ts";
import type { DeepSeekAuthLike } from "./lib/deepseek-search.ts";
import { createWebFetchProvider, PROVIDER_ID } from "./lib/web-provider.ts";
import {
  BRAVE_SEARCH_ENDPOINT,
  createWebSearchProvider,
  DEFAULT_SEARCH_TOTAL_BUDGET_BYTES,
  SEARCH_PROVIDER_ID,
  SERPER_SEARCH_ENDPOINT,
} from "./lib/search-provider.ts";
import {
  createMcpImageSink,
  mcpSearchTool,
  mcpToolEntries,
  startMcpServer,
} from "./lib/mcp-server.ts";
import type { McpServerHandle } from "./lib/mcp-server.ts";
import {
  DEFAULT_MCP_PORT,
  DEFAULT_MCP_TOOL_LOADING,
  MCP_MODES,
  MCP_SERVER_NAME,
  MCP_TOOL_LOADINGS,
  MCP_TOKEN_ENV,
  OFFICIAL_MCP_STARTUP_TIMEOUT_MS,
} from "./lib/mcp-contract.ts";
import type { McpMode, McpToolLoading } from "./lib/mcp-contract.ts";
import { MESSAGES } from "./lib/messages.ts";
import type { ScraplingMessages } from "./lib/messages.ts";
import { registerGuidanceSkill } from "./lib/skill.ts";
import {
  LOCALE_SETTINGS_NAMESPACE,
  fieldOf,
  isRecord,
  messagesFor,
  resolveLocalePreference,
  claimInstance,
} from "@jayyuen66/dsh-plugin-shared/tool";
import { officialMcpBinary, officialMcpHint } from "./lib/official-mcp.ts";
import type { SearchBackend } from "./lib/search-backends.ts";
import { SEARCH_BACKENDS } from "./lib/search-backends.ts";
import { PROXY_ROTATION_STRATEGIES } from "./lib/proxy-rotation.ts";
import type { ProxyRotationStrategy } from "./lib/proxy-rotation.ts";
import { createAnswerer, profileRoute } from "./lib/answer.ts";
import type { AnswerRoute } from "./lib/answer.ts";
import { bindAnswerModelSlot } from "./lib/answer-slot.ts";
import {
  createDownloadTool,
  createScreenshotTool,
  createSessionActTool,
  createSessionReadTool,
} from "./lib/browser-tools.ts";
import { createDocumentTool } from "./lib/document-tool.ts";
import {
  createAnswerTool,
  createCaptureXhrTool,
  createCrawlTool,
  createExtractTool,
  createFetchTool,
  createLinksTool,
  createLocateTool,
  createRenderTool,
  createSessionCloseTool,
  createSessionFetchTool,
  createSessionListTool,
  createSessionNetworkTool,
  createSessionOpenTool,
  createSessionStateLoadTool,
  createSessionStateSaveTool,
  bindLiveTimeout,
} from "./lib/tools.ts";
import type {
  AttachmentSaver,
  CrawlJobRunner,
  CrawlSink,
  ToolDeps,
  ToolSettings,
} from "./lib/tools.ts";
import type { SidecarCapabilities, SidecarClient } from "./lib/sidecar.ts";
// 把「每次读都现算」的活视图交给工具 builder：装配期算一次的值会让标了 .volatile() 的
// 旋钮改完永不生效（宿主只换引用的值、不重跑 apply，而 builder 每个只被调一次）。
import { liveView } from "./lib/live-view.ts";
// 双路径装载的自保：同一份插件被两个装载路径各跑一次 apply 时，注册面在第二遍撞名即抛。
// 实现住在 shared 的 lib/instance-lock；判据与取舍见它的头注释。

/**
 * 抽取输出的形态。
 *
 * 直接从 dsh 官方的 `WebFetchBody["kind"]` 派生（`'html' | 'text'`），只补上
 * Scrapling 提供而 dsh 内置 web_fetch 没有的 `'markdown'`。不复述官方联合类型，
 * 官方将来加成员时这里自动跟随。
 */
export type ExtractionType = WebFetchBody["kind"] | "markdown";

/** 页面必须就绪的 CSS selector 状态；与 Scrapling 的 SelectorWaitStates 一致。 */
export type WaitSelectorState = "attached" | "detached" | "hidden" | "visible";

/**
 * 插件配置。标 `.volatile()` 的字段会投影成设置卡，用户可改；不标的属于部署级
 * 调参，只能走 cordis.patch.yml 的 `config:` 块。
 */
export interface Config {
  // ---- 环境定位（用户可改）----
  /** Python 解释器名或绝对路径；留空则依次探托管 venv、裸托管解释器（这两档仅 macOS arm64 / Windows x64）、仓内 `_env/.venv` 与 PATH。 */
  pythonBin: Volatile<string>;
  /**
   * 选中的解释器起不来时是否直接拒绝加载（true）还是降级为「所有工具不可用」。
   *
   * 判的是**进程能不能起来**（解释器路径错、协议对不上、握手超时）；解释器起得来但里面
   * 没装 Scrapling 是另一回事，那种情况无论开关如何都只降级，并在日志里点名解释器路径。
   */
  failFastOnMissingPython: Volatile<boolean>;

  // ---- 每工具开关（用户可改）----
  fetchEnabled: Volatile<boolean>;
  extractEnabled: Volatile<boolean>;
  locateEnabled: Volatile<boolean>;
  linksEnabled: Volatile<boolean>;
  renderEnabled: Volatile<boolean>;
  captureXhrEnabled: Volatile<boolean>;
  /** scrapling_session_network（读已开会话的网络历史）总开关。 */
  networkEnabled: Volatile<boolean>;
  sessionEnabled: Volatile<boolean>;
  /** scrapling_session_state_save / _load（登录态存取）总开关。 */
  sessionStateEnabled: Volatile<boolean>;
  crawlEnabled: Volatile<boolean>;
  /** scrapling_answer（页面问答）总开关。 */
  answerEnabled: Volatile<boolean>;
  sessionReadEnabled: Volatile<boolean>;
  sessionActionsEnabled: Volatile<boolean>;
  downloadEnabled: Volatile<boolean>;
  documentsEnabled: Volatile<boolean>;
  screenshotEnabled: Volatile<boolean>;
  /** 部署级动作门禁；关时动作工具不注册，Python 也硬拒。 */
  allowBrowserActions: boolean;
  /** 部署级下载门禁；关时下载工具不注册，Python 也硬拒。 */
  allowFileDownloads: boolean;
  /** 单次下载的字节上限。 */
  downloadMaxBytes: number;
  /**
   * 单张截图的原始字节上限（部署级）。
   *
   * Host 的 JSONL 帧上限是 8 MiB，base64 按 4/3 膨胀：6 MiB 原始字节正好 8 MiB，
   * 再加 JSON 外壳就超帧，而超帧会拆掉整个 sidecar。这里封 6 MiB，Python 侧还会
   * 再卡一道 base64 后的帧预算。
   */
  screenshotMaxBytes: number;
  /** PDF 单次读取的字节、页数与输出字符上限；模型只能往下收。 */
  documentMaxBytes: number;
  documentMaxPages: number;
  documentMaxOutputChars: Volatile<number>;

  // ---- 抽取与封顶（用户可改，直接影响模型看到的 token 成本）----
  extractionType: Volatile<ExtractionType>;
  mainContentOnly: Volatile<boolean>;
  fetchMaxOutputChars: Volatile<number>;
  extractMaxOutputChars: Volatile<number>;
  renderMaxOutputChars: Volatile<number>;
  xhrMaxOutputChars: Volatile<number>;
  crawlMaxItems: Volatile<number>;
  /**
   * 是否剥掉正文里内嵌的 `data:` URI 图片（只留 alt 文本）。默认开。
   *
   * 这类图片对模型是**纯 token 噪音**：一段 base64 SVG 编码进上下文要按字符计费，而模型
   * 从里面读不出任何图形信息。不含内联图的页面逐字节不变；含内联的页面省掉的量取决于内联图
   * 有多少—— 站点要么一个都不内联，要么就是一整块 logo 墙，中间态很少。所以默认开启对不含
   * 内联图的站点零风险，收益全部出现在命中时。
   *
   * 关掉的理由只有一个：目标是把内联图当**数据**读（例如从 base64 里取配色或指纹）。那属于
   * 罕见用法，所以做成可关而不是写死。
   */
  stripInlineImages: Volatile<boolean>;

  // ---- 浏览器行为（用户可改）----
  headless: Volatile<boolean>;
  networkIdle: Volatile<boolean>;
  blockAds: Volatile<boolean>;
  /**
   * 是否把 open shadow root 里的内容并进正文。默认关。
   *
   * 页面把正文封进 shadow DOM 时，不打开它在一段 HTML 里根本看不到那些内容。模型也可在
   * 浏览器类工具上按次覆盖这一枚。
   */
  pierceShadow: Volatile<boolean>;
  waitSelectorState: Volatile<WaitSelectorState>;

  // ---- 超时与进程回收（用户可改）----
  /** 常驻进程拉起后的握手超时（毫秒）。 */
  sidecarHandshakeTimeoutMs: Volatile<number>;
  /** 单次抓取的默认协同超时；声明在 ToolDefinition.timeoutMs 上。 */
  fetchTimeoutMs: Volatile<number>;
  /** 超时后等待进程退出的宽限（毫秒），透传给 ctx.subprocess 的 graceMs。 */
  sidecarGraceMs: Volatile<number>;

  // ---- 部署级（不可 volatile）----
  /** Python 侧单次请求的硬上限（秒），防止单次抓取无限期占用 sidecar 进程。 */
  requestTimeoutSeconds: number;
  /** 交互式同步 API 的 url 长度上限；与 dsh 内置 http fetch provider 的 2048 对齐。 */
  maxUrlLength: number;
  /**
   * 是否把**写方法**（POST/PUT/DELETE 与 `body`）开放给模型。默认关。
   *
   * **安全相关**：闸门管的是请求**去哪里**，而写方法管的是它到了之后**干什么**。被注入的
   * 页面文字完全可以要求发一个改状态的请求，而那次写入落在对端就收不回来。关的时候
   * `scrapling_fetch` 的参数表里根本没有 `method`/`body`（模型看不见一个用了也没用的旋钮），
   * Python 侧再独立硬拒一次 —— 两道判断各管一侧，不依赖对方。
   */
  allowWriteMethods: boolean;
  /** 三种互斥模式；`mcp` 与 `official-mcp` 都不注册原生工具。 */
  integrationMode: McpMode;
  /** 本插件 MCP server 的端口；动态注册直接用这一位，手工接入时还要与 profile 里那条 URL 同值。 */
  mcpPort: number;
  /**
   * MCP 工具是直接进入工具列表（eager），还是先列目录、由 agent 按需加载（on-demand）。
   *
   * 部署级：动态注册与 setup 生成的手工条目都读这一位，改完必须重启宿主。
   */
  mcpToolLoading: McpToolLoading;
  /** 官方 MCP 模式的开关：宿主有 mcpManager 时它就是动态注册开关；没有时 setup 生成手工条目还要 --accept-risk 同一次表态。 */
  officialMcpEnabled: boolean;
  /**
   * 浏览器二进制路径；留空表示不指定（用引擎自带的 Chromium，除非宿主环境已有
   * `SCRAPLING_EXECUTABLE_PATH`）。
   *
   * Scrapling 0.5.2 起只从 `SCRAPLING_EXECUTABLE_PATH` 读这个路径，构造参数已删除；
   * 本插件在拉起 sidecar 时把这里解析成绝对路径写进该环境变量，Python 侧再按安装的
   * 上游版本决定是否转换成旧版参数。
   *
   * **安全相关**：等于让 Chromium 执行这个文件。只从部署配置来，模型入参到不了这里。
   */
  browserExecutablePath: string;
  /**
   * 页面创建时注入的 JS 文件路径；留空表示不注入。部署级。
   *
   * **安全相关**：等于让页面在加载时执行这个文件里的任意 JavaScript。只从部署配置来，
   * 模型入参到不了这里。
   */
  browserInitScript: string;
  /**
   * 已运行浏览器的 CDP 端点；留空不暴露 remote 会话。部署级。
   *
   * **安全相关**：能访问该端点就能控制远端浏览器。只从部署配置来，模型入参到不了这里。
   */
  browserCdpUrl: string;
  /**
   * remote 会话是否复用 CDP 浏览器已有的默认 context（登录态、cookie、已开标签页）。默认 false。
   *
   * **安全相关**：开着它等于把远端浏览器里已有的登录态交给模型工具使用，并可能留下模型打开的
   * 标签页。只从部署配置来，模型入参到不了这里；隔离 context 仍是默认。
   */
  browserRemoteReuseLogin: boolean;
  /**
   * 是否改用本机安装的 Google Chrome 而不是引擎自带的 Chromium。部署级。
   *
   * 有些站点/扩展只在真 Chrome 上可用；代价是要求这台机器装了 Chrome，否则浏览器起不来。
   */
  browserRealChrome: boolean;
  /**
   * 是否让浏览器走 DNS-over-HTTPS。默认关。部署级。
   *
   * 配了代理时开它可以防 DNS 泄露（解析不经由本机解析器）。
   */
  browserDnsOverHttps: boolean;
  /**
   * 浏览器会话是否默认记录网络历史。默认关。部署级。
   *
   * 模型可以在 `scrapling_session_open` 上按次用 `recordNetwork` 打开；没开记录的会话调
   * `scrapling_session_network` 会直接报错，而不是回一个空列表。
   */
  recordRequests: boolean;
  /** 每个会话最多保留多少条网络记录。部署级。 */
  maxRecordedRequests: number;
  /**
   * 会话登录态文件的存放目录；留空表示禁用存取这对工具。部署级。
   *
   * **安全相关**：登录态存取是**写文件**的能力。目录由这里定死，模型只能给一个纯文件名
   * （不能带路径），等于不给它一个任意文件写入口。
   */
  sessionStateDir: string;
  /** adaptive 指纹库的后端：sqlite（同目录文件）或 redis。部署级，模型改不了。 */
  adaptiveStorage: "sqlite" | "redis";
  /** Redis 后端的连接串；adaptiveStorage=redis 时才读。 */
  redisUrl: string;
  /** sidecar 的工作目录；留空则用 ~/.dsh-scrapling。需要可写 —— adaptive 的库落这里。 */
  dataDir: Volatile<string>;
  /**
   * 一次爬虫的整体截止（秒）。部署级。
   *
   * 页数上限（crawlMaxItems）管不了慢站点：一页等一分钟的 1000 页爬取能跑十几个小时，
   * 而爬虫跑在没人看的后台线程里，作业被 kill 也只停得住宿主的轮询。到点由 Python 侧
   * 收尾，所以这一项是「爬虫最长能跑多久」的唯一硬闸。
   */
  crawlMaxRuntimeSeconds: number;
  /**
   * 爬虫是否遵守 robots.txt。默认关（沿用 Scrapling spider 的默认值）。部署级。
   *
   * 打开后的取数规则（上游 `spiders/robotstxt.py`）：抓取**异常或 5xx** 时该域按
   * 全面禁止处理——宁可跳过也不越界；站点**没有** robots.txt（HTTP 404）视作允许全部，
   * 这是最常见的形态，不会被阻塞。
   */
  crawlRespectRobots: boolean;
  /** 爬虫两次请求之间的间隔（毫秒）。默认 0。部署级。 */
  crawlDownloadDelayMs: number;
  /** 爬虫的并发请求数。默认 4（与 Scrapling spider 默认值一致）。部署级。 */
  crawlConcurrentRequests: number;
  /** 爬虫是否按站点响应自适应限速。默认关。部署级。 */
  crawlAutothrottle: boolean;
  /** 爬虫的抓取顺序：bfs（先进先出，默认）/ dfs（后进先出）。部署级。 */
  crawlStrategy: "bfs" | "dfs";
  /**
   * 爬虫断点目录；留空表示不落断点。部署级。
   *
   * 设了它，重启后的爬取可以从上次的队列接着走，而不是从起始 URL 重跑。
   */
  crawlCheckpointDir: string;
  /** 是否注册成 ctx.web 的 fetch provider；默认开，但部署侧仍要配 fetchProvider 才真正接管。 */
  provideWebFetch: Volatile<boolean>;
  /** 是否注册成 ctx.web 的 search provider。 */
  provideWebSearch: Volatile<boolean>;
  /** search 与 web_fetch 共用的正文读取策略；默认 auto 静态优先、正文不足时按需渲染。 */
  webFetchStrategy: Volatile<WebFetchStrategy>;
  /**
   * 发现后端：auto 依次尝试「配了 key 的 API 后端」与 SearXNG，两条都没有时**只有**
   * searchPublicFallback 为 true 才回落到公共引擎（DuckDuckGo → Bing）。默认关。
   */
  searchBackend: Volatile<SearchBackend>;
  /**
   * auto 后端是否允许回落到公共引擎（DuckDuckGo / Bing）。
   *
   * 默认 false：公共引擎会把查询词发给第三方，属于部署方要明确同意的行为。显式把
   * searchBackend 设成某个公共后端时这一项不参与判断 —— 那本身就是明确同意。
   */
  searchPublicFallback: Volatile<boolean>;
  /** Tavily API key；空串表示没配，Tavily 后端会在 search 时报 SEARCH_AUTH。 */
  tavilyApiKey: Volatile<string>;
  /** Brave Search API key（`searchBackend=brave` 时必填）。 */
  braveApiKey: Volatile<string>;
  /** Serper.dev API key（`searchBackend=serper` 时必填）。 */
  serperApiKey: Volatile<string>;
  /** SearXNG 实例地址（`searchBackend=searxng` 时必填），例如 `https://searx.example.com`。 */
  searxngEndpoint: Volatile<string>;
  /** DeepSeek Search API 端点（部署级）；授权由可选 ctx.deepseekAuth 提供。 */
  deepseekSearchEndpoint: string;
  /** DuckDuckGo HTML 端点（测试或部署覆盖）。 */
  duckduckgoEndpoint: string;
  /** Tavily 端点（部署级；测试或代理可覆盖）。 */
  tavilyApiEndpoint: string;
  /** Bing 端点（部署级；测试或代理可覆盖）。 */
  bingEndpoint: string;
  /** 搜索结果里前几条要真的抓下来渲染；0 表示只给链接列表。 */
  searchRenderTopN: number;
  /** 一次搜索交回模型的聚合正文字节预算；默认 24,000，可在设置卡调整。 */
  searchMaxOutputBytes: Volatile<number>;
  /**
   * scrapling_answer 用哪个 provider 路由。
   *
   * 留空 = 跟随**当前会话的模型**（`session.requestHeader().config`，会话中途换模型也跟着
   * 变），这与官方内置 web_search 的做法一致，也让插件不额外烧另一份额度。provider 与
   * model 必须同时填；只填一项时按未填处理，继续跟随会话模型 —— 想让「读网页」和「写代码」
   * 分给不同模型时两项一起填。
   */
  answerProvider: Volatile<string>;
  /** 配合 answerProvider 的模型 id；answerProvider 为空或这一项为空时都不生效。 */
  answerModel: Volatile<string>;
  /** 单次回答的 token 上限。 */
  answerMaxTokens: Volatile<number>;
  /**
   * 守卫额外放行的主机名（逗号分隔）。
   *
   * **安全相关**：指到内网地址等于主动放弃对那些目标的 SSRF 防护。默认空 = 最严。
   * 抓自建/内网站点是真实需求（自建 CMS、内网 Git、预发环境），所以留了口子，
   * 但必须由部署方显式设置并自行承担后果。
   */
  allowedHosts: Volatile<string>;
  /**
   * 手动追加的「代理合成地址段」（CIDR，逗号分隔）。默认空。
   *
   * 正常用不上：fake-ip 型解析器会被自动认出（见 lib/url-policy.ts 的 detectSyntheticResolver），
   * 认出后只放宽到 198.18.0.0/15 的**整段**。这一项是给自建池落在这段之外的场合兜底的；
   * 100.64.0.0/10 与真实内网重叠，也需要显式写在这里才放行。列进来的段等于放弃对它们的
   * SSRF 防护。
   */
  syntheticDnsRanges: Volatile<string>;
  /**
   * 代理轮换列表：逗号或换行分隔的多个代理地址（每项格式同 proxyUrl）。至少两项时，
   * 静态抓取、爬虫与一次性浏览器抓取按请求/重试轮流使用；浏览器会话、登录态存取与
   * 附件下载回退会话固定用第一项（上游轮换模式每次 fetch 新建 context，会丢 cookie）。
   * 非空时压过 proxyUrl、环境代理变量与系统代理。
   *
   * **安全相关**：与 proxyUrl 同级，只从设置卡与部署配置来，绝不进入任何工具 schema。
   */
  proxyList: Volatile<string>;
  /**
   * 代理轮换策略：`cyclic` 按列表顺序轮流（默认），`random` 每次请求随机选一项。
   * 仅当 `proxyList` 至少有两项时生效；只从设置卡与部署配置来，绝不进入任何工具 schema。
   */
  proxyRotationStrategy: Volatile<ProxyRotationStrategy>;
  /**
   * 抓取走的代理地址，如 http://127.0.0.1:7890 或 socks5://127.0.0.1:7890；可带
   * user:pass@。留空表示依次跟随环境里的代理变量与操作系统的代理设置。
   *
   * 绝大多数情况留空即可：TUN 模式的代理由系统接管，环境里的 HTTPS_PROXY 与 macOS /
   * Windows 的「系统代理」都会被 Python 侧自动接上。填它是为了压过那两者，或者在使用
   * PAC（自动配置脚本）时手动指定——PAC 要下载脚本并求值，本包不做。
   *
   * **安全相关**：它决定请求从哪儿出去，属于部署级能力，只从设置卡与部署配置来，绝不进入
   * 任何工具 schema。
   */
  proxyUrl: Volatile<string>;
  /** 不走代理的主机名（逗号分隔），对应 NO_PROXY；整台机器直连填 `*`。 */
  proxyBypass: Volatile<string>;
  /**
   * 额外的 NAT64 前缀（形如 `2001:4860:4860::/96`），逗号分隔。
   * 用运营商自建 NAT64 前缀的网络必须在这里声明，否则藏在 IPv6 里的私网 IPv4
   * 会被当成普通公网 IPv6 放行。留空表示只用两个标准化前缀。
   */
  nat64Prefixes: Volatile<string>;
}

const configSchema = Schema.object({
  pythonBin: Schema.string().default("").volatile(),
  failFastOnMissingPython: Schema.boolean().default(true).volatile(),

  fetchEnabled: Schema.boolean().default(true).volatile(),
  extractEnabled: Schema.boolean().default(true).volatile(),
  locateEnabled: Schema.boolean().default(true).volatile(),
  linksEnabled: Schema.boolean().default(true).volatile(),
  renderEnabled: Schema.boolean().default(true).volatile(),
  captureXhrEnabled: Schema.boolean().default(true).volatile(),
  networkEnabled: Schema.boolean().default(true).volatile(),
  sessionEnabled: Schema.boolean().default(true).volatile(),
  sessionStateEnabled: Schema.boolean().default(true).volatile(),
  // crawl 默认开：静态 Spider 不需要浏览器；profile 没有作业后端时 startCrawlJob 会明确报
  // JOBS_UNAVAILABLE，而不是静默返回成功。
  crawlEnabled: Schema.boolean().default(true).volatile(),
  answerEnabled: Schema.boolean().default(true).volatile(),
  sessionReadEnabled: Schema.boolean().default(true).volatile(),
  sessionActionsEnabled: Schema.boolean().default(true).volatile(),
  downloadEnabled: Schema.boolean().default(true).volatile(),
  documentsEnabled: Schema.boolean().default(true).volatile(),
  screenshotEnabled: Schema.boolean().default(true).volatile(),
  allowBrowserActions: Schema.boolean().default(false),
  allowFileDownloads: Schema.boolean().default(false),
  downloadMaxBytes: Schema.natural()
    .min(1)
    .default(10 * 1024 * 1024),
  // 部署级截图原始字节上限。6 MiB 是 JSONL 帧预算（8 MiB）除以 base64 的 4/3 膨胀
  // 之后还剩外壳余量的那一档；Python 侧在 base64 之前和之后各判一次。
  screenshotMaxBytes: Schema.natural()
    .min(1)
    .max(6 * 1024 * 1024)
    .default(6 * 1024 * 1024),
  documentMaxBytes: Schema.natural()
    .min(1)
    .default(20 * 1024 * 1024),
  documentMaxPages: Schema.natural().min(1).default(200),
  documentMaxOutputChars: Schema.natural().min(1).default(200_000).volatile(),

  extractionType: Schema.union(["markdown", "html", "text"]).default("markdown").volatile(),
  mainContentOnly: Schema.boolean().default(true).volatile(),
  fetchMaxOutputChars: Schema.natural().min(1).default(200_000).volatile(),
  extractMaxOutputChars: Schema.natural().min(1).default(200_000).volatile(),
  renderMaxOutputChars: Schema.natural().min(1).default(200_000).volatile(),
  xhrMaxOutputChars: Schema.natural().min(1).default(120_000).volatile(),
  crawlMaxItems: Schema.natural().min(1).default(1000).volatile(),
  // 爬虫的整体截止（秒）。页数上限管不了「一页等一分钟」的慢站点，而这个工具是后台
  // 作业：到点不收尾的话，它能跑多久只取决于站点有多慢。
  crawlMaxRuntimeSeconds: Schema.natural().min(1).default(1800),
  // 内嵌 base64 图片是纯 token 噪音，默认剥掉；要读原始 data URI 的场景才关。
  stripInlineImages: Schema.boolean().default(true).volatile(),

  headless: Schema.boolean().default(true).volatile(),
  networkIdle: Schema.boolean().default(false).volatile(),
  blockAds: Schema.boolean().default(true).volatile(),
  // shadow DOM 里的正文默认看不到，要读得显式打开；能按次覆盖，所以它留在设置卡上。
  pierceShadow: Schema.boolean().default(false).volatile(),
  waitSelectorState: Schema.union(["attached", "detached", "hidden", "visible"])
    .default("attached")
    .volatile(),

  // 这三个是 settings 卡可调的：接口声明 Volatile、消费处一律 .get()、夹具也按引用
  // 构造。漏掉 .volatile() 时 schema 产出的是裸值，.get() 就是 TypeError —— 而 TypeScript
  // 信的是接口，夹具也照接口造，类型检查与单测都看不出来，只有宿主真正 resolve 之后
  // 加载插件才会炸。
  sidecarHandshakeTimeoutMs: Schema.natural().min(1).default(30_000).volatile(),
  fetchTimeoutMs: Schema.natural().min(1).default(120_000).volatile(),
  sidecarGraceMs: Schema.natural().min(1).default(5000).volatile(),
  // 下面这些刻意保持非 volatile：部署级旋钮，不进设置卡，只走 cordis.patch.yml 的
  // config: 块。消费处也就不调 .get()，保持裸值语义。
  requestTimeoutSeconds: Schema.natural().min(1).default(120),
  maxUrlLength: Schema.natural().min(1).default(2048),
  // 写方法默认关：读网页是这个插件的本职，改对端状态不是。要开得在 cordis.patch.yml 的
  // config: 块里明确表态 —— 刻意不进设置卡，因为设置卡是模型之外的人共享的界面，而这一档
  // 表态属于「这台部署允许什么」，属于部署方而不是某次会话。
  allowWriteMethods: Schema.boolean().default(false),
  // 模式互斥，切换后必须重启：native 注册原生工具，mcp 只起本插件的 MCP server，
  // official-mcp 两种都不做 —— 宿主有 mcpManager（web-app 组合包提供）时动态注册官方 server，
  // 没有（CLI/headless）时由 setup 生成 dsh-mcp-client 条目。
  // 这一档刻意是部署级而不是会话级 —— 一个模型不该在回合里决定自己被怎么接进去。
  integrationMode: Schema.union([...MCP_MODES]).default("native"),
  // 端口要与 profile 里那条 dsh-mcp-client 的 URL 同值（手工接入）；动态注册直接用这一位。
  // 改完必须重跑 setup 或重启宿主，doctor 会查。
  mcpPort: Schema.natural().default(DEFAULT_MCP_PORT),
  // 工具装载档位与宿主 manager/client 同名同域；旧配置缺席时保持 eager。
  mcpToolLoading: Schema.union([...MCP_TOOL_LOADINGS]).default(DEFAULT_MCP_TOOL_LOADING),
  // 官方 server 的工具集（含 browser_evaluate 这类任意 JS）不经本插件的 guard，所以默认关。
  // 宿主有 mcpManager 时这一位就是动态注册的开关；没有时 setup 还要 --accept-risk 同一次表态
  // 才生成手工条目。条数不写在这里：它随上游版本漂。
  officialMcpEnabled: Schema.boolean().default(false),
  // 浏览器二进制路径：给装在非标准位置的企业镜像 / 便携版 Chromium 用的。部署级强能力，
  // 模型入参到不了这里；拉起 sidecar 时以 SCRAPLING_EXECUTABLE_PATH 交给 Python。
  browserExecutablePath: Schema.string().default(""),
  // 页面创建时注入的 JS 文件路径：等于让页面执行这个文件，所以只从部署配置来。
  browserInitScript: Schema.string().default(""),
  // 已运行浏览器的 CDP 端点：强能力，只从部署配置来；空串不暴露 remote 会话。
  browserCdpUrl: Schema.string().default(""),
  // remote 会话复用远端默认 context（已有登录态/标签页）：强能力，默认新建隔离 context。
  browserRemoteReuseLogin: Schema.boolean().default(false),
  // 改用本机 Google Chrome 而不是自带 Chromium：要求这台机器装了 Chrome。
  browserRealChrome: Schema.boolean().default(false),
  // 走 DNS-over-HTTPS：配代理时防 DNS 泄露。
  browserDnsOverHttps: Schema.boolean().default(false),
  // 会话是否默认记录网络历史。模型可在 session_open 上按次打开；默认关，因为记录要占用内存。
  recordRequests: Schema.boolean().default(false),
  maxRecordedRequests: Schema.natural().min(1).default(100),
  // 登录态文件目录：空 = 禁用存取这对工具。写文件的能力，路径由部署方定死。
  sessionStateDir: Schema.string().default(""),
  // adaptive 指纹库放哪：默认沿用 SQLite（随 dataDir），redis 让多进程/多机共享同一份指纹。
  // 只认这两档；拼错的值落在 schema 校验上，而不是运行时静默回退。
  adaptiveStorage: Schema.union(["sqlite", "redis"]).default("sqlite"),
  redisUrl: Schema.string().default("redis://127.0.0.1:6379/0"),
  // 爬虫礼仪与顺序：全是部署方对目标站点的表态，模型入参到不了这里。默认沿用 Scrapling
  // spider 的取值（不遵守 robots.txt、无间隔、并发 4、不自动限速、bfs、不落断点）。
  crawlRespectRobots: Schema.boolean().default(false),
  crawlDownloadDelayMs: Schema.natural().min(0).default(0),
  crawlConcurrentRequests: Schema.natural().min(1).default(4),
  crawlAutothrottle: Schema.boolean().default(false),
  crawlStrategy: Schema.union(["bfs", "dfs"]).default("bfs"),
  crawlCheckpointDir: Schema.string().default(""),
  nat64Prefixes: Schema.string().default("").volatile(),
  dataDir: Schema.string().default("").volatile(),
  provideWebFetch: Schema.boolean().default(true).volatile(),
  provideWebSearch: Schema.boolean().default(true).volatile(),
  webFetchStrategy: Schema.union(["static", "auto", "browser"]).default("auto").volatile(),
  // 取值直接读 lib/search-backends.ts 的那一份数组，不在这里再抄一遍字面量：抄一遍之后
  // 「名单加了一项却忘改 schema」时 CLI 与设置卡认这个值、而配置读入时被 schema 拒掉，
  // TypeScript 帮不上忙（两个独立字面量），症状是「卡上选了它、保存后不生效」。
  searchBackend: Schema.union(SEARCH_BACKENDS).default("auto").volatile(),
  searchPublicFallback: Schema.boolean().default(false).volatile(),
  tavilyApiKey: Schema.string().default("").volatile(),
  braveApiKey: Schema.string().default("").volatile(),
  serperApiKey: Schema.string().default("").volatile(),
  searxngEndpoint: Schema.string().default("").volatile(),
  deepseekSearchEndpoint: Schema.string().default(DEEPSEEK_SEARCH_ENDPOINT),
  duckduckgoEndpoint: Schema.string().default("https://html.duckduckgo.com/html/"),
  tavilyApiEndpoint: Schema.string().default("https://api.tavily.com/search"),
  bingEndpoint: Schema.string().default("https://www.bing.com/search"),
  // 搜索结果里前几条要真的抓下来渲染。渲染正是这半个需求的价值：内置 web_fetch 结构上
  // 读不到 SPA，这里走的是带浏览器的路径。
  searchRenderTopN: Schema.natural().min(0).default(3),
  searchMaxOutputBytes: Schema.natural()
    .min(1)
    .default(DEFAULT_SEARCH_TOTAL_BUDGET_BYTES)
    .volatile(),
  // 回答模型：三项都留空就是「跟随会话当前模型」，也就是官方内置 web_search 的做法。
  answerProvider: Schema.string().default("").volatile(),
  answerModel: Schema.string().default("").volatile(),
  answerMaxTokens: Schema.natural().min(1).default(2000).volatile(),
  allowedHosts: Schema.string().default("").volatile(),
  // 代理软件合成的 DNS 答案要放行才抓得了东西，默认关。不开代理就不需要它。
  syntheticDnsRanges: Schema.string().default("").volatile(),
  proxyList: Schema.string().default("").volatile(),
  proxyRotationStrategy: Schema.union(PROXY_ROTATION_STRATEGIES).default("cyclic").volatile(),
  proxyUrl: Schema.string().default("").volatile(),
  proxyBypass: Schema.string().default("").volatile(),
});

// 同名再导出：interface 提供类型，schema 提供运行时校验（宿主据此渲染设置卡
// 并校验 cordis.patch.yml 里的 `config:`）。这是 dsh 插件的约定写法。
export { configSchema as Config };

/**
 * 登记本插件的作业类型。
 *
 * `JobKindMap` 是官方留的「可合并扩展」点：作业 id 的前缀也由它决定
 * （宿主按 `<kind>-<16 位 hex>` 生成）。不声明的话只剩内置的 `bash` 一种
 * （`subagent` 已不是内置 kind）—— 模型在 job_list 里就会把爬虫误认成 shell 作业。
 */
declare module "@deepseek-ai/dsh-jobs" {
  interface JobKindMap {
    scrapling: "scrapling";
  }
}

/** 插件 id（同时是设置卡命名空间，由 cordis.patch.yml 的 `id` 字段决定）。 */
export const name = "scrapling";

/**
 * 插件注入的服务。
 *
 * `subprocess` 是关键：没有它 sidecar 起不来，插件也就没有存在的意义。与官方
 * tool-web / tool-lsp 同样的写法（工具 + 自己的 seam）。
 *
 * 不再注入 `systemPrompt`：常驻指引已经挂到每条工具定义的 `guidance` 上，段名与位置由宿主
 * 在 `ctx.tools.register()` 里解析（`dsh-tools` 自己依赖 systemPrompt，经由 `tools` 传递在场）。
 * 这里再声明一次只会让「本插件直接读了 systemPrompt」这句话重新变成事实之外的东西。
 */
export const inject = ["tools", "subprocess", "web", "settings"];

/**
 * Host 半真正用到的那一点 settings 宿主服务。
 *
 * 窄声明而不是直接用 `Context["settings"]`：那条类型挂在 `@deepseek-ai/dsh-settings` 的
 * 模块增强上，本包不 import 它（只把它当可选 peer），增强就不会进本包的类型图，写出来
 * 的是 `ctx.settings` 编译不过。少声明一处总比多依赖一个类型来源稳。
 */
interface SettingsFace {
  readonly settings: {
    configure: (presentation: { auto?: boolean }, owner?: Context["fiber"]) => () => void;
    /**
     * 读已注册命名空间的现值。
     *
     * 加这一位是为了跟上官方「设置 → 常规」里的语言偏好：它存在 settings 的 `locale` 命名空间，
     * 跨命名空间读在宿主上只有 describe() 一条路。窄写成「有 ns / 有 value 的行」而不是引
     * `@deepseek-ai/dsh-settings` 的 `SettingsDescriptor`：那会把这个包变成运行期类型依赖，
     * 而这里只用到两个字段。
     */
    describe: () => readonly { readonly ns: string; readonly value?: unknown }[];
  };
}

/**
 * 读一遍已注册命名空间的现值；读不到就是空表。
 *
 * `describe` 只是一次读表，抛错时按「没有偏好」处理 —— 语言只是文案，不该有让整次装配
 * 失败的权力。
 *
 * @param host - 已通过宿主服务守卫的宿主上下文
 * @returns 命名空间行（读失败时是空表）
 */
function settingsRowsOf(
  host: SettingsFace,
): readonly { readonly ns: string; readonly value?: unknown }[] {
  try {
    return host.settings.describe();
  } catch {
    return [];
  }
}

/**
 * 按官方 locale 偏好取本次装配的模型可见文案。
 *
 * 与 `dsh-zvec-grep` / `dsh-ocr-review` 同一条路：用户在「设置 → 常规」里改语言，下一次装配
 * 就换一份文案，本包不另开自己的语言设置项。读不到（未装 client-locale、条目未投影、
 * describe 抛错）时落回中文默认，不会因为读偏好失败而让插件装不起来。
 *
 * @param host - 已通过宿主服务守卫的宿主上下文
 * @returns 当前语言的文案表
 */
export function localeMessagesOf(host: {
  readonly settings: SettingsFace["settings"];
}): ScraplingMessages {
  const preference = settingsRowsOf(host).find(
    (row) => row.ns === LOCALE_SETTINGS_NAMESPACE,
  )?.value;
  return messagesFor(MESSAGES, resolveLocalePreference(preference));
}

/** 每工具开关的**快照**。 */
export interface ToolFlags {
  fetch: boolean;
  extract: boolean;
  locate: boolean;
  links: boolean;
  render: boolean;
  captureXhr: boolean;
  network: boolean;
  session: boolean;
  sessionState: boolean;
  crawl: boolean;
  answer: boolean;
  sessionRead: boolean;
  sessionActions: boolean;
  download: boolean;
  documents: boolean;
  screenshot: boolean;
}

/**
 * 从 Config 现取一次 volatile 快照。
 *
 * 引用可以随时被设置卡改写，所以按 cosmokit 的约定「capture its value for one
 * operation only」——每次决策现取一次，不长期缓存。
 *
 * @param config - 宿主传入的配置
 * @returns 每工具开关的真值快照
 */
export function snapshotFlags(config: Config): ToolFlags {
  return {
    fetch: config.fetchEnabled.get(),
    extract: config.extractEnabled.get(),
    locate: config.locateEnabled.get(),
    links: config.linksEnabled.get(),
    render: config.renderEnabled.get(),
    captureXhr: config.captureXhrEnabled.get(),
    network: config.networkEnabled.get(),
    session: config.sessionEnabled.get(),
    sessionState: config.sessionStateEnabled.get(),
    crawl: config.crawlEnabled.get(),
    answer: config.answerEnabled.get(),
    sessionRead: config.sessionReadEnabled.get(),
    // 部署门禁压过卡片开关：关着时工具不注册，模型看不见一个必然被 Python 拒的旋钮。
    sessionActions: config.sessionActionsEnabled.get() && config.allowBrowserActions,
    download: config.downloadEnabled.get() && config.allowFileDownloads,
    documents: config.documentsEnabled.get(),
    screenshot: config.screenshotEnabled.get(),
  };
}

/** 指引文案在 :type:`ScraplingMessages` 上的键名。 */
type GuidanceKey =
  | "guidanceFetch"
  | "guidanceExtract"
  | "guidanceLocate"
  | "guidanceLinks"
  | "guidanceRender"
  | "guidanceCaptureXhr"
  | "guidanceNetwork"
  | "guidanceSession"
  | "guidanceSessionState"
  | "guidanceCrawl"
  | "guidanceAnswer"
  | "guidanceSessionRead"
  | "guidanceSessionActions"
  | "guidanceDownload"
  | "guidanceDocuments"
  | "guidanceScreenshot";

/**
 * 每个工具一段「什么时候换到它」的指引：开关 → 文案表里的那一条。
 *
 * 键与 :type:`ToolFlags` 同构，于是 `Record<keyof ToolFlags, GuidanceKey>` 让「加了一个工具
 * 却忘了写指引」变成编译错误。文案正文住在
 * `lib/messages.ts`（跟随宿主语言），这里只留对应关系。
 *
 * **一行只准点自己那组工具的全名**（别的开关下的工具用「静态抓取」「浏览器抓取」这类说法带过）。
 * :func:`guidanceFor` 按「这句话点名的工具此刻是不是真注册着」决定说不说，所以跨组的点名会让
 * 一段本来还有用的指引跟着别组一起消失 —— 例如没装 Chromium 的机器上，连「先用静态抓取」这句
 * 都没人说了。简称（`_fetch`）也扫不出来，等于那句话继续教模型去调一个不存在的工具。
 */
const GUIDANCE_KEYS: Record<keyof ToolFlags, GuidanceKey> = {
  fetch: "guidanceFetch",
  extract: "guidanceExtract",
  locate: "guidanceLocate",
  links: "guidanceLinks",
  render: "guidanceRender",
  captureXhr: "guidanceCaptureXhr",
  network: "guidanceNetwork",
  session: "guidanceSession",
  sessionState: "guidanceSessionState",
  crawl: "guidanceCrawl",
  answer: "guidanceAnswer",
  sessionRead: "guidanceSessionRead",
  sessionActions: "guidanceSessionActions",
  download: "guidanceDownload",
  documents: "guidanceDocuments",
  screenshot: "guidanceScreenshot",
};

/** 一个工具对运行环境的最低要求。 */
export type ToolRequirement =
  | "scrapling"
  | "browser"
  | "browser-or-remote"
  | "jobs"
  | "session-state"
  | "documents";

/** 会话状态工具的能力门：`sessionStateDir` 配了才有地方写到磁盘。 */
const SESSION_STATE_REQUIREMENT = "session-state";
const BROWSER_OR_REMOTE_REQUIREMENT = "browser-or-remote";
/**
 * 单实例锁的服务名。dshmarket 热挂子树与 bundle 层会各跑一次 `apply`，第二遍的注册面会撞
 * 「同名已注册」而把 fiber 打成 failed；抢这把锁能把第二遍安静地挡在注册面之外。
 * 取包名形态而**不带随机后缀**：名字必须每一份实例都算出同一个串才可能互斥，随机后缀等于
 * 谁都能抢到。判据与边界见 shared 的 lib/instance-lock 头注释。
 */
const INSTANCE_LOCK_KEY = "@jayyuen66/dsh-scrapling/instance";
/** 工具构造器：名字到「给定依赖造一个工具定义」的映射。 */
type ToolBuilder = (deps: ToolDeps) => ToolDefinition;

/** 工具登记表里的一项。 */
export interface ToolSpec {
  /** 模型可见的工具名。 */
  readonly name: string;
  /** 用户侧的开关字段名（ToolFlags 上的键）。 */
  readonly flag: keyof ToolFlags;
  /** 对运行环境的最低要求。 */
  readonly requires: ToolRequirement;
  /** 造这个工具的构造器。 */
  readonly build: ToolBuilder;
}

/**
 * 全部工具的登记表。
 *
 * 顺序即注册顺序，也方便测试逐条对照。构造器直接挂在每一项上，而不是另开一张
 * 「名字 → 构造器」表：两张表只要有一处对不上，`apply` 就会拿不到构造器而跳过那条，
 * 工具于是**静默不注册** —— 日志里只有一行 warn，模型那边只是看不见这个工具，
 * 而 100% 覆盖率照样是绿的（跳过的分支也被走到了）。合成一张表之后这种走散无从发生。
 */
export const TOOL_SPECS: readonly ToolSpec[] = [
  { name: "scrapling_fetch", flag: "fetch", requires: "scrapling", build: createFetchTool },
  { name: "scrapling_extract", flag: "extract", requires: "scrapling", build: createExtractTool },
  { name: "scrapling_locate", flag: "locate", requires: "scrapling", build: createLocateTool },
  { name: "scrapling_links", flag: "links", requires: "scrapling", build: createLinksTool },
  {
    name: "scrapling_render",
    flag: "render",
    requires: "browser",
    build: createRenderTool,
  },
  {
    name: "scrapling_capture_xhr",
    flag: "captureXhr",
    requires: "browser",
    build: createCaptureXhrTool,
  },
  // 会话类是多个独立工具而不是一个：开/用/读历史/存状态/取状态/列/关各自是一次独立动作，
  // 模型按当前持有的句柄挑该调哪一个，合成一个工具就得让它再吃一个 action 参数把这一步
  // 路由出去。四条会话类共用 `session` flag，网络历史与登录态存取各自有独立的 flag，
  // 对应的开关关掉时那一组工具一起消失。
  {
    name: "scrapling_session_open",
    flag: "session",
    requires: "scrapling",
    build: createSessionOpenTool,
  },
  {
    name: "scrapling_session_fetch",
    flag: "session",
    requires: "scrapling",
    build: createSessionFetchTool,
  },
  {
    name: "scrapling_session_network",
    flag: "network",
    requires: "scrapling",
    build: createSessionNetworkTool,
  },
  {
    name: "scrapling_session_state_save",
    flag: "sessionState",
    requires: SESSION_STATE_REQUIREMENT,
    build: createSessionStateSaveTool,
  },
  {
    name: "scrapling_session_state_load",
    flag: "sessionState",
    requires: SESSION_STATE_REQUIREMENT,
    build: createSessionStateLoadTool,
  },
  {
    name: "scrapling_session_list",
    flag: "session",
    requires: "scrapling",
    build: createSessionListTool,
  },
  {
    name: "scrapling_session_close",
    flag: "session",
    requires: "scrapling",
    build: createSessionCloseTool,
  },
  // 爬虫是唯一需要**作业后端**的工具：它把整站抓取挂到 ctx.jobs 上跑，其余工具
  // 都是一次性调用。没有作业后端时它必然在 start() 那一刻失败，因此按能力跳过。
  { name: "scrapling_crawl", flag: "crawl", requires: "jobs", build: createCrawlTool },
  {
    name: "scrapling_answer",
    flag: "answer",
    requires: "scrapling",
    build: createAnswerTool,
  },
  {
    name: "scrapling_session_read",
    flag: "sessionRead",
    requires: BROWSER_OR_REMOTE_REQUIREMENT,
    build: createSessionReadTool,
  },
  {
    name: "scrapling_session_act",
    flag: "sessionActions",
    requires: BROWSER_OR_REMOTE_REQUIREMENT,
    build: createSessionActTool,
  },
  {
    name: "scrapling_download",
    flag: "download",
    requires: "scrapling",
    build: createDownloadTool,
  },
  {
    name: "scrapling_read_document",
    flag: "documents",
    requires: "documents",
    build: createDocumentTool,
  },
  {
    name: "scrapling_screenshot",
    flag: "screenshot",
    requires: BROWSER_OR_REMOTE_REQUIREMENT,
    build: createScreenshotTool,
  },
];

/**
 * 按当前开关**和这个 scope 真注册着的工具**拼出指引文本。
 *
 * 两道判据缺一不可：
 *
 * - 开关：README 承诺「关掉某个工具时它的指引段一并消失」。
 * - 注册状态：注册还要过 `planTools` 的环境要求（没装 Chromium 时 render / capture_xhr 不注册），
 *   而 Python 起不来时 `failFastOnMissingPython=false` 那条降级路会**一个工具都不注册**。
 *   只看开关的话，这些机器上模型会读到一串点了就报 UNKNOWN_TOOL 的建议 —— 上游 `web_fetch`
 *   也是按 `ctx.tools.get(name, scope)` 现判的。
 *
 * 写在 `TOOL_SPECS` 之后便于逐条对照：那句 `scrapling_render` 有没有真的注册，
 * 要从同一份登记表问。
 *
 * @param flags - 每工具开关的快照
 * @param isAvailable - 这个 scope 看不看得见那个工具
 * @param messages - 当前语言的文案表（指引正文从它取）
 * @returns 拼好的指引文本；一句都不剩时为空串（上游据此把整段视作没有内容）
 */
export function guidanceFor(
  flags: ToolFlags,
  isAvailable: (tool: string) => boolean,
  messages: ScraplingMessages,
): string {
  // 摊成按键可选的表再取：`Object.entries(GUIDANCE_KEYS)` 给的是 string 键，而这张表的完整性
  // 已经由 `Record<keyof ToolFlags, GuidanceKey>` 在编译期钉住了，这里只需要把值取出来。
  const enabled: Record<string, boolean | undefined> = { ...flags };
  const lines: string[] = [];
  for (const [flag, key] of Object.entries(GUIDANCE_KEYS)) {
    const text = messages[key];
    // 同组的工具要**全部**到位：会话那一句点了 open/fetch/close 三个名字，只注册了两个
    // 就等于让模型去调一个不存在的东西。
    const named = TOOL_SPECS.filter((spec) => spec.flag === flag || text.includes(spec.name));
    if (enabled[flag] === true && named.every((spec) => isAvailable(spec.name))) {
      lines.push(text);
    }
  }
  return lines.join("\n");
}

/**
 * 常驻 systemPrompt 段的文本：摘要，外加一句指路句（只在 skill 真注册上时）。
 *
 * 指路句说的是「完整指引见 skill `scrapling`」，而 skill 可能根本没注册 —— 精简 profile 里
 * 没有 `@deepseek-ai/dsh-skill`，一个工具都没注册的降级装配下正文也是空的。那种时候把模型
 * 指向一个不存在的 skill，它按名去加载只会拿到「没有这个 skill」，比不说更糟。
 *
 * 抽成导出的纯函数是为了能直接钉住这两支：`apply` 里那条路径要真把 sidecar 拉起来才走得到
 * 「skill 注册成功」那一档，而它与文案无关，不必靠环境齐备的集成用例来验。
 *
 * @param messages - 当前语言的文案表
 * @param skillRegistered - 本仓库是否成功注册了虚拟 skill
 * @returns 常驻段的文本
 */
export function usageSummaryOf(messages: ScraplingMessages, skillRegistered: boolean): string {
  return skillRegistered
    ? `${messages.usageSummary}\n${messages.skillPointer}`
    : messages.usageSummary;
}

/**
 * 一个工具的输出预算取自哪枚设置项。
 *
 * 三种抓取方式的正文体量差一个数量级（静态 HTML、渲染后的 DOM、XHR 快照），共用一个
 * 旋钮就没有分别调节的余地。会话类工具产出的是句柄与列表而非页面正文，跟渲染同档。
 *
 * 导出是为了能被直接测。这一层只被 apply() 的注册循环覆盖到，而注册取决于运行环境：
 * 没有浏览器时 scrapling_capture_xhr 不注册，它那一支不会被执行，覆盖率也就看不出缺的是
 * 哪一段。
 *
 * @param config - 已解析的设置
 * @param toolName - 工具名
 * @returns 该工具的字节预算
 */
export function outputBudgetOf(config: Config, toolName: string): number {
  if (toolName === "scrapling_fetch") {
    return config.fetchMaxOutputChars.get();
  }
  if (toolName === "scrapling_extract" || toolName === "scrapling_session_read") {
    return config.extractMaxOutputChars.get();
  }
  // locate / links 也只解析调用方给的 HTML，产出体量与 extract 同档。
  if (toolName === "scrapling_locate" || toolName === "scrapling_links") {
    return config.extractMaxOutputChars.get();
  }
  if (toolName === "scrapling_capture_xhr") {
    return config.xhrMaxOutputChars.get();
  }
  if (toolName === "scrapling_read_document") {
    return config.documentMaxOutputChars.get();
  }
  return config.renderMaxOutputChars.get();
}

/** 内部哨兵：区分「无需环境」与「环境已满足」，两者都不等于「环境缺失」。 */
const NONE = "none" as const;

/** 一个工具没被注册的原因。 */
export type SkipReason =
  | "disabled"
  | "scrapling-missing"
  | "browser-missing"
  | "documents-missing"
  | "jobs-unavailable"
  | "attachments-missing"
  | "session-state-unavailable";

/** 注册计划的结果。 */
export interface ToolPlan {
  /** 会被注册的工具名，按登记表顺序。 */
  readonly ready: readonly string[];
  /** 被跳过的工具与原因，供日志与设置卡提示使用。 */
  readonly skipped: readonly { name: string; reason: SkipReason }[];
}

/**
 * 算出这次该注册哪些工具。
 *
 * 两个维度同时看：用户的开关，以及运行环境到底具备什么。前者是用户说了算，后者是
 * 探测出来的既成事实 —— 缺能力时**不注册**而不是注册了再报错，这样模型根本看不到
 * 一个必然失败的工具，不会白白浪费一轮。
 *
 * @param flags - 每工具开关快照
 * @param capabilities - sidecar 握手报上来的能力；undefined 表示尚未探测成功
 * @param jobsReady - 作业后端是否可用（false 时爬虫不注册）
 * @param attachmentsReady - 附件落库能力是否可用（false 时截图不注册）
 * @param sessionStateReady - sessionStateDir 是否已配置（false 时登录态存取不注册）
 * @returns 注册计划
 */
export function planTools(
  flags: ToolFlags,
  capabilities: SidecarCapabilities | undefined,
  jobsReady = false,
  attachmentsReady = true,
  sessionStateReady = false,
): ToolPlan {
  const ready: string[] = [];
  const skipped: { name: string; reason: SkipReason }[] = [];
  const satisfied = (requires: ToolRequirement): SkipReason | typeof NONE => {
    if (requires === "documents") {
      return capabilities?.documents === true ? NONE : "documents-missing";
    }
    // 还没握手成功时一律按「缺 scrapling」处理：没有 scrapling，后面什么都没意义。
    if (capabilities?.scrapling !== true) {
      return "scrapling-missing";
    }
    if (requires === "browser" && !capabilities.browser) {
      return "browser-missing";
    }
    if (requires === "browser-or-remote" && !capabilities.browser && capabilities.remote !== true) {
      return "browser-missing";
    }
    // 作业后端缺失时爬虫必挂：`jobs.start()` 会在发起任何请求之前抛
    // 「no job controller serves this agent」。不注册它，模型就不会浪费一轮去调一个
    // 注定失败的工具 —— 与 browser-missing 同一套取舍。
    if (requires === "jobs" && !jobsReady) {
      return "jobs-unavailable";
    }
    // 登录态存取要有写到磁盘目录：sessionStateDir 为空时 sidecar 一律回
    // `SESSION_STATE_DISABLED`，注册出去就是两只注定失败的工具。
    if (requires === SESSION_STATE_REQUIREMENT && !sessionStateReady) {
      return "session-state-unavailable";
    }
    return NONE;
  };

  for (const spec of TOOL_SPECS) {
    const missing = satisfied(spec.requires);
    const enabled = flags[spec.flag];
    if (missing !== NONE) {
      skipped.push({ name: spec.name, reason: missing });
    } else if (!enabled) {
      skipped.push({ name: spec.name, reason: "disabled" });
    } else if (spec.name === "scrapling_screenshot" && !attachmentsReady) {
      // 环境满足、开关也开，但截图没有落库去处：不注册，免得模型点开一个必然失败的按钮。
      skipped.push({ name: spec.name, reason: "attachments-missing" });
    } else {
      ready.push(spec.name);
    }
  }
  return { ready, skipped };
}

/**
 * 解析 sidecar 的工作目录。
 *
 * profile 目录没有暴露给插件（`ocr-review` 也是退回 `os.homedir()` 派生），所以这里
 * 沿用同样的做法：默认落在 `~/.dsh-scrapling`，用户可以在设置里改。这个目录要能写 ——
 * adaptive 的 SQLite 指纹库就落在这里。
 *
 * @param configured - 用户配置的目录；空白则用默认
 * @returns 绝对路径
 */
export function resolveDataDir(configured: string): string {
  const trimmed = configured.trim();
  if (trimmed.length > 0) {
    return path.resolve(trimmed);
  }
  return path.join(os.homedir(), ".dsh-scrapling");
}

/** 选中的解释器，以及它为什么被选中。 */
export interface PythonChoice {
  /** 交给 `ctx.subprocess.resolveExecutable` 的那个名字或绝对路径。 */
  readonly path: string;
  /** 选中来源：显式配置 / 托管 venv / 裸托管解释器 / 仓内 venv / PATH。 */
  readonly via: "configured" | "managed-venv" | "managed" | "_env/.venv" | "PATH";
}

/**
 * 定下这次用哪个 Python。
 *
 * 解析本体在 `lib/runtime.ts` 的 `resolveRuntime`：显式配置 → 托管 venv → 裸托管解释器（这两档
 * 只在 macOS arm64 / Windows x64 上尝试）→ 仓内 `_env/.venv`（`py:setup` 建的那份；POSIX 认可执行位，
 * Windows 认文件存在）→ PATH（POSIX 是 `python3`，Windows 是 `python`）。这里只把 runtime
 * 那一层的 `repo` / `path` 标签翻成 `_env/.venv` / `PATH`，其余原样透传（`managed-venv` 与 `managed` 必须分开报，
 * 见 {@link PythonChoice.via}）。
 *
 * @param configured - 设置卡上的 `pythonBin`；空白表示没表态
 * @param packageRoot - 包根目录（`host.js` 所在的那一层）
 * @param dataDir - 数据目录；托管两档（仅 macOS arm64 / Windows x64）从它下面探 `runtime/venv` 与 `runtime/python`
 * @returns 选中的解释器与来源
 */
export function resolvePythonBin(
  configured: string,
  packageRoot: string,
  dataDir = "",
): PythonChoice {
  const runtime = resolveRuntime({
    pythonBin: configured,
    dataDir,
    repoRoot: packageRoot,
  });
  if (runtime.via === "repo") {
    return { path: runtime.pythonPath, via: "_env/.venv" };
  }
  if (runtime.via === "path") {
    return { path: runtime.pythonPath, via: "PATH" };
  }
  return { path: runtime.pythonPath, via: runtime.via };
}

/**
 * 确保 sidecar 的工作目录存在。
 *
 * 这是必须的：`ctx.subprocess` 拿到一个不存在的 `cwd` 会直接 ENOENT，而 sidecar 还没
 * 起来，报错只会表现为「进程起不来」，看不出真正的原因是目录缺失。目录里还要放 adaptive 的
 * SQLite 指纹库，本来就得可写。
 *
 * @param dir - 绝对路径
 */
async function ensureDataDir(dir: string): Promise<void> {
  await mkdir(dir, { recursive: true });
}

/**
 * 数据目录建不出来时的处置。
 *
 * 目录建不出来 sidecar 的 cwd 必然 ENOENT，进程起不来 —— 与「解释器起不来」同一档，
 * 所以跟 failFastOnMissingPython 的既有表态走：开着抛 CONFIG_INVALID 拒绝加载，不静默
 * 降级成「设置卡能开、工具一个没有」的空壳；关着才降级，返回要 warn 的那一行。文案点名
 * dataDir 与具体路径，不冒充 sidecar 的死因。
 *
 * @param error - ensureDataDir 捕获到的错误
 * @param dataDir - 已解析的数据目录
 * @param failFast - failFastOnMissingPython 的当前表态
 * @returns 降级路径要打的 warn；failFast 时不返回（直接抛）
 */
function handleDataDirFailure(error: unknown, dataDir: string, failFast: boolean): string {
  const detail = `dataDir 指向的 ${dataDir} 建不出来：${String(error)}。`;
  if (failFast) {
    throw new SidecarError(
      "CONFIG_INVALID",
      `${detail}插件已拒绝加载；把 dataDir 指向一个可写的目录，或把 failFastOnMissingPython 关掉降级运行。`,
    );
  }
  return `[dsh-scrapling] ${detail}本插件不注册任何工具。`;
}

/**
 * 爬虫进度事件的路由表：crawlId → 那是哪个作业的输出环形缓冲。
 *
 * 为什么不是单个槽位：`py/crawl.py` 的 `MAX_CONCURRENT_CRAWLS` 是 2，`crawl.run` 立刻
 * 返回、作业在后台跑，所以模型完全可以在第一只蜘蛛还在跑时再起一只。单槽位下两只蜘蛛的
 * 事件会一起落进最后登记的那个作业 —— 一只的「N/M」进度出现在另一只的输出里。
 *
 * 事件帧与 `crawl.run` 的响应走同一条 stdout，唯一可用的归属键是帧里的 crawlId；而
 * crawlId 在响应回来之前宿主并不知道，所以 `crawlStarted` 这一帧（Python 在 return 之前
 * 就发出）通常会被丢掉 —— 它携带的那句话由工具层自己打的那行 progress 覆盖，没有信息
 * 损失。
 */
export interface CrawlEventRouter {
  /** 登记某个 crawlId 的输出出口。 */
  readonly register: (crawlId: string, sink: CrawlSink) => void;
  /** 遗掉一个出口的全部登记（作业结束、被取消）。 */
  readonly forget: (sink: CrawlSink) => void;
  /** 把一帧事件交给它所属的作业；没有登记时先缓存，等 register 到达再补发。 */
  readonly route: (crawlId: string, text: string) => void;
}

/**
 * 建一份爬虫事件路由表。
 *
 * 导出是为了能被直接测：`forget` 的「不匹配」那条分支与 `route` 的「没有登记」那条分支
 * 都要靠构造两个作业才走得到，而整条链路只在真拉起 Python 的集成用例里才有事件。
 *
 * `crawl.run` 的响应与事件帧共用一条 stdout，而 Python 在 return 之前就会发
 * `crawlStarted`，紧接着还可能发 `progress` / `crawlSkipped` / `crawlError`。这些帧
 * 到达时 Host 还没拿到 crawlId，`register` 尚未执行；旧实现直接丢掉，表现是作业输出
 * 里只剩页面正文、没有任何进度或跳过原因。这里按 crawlId 暂存一小段，register 到达时
 * 按序补发；暂存有全局上限，避免永不 register 的 crawl 把内存留成无界队列。
 *
 * @returns 路由表
 */
export function createCrawlEventRouter(): CrawlEventRouter {
  const sinks = new Map<string, CrawlSink>();
  const pending = new Map<string, string[]>();
  const MAX_PENDING_CRAWLS = 32;
  const MAX_PENDING_EVENTS = 64;
  return {
    register: (crawlId, sink): void => {
      sinks.set(crawlId, sink);
      const queued = pending.get(crawlId);
      if (queued !== undefined) {
        pending.delete(crawlId);
        for (const text of queued) {
          sink.append(text);
        }
      }
    },
    forget: (sink): void => {
      for (const [crawlId, registered] of sinks) {
        if (registered === sink) {
          sinks.delete(crawlId);
          // 已经交给这个作业的 crawlId 不再需要暂存；未知 crawlId 的早期事件仍
          // 保留给可能随后 register 的作业，但受上面的全局上限约束。
          pending.delete(crawlId);
        }
      }
    },
    route: (crawlId, text): void => {
      const sink = sinks.get(crawlId);
      if (sink !== undefined) {
        sink.append(`${text}\n`);
        return;
      }
      let queued = pending.get(crawlId);
      if (queued === undefined) {
        if (pending.size >= MAX_PENDING_CRAWLS) {
          const oldest = pending.keys().next().value;
          /* v8 ignore next -- pending.size >= MAX_PENDING_CRAWLS 保证迭代器至少有一项 */
          if (oldest !== undefined) {
            pending.delete(oldest);
          }
        }
        queued = [];
        pending.set(crawlId, queued);
      }
      if (queued.length < MAX_PENDING_EVENTS) {
        queued.push(`${text}\n`);
      }
    },
  };
}

/**
 * 把作业句柄包装成工具层要的输出出口。
 *
 * @param job - 作业句柄
 * @param signal - 作业的取消信号
 * @param router - 爬虫事件路由表
 * @returns 输出出口
 */
function sinkOf(
  job: { append: (text: string) => void; updateProgress: (line: string) => void },
  signal: AbortSignal,
  router: CrawlEventRouter,
): CrawlSink {
  const sink: CrawlSink = {
    append: (text): void => {
      job.append(text);
    },
    progress: (line): void => {
      job.updateProgress(line);
    },
    signal,
    track: (crawlId): void => {
      router.register(crawlId, sink);
    },
  };
  return sink;
}

/**
 * 作业后端能不能起作业。
 *
 * 判据是 `attachController` 在不在 —— 而不是"`ctx.jobs` 存在"（它几乎总在），也不是
 * "试着起一个作业"（那会留一条记录、还要处理清理失败）。
 *
 * 为什么 `attachController` 就够：`scrapling_crawl` 起作业时自己挂 controller
 * （见 `startUnderCrawlController`），所以后端只要能 attach 就能起。反过来，一个连
 * `attachController` 都没有的注册表实现，本插件确实无从挂闸门。
 *
 * @param jobs - `ctx.get("jobs")` 的取值
 * @returns 可用为 true
 */
function probeJobsReady(jobs: unknown): boolean {
  if (typeof jobs !== "object" || jobs === null) {
    return false;
  }
  const face = jobs as { attachController?: unknown; start?: unknown };
  return typeof face.attachController === "function" && typeof face.start === "function";
}

/** 作业注册登记表的最小类型：本包只用到 start 与 attachController。
 *  两个成员都按泛型给，调用方传什么类型就回什么类型 —— 不镜像宿主那份 JobSpec。 */
interface CrawlJobsFace<Spec, Id> {
  start: (spec: Spec) => Id;
  attachController: (name: string) => () => void;
}

/**
 * 在**自挂的 controller 作用域内**起一个作业，返回后立刻撤销附着。
 *
 * 为什么不是常驻附着：`attachController` 是往宿主那一层登记「有人能收这桶作业」的闸门。
 * 常驻一枚等于在本插件活着的整段时间里替全宿主开着它 —— 而官方契约要求生产者起的作业
 * 必须是 owner 收得掉的。只在 `start()` 那一瞬挂着，宿主其余判定一个字不变。
 *
 * @param jobs - 作业注册表
 * @param spec - 作业描述（原样交给 `start`）
 * @returns 作业 id
 */
function startUnderCrawlController<Spec, Id>(jobs: CrawlJobsFace<Spec, Id>, spec: Spec): Id {
  const detach = jobs.attachController("scrapling: crawl");
  try {
    return jobs.start(spec);
  } finally {
    detach();
  }
}

/**
 * 把作业主体抛出的错误折成结算行的 detail。
 *
 * 带码的错误（sidecar 的 `BAD_ARGS` / `URL_BLOCKED`）必须把码留在文案最前面，模型
 * 才能据此改参数；其它错误（宿主服务、意外异常）保留原文，不编一个假码出来。
 *
 * @param error - 作业主体捕获到的错误
 * @returns 写进 JobOutcome.detail 的文案
 */
export function crawlFailureDetail(error: unknown): string {
  if (error instanceof SidecarError) {
    // 幂等：Python 侧有时已把码拼进 message，再拼一次就是 `X: X: …`。
    return sidecarErrorWithCode(error.code, error.message, error.details, { cause: error }).message;
  }
  return String(error);
}

/**
 * 起一个爬虫后台作业。
 *
 * 作业产出者返回的 `done` **不能 reject**：运行时会把 rejection 翻成 `failed`，而那
 * 只是记录状态、不代表工作真的停了。所有失败都走显式的 `killed` outcome，语义才准确。
 *
 * @param ctx - 宿主上下文
 * @param router - 爬虫事件路由表
 * @param label - 一行说明（模型可见）
 * @param run - 作业主体
 * @returns 作业 id
 */
// 返回 Promise 却是非 async 是刻意的：jobs.start 同步，而下面两处 Promise.resolve/reject
// 要保证同步抛错也落成 rejection。改成 async 就得连带重写那三处 return —— 实测另报
// unicorn/no-useless-promise-resolve-reject 三条与 typescript/return-await 一条。
// oxlint-disable-next-line typescript/promise-function-async -- 返回 Promise 的非 async 包装是刻意的
function startCrawlJob(
  ctx: Context,
  router: CrawlEventRouter,
  label: string,
  run: CrawlJobRunner,
): Promise<string> {
  // jobs 是可选服务：并非每个 profile 都装了作业后端，因此它不在 inject 里。文档的规则是
  // 可选服务一律用 ctx.get(name) 取 —— 属性代理 ctx.jobs 走的是
  // 只向祖先的 fiber 遍历（cordis vendor/cordis/src/reflect.ts），而 jobs 由兄弟 fiber 提供时
  // 那次遍历会一路走到 root 然后抛错；ctx.get 走全局 isolate store，与拓扑无关。
  // 在使用点取而不是 apply 时取一次：作业后端可能在插件装上之后才出现。
  const jobs = ctx.get("jobs");
  if (jobs === undefined) {
    return Promise.reject(
      new SidecarError(
        "JOBS_UNAVAILABLE",
        "这个 profile 没有作业后端（ctx.jobs 不可用），scrapling_crawl 需要它来跑后台作业。" +
          "本插件在注册时已按能力跳过 crawl，走到这里说明注册之后后端被卸载了。" +
          "单页抓取（scrapling_fetch / extract / render）不受影响。",
      ),
    );
  }
  // 自己挂一枚 controller，只在 `start()` 那一瞬。
  //
  // 为什么必需：`dsh-jobs-local` 的 `servesOwner` 先看**宿主那一层**有没有 controller
  // 附着，没有才看 owner 的 scope 链；而 `attachController` 只能往宿主那一层注册（它用的是
  // jobs 服务自己的 ctx）。web profile 把宿主那一层的 `tool-jobs` **显式 disabled**（改由各
  // preset 提供），于是宿主平面恒为空 —— 裸 `start()` 在默认 profile 下必抛
  // 「background jobs unavailable: no job controller serves this agent (load
  // @deepseek-ai/dsh-tool-jobs in its composition)」。
  // 同工作区的 `dsh-ocr-review` 用同一条解法（`startUnderOcrController`），本工具照做。
  //
  // 为什么只挂一瞬：常驻一枚等于在「宿主故意没装 job 工具」的组成里替全宿主开着那道闸门。
  // detach 之后 `start()` 立刻回到被拒（实测），所以这不会改变宿主的任何既有判定。
  // jobs.start 本身是同步的；用 Promise.resolve 包一层是为了匹配工具层那条
  // async 契约 —— 免得以后真要等点什么（比如先确认会话）时再改两边。
  // attachController 与 start 在调用一刻同步抛（注册表在、controller 却没了的那一类）
  // 也必须落成 rejection：本函数声明的是 Promise<string>，同步 throw 不落入声明的
  // Promise，而是沿调用栈直接抛出，调用方的 .catch 收不到；文案与上面「jobs 不在」那支
  // 同码，宿主原样的报错少一句模型可执行的上下文。
  try {
    return Promise.resolve(
      startUnderCrawlController(jobs, {
        kind: "scrapling",
        label,
        description: `scrapling_crawl: ${label}`,
        run: (job) => {
          const controller = new AbortController();
          const sink = sinkOf(job, controller.signal, router);
          // 取消只置 signal；sidecar 客户端作废当前请求并发送 cancel 帧，不拆共享进程。
          // 爬虫自身仍由 drainCrawl 的 crawl.stop 显式叫停。
          controller.signal.addEventListener(
            "abort",
            () => {
              router.forget(sink);
            },
            { once: true },
          );
          const done = (async (): Promise<JobOutcome> => {
            // 作业结束后 sidecar 仍可能推来收尾帧，它们会被写进一个已经结束的作业。清在这里，
            // 且按出口身份清 —— 两只蜘蛛并行时不该由旧的把新的登记一起清掉。
            try {
              await run(sink);
              return { status: "completed" };
            } catch (error: unknown) {
              // 取消不是失败：signal 已被 abort 时给 killed 一个可读原因，让作业面板与模型
              // 分得清「我让它停的」与「它自己断了」。JobOutcome 的状态词表只有
              // completed / killed / failed，所以取消也落 killed，靠 detail 区分。
              if (controller.signal.aborted) {
                return { status: "killed", detail: "cancelled" };
              }
              // sidecar 错误把码带进 detail：作业结算行是模型看结果的唯一一帧，丢了码
              // 就只剩一句光秃秃的话，而 URL_BLOCKED / BAD_ARGS 该带它去修正参数。
              return { status: "failed", detail: crawlFailureDetail(error) };
            } finally {
              router.forget(sink);
            }
          })();
          return {
            cancel: (): void => {
              controller.abort();
            },
            done,
          };
        },
      }),
    );
  } catch (error) {
    return Promise.reject(
      new SidecarError(
        "JOBS_UNAVAILABLE",
        `作业后端在起作业那一刻抛错：${String(error)}。` +
          "scrapling_crawl 需要一个能 attach controller 的作业后端；" +
          "单页抓取（scrapling_fetch / extract / render）不受影响。",
      ),
    );
  }
}

/**
 * sidecar 启动失败时的兜底文案。
 *
 * 统一走 String() 而不对 Error 分流：`String(new Error("x"))` 得到 "Error: x"，
 * 既带上了错误类名又带着消息，比只取 message 信息更多；少一条分支也就少一处
 * 「测试永远走不到」的代码。
 *
 * @param error - 捕获到的任意值
 * @returns 可直接进日志的一行
 */
function probeFailure(error: unknown): string {
  return `[dsh-scrapling] 未能启动 Python sidecar：${String(error)}`;
}

/**
 * 取这次抓取要用的代理地址：设置卡上的 proxyUrl 优先，否则跟随环境的代理变量。
 *
 * 浏览器引擎不认环境变量，所以显式配置是让 render / capture_xhr 走代理的唯一
 * 办法；静态抓取由 curl_cffi 自行读环境，两者因此共用这一个来源。
 *
 * @param config - 已解析的设置
 * @returns 代理地址；留空表示跟随环境
 */
function proxyOf(config: Config): string {
  return config.proxyUrl.get().trim();
}

/** 逗号串切成列表：去空白、丢空项。 */
function commaList(raw: string): string[] {
  return raw
    .split(",")
    .map((item) => item.trim())
    .filter((item) => item.length > 0);
}

/**
 * 把出站闸门那几项设置折成 `createUrlPolicy` 的入参。
 *
 * 逗号串一律按「切分 → 去空白 → 丢空项」处理，列表空时整条键不给：策略侧把缺席当作「用内建
 * 默认」，交一个空数组会盖掉那个默认。这一层单独成函数，是因为合成段只作用于 DNS 解析结果，
 * 闸门用 IP 字面量探不到它——透传是否成立只能在返回值上判。
 *
 * @param config - 已解析的设置
 * @returns 交给 `createUrlPolicy` 的入参（不含 resolver）
 */
export function urlPolicyOptionsOf(config: Config): UrlPolicyOptions {
  const nat64Prefixes = commaList(config.nat64Prefixes.get());
  const allowHosts = commaList(config.allowedHosts.get());
  const syntheticRanges = commaList(config.syntheticDnsRanges.get());
  return {
    maxUrlLength: config.maxUrlLength,
    ...(nat64Prefixes.length > 0 ? { nat64Prefixes } : {}),
    ...(allowHosts.length > 0 ? { allowHosts } : {}),
    ...(syntheticRanges.length > 0 ? { syntheticRanges } : {}),
  };
}

/**
 * Host 侧出站 URL 准入闸门：判否就地抛 `URL_BLOCKED`，请求根本不发出去。
 *
 * 这是 `lib/url-policy.ts` 在生产装配里的构造点——没有这里，那份判定就只剩测试一个
 * 调用者，Host 侧那道 SSRF 防线形同虚设（真防线只剩 Python 侧 guard.py 一道）。
 * 两侧都要有：Host 侧判完到子进程真连之间隔着一个进程边界，
 * DNS 记录在这中间被改就能绕过（TOCTOU）。
 *
 * 策略参数里的 `nat64Prefixes` 来自同一枚设置，与 Python 侧共用同一份配置，两边判定同解。
 *
 * @param config - 已解析的设置
 * @returns 闸门函数；判否时 reject，通过时交回归一后的 URL
 */
export function createUrlGate(config: Config): (url: string) => Promise<string> {
  // 闸门参数里 nat64Prefixes / allowedHosts / syntheticDnsRanges 都标了 volatile：设置卡改值
  // 不会重跑 apply，装配期建一次 policy 会让改后的名单、前缀永远不生效（撤掉的白名单还继续
  // 放行）。按当前设置重建，键相同就复用旧 policy，省掉每次请求重新解析前缀与前缀表。
  let cachedKey = "";
  let policy: ReturnType<typeof createUrlPolicy> | undefined;
  const policyNow = (): ReturnType<typeof createUrlPolicy> => {
    const options = urlPolicyOptionsOf(config);
    const key = JSON.stringify(options);
    if (policy === undefined || key !== cachedKey) {
      try {
        policy = createUrlPolicy(options);
      } catch (error) {
        // gates-allow: 方向是**拒绝加载**而不是「忽略这一条」：丢掉一个前缀 = 把它内嵌的私网 IPv4 当成
        // 普通公网 IPv6 放行，比「插件起不来」危险得多。把底层那条原始 Error 换成一句
        // 部署方读得懂的话，指明该改哪个设置项、长什么样。
        throw new SidecarError(
          "CONFIG_INVALID",
          `nat64Prefixes 配置非法：${String(error)}。每项须形如 <IPv6 前缀>/<32|40|48|56|64|96>，` +
            "逗号分隔。插件已拒绝加载，以免把藏在 IPv6 里的私网 IPv4 当成公网放行。",
        );
      }
      cachedKey = key;
    }
    return policy;
  };
  // 初始配置非法仍在装配期抛（保持原有装载期拒绝语义）。
  policyNow();
  return async (url: string): Promise<string> => {
    const verdict = await policyNow().verify(url);
    if (!verdict.ok) {
      // 这条文案会进会话日志与模型上下文：模型交进来的地址原样回显，`user:pass@host`
      // 里的口令就跟着泄露。展示层脱敏，判定与连接仍用原串。
      throw new SidecarError("URL_BLOCKED", `${redactUrlSecrets(url)}: ${verdict.message}`);
    }
    // 交回归一串，让 sidecar 发出去的与这里判过的是同一个地址。
    return verdict.url.toString();
  };
}

/**
 * 两个 web provider 共用的热改项读取器。
 *
 * 下列 provider 相关的 `.volatile()` 设置各对应一枚取值函数：设置卡改值**不会重跑 `apply`**
 * （宿主只把新值提交给已装好的那份配置引用），所以任何在装配时抄下值的写法都会让旋钮
 * 失效而毫无征兆。抽成具名工厂有两个好处：两个 provider 只有一处口径，且「读取器真的每次
 * 现取」可以直接对着它测 —— 不必为了覆盖五个箭头去真起一个 sidecar。
 *
 * 非 volatile 的部署值（各后端端点、renderTopN）不在这里：它们改值本来就要重装，传字面量
 * 就够了；混进来反而让调用点看不出哪些是热改位。
 *
 * @param config - 已解析的设置
 * @returns 十位热改项各自的读取器
 */
export function providerReadersOf(config: Config): {
  backend: () => SearchBackend;
  apiKey: () => string;
  braveApiKey: () => string;
  serperApiKey: () => string;
  searxngEndpoint: () => string;
  publicFallback: () => boolean;
  maxOutputBytes: () => number;
  searchMaxOutputBytes: () => number;
  timeoutMs: () => number;
  fetchStrategy: () => WebFetchStrategy;
} {
  return {
    backend: () => config.searchBackend.get(),
    apiKey: () => config.tavilyApiKey.get(),
    braveApiKey: () => config.braveApiKey.get(),
    serperApiKey: () => config.serperApiKey.get(),
    searxngEndpoint: () => config.searxngEndpoint.get(),
    publicFallback: () => config.searchPublicFallback.get(),
    maxOutputBytes: () => config.fetchMaxOutputChars.get(),
    searchMaxOutputBytes: () => config.searchMaxOutputBytes.get(),
    timeoutMs: () => config.fetchTimeoutMs.get(),
    fetchStrategy: () => config.webFetchStrategy.get(),
  };
}

/**
 * 把本插件注册成 ctx.web 的 fetch provider，让内置 web_fetch 由 Scrapling 执行。
 *
 * 抽出来是为了让 apply() 保持可读。开关默认开（真接管内置 web_fetch），但部署侧仍要再配一次
 * `fetchProvider: "scrapling"`：否则 base bundle 里那条 `fetchProvider: http` 仍然赢，而多个
 * 可用 provider 又没点名时会报 WEB_PROVIDER_AMBIGUOUS，把内置工具直接弄坏。
 *
 * @param ctx - 宿主上下文
 * @param sidecar - 已握手的 sidecar 客户端
 * @param config - 已解析的设置
 */
function registerFetchProvider(ctx: Context, sidecar: SidecarClient, config: Config): void {
  const readers = providerReadersOf(config);
  const provider = createWebFetchProvider({
    sidecar,
    // 传读取器而不是当下的值：这三个都是 volatile 位，抄进闭包的值在设置卡改完后就永远
    // 停在旧值（`apply` 不会重跑）。
    maxOutputBytes: readers.maxOutputBytes,
    timeoutMs: readers.timeoutMs,
    fetchStrategy: readers.fetchStrategy,
  });
  // sidecar 未就绪也注册：宿主的 provider 列表按注册面展示（列表不过滤可用性），而歧义判定
  // 只数 available() 为真的 provider —— 注册一条不可用的不改变内置 web_fetch 的选择结果，
  // 却让用户在 provider 列表里看得见 scrapling，并知道环境尚未就绪。
  ctx.web.registerFetchProvider(provider);
  ctx.logger.info(
    provider.available()
      ? `[dsh-scrapling] 已注册 ctx.web fetch provider（id=${PROVIDER_ID}）。` +
          '内置 web_fetch 要真正走它，部署配置里还需写 fetchProvider: "scrapling"。'
      : `[dsh-scrapling] 已注册 ctx.web fetch provider（id=${PROVIDER_ID}；sidecar 尚未就绪，provider 列表可见但暂不可用）。` +
          '内置 web_fetch 要真正走它，部署配置里还需写 fetchProvider: "scrapling"。',
  );
}

/** 取可选的 deepseekAuth 服务；服务缺席或形状不合时回 undefined。 */
function deepseekAuthOf(ctx: Context): DeepSeekAuthLike | undefined {
  const value: unknown = ctx.get("deepseekAuth");
  return isDeepSeekAuth(value) ? value : undefined;
}

/**
 * 读取当前发起请求所属会话的模型路线 id。
 *
 * alpha.2 起 `WebSearchRequest` 不再携带 `llmProvider`；官方 DeepSeek 搜索 provider 从
 * `agents.currentInitiator()` 的会话请求上下文取同一枚路线。服务缺席、方法抛错或字段不是
 * 非空字符串时返回 undefined，让鉴权按不指定路线选择凭据。
 *
 * @param ctx - 宿主上下文
 * @returns 路线 id 或 undefined
 */
function serviceFieldOf(value: unknown, key: string): unknown {
  return isRecord(value) ? value[key] : undefined;
}

export function currentLlmProviderOf(ctx: Context): string | undefined {
  let provider: unknown;
  try {
    const agents: unknown = ctx.get("agents");
    const initiator = serviceFieldOf(agents, "currentInitiator");
    const current: unknown =
      isRecord(agents) && typeof initiator === "function"
        ? Reflect.apply(initiator, agents, [])
        : undefined;
    const session = serviceFieldOf(current, "session");
    const requestContext = serviceFieldOf(session, "requestContext");
    const route: unknown =
      isRecord(session) && typeof requestContext === "function"
        ? Reflect.apply(requestContext, session, [])
        : undefined;
    provider = serviceFieldOf(route, "provider");
  } catch {
    // gates-allow: [silent-catch] 当前模型路线是可选增强，服务缺席或调用抛错时按不指定路线降级
    provider = undefined;
  }
  return typeof provider === "string" && provider.length > 0 ? provider : undefined;
}

function searchProviderOf(
  ctx: Context,
  config: Config,
  sidecar: SidecarClient,
  urlGate: (url: string) => Promise<string>,
): WebSearchProvider {
  return createWebSearchProvider({
    sidecar,
    // provider 相关的热改项一律传读取器，与非热改的部署值分开写（见 providerReadersOf）。
    ...providerReadersOf(config),
    apiEndpoint: config.tavilyApiEndpoint,
    bingEndpoint: config.bingEndpoint,
    braveEndpoint: BRAVE_SEARCH_ENDPOINT,
    serperEndpoint: SERPER_SEARCH_ENDPOINT,
    duckduckgoEndpoint: config.duckduckgoEndpoint,
    deepseekAuth: deepseekAuthOf(ctx),
    deepseekEndpoint: () => config.deepseekSearchEndpoint,
    currentLlmProvider: () => currentLlmProviderOf(ctx),
    fetchImpl: globalThis.fetch,
    renderTopN: config.searchRenderTopN,
    urlGate,
  });
}

/**
 * `mcp` 模式的装配：把同一份工具表端给 MCP server，原生工具一个都不注册。
 *
 * 截图在本模式下不落宿主 attachment 库，而是走 {@link createMcpImageSink}：MCP 客户端要的
 * 是 image content，而外部连接没有所属会话可以挂附件。
 *
 * @param ctx - 宿主上下文
 * @param config - 已解析的设置（端口与模式都在这里）
 * @param plan - 与 native 同一份注册计划
 * @param depsFor - 按工具补好预算后的依赖包
 * @param search - 搜索发现层；不可用时 MCP 侧也不端 `search`
 * @param env - 读 token 用的环境，测试可注入
 */
/** 装配工具这一层所需的一切；模式判据与 MCP server 共用同一份。 */
export interface SurfaceArgs {
  readonly ctx: Context;
  readonly config: Config;
  readonly plan: ToolPlan;
  readonly depsFor: (spec: ToolSpec) => ToolDeps;
  readonly search: WebSearchProvider;
  readonly env: NodeJS.ProcessEnv;
  /**
   * 当前语言的文案表。
   *
   * 可选而不是必填：MCP 这一面在测试里被单独装配，而它只用到搜索工具那几条文案 ——
   * 真装配路径（`apply`）一定给，测试不给时按中文默认走。
   */
  readonly messages?: ScraplingMessages | undefined;
}

/**
 * 宿主 mcpManager 挂在 web-app 与 sdk-app 两个组合包里（alpha.3 起 SDK 默认组合也装了它，
 * 见 deepseek-harness `packages/bundle/sdk-app/cordis.patch.yml`）；base / headless /
 * sdk-minimal / acp-app 没有。可选服务一律 `ctx.get` 取。
 */
interface McpManagerLike {
  register: (name: string, entry: McpRegistrationEntry) => () => void;
}

/** 动态注册 entry 的最小形状（宿主 ServerEntrySchema 校验；超时必填，reconnect 走宿主默认）。 */
interface McpRegistrationEntry {
  transport: "stdio" | "streamable-http";
  command?: string;
  args?: string[];
  url?: string;
  headers?: Record<string, string>;
  /** stdio 进程的环境变量增量；宿主 schema 只允许 stdio 条目带它。 */
  env?: Record<string, string>;
  toolCallTimeoutMs: number;
  /** 每次启动尝试的预算；缺省由宿主 schema 给 30s。 */
  startupTimeoutMs?: number;
  closeTimeoutMs: number;
  reconnect: Record<string, unknown>;
  toolLoading: McpToolLoading;
}

function isMcpManager(value: unknown): value is McpManagerLike {
  return (
    typeof value === "object" &&
    value !== null &&
    "register" in value &&
    typeof value.register === "function"
  );
}

function mcpManagerOf(ctx: Context): McpManagerLike | undefined {
  const manager: unknown = ctx.get("mcpManager");
  return isMcpManager(manager) ? manager : undefined;
}

/** 动态注册一枚 MCP server（名 MCP_SERVER_NAME）；取不到 mcpManager 或注册失败（重名等）
 *  回退既有接入方式，返回是否注册成功。注册项随本插件生命周期撤除（ctx.effect）。 */
function registerMcpDynamic(ctx: Context, entry: McpRegistrationEntry): boolean {
  const manager = mcpManagerOf(ctx);
  if (manager === undefined) {
    return false;
  }
  try {
    const dispose = manager.register(MCP_SERVER_NAME, entry);
    ctx.effect(() => dispose);
    return true;
  } catch (error) {
    ctx.logger.warn(`[dsh-scrapling] MCP 动态注册失败，回退既有接入：${String(error)}`);
    return false;
  }
}

export async function startMcpSurface(args: SurfaceArgs): Promise<McpServerHandle> {
  const { config, ctx, depsFor, env, plan, search } = args;
  const sink = createMcpImageSink();
  const ready = new Set(plan.ready);
  const tools: { name: string; definition: ToolDefinition }[] = [];
  for (const spec of TOOL_SPECS) {
    if (ready.has(spec.name)) {
      tools.push({
        name: spec.name,
        definition: spec.build({ ...depsFor(spec), attachments: sink }),
      });
    }
  }
  const entries = mcpToolEntries(
    tools,
    search.available() ? mcpSearchTool(search, args.messages ?? MESSAGES.zh) : undefined,
  );
  const token = (env[MCP_TOKEN_ENV] ?? "").trim();
  const handle = await startMcpServer({
    port: config.mcpPort,
    entries,
    imageSink: sink,
    ...(token.length > 0 ? { token } : {}),
  });
  ctx.effect(() => () => handle.close());
  const registered = registerMcpDynamic(ctx, {
    transport: "streamable-http",
    url: handle.url,
    ...(token.length > 0 ? { headers: { Authorization: `Bearer ${token}` } } : {}),
    toolCallTimeoutMs: 120_000,
    closeTimeoutMs: 5000,
    reconnect: {},
    toolLoading: config.mcpToolLoading,
  });
  const notice = token.length > 0 ? " · 需要 bearer token" : " · 无 token，只绑回环";
  const via = registered ? "已动态注册到宿主 mcpManager" : "需手配 dsh-mcp-client 接入";
  ctx.logger.info(
    `[dsh-scrapling] MCP server：${handle.url} · ${String(entries.length)} 个工具${notice} · ${via}`,
  );
  return handle;
}

/**
 * 给一条工具定义挂上常驻指引声明。
 *
 * 用展开而不是 `Object.defineProperty`：`guidance` 是只读常量，不像 `timeoutMs` 那样要活视图；
 * 展开出来的是新对象，builder 返回的那份不被改写（`mcp` 模式复用同一批 builder，别把提示词
 * 面的字段带进 MCP server 的定义里）。
 *
 * @param definition - builder 交出来的定义
 * @param guidance - 本插件所有工具共用的那一份
 * @returns 带 `guidance` 的新定义
 */
function withUsageGuidance(definition: ToolDefinition, guidance: ToolGuidance): ToolDefinition {
  return { ...definition, guidance };
}

/** `registerNativeTool` 取用的宿主面；结构类型便于在测试里只造这两项。 */
export interface NativeToolHost {
  readonly tools: {
    readonly getRegistration: (name: string) => ToolDefinition | undefined;
    readonly register: (tool: ToolDefinition) => () => void;
  };
  readonly logger: {
    readonly info: (line: string) => void;
    readonly error: (line: string, ...args: unknown[]) => void;
  };
}

/** 一枚工具的注册结果；`registered` 为真时确实调用了宿主 `register()`。 */
export interface NativeToolRegistrationResult {
  readonly registered: boolean;
  readonly status: "registered" | "idempotent-duplicate" | "name-conflict" | "lookup-failed";
  readonly name: string;
}

/** 取工具描述首行用于冲突诊断；与宿主歧义错误的截断口径一致（80 字符）。 */
function registrationSummary(definition: ToolDefinition): string {
  const { description } = definition;
  const newline = description.indexOf("\n");
  const firstLine = newline === -1 ? description : description.slice(0, newline);
  return firstLine.length > 80 ? `${firstLine.slice(0, 79)}…` : firstLine;
}

/**
 * 注册一个原生工具前先看同一作用域是否已有同名定义。
 *
 * 宿主契约（`@deepseek-ai/dsh-tools`）：同一作用域重复 `register` 同名工具抛普通 Error
 * （`tool "<name>" is already registered in this scope`）；同名定义来自被 include 的另一
 * 注册表、或解析出多份定义时，查询与注册会抛 `ToolCompositionError`（code
 * `INVALID_TOOL_COMPOSITION`）。正常重载由 cordis effect 先卸载旧工具，因此命中**同一个
 * 注册对象**只可能是本插件的幂等重入，记 info 后跳过。命中另一份定义属于外部同名冲突，
 * 模型侧会缺这枚工具，记 error 级结构化诊断并跳过这一枚，让其余工具与设置面继续装配。
 * 查询本身失败时无法断定是不是冲突，同样按 error 诊断并跳过。`register()` 自身抛出的错误
 * 不在这里吞掉 —— 那说明定义或装配前提有问题，应沿装配路径暴露。
 *
 * 仅以对象身份判定幂等：工具定义每次装配都会重建（guidance/timeout 等包装产生新对象），
 * 同一作用域内的重建重复注册会按 `name-conflict` 处理，因为宿主本就把它视为重复；
 * `ToolDefinition` 没有属主字段，仅凭名称与描述无法可靠区分“本插件重建”和外部占用。
 *
 * @param host - 提供 `tools` 与 `logger` 的装配上下文
 * @param definition - 要注册的工具定义
 * @returns 注册状态、原因与工具名
 */
export function registerNativeTool(
  host: NativeToolHost,
  definition: ToolDefinition,
): NativeToolRegistrationResult {
  const toolName = definition.name;
  let existing: ToolDefinition | undefined;
  try {
    existing = host.tools.getRegistration(toolName);
  } catch (error) {
    host.logger.error(
      `[dsh-scrapling] code=TOOL_LOOKUP_FAILED 工具 ${toolName} 注册前查询同名定义失败，` +
        "本枚未注册；请检查宿主工具组合是否存在多定义或注册表异常。",
      error,
    );
    return { registered: false, status: "lookup-failed", name: toolName };
  }

  if (existing !== undefined) {
    if (existing === definition) {
      host.logger.info(
        `[dsh-scrapling] code=TOOL_REGISTER_IDEMPOTENT 工具 ${toolName} ` +
          "已由当前装配注册，跳过重复注册。",
      );
      return {
        registered: false,
        status: "idempotent-duplicate",
        name: toolName,
      };
    }
    host.logger.error(
      `[dsh-scrapling] code=TOOL_NAME_CONFLICT 工具 ${toolName} 已被另一份工具定义占用，` +
        `本枚未注册（既有定义：${registrationSummary(existing) || "<no description>"}）；` +
        "停用提供该名称的其他插件、修正重名或调整工具名后重载，否则模型侧缺少这枚工具。",
    );
    return { registered: false, status: "name-conflict", name: toolName };
  }

  host.tools.register(definition);
  return { registered: true, status: "registered", name: toolName };
}

/**
 * 远端两档（`mcp` / `official-mcp`）的常驻段。
 *
 * native 档里这段文本挂在每条工具定义的 `guidance` 上，由宿主在「注册可见」时渲染；远端档
 * 本地没有定义，宿主那条链路无从触发。**只在这两档调用**，两处不会同时注册同一段名。
 *
 * `systemPrompt` 经 `ctx.get` 取而不是写进 `inject`：它在宿主组合里始终在场，但这条路径是
 * 「取不到就不说」的可选增强，不该因为某个精简组合缺它而让整套插件装不上。服务面按结构现认
 * （`getSectionOrder` + `section` 两个函数）而不做类型断言：这条增强只值这一层检查。
 * `section()` 自己落在当前 fiber 的层里（`layers.effect`），卸载时随插件一起回收，这里不另包
 * 一层 effect。
 *
 * @param ctx - 装配上下文
 * @param guidance - 与 native 档同一份声明（段名、位置、文本都取自它）
 */
function registerRemoteGuidance(ctx: Context, guidance: ToolGuidance): void {
  // 函数形态的 text 要一份可见工具名单，远端档说不出这份名单，宁可不注册也不说空话。
  // 本仓没有任何一条路径会走到这里：`usageGuidanceOf` 只产字符串态，函数态是
  // ToolGuidance 类型面（`string | 函数`）留的宽度。删掉它 `text` 就收窄不了、也传不进
  // section；留着又永远量不到，所以按 v8 的约定标成不可达。
  /* v8 ignore next 3 -- usageGuidanceOf 只产 string 态，函数态到不了远端档 */
  if (typeof guidance.text !== "string") {
    return;
  }
  const prompt: unknown = ctx.get("systemPrompt");
  if (!isRecord(prompt)) {
    return;
  }
  const getSectionOrder = fieldOf(prompt, "getSectionOrder");
  const section = fieldOf(prompt, "section");
  if (typeof getSectionOrder !== "function" || typeof section !== "function") {
    return;
  }
  const order: unknown = Reflect.apply(getSectionOrder, prompt, [guidance.order]);
  if (typeof order !== "number") {
    ctx.logger.warn(
      `[dsh-scrapling] 工具指引段位序未找到（${guidance.order}），常驻指引未注册；宿主可能已移除该段名`,
    );
    return;
  }
  // `section` 在 ToolGuidance 上可选，但 `usageGuidanceOf` 恒给 "scrapling-usage"，
  // 后备是类型面留的宽度，运行期到不了。
  /* v8 ignore next -- usageGuidanceOf 恒给 section，后备分支到不了 */
  const sectionName = guidance.section ?? "scrapling-usage";
  Reflect.apply(section, prompt, [
    {
      name: sectionName,
      order,
      interpolate: false,
      text: guidance.text,
    },
  ]);
}

/**
 * 按模式装配工具这一层（三种模式互斥，互斥在这里落）：native 注册原生工具，`mcp` 把同一份表
 * 端给 MCP server，`official-mcp` 两样都不做 —— 只在宿主有 mcpManager 时动态注册官方 server。
 * 模式只在装配时读一次，改完必须重启。
 */
async function registerSurface(args: SurfaceArgs, guidance: ToolGuidance): Promise<void> {
  const { config, ctx, depsFor, plan } = args;
  if (config.integrationMode === "mcp") {
    await startMcpSurface(args);
    // 工具走 MCP 装进宿主，本地一条定义都没有，guidance 无处可挂 —— 同一份摘要自己注册一段，
    // 否则模型在这一档看不到任何选型规则。
    registerRemoteGuidance(ctx, guidance);
    return;
  }
  if (config.integrationMode === "official-mcp") {
    const dataDir = resolveDataDir(config.dataDir.get());
    const command = officialMcpBinary(dataDir);
    const executablePath = config.browserExecutablePath.trim();
    const registered =
      config.officialMcpEnabled &&
      registerMcpDynamic(ctx, {
        transport: "stdio",
        command,
        args: [],
        // 官方 server 与 sidecar 一样，0.5.2 起只从环境变量读浏览器二进制。
        ...(executablePath.length > 0
          ? { env: { SCRAPLING_EXECUTABLE_PATH: path.resolve(executablePath) } }
          : {}),
        toolCallTimeoutMs: 120_000,
        // 官方 server 是官方 CLI 起的 Python 子进程：托管 venv 首次冷启要 import
        // scrapling（含 scrapy / playwright 依赖链），慢机器上贴 30s 不是罕见事。
        // 显式放宽到 60s；动态注册与 setup 生成的手工条目用同一个值。
        startupTimeoutMs: OFFICIAL_MCP_STARTUP_TIMEOUT_MS,
        closeTimeoutMs: 5000,
        reconnect: {},
        toolLoading: config.mcpToolLoading,
      });
    ctx.logger.info(
      registered
        ? "[dsh-scrapling] integrationMode=official-mcp：官方 scrapling-mcp 已动态注册到宿主 mcpManager。"
        : `[dsh-scrapling] integrationMode=official-mcp：不注册原生工具，也不起本插件的 MCP server。${officialMcpHint(
            config.officialMcpEnabled,
          )}`,
    );
    // 与 mcp 档同理：工具由官方 server 提供，摘要只能自己注册。
    registerRemoteGuidance(ctx, guidance);
    return;
  }
  const ready = new Set(plan.ready);
  for (const spec of TOOL_SPECS) {
    if (ready.has(spec.name)) {
      const deps = depsFor(spec);
      // 墙钟在 builder 里算过一次（`timeoutMs: toolTimeoutOf(settings)`，见 lib/tools.ts），
      // 那一次求值发生在装配时；这里改挂 getter，让 `fetchTimeoutMs` 改完也立即生效。
      //
      // `guidance` 与 timeoutMs 分开挂：前者是常量声明（宿主按段名合并），后者是活视图。
      // 各自都必须在**注册那一刻**就在对象上 —— `ctx.tools.register()` 读的是产物本身。
      const definition = withUsageGuidance(spec.build(deps), guidance);
      registerNativeTool(
        { tools: ctx.tools, logger: ctx.logger },
        bindLiveTimeout(definition, deps.settings),
      );
    }
  }
}

/**
 * 把本插件注册成 ctx.web 的 search provider，让内置 web_search 走「检索 + 渲染」。
 *
 * **始终注册**：sidecar 不可用、或 auto 后端没有任何可用发现路径（未配 key / SearXNG，
 * 且 searchPublicFallback 为 false）时 available() 为假，宿主的 provider 列表照样列出它、
 * 歧义判定则不数它 —— 注册一条不可用的不改变内置 web_search 的选择结果。Tavily 没配 key
 * 仍然算可用：让 search() 报 SEARCH_AUTH，比在可用性阶段静默降级更容易定位配置问题。
 *
 * @param ctx - 宿主上下文
 * @param provider - searchProviderOf 造出的 provider
 * @param backend - 装配时选中的发现后端（进日志）
 */
function registerSearchProvider(
  ctx: Context,
  provider: WebSearchProvider,
  backend: SearchBackend,
): void {
  ctx.web.registerSearchProvider(provider);
  ctx.logger.info(
    provider.available()
      ? `[dsh-scrapling] 已注册 ctx.web search provider（id=${SEARCH_PROVIDER_ID}, backend=${backend}）。` +
          '内置 web_search 要真正走它，部署配置里还需写 searchProvider: "scrapling"。'
      : `[dsh-scrapling] 已注册 ctx.web search provider（id=${SEARCH_PROVIDER_ID}, backend=${backend}；` +
          "sidecar 不可用，或 auto 后端没有任何可用发现路径——未配 key / SearXNG 且 " +
          "searchPublicFallback 为 false；provider 列表可见但暂不可用）。" +
          '内置 web_search 要真正走它，部署配置里还需写 searchProvider: "scrapling"。',
  );
}

/**
 * 一份已解析的工具设置，不含按工具而定的输出预算（那一项由 {@link outputBudgetOf} 补上）。
 */
type BaseSettings = Omit<ToolSettings, "maxOutputBytes">;

/**
 * 把 Config 读成一份设置**值**：volatile 字段取引用的当前值，部署级字段原样搬过去。
 *
 * 这个函数本身只配当"读取器"用 —— 它交回的是那一刻的值。装配期把它调一次然后存成常量，
 * 等于把标了 `.volatile()` 的旋钮钉死在装配那一刻：宿主改设置只换引用的值、不重跑 `apply`，
 * 而工具 builder 每个只被调用一次（`ctx.tools.register(spec.build(deps))`）。要交出去的
 * 必须是 {@link settingsViewOf} 包出来的活视图。
 *
 * 抽出来是为了让 apply() 只留「注册哪些、按什么顺序」这条主干；较长的注册循环里再夹一
 * 整份字段表会把真正的分支淹没。
 *
 * @param config - 已解析的设置
 * @param dataDir - 已解析的数据目录
 * @returns 除输出预算之外的那一份设置（**当前值**，不是视图）
 */
function readBaseSettings(config: Config, dataDir: string | (() => string)): BaseSettings {
  const resolvedDataDir = typeof dataDir === "function" ? dataDir() : dataDir;
  return {
    downloadDir: path.join(resolvedDataDir, "downloads"),
    downloadMaxBytes: config.downloadMaxBytes,
    screenshotMaxBytes: config.screenshotMaxBytes,
    documentMaxBytes: config.documentMaxBytes,
    documentMaxPages: config.documentMaxPages,
    extractionType: config.extractionType.get(),
    mainContentOnly: config.mainContentOnly.get(),
    timeoutMs: config.fetchTimeoutMs.get(),
    headless: config.headless.get(),
    networkIdle: config.networkIdle.get(),
    pageTimeoutMs: config.fetchTimeoutMs.get(),
    waitSelectorState: config.waitSelectorState.get(),
    pierceShadow: config.pierceShadow.get(),
    requestTimeoutSeconds: config.requestTimeoutSeconds,
    blockAds: config.blockAds.get(),
    crawlMaxItems: config.crawlMaxItems.get(),
    crawlMaxRuntimeSeconds: config.crawlMaxRuntimeSeconds,
    browserInitScript: config.browserInitScript,
    browserCdpUrl: config.browserCdpUrl,
    browserRemoteReuseLogin: config.browserRemoteReuseLogin,
    browserRealChrome: config.browserRealChrome,
    browserDnsOverHttps: config.browserDnsOverHttps,
    recordRequests: config.recordRequests,
    maxRecordedRequests: config.maxRecordedRequests,
    sessionStateDir: config.sessionStateDir,
    adaptiveStorage: config.adaptiveStorage,
    redisUrl: config.redisUrl,
    crawlRespectRobots: config.crawlRespectRobots,
    crawlDownloadDelayMs: config.crawlDownloadDelayMs,
    crawlConcurrentRequests: config.crawlConcurrentRequests,
    crawlAutothrottle: config.crawlAutothrottle,
    crawlStrategy: config.crawlStrategy,
    crawlCheckpointDir: config.crawlCheckpointDir,
    allowWriteMethods: config.allowWriteMethods,
    stripInlineImages: config.stripInlineImages.get(),
  };
}

/**
 * 交给工具 builder 的那份设置：**每次读属性现算**，不是装配时的值。
 *
 * 为什么必须这样：宿主对设置卡的改动只提交给已装好的那些 volatile 引用
 * （`cordis-plugin-loader` 的 `_commitVolatile()` → `cosmokit` 的 `updateVolatile` 原地换值），
 * **不会重跑 `apply`**；而工具 builder 每个只被调用一次（`ctx.tools.register(spec.build(deps))`），
 * 各 builder 又一进来就先解构 `deps.settings`。于是装配期算一次的 settings 一旦
 * 是值快照，`extractionType` / `headless` / `fetchMaxOutputChars` 这些标了 `.volatile()` 的
 * 旋钮改完就**永不生效**——卡片上保存成功、刷新也持久，工具行为纹丝不动。
 *
 * 输出预算按工具名分别算（`outputBudgetOf`），所以视图的 `read()` 接收工具名：它同样每次
 * 现读，四个 `*MaxOutputChars` 改完也立即生效。
 *
 * @param config - 已解析的设置
 * @param dataDir - 已解析的数据目录或其读取器（dataDir 是 volatile，设置卡改值不重跑 apply）
 * @param toolName - 工具名（决定取哪一档输出预算）
 * @returns 活视图；属性每次访问都重新读引用
 */
export function settingsViewOf(
  config: Config,
  dataDir: string | (() => string),
  toolName: string,
): ToolSettings {
  return liveView(() => ({
    ...readBaseSettings(config, dataDir),
    maxOutputBytes: outputBudgetOf(config, toolName),
  }));
}

/**
 * 守卫与代理配置的环境变量表：两侧必须同解的策略项都在这里。
 *
 * 每次调用前经 `guard.configure` RPC 热同步给运行中的 Python 进程；拉起新进程时也会并入
 * 子进程的初始环境，保证第一轮请求前就按当前设置判。
 *
 * @param config - 已解析的设置
 * @returns 守卫与代理策略的环境变量表
 */
export function runtimeGuardEnvOf(config: Config): Record<string, string> {
  return {
    DSH_SCRAPLING_ALLOWED_HOSTS: config.allowedHosts.get(),
    // 自建 NAT64 前缀必须送到 Python 侧，否则藏在里面的私网 IPv4 会被当公网放行。
    DSH_SCRAPLING_NAT64_PREFIXES: config.nat64Prefixes.get(),
    // 合成段与代理都必须两侧同解，否则 Host 侧放行了、Python 侧守卫照样 abort 浏览器请求，
    // 表现为 Page.goto: net::ERR_FAILED。
    DSH_SCRAPLING_SYNTHETIC_RANGES: config.syntheticDnsRanges.get(),
    DSH_SCRAPLING_PROXY: proxyOf(config),
    DSH_SCRAPLING_PROXY_LIST: config.proxyList.get(),
    DSH_SCRAPLING_PROXY_ROTATION_STRATEGY: config.proxyRotationStrategy.get(),
    DSH_SCRAPLING_PROXY_BYPASS: config.proxyBypass.get(),
    // 写方法这一档同样两侧各判一次：这一份送过去让 Python 硬拒，而 Host 这边直接不把
    // method/body 摆到模型可见前。给 "0" 而不是留空，是为了在进程环境里一眼读得出表态。
    DSH_SCRAPLING_ALLOW_WRITE_METHODS: config.allowWriteMethods ? "1" : "0",
    DSH_SCRAPLING_ALLOW_BROWSER_ACTIONS: config.allowBrowserActions ? "1" : "0",
    DSH_SCRAPLING_ALLOW_FILE_DOWNLOADS: config.allowFileDownloads ? "1" : "0",
  };
}

/**
 * sidecar 启动期环境变量表：只放必须在进程启动时给出的设置项。
 *
 * `browserExecutablePath` 走 `SCRAPLING_EXECUTABLE_PATH` 而不是调用参数：Scrapling 0.5.2
 * 起只从环境变量读它，空串则不写这一位（写空值会盖掉宿主环境里用户的同名设置）。
 * `sessionStateDir` 同理走 `SCRAPLING_STATE_DIR`：0.5.4 的 `save_state` / `load_state`
 * 只接受这个目录下的裸文件名，而它在 scrapling 导入时求值一次，只能随进程启动给出。
 * 这两项变化会改变 sidecar 的启动键，下一次调用前优雅换代。
 *
 * @param config - 已解析的设置
 * @returns 交给 `ctx.subprocess.spawn` 的环境变量增量
 */
export function sidecarEnvOf(config: Config): Record<string, string> {
  const browserExecutablePath = config.browserExecutablePath.trim();
  const sessionStateDir = config.sessionStateDir.trim();
  return {
    // Scrapling 0.5.2 起浏览器二进制只从这一枚环境变量读；空串不出现，避免覆盖
    // 宿主环境里已有的同名设置。路径按宿主 cwd 归一，sidecar 的 cwd 是 dataDir。
    ...(browserExecutablePath.length > 0
      ? { SCRAPLING_EXECUTABLE_PATH: path.resolve(browserExecutablePath) }
      : {}),
    // Scrapling 0.5.4 起 save_state / load_state 只认这个目录下的裸文件名。它在 scrapling
    // 导入时求值一次，所以只能在拉起 sidecar 时给：改 sessionStateDir 会改变 sidecar 的
    // 环境指纹，下一次调用前优雅换代后再按新目录取值。
    // 与 Python 侧的部署参数同源，两处目录不一致时 state 存取会直接失败而不是写错地方。
    ...(sessionStateDir.length > 0 ? { SCRAPLING_STATE_DIR: path.resolve(sessionStateDir) } : {}),
  };
}

/**
 * 造 sidecar 客户端：解释器、桥接脚本、数据目录与两侧同解的环境变量都在这里对齐。
 *
 * 从 apply 抽出来是因为它自己就有一组不变量（两侧同解的环境变量 + 回收路径），
 * 摊在 apply 里会让「卸载时收干净」这条与「注册哪些工具」混成一段读不下去的逻辑。
 *
 * @param options - 已解析好的解释器、配置、URL 闸门与爬虫事件路由
 * @returns sidecar 客户端与它的事件接口
 */
function makeSidecar(options: {
  ctx: Context;
  config: Config;
  pythonBin: () => string;
  urlGate: (url: string) => Promise<string>;
  crawlEvents: ReturnType<typeof createCrawlEventRouter>;
}): SidecarClient {
  const { ctx, config, pythonBin, urlGate, crawlEvents } = options;
  return createSidecar(ctx, {
    // 解释器、工作目录、超时与启动期环境都传读取器：这些设置里 pythonBin / dataDir /
    // 三个超时是 volatile，装配期抄成常量会让设置卡改了不生效。
    pythonBin,
    bridgePath: path.join(import.meta.dirname, "py", "bridge.py"),
    cwd: () => resolveDataDir(config.dataDir.get()),
    prepareCwd: ensureDataDir,
    handshakeTimeoutMs: () => config.sidecarHandshakeTimeoutMs.get(),
    requestTimeoutMs: () => config.fetchTimeoutMs.get(),
    graceMs: () => config.sidecarGraceMs.get(),
    // search provider 与 sidecar 共用同一个闸门：两边必须对同一个地址下同一个结论，
    // 否则「搜索结果里给了这个地址、抓它时又被拦下」。
    urlGate,
    env: () => sidecarEnvOf(config),
    // 守卫与代理配置单独走 guardEnv：拉起时并入初始环境，运行中改设置经 guard.configure
    // RPC 热同步，不因这些值变化重建进程；启动期环境（env）变化才触发换代。
    guardEnv: () => runtimeGuardEnvOf(config),
    log: (line) => {
      ctx.logger.debug(line);
    },
    onEvent: (frame) => {
      // 进度事件没有 id，归属只能靠帧里的 crawlId；没有对应作业时直接丢掉。
      /* v8 ignore start —— 非字符串兜底到不了：py/crawl.py 每帧都带 text 与 crawlId。
         留着只为防对端改协议时打挂宿主（那时退回整帧 JSON 也还读得懂）。 */
      const text = typeof frame["text"] === "string" ? frame["text"] : JSON.stringify(frame);
      crawlEvents.route(typeof frame["crawlId"] === "string" ? frame["crawlId"] : "", text);
    },
  });
}

/**
 * 作业后端不可用时把**怎么修**写出来。
 *
 * 这条路径上只少了 scrapling_crawl 一个工具，其余照常注册，所以它不是致命错误；
 * 宿主报错文案的建议是「load @deepseek-ai/dsh-tool-jobs in its composition」——那个包
 * 多半早已安装，缺的是宿主层的装载条目（web 组合包把它 disabled），按文案启用装载即可。
 *
 * @param ctx - 宿主上下文（只用于 logger）
 * @param plan - 本次注册计划
 */
function warnJobsUnavailable(ctx: Context, plan: ToolPlan): void {
  if (!plan.skipped.some((item) => item.reason === "jobs-unavailable")) {
    return;
  }
  ctx.logger.warn(
    "[dsh-scrapling] scrapling_crawl 不注册：这个 profile 的作业后端没有 controller 附着。" +
      "修法是在 profile 的 cordis.patch.yml 里显式启用 host 层的 tool-jobs：" +
      "`- id: tool-jobs` / `  name: '@deepseek-ai/dsh-tool-jobs'` / `  disabled: false`，" +
      "改完重启宿主。其余工具不受影响。",
  );
}

/**
 * sessionStateDir 未配置时，把两只注定失败的登录态工具拦在注册之外，并点名修法。
 *
 * 这一条与 jobs-unavailable 同缘：目录为空时 sidecar 的 state.save / state.load 一律回
 * `SESSION_STATE_DISABLED`，注册出去只会让模型点开一个必然失败的按钮。跳过它不影响
 * 其余会话工具（open / fetch / list / close 照常）。
 *
 * @param ctx - 宿主上下文（只用于 logger）
 * @param plan - 本次注册计划
 */
function warnSessionStateUnavailable(ctx: Context, plan: ToolPlan): void {
  if (!plan.skipped.some((item) => item.reason === "session-state-unavailable")) {
    return;
  }
  ctx.logger.warn(
    "[dsh-scrapling] scrapling_session_state_save/_load 不注册：sessionStateDir 未配置。" +
      "在设置卡里填一个可写目录（例如 ~/.dsh-scrapling/sessions），或留空就维持这一档 ——" +
      "它会同时保存 cookie / localStorage / IndexedDB。其余会话工具不受影响。",
  );
}

/**
 * 没有可用的 Scrapling 面时，把选中的解释器与两种成因一起点名。
 *
 * 计划里这一档 reason 覆盖两态：握手没成功（解释器路径错、协议不合、超时、进程崩）与
 * 解释器起来了但里面没装 Scrapling，planTools 把两者按同一档处理。所以这句不能只说后者：
 * 只给一行 pip 安装命令，会把一个路径写错的部署支去装一个装不上的包。握手失败的准确成因
 * 在更早那条「未能启动 Python sidecar」的 warn 里，这里把它指回去。
 *
 * @param ctx - 宿主上下文（只用于 logger）
 * @param plan - 本次注册计划
 * @param python - 选中的解释器
 */
function warnScraplingMissing(ctx: Context, plan: ToolPlan, python: PythonChoice): void {
  if (!plan.skipped.some((item) => item.reason === "scrapling-missing")) {
    return;
  }
  ctx.logger.warn(
    `[dsh-scrapling] 没有可用的 Scrapling 面（选中的解释器 ${python.path}）。两种成因：` +
      '① 这个解释器里没装它 —— 装它（pip install "scrapling[rag]>=0.5.4,<0.6"）或把 pythonBin 指向装了它的解释器；' +
      "② sidecar 压根没起来 —— 按上面那条「未能启动 Python sidecar」的成因修，装包不解决它。",
  );
}

/**
 * 插件入口。
 *
 * 流程：建客户端 → 探测能力 → 按「开关 ∩ 能力」注册工具。
 *
 * 能力探测会真的拉起一个 Python 进程，所以 `apply` 是 async 的 ——
 * 官方也这么做（deepseek-harness 的 `packages/fs/tool-fs-search`）。
 *
 * @param ctx - 宿主上下文
 * @param config - 已由 schemastery 填满默认值的配置
 */
/**
 * 常驻提示词段在每条工具定义上的声明。
 *
 * 段名仍是 `scrapling-usage`，位置仍借 `TOOL_WEB_FETCH`：本插件正是内置 `web_fetch` 的那一套
 * 替代/补充品，读的人应当在自己的抓取工具旁边看到它，而不是在 prompt 末尾。
 *
 * 为什么挂在 `guidance` 上、不再自己注册一段：「这个 scope 能不能看见某个工具」在 alpha.3 有
 * 两个答案 —— `ctx.tools.get()` 答的是**根注册表**的入口，而原生根只列入口、PTC 根只列
 * `run_code`（程序里绑定的工具全都不在里面）。自己按 `get()` 判可见性，PTC 档会把
 * 摘要整段吞掉。`guidance` 判的是「查看方作用域的注册项是否解析到这个确切定义」，原生声明、
 * PTC 程序绑定、`restrict()` 与更近的同名定义四种情况一并覆盖 —— 宿主把这条通道留给
 * 「早于该规则的既有提示词文本」，本段正是其中之一。
 *
 * 所有工具必须声明**同一份** guidance（同 `section`、同 `order`、同正文）：宿主按段名合并，
 * 至少一条工具可见才渲染；一条都不可见时整段为空，降级装配因此仍然读不到任何文字。
 *
 * 正文只是**摘要**：全文在 `registerGuidanceSkill` 注册的那枚虚拟 skill 里。
 *
 * @param messages - 当前语言的文案表
 * @param skillRegistered - 指引全文那枚 skill 是否注册成功（决定要不要加指路句）
 * @returns 交给每条工具定义的那份 guidance
 */
export function usageGuidanceOf(
  messages: ScraplingMessages,
  skillRegistered: boolean,
): ToolGuidance {
  return {
    section: "scrapling-usage",
    order: "TOOL_WEB_FETCH",
    text: usageSummaryOf(messages, skillRegistered),
  };
}

/**
 * 抢「同一作用域只让一份 `apply` 走注册面」的单实例锁；抢不到就打一行说明并回 false。
 *
 * 为什么需要它：market 层与 bundle 层可能把**同一份 host.js** 各挂一次（market 运行期热装
 * 插件时，profile 里会同时出现 market 自己的 Include 子树与 bundle 条目）。于是同一个进程里
 * `apply` 跑两遍，注册面（工具 / prompt section / Typert Remote 服务 / skill / MCP）在第二遍
 * 全部撞「同名已注册」而抛错；抛错穿出 `apply` ⇒ 那条 fiber 落 `failed`，用户在插件页看到
 * 「启动失败」。判据与边界见 shared 的 lib/instance-lock 头注释。
 *
 * 「后到者让路」与持久性天然一致：双挂只发生在用户经 market 现场启用插件的那一次会话里，
 * 下一次启动若只剩 bundle 层一条，状态自己就会恢复。锁随那一份的
 * fiber 卸载自动释放，所以后续装配仍能抢到。
 *
 * 必须放在 `apply` 最前面调用：让路那一份不该起 sidecar、不该建数据目录、不该做任何不可回退的
 * 事。抽成独立函数是为了让 `apply` 的语句数留在 lint 上限内，不是为了复用。
 */
function claimSingleInstance(ctx: Context & SettingsFace): boolean {
  if (claimInstance(ctx, INSTANCE_LOCK_KEY)) {
    return true;
  }
  ctx.logger.warn(
    "[dsh-scrapling] 检测到本插件已在同一作用域内装载：本次装配让路，工具与设置卡由在册的那一份提供。",
  );
  return false;
}

/**
 * 按 (pythonBin, dataDir) 两个 volatile 的当前值解析解释器；未变时复用缓存。
 *
 * 设置卡改解释器或数据目录后下一次拉起 sidecar 用新解析结果，未变时不必每个工具调用
 * 都重扫文件系统。
 *
 * @param config - 已解析的设置
 * @returns 每次返回当前应使用的解释器选择
 */
function livePythonResolver(config: Config): () => PythonChoice {
  let cachedKey = "";
  let cached: PythonChoice | undefined;
  return (): PythonChoice => {
    const configured = config.pythonBin.get();
    const currentDataDir = resolveDataDir(config.dataDir.get());
    const key = `${configured}\u0000${currentDataDir}`;
    if (cached === undefined || key !== cachedKey) {
      cached = resolvePythonBin(configured, import.meta.dirname, currentDataDir);
      cachedKey = key;
    }
    return cached;
  };
}

/**
 * 装配本体。抽出来是为了让 `apply` 留在 lint 的语句数上限内（`apply` 只做「抢锁 → 装配」），
 * 判据与取舍见 `claimSingleInstance` 的说明。
 */
async function activate(ctx: Context & SettingsFace, config: Config): Promise<void> {
  // 登记「本页由自带卡片编辑」。`auto: false` 是告诉宿主别再自动生成一份通用表单 ——
  // 自动那份会把整表字段摊成没有分组、没有说明的长列表，而真正在编辑这张卡的
  // client.js 已经按用途分了组、补了「改了会怎样」。
  //
  // 这行不是可有可无的礼貌：宿主侧的设置投影一直存在（命名空间由 cordis.patch.yml 的
  // `id` 决定），缺的只是页面。哪天宿主开始自动生成页面而我们没登记，用户就会同时看到
  // 两份互相覆盖的表单。
  ctx.effect(() => ctx.settings.configure({ auto: false }, ctx.fiber), "scrapling: settings page");

  const flags = snapshotFlags(config);
  const dataDir = resolveDataDir(config.dataDir.get());
  // 选中哪支解释器每一次都要说出来：这台机器上「仓内 venv 有 scrapling、PATH 上的 python3
  // 没有」是常态，而两者的症状完全一样（工具一个都不注册），日志里没有这一行就只能靠猜。
  const resolvePythonLive = livePythonResolver(config);
  const python = resolvePythonLive();
  ctx.logger.info(`[dsh-scrapling] Python 解释器：${python.path}（${python.via}）`);
  // 闸门建一次、两处共用：sidecar 每次调用过它，search provider 的 sources 也过它。
  const urlGate = createUrlGate(config);
  const crawlEvents = createCrawlEventRouter();
  try {
    await ensureDataDir(dataDir);
  } catch (error) {
    ctx.logger.warn(handleDataDirFailure(error, dataDir, config.failFastOnMissingPython.get()));
    return;
  }

  // 运行环境上的远程通道先于 sidecar 注册：sidecar 探测失败并降级（failFastOnMissingPython=false）
  // 时卡片仍能安装/修复。failFast=true 时插件本身不加载，首次安装走 CLI。
  // 它同时也是设置卡上“安装/修复/取消”的唯一入口，注册失败只该少掉这一栏。
  const runtimeRemote = installRuntimeRemote(ctx, {
    // dataDir 与 pythonBin 都是 volatile：设置卡改了之后 status / install 立刻按新值工作。
    dataDir: () => resolveDataDir(config.dataDir.get()),
    repoRoot: import.meta.dirname,
    pythonBin: () => config.pythonBin.get(),
    io: defaultInstallerIO,
    jobsOf: (): RuntimeJobs | undefined => ctx.get("jobs"),
    installPackFn: installCapabilityPack,
  });
  if (!runtimeRemote) {
    ctx.logger.warn("[dsh-scrapling] 运行环境远程面未注册：当前上下文没有服务注册口");
  }

  const sidecar = makeSidecar({
    ctx,
    config,
    pythonBin: () => resolvePythonLive().path,
    urlGate,
    crawlEvents,
  });

  // 进程随插件卸载一起回收。disposer 把 promise 直接交回去：cordis 的
  // `Disposable<T> = () => T` 允许返回任意值，宿主会 await 它 —— 这样能保证
  // 「插件已卸载」返回时 Python 进程与浏览器一定收干净，而不是留在后台。
  const disposeSidecar = (): Promise<void> => sidecar.dispose();
  ctx.effect(() => disposeSidecar);

  let capabilities: SidecarCapabilities | undefined;
  try {
    capabilities = await sidecar.ensureStarted();
  } catch (error) {
    // failFastOnMissingPython=true（默认）＝拒绝加载：Python 装不上时本插件没有半个功能可用，
    // 静默降级只会让模型在几轮之后才发现工具全都不见了。false 才走降级：警告，然后按
    // 「所有工具不可用」注册（planTools 对 capabilities===undefined 的既有行为）。
    if (config.failFastOnMissingPython.get()) {
      throw error;
    }
    ctx.logger.warn(probeFailure(error));
  }

  // 作业后端在建计划**之前**探一次：它决定 scrapling_crawl 注册不注册。
  // 探测走行为（见 probeJobsReady 的注释）：`ctx.jobs` 在、但 `start()` 被拒是真实存在
  // 的一态（host 层的 tool-jobs 被 disabled 时），只看对象在不在会把一个必挂的工具注册出去。
  const jobsReady = probeJobsReady(ctx.get("jobs"));
  // 宿主 attachment 服务提供的接口比截图需要的多；这里只取 saveImage 这一项，
  // 签名由截图工具的实际调用验证。
  // oxlint-disable-next-line typescript/no-unsafe-type-assertion
  const attachments = ctx.get("attachments") as AttachmentSaver | undefined;
  // 截图的落库处有两套：native 端用宿主那枚 attachment 服务，mcp 端由 startMcpSurface
  // 自带 createMcpImageSink。因此「没有落库去处」只在 native 模式下成立；把宿主服务的在场
  // 当成唯一判据，会让没有 attachment 库的 profile 切到 mcp 后连一只本来可用的截图工具都看不到。
  const imageSinkReady = attachments !== undefined || config.integrationMode === "mcp";
  const plan = planTools(
    flags,
    capabilities,
    jobsReady,
    imageSinkReady,
    config.sessionStateDir.trim().length > 0,
  );
  for (const item of plan.skipped) {
    if (item.reason !== "disabled") {
      ctx.logger.warn(`[dsh-scrapling] ${item.name} 不注册：${item.reason}`);
    }
  }
  // 缺 scrapling 时把选中解释器一起点名：这条路径上工具全都不注册，而「解释器里没装」
  // 与「装了但 PATH 指错」在日志里长得一样，用户要的是那一行路径。
  warnScraplingMissing(ctx, plan, python);

  warnJobsUnavailable(ctx, plan);

  warnSessionStateUnavailable(ctx, plan);

  // 按计划真正注册。登记表里每一项自己带着构造器，所以不存在「加了一个工具却忘了接线」
  // 这一类漏注册。
  const startJob = (label: string, run: CrawlJobRunner): Promise<string> =>
    startCrawlJob(ctx, crawlEvents, label, run);
  // 回答模型：三项配置全空就跟随会话当前模型，与官方内置 web_search 的做法一致。
  // profile 默认值只当兜底 —— 会话发起的调用总能读到活的请求头。
  //
  // **两项路由都写成取值函数**：`answerProvider` / `answerModel` 是 volatile（宿主改设置卡
  // 只换引用、不重跑 apply），而 `agentDefaultModel` 的 `currentSelection()` 本身就是活查询。
  // 装配期 `.get()` 成常量的话，用户在卡上换了问答模型、保存也成功，后续问答仍走老路由 ——
  // 与 `maxTokens` 同一条热更新约束。
  const answerRoute = (): AnswerRoute | undefined => {
    const provider = config.answerProvider.get().trim();
    const model = config.answerModel.get().trim();
    return provider.length > 0 && model.length > 0 ? { provider, model } : undefined;
  };
  // 文案在装配期解析一次：模型可见面在插件装好之后不会再变，而用户改语言会触发重装。
  // 它要排在 createAnswerer 之前 —— 问答的系统提示与回执正文都从这一份取。
  const localeMessages = localeMessagesOf(ctx);
  const answer = createAnswerer({
    ctx,
    override: answerRoute,
    fallback: () => profileRoute(ctx.get("agentDefaultModel")),
    slot: bindAnswerModelSlot(ctx),
    // 取值函数而不是数值：`answerMaxTokens` 是 volatile，宿主改设置卡不会重跑 apply，
    // 快照进闭包的话卡片保存成功、问答却仍用旧上限。
    maxTokens: () => config.answerMaxTokens.get(),
    messages: localeMessages,
  });
  const searchProvider = searchProviderOf(ctx, config, sidecar, urlGate);
  // 预算按工具分别给：静态抓取的正文、浏览器渲染后的正文、XHR 快照三者体量差一个
  // 数量级，共用一份预算等于把三档调节压成一档——调 fetch 的旋钮会连带改掉 render。
  //
  // `settings` 是**活视图**：属性每次读都现取 volatile 引用。这里不能写成
  // `{ ...readBaseSettings(...), maxOutputBytes: ... }` —— 对象展开会把每个 getter 当场求值
  // 成常量，等于把刚修好的热更新又冻回去。
  const depsFor = (spec: ToolSpec): ToolDeps => ({
    sidecar,
    settings: settingsViewOf(config, () => resolveDataDir(config.dataDir.get()), spec.name),
    messages: localeMessages,
    startCrawlJob: startJob,
    answer,
    attachments,
  });
  // 每开关一句的完整指引（枚数由 GUIDANCE_KEYS 与 test/messages.test.ts 钉住）注册成虚拟 skill：
  // 常驻提示词每种会话都要背摘要，而「什么时候换到哪个工具」只在真动手抓取时才需要。
  // 正文在这里按 plan.ready 算好 —— 指的是**装配时真会注册的工具**，所以没装浏览器的机器
  // 上那枚 skill 里也不会出现 render / capture_xhr 那几句。
  //
  // 返回值决定常驻摘要要不要加那句「完整指引见 skill」：skill 服务没装载（精简 profile）
  // 或一个工具都没注册时它不注册，此时指路句会把模型指向一个不存在的 skill。
  //
  // **必须排在 registerSurface 之前**：摘要正文是每条工具定义上的 `guidance` 常量，
  // 而 `ctx.tools.register()` 读的就是注册那一刻的对象。先注册后算的话，指路句永远进不了
  // 已注册的那份 guidance。
  const skillRegistered = registerGuidanceSkill(
    ctx,
    guidanceFor(snapshotFlags(config), (tool) => plan.ready.includes(tool), localeMessages),
    localeMessages.skillDescription,
  );

  await registerSurface(
    {
      ctx,
      config,
      plan,
      depsFor,
      search: searchProvider,
      env: process.env,
      messages: localeMessages,
    },
    usageGuidanceOf(localeMessages, skillRegistered),
  );

  if (config.provideWebFetch.get()) {
    registerFetchProvider(ctx, sidecar, config);
  }

  if (config.provideWebSearch.get()) {
    registerSearchProvider(ctx, searchProvider, config.searchBackend.get());
  }

  ctx.logger.info(
    `[dsh-scrapling] 能力 ${JSON.stringify(capabilities ?? null)}；` +
      `注册 ${plan.ready.length}/${TOOL_SPECS.length}：${plan.ready.join(", ") || "(none)"}`,
  );
}

/** cordis 入口：先抢单实例锁，抢到才装配。 */
export async function apply(ctx: Context & SettingsFace, config: Config): Promise<void> {
  if (!claimSingleInstance(ctx)) {
    return;
  }
  await activate(ctx, config);
}
