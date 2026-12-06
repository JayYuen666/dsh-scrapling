// lib/tool-settings.ts —— 工具设置的类型面（从 tools 拆出）。
//
// 为什么单列：tool-timeout 只需要 `ToolSettings` 这一个类型，却因为 tools import 了
// `toolTimeoutOf` 而和 output 一起被卷进三文件环。把这三个纯类型放在零依赖模块，
// tools 的值导出不再反向拉住 tool-timeout；tools 仍 re-export 三个名字，导入面不变。

export type ExtractionType = "markdown" | "html" | "text" | "json";

export interface ToolSettings {
  /** 抽取形态。 */
  readonly extractionType: ExtractionType;
  /** 是否只取 body 内容。 */
  readonly mainContentOnly: boolean;
  /** 单个工具结果的字节预算。 */
  readonly maxOutputBytes: number;
  /** 单次 sidecar 请求的协同超时（毫秒）。**这是内层的数**：注册给宿主的
   *  `ToolDefinition.timeoutMs` 由 `toolTimeoutOf` 在此基础上加一份余量，理由见那里的注释。 */
  readonly timeoutMs: number;
  /** 浏览器是否无头运行。 */
  readonly headless: boolean;
  /** 是否等到网络静默；SPA 场景下不打开就会只拿到加载占位。 */
  readonly networkIdle: boolean;
  /** 浏览器侧的导航超时（毫秒），与工具的协同超时是两层。 */
  readonly pageTimeoutMs: number;
  /** 等待的选择器状态。 */
  readonly waitSelectorState: WaitSelectorState;
  /** 是否把 open shadow root 的内容并进正文。 */
  readonly pierceShadow: boolean;
  /** 下载位置（dataDir/downloads）。 */
  readonly downloadDir: string;
  /** 单次下载的字节上限。 */
  readonly downloadMaxBytes: number;
  /** 单张截图的原始字节上限（部署级）；Host 帧预算决定它不能超过 6 MiB。 */
  readonly screenshotMaxBytes: number;
  /** PDF 读取的部署上限；模型参数只能向下收。 */
  readonly documentMaxBytes: number;
  readonly documentMaxPages: number;
  /** Python 侧单次请求的硬上限（秒）。与 timeoutMs 是两层：后者管宿主等多久，前者管子进程
   *  自己何时放弃——只设前者，一个卡死的子进程会一直占着宿主的协同超时。 */
  readonly requestTimeoutSeconds: number;
  /** 浏览器侧是否拦截广告与追踪资源。 */
  readonly blockAds: boolean;
  /** crawl 一次最多抓多少条。 */
  readonly crawlMaxItems: number;
  /**
   * 一次爬虫的整体截止（秒）。
   *
   * 页数上限管不了慢站点：1000 页、每页等一分钟的爬取能跑十几个小时，而爬虫是没人看的
   * 后台线程。到点由 Python 侧按引擎自己的停机通道收尾，不需要谁来杀它。
   */
  readonly crawlMaxRuntimeSeconds: number;
  /** 页面创建时注入的 JS 文件绝对路径。部署级，模型改不了。 */
  readonly browserInitScript: string;
  /** CDP 浏览器端点；留空不暴露 remote 会话。部署级，模型改不了。 */
  readonly browserCdpUrl: string;
  /** remote 会话复用远端默认 context（已有登录态）；默认 false 即新建隔离 context。部署级。 */
  readonly browserRemoteReuseLogin: boolean;
  /** 是否改用本机安装的 Google Chrome（而不是自带 Chromium）。部署级。 */
  readonly browserRealChrome: boolean;
  /** 是否让浏览器走 DNS-over-HTTPS（配代理时防 DNS 泄露）。部署级。 */
  readonly browserDnsOverHttps: boolean;
  /** 会话是否默认记录网络历史；模型可在 session_open 上按次打开。部署级默认值。 */
  readonly recordRequests: boolean;
  /** 每个会话最多保留多少条网络记录。部署级。 */
  readonly maxRecordedRequests: number;
  /** 会话登录态文件的存放目录；空表示禁用这对工具。部署级，模型改不了。 */
  readonly sessionStateDir: string;
  /** adaptive 指纹库后端；与 `redisUrl` 一起经 deployment 命名空间下传给 sidecar。 */
  readonly adaptiveStorage: "sqlite" | "redis";
  readonly redisUrl: string;
  /** 爬虫是否遵守 robots.txt。部署级。 */
  readonly crawlRespectRobots: boolean;
  /** 爬虫两次请求之间的间隔（毫秒）。部署级。 */
  readonly crawlDownloadDelayMs: number;
  /** 爬虫的并发请求数。部署级。 */
  readonly crawlConcurrentRequests: number;
  /** 爬虫是否启用自适应限速（按站点响应自动放慢）。部署级。 */
  readonly crawlAutothrottle: boolean;
  /** 爬虫的抓取顺序：bfs 先进先出 / dfs 后进先出。部署级。 */
  readonly crawlStrategy: "bfs" | "dfs";
  /** 爬虫断点目录；空表示不落断点。部署级。 */
  readonly crawlCheckpointDir: string;
  /**
   * 部署有没有开放**写方法**（POST/PUT/DELETE 与 `body`）。
   *
   * 关的时候这两个入参根本不出现在 `scrapling_fetch` 的参数表里 —— 模型看不见一个用了也没
   * 用的旋钮，比给了它再在运行时报错更诚实。Python 侧按同一份环境独立硬拒，两侧不互相依赖。
   */
  readonly allowWriteMethods: boolean;
  /**
   * 是否剥掉正文里内嵌的 `data:` URI 图片（只留 alt 文本）。
   *
   * 走 deployment 命名空间而不是模型入参：它改的是**所有**抓取的输出形态，属于部署侧的
   * 取舍，不该由被 prompt 注入的模型逐次决定。
   */
  readonly stripInlineImages: boolean;
}

export type WaitSelectorState = "attached" | "detached" | "hidden" | "visible";
