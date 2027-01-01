<p align="center">
  <img src="https://cdn.jsdelivr.net/gh/JayYuen666/dsh-scrapling@main/icon.svg" width="96" height="96" alt="dsh-scrapling logo" />
</p>

<h1 align="center">dsh-scrapling</h1>

<p align="center"><em>dsh 的 Scrapling 网页抓取插件：JS 渲染、结构化抽取与后台爬虫，背后是单个常驻 Python sidecar。</em></p>

<p align="center">
  <a href="https://www.npmjs.com/package/@jayyuen66/dsh-scrapling"><img src="https://img.shields.io/npm/v/@jayyuen66/dsh-scrapling?style=flat-square&logo=npm&logoColor=white" alt="npm version" /></a>
  <a href="https://www.npmjs.com/package/@jayyuen66/dsh-scrapling"><img src="https://img.shields.io/npm/d18m/@jayyuen66/dsh-scrapling?style=flat-square" alt="npm downloads (total)" /></a>
  <a href="https://github.com/JayYuen666/dsh-scrapling/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/JayYuen666/dsh-scrapling/ci.yml?branch=main&style=flat-square&label=ci" alt="ci" /></a>
  <img src="https://img.shields.io/badge/license-MIT-4c1?style=flat-square" alt="MIT" />
  <img src="https://img.shields.io/badge/node-%5E24.22.3%20%7C%7C%20%3E%3D26.13.1-4c1?style=flat-square&logo=nodedotjs&logoColor=white" alt="node" />
  <img src="https://img.shields.io/badge/dsh-%5E0.4.1--alpha.2-658EFF?style=flat-square" alt="dsh" />
  <a href="https://github.com/deepseek-ai/deepseek-harness"><img src="https://img.shields.io/badge/powered_by_dsh-4D6BFE?style=flat-square&logo=deepseek&logoColor=white" alt="powered by dsh" /></a>
</p>

<p align="center">
  <a href="https://github.com/JayYuen666"><img src="https://img.shields.io/badge/GitHub-JayYuen666-181717?style=flat-square&logo=github&logoColor=white" alt="GitHub" /></a>
  <a href="mailto:cqwkkj@gmail.com"><img src="https://img.shields.io/badge/Email-cqwkkj@gmail.com-EA4335?style=flat-square&logo=gmail&logoColor=white" alt="Email" /></a>
  <a href="https://twitter.com/JayYuen666"><img src="https://img.shields.io/badge/Twitter-X%2FJayYuen666-000000?style=flat-square&logo=x&logoColor=white" alt="Twitter/X" /></a>
  <a href="./README.md"><img src="https://img.shields.io/badge/lang-English-658EFF?style=flat-square" alt="English" /></a>
</p>

**[dsh](https://github.com/deepseek-ai/deepseek-harness) 的网页抓取扩展：把 [Scrapling](https://github.com/D4Vinci/Scrapling) 变成智能体工具——JS 渲染、带自愈选择器的 CSS/XPath 抽取、带登录态的会话、后台爬虫与页面问答。解释器与浏览器引擎由你提供；原生工具调用跑在一个常驻 Python 进程里。**

## 它做什么

dsh 自带 `web_fetch` 与 `web_search`。内置 `web_fetch` 刻意朴素：纯 HTTP(S) GET、不执行 JS、User-Agent 如实申报。这是好默认——代价是 SPA 只能取回加载壳。在一个正文要 JS 跑完才出现的页面上实测：

| 管线 | 拿到的文本 |
|---|---|
| 裸 HTML 转文本（无 JS） | `SPA Shell / LOADING_PLACEHOLDER` |
| `Fetcher`（curl_cffi，仍无 JS） | `SPA Shell / LOADING_PLACEHOLDER` |
| 浏览器渲染（patchright） | 完整渲染后的 DOM、Markdown 表格、结构化行 |

![架构：dsh 宿主——插件——常驻 Python sidecar——经 SSRF 闸门出站](docs/images/architecture.zh.svg)

本包补上内置工具结构上做不到的部分：

- **浏览器渲染**——经 patchright 执行 JavaScript。
- **结构化抽取**——CSS/XPath 选择，返回数据而不是一整墙 Markdown。
- **选择器自愈**——Scrapling 的 `adaptive` 模式在站点改版后重新定位元素：类名改了之后原来返回 `None` 的选择器，开着 `adaptive` 就能找回来。

原生与内置 `mcp` 模式的工具调用跑在**一个长活 Python 进程**上；`official-mcp` 会另起官方 MCP server 进程。持久化使 cookie、页面池和指纹库能在多次调用间保留。工具按运行条件注册；只有所需运行环境可用的工具才会注册，模型不会看到无法执行的工具。每个工具的结果行都经官方 tool-call 视图槽渲染。`scrapling_answer` 是唯一要**再花一次模型调用**的工具。

## 安装

```sh
dsh plugin --profile web add @jayyuen66/dsh-scrapling
```

卸载用 `dsh plugin --profile web remove @jayyuen66/dsh-scrapling`。包在公共 npm registry 上，安装不需要凭据，也不需要 scoped-registry 配置。

- **需要 Node.js `^24.22.3 || >=26.13.1`。** 这条声明的范围与宿主 Node 支持范围一致（24.x 线为 24.22.3 及以上，或 26.13.1 及以上），不是 Node 22.18 的类型剥离线；宿主能否启动仍由宿主自己的 `engines.node` 决定。
- **需要宿主 `dsh` 在 `0.4.1-alpha.2` 这条线上或更晚。** 宿主真正读的是 `engines.dsh`（`^0.4.1-alpha.2`），且它单独决定；窗口外的宿主会被拒，需要显式风险授权 `dsh plugin --profile <p> allow-version <pkg>@<ver> --dsh-version <exact> --accept-risk`。支持窗口是滚动的，这一句里的版本号不是长期承诺。
- **需要 Python 3.14+ 且装了 Scrapling**——由 `pythonBin` 指定，或按固定链找到（macOS arm64 / Windows x64 的托管 venv → 源码检出的仓内 `_env/.venv` → `PATH` 上的 `python3`/`python`）。选中的是哪一支，装载时会打进日志；缺 Scrapling 时报错里带着可照抄的安装行：

```sh
pip install "scrapling[rag]>=0.5.4,<0.6"
python -m patchright install chromium
```

- **为什么是 `rag` 不是 `fetchers`：** `rag` 是 `fetchers` 加 `markdownify`，而默认抽取形态就是 `markdown`——只装 `fetchers` 时第一次抓取会在 Markdown 转换处抛 `ModuleNotFoundError`。
- **版本范围：** 对照 Scrapling **0.5.4** 开发并验证，途经的接口不是稳定 API 面（`Selector`、`Spider`、`SessionManager` 与转换器的去噪辅助）。上界钉在 `0.6` 以下。
- **不用安装器，浏览器引擎就归你管。** 可选 CLI 能装好 macOS arm64 / Windows x64 的经验证组合；插件装载时什么都不下载。没有浏览器时它只是不注册依赖浏览器的工具。
- **宿主包按官方口径分两组。** 无状态 dsh 运行期工具（`@deepseek-ai/schemastery`、`@deepseek-ai/dsh-output-retention`、`@deepseek-ai/dsh-typert-protocol`）是普通 `dependencies`；需要与宿主共享运行期实例的包（`@deepseek-ai/dsh-auxiliary-model`、`@deepseek-ai/dsh-error`、`@deepseek-ai/dsh-tools`、`@deepseek-ai/dsh-web`）、裸 `@deepseek-ai/dsh` 兼容性 peer 与可选 `react` / `react-dom` 放 `peerDependencies`。`test/publish-manifest.test.ts` 断言没有宿主包正文被内联，且产物按值导入的每一枚宿主包都归属上述两组之一。仅用于类型、测试、本地 CLI 或装配校验的宿主包（含 `@deepseek-ai/dsh-llm`）精确钉在 `devDependencies`。
- **产物是 ESM-only 且不入库**——`prepack` 重建，发出去的字节永远是当前源码的产物。

### shared 的版本下限

本包声明 `^0.3.12`（shared `0.3.12` 是首个对齐宿主 `0.4.1-alpha.2` 线的版本）。本版从 `./client` 导入 `remoteServiceKey`，该导出自 shared `0.3.8` 起提供；shared `0.3.12` 对齐宿主 `0.4.1-alpha.2` 线，伞根 catalog 现为 `^0.3.12`。profile 用 pnpm `overrides` 钉得更低时，会装到一份缺少运行期所导入名字的副本，宿主启动时报 `N entries did not activate` 加 `does not provide an export named ...`——装得上、永不加载，而单仓 CI 看不见这一类。

bundle 顺序也会决定这件事：多个 bundle 插入同名 `dsh-plugin-shared` 行时，由 `dsh.profile.bundles` 里最靠前且声明该依赖的 bundle 决定加载哪份。请让最终拿到的那份不低于本包声明的版本；混装新旧插件时先统一升级。本版起的客户端样式表（`meta.stylesheets`）、`ProgressBar` 与保存回路的 `useInvalidFields.clear({ guard })` 需要 `0.3.4` 或更晚，`scripts/gates.mjs` 用的 `./tool/gates` 也不在 `0.3.3` 里。

## 能力包（macOS arm64、Windows x64）

包内自带 `bin/dsh-scrapling.mjs`。它把能力包装进 `dataDir/runtime`（默认 `~/.dsh-scrapling`）——绝不碰系统 Python，也不碰用户的 Playwright 缓存。**没有 `postinstall`**；插件装载时什么都不下载。

```sh
dsh-scrapling setup --feature core --apply
dsh-scrapling setup --feature browser --apply
dsh-scrapling setup --status
```

- `core` 装托管 Python 3.14.11、Scrapling 0.5.4 与钉版 wheel；`browser` 加完整 Chromium 构建。`search`、`media`、`documents`、`mcp` 与 `adaptive-redis` 共用 `core` 的 venv。`documents` 额外安装钉版 pypdf 7.4.2。`runtime-requirements.txt` 已钉住 `mcp` 2.4.1，Scrapling 同时提供 `scrapling-mcp` 入口；安装或修复 `mcp` 能力时会执行共享的核心依赖安装并写入能力状态。`adaptive-redis` 使用同一依赖清单中的钉版 `redis` 客户端。设置卡把每个包报成 `ready` / `missing` / `corrupt` / `installing`，并能以后台作业发起同样的安装 / 修复 / 取消。
- `--feature` 默认是干跑；`--apply` 才落笔。`--repair` 原地重装、不动用户数据；`--uninstall <pack> [--purge]` 移除运行时文件。
- **从旧版插件升级后先修复 `core` 包**（`dsh-scrapling setup --feature core --repair --apply`）：已有 venv 会保留建它时的 Scrapling 与 `lxml` 版本。状态会检查可执行解释器和钉版分发包目录；ready 标记对应的固定元数据缺失或变化时报 `corrupt`。状态检查不会实际启动 sidecar，也不会在安装后复验 wheel 哈希。
- `--offline <dir>` 全程离线安装（Python 归档 + 带哈希钉版的 `wheels/` 目录）；缺资产报 `INSTALL_OFFLINE_ASSETS`，不会悄悄上线。`setup --status --profile <dir>` 读该 profile 的 `pythonBin` / `dataDir` 并按那个目录报包状态。
- **macOS arm64 与 Windows x64** 自带托管解释器，清单收录经验证的 Python 3.14.11 资产。Linux 与 macOS x64 仍是 blocked：每个包都报 `blocked`，安装器拒绝猜测资产路径。

## 验证装好了

1. **层进了栈。** `dsh --profile web --dump-config` 能看到本包的层行。该命令**不是只读**的（会重写 profile 的根装配文件）；stdout 与 stderr 要分开读，层行形态 `# == <层>` 与 `# == <层>, patched by <路径>` 都算命中。
2. **启动日志点名解释器与注册计划。** 有一行打印探测到的能力与注册了几个工具；选中的解释器路径在装载时记日志。
3. **设置卡渲染出来**，在插件详情页上按用途分组；改一个值保存键亮起，写入返回 200。
4. **一次工具往返。** 让模型抓一个重 JS 的页面：结果行经官方 tool-call 视图渲染在会话里。没有浏览器的机器上，render / capture_xhr 不在模型工具列表里，指引也从 skill 正文里消失——那是条件注册在起作用，不是故障。若**所有**工具都不在，是 sidecar 没起来：启动日志点名了解释器，缺 Scrapling 的报错带着可照抄的 `pip install` 行。

## 它不提供什么

- **它不是搜索引擎。** 检索走七个具体后端之一，或用 `searchBackend: auto` 在已配置的发现路径里挑。六个跑在 Python sidecar；`deepseek` 经可选的 `ctx.deepseekAuth` 在宿主跑。选中的后端缺凭据时报 `SEARCH_AUTH`，不会悄悄换后端。
- **npm 包里不带解释器与浏览器。** 它们来自你的机器或可选的 CLI 安装器；缺哪块就少哪块工具，装载时不会现场拉取。
- **宿主侧不加 HTTP 路由。** 真正监听的只有 `integrationMode: mcp` 下的 MCP server，绑 `127.0.0.1`：其余路径 404，声明体积超 1 MiB 得 411/413，bearer token 只从 `DSH_SCRAPLING_MCP_TOKEN` 读——没设 token 时启动会打一条 stderr 告知：端点无鉴权、本机任意进程可调。
- **不加 dsh 子命令。** 包自带的 `dsh-scrapling` CLI 只管能力包与 MCP 手工接入那半（`setup --mode native|mcp|official-mcp`、`doctor --mode`）。

## 在 dsh 里启用

- `dsh.bundle.patch` 指向 `cordis.patch.yml`，后者带一条 `- id: dsh-plugin-shared` 供应行（必须保持开启；停用它设置卡就失去共享组件供应）与 **裸包名** 的 `- id: scrapling` 条目。卡片组件来自 shared 客户端行，按 `@jayyuen66/dsh-plugin-shared/client` 外部化；宿主模块表提供 `react`、`zod` 与这条 shared 行。
- 同一份 patch 还带 `- id: auxiliary-model-scrapling-answer`（`@deepseek-ai/dsh-auxiliary-model/slot`），注册 `scrapling-answer` 辅助模型任务的实时偏好行。
- 客户端半注册设置卡（以 bundle 包名为键）、设置页左侧分区、`conversation.session.panel.section` 运行环境摘要与每个工具一条的结果行（`tool.call.toolview`，用官方 tool-call 视图 props 画）；宿主渲染该槽时，首页空会话头条（`conversation.hero.headline`）的默认标题后还会追加一段运行环境就绪注记。读不到运行环境状态时不追加注记。
- 设置命名空间是条目 id `scrapling`；优先级为设置卡值 > 注册行 `config:` > schema 默认。把字段改回默认值保存的是**清除覆盖**，不是写同值。
- 多数卡上取值每次调用现读，保存后**下一次工具调用**就生效；`pythonBin`、`dataDir`、超时两位以及闸门与 sidecar 进程环境那几项也在其中：启动参数变了就在下一次调用前优雅回收并拉起 sidecar，闸门与代理值则在调用前热同步给运行中的 Python 进程。仍固定在装配期的只有十六个工具开关、`provideWebFetch` / `provideWebSearch` 与 `failFastOnMissingPython`，改这些要重启宿主。
- 关掉某个工具，它的指引也一并消失，分两层：**常驻段只有一段摘要**，作为 `guidance` 挂在每条工具定义上；逐工具那十六句注册成虚拟 skill `scrapling`。宿主只在「查看方作用域还能解析到至少一条定义」时渲染该段——原生声明、PTC 程序绑定、`restrict()` 与同名遮蔽一并覆盖。`mcp` 与 `official-mcp` 两档工具来自 MCP，插件自己把同一段摘要注册成普通段。
- `scrapling_crawl` 注册自己的作业类型，`job_list` 里它显示为爬虫作业而不是 shell 作业。

## 工具面

二十个工具，挂在十六个设置开关后面（九个会话工具共用其中五个），全部有测试覆盖：

| 工具 | 后端 | 需要浏览器 | 并发 |
|---|---|---|---|
| `scrapling_fetch` | `Fetcher`（curl_cffi） | 否 | 并发；`allowWriteMethods` 开启后写动词串行 |
| `scrapling_extract` | `Selector` + CSS/XPath + `adaptive` | 否 | 并发 |
| `scrapling_locate` | 文本 / 正则 / 相似元素定位，返回可用选择器 | 否 | 并发 |
| `scrapling_links` | `LinkExtractor` 加下一页候选 | 否 | 并发 |
| `scrapling_render` | `StealthySession`（patchright） | 是 | 串行；反检测开关（`solveCloudflare` / `hideCanvas` / `blockWebrtc`）在这里 |
| `scrapling_capture_xhr` | 一次性会话、页面级记录 | 是 | 串行 |
| `scrapling_session_open` / `scrapling_session_fetch` / `scrapling_session_network` / `scrapling_session_state_save` / `scrapling_session_state_load` / `scrapling_session_list` / `scrapling_session_close` | Scrapling 会话类 | 浏览器会话才要 | 串行 |
| `scrapling_session_read` | 浏览器会话当前页的 DOM 文本或 AI 模式 ARIA 快照 | 是 | 串行 |
| `scrapling_session_act` | 会话页上的结构化动作，含选择器/坐标拖放（部署门禁） | 是 | 串行 |
| `scrapling_download` | 字节下载进 `dataDir/downloads`（部署门禁） | 否 | 并发 |
| `scrapling_read_document` | 可选 pypdf 的流式 PDF 文本 | 否 | 并发；默认 20 MiB / 前 200 页（超出截断）/ 200000 UTF-8 字节 |
| `scrapling_screenshot` | PNG/JPEG 截图交宿主 attachment 服务 | 是 | 串行 |
| `scrapling_crawl` | Scrapling Spider 框架（`content` / `sitemap` / `feed` / `shopify`），跑成作业 | 否 | 串行 |
| `scrapling_answer` | 任意抓取路径加 `ctx.llm` | `render: true` 时要 | 串行 |

![工具选型：先静态、按需渲染，外加七种特殊情形](docs/images/tool-selection.zh.svg)

![部署形态与边界：三种 integrationMode、解释器五档解析、协议地板与 MCP 面守卫](docs/images/deploy-boundaries.zh.svg)

- **配额。** 最多 8 个打开的会话（其中浏览器会话 3 个）、2 只爬虫在飞、逐页正文按 `*MaxOutputChars` 截顶、协议帧 8 MB、排队帧 16 条。到顶报的是具体错误码（`SESSION_LIMIT` / `CRAWL_BUSY` / `BAD_FRAME`），模型可以据此退避。
- **`scrapling_crawl` 立即返回作业 id。** `job_list` 看进度、`job_output` 读输出、`job_kill` 叫停；profile 没有作业注册表时它根本不注册。爬虫有墙钟上限（`crawlMaxRuntimeSeconds`）且绝不离开起始域。
- **`scrapling_crawl` 的输入项跟随模式。** `sitemap` 模式下 `sitemapAlternateLinks: true` 还会输出站点地图条目里的 `<link href>` 备用链接。`feed` 模式下，`feedNamespaces` 在 `itertag` 使用前缀时把 XML 前缀映射到命名空间 URI；CSV feed 传非空映射会被拒绝，未定义的前缀报 `BAD_ARGS`。
- **`scrapling_links` 可先改写候选链接再过滤。** `process` 是最多 32 步的有序数组；每步为 `{ pattern, replacement }` 或 `{ pattern, drop: true }`，正则最多 2048 个字符。步骤在 URL 解析后、allow/deny/扩展名过滤前执行；被丢弃或改写为空的 URL 会消失。下一页候选按同一改写后的形式匹配。形状或正则非法时报 `BAD_ARGS`。
- **`scrapling_answer` 先抓页面，再把正文与问题交给模型**，返回结论而不是整页。任务 `scrapling-answer`（显示名「网页问答」）注册进宿主的辅助模型服务；每次调用都解析该任务的偏好：跟随主模型（默认）、共享辅助模型或固定路由。任务跟随主模型时，默认使用当前会话已在用的模型；要分开路由就钉 `answerProvider` / `answerModel`。宿主提供模型目录且目录非空而不含最终解析出的路由时，调用当场被拒并报 `ANSWER_MODEL_UNKNOWN` 点名 provider/model；目录为空、取不到或抛错都不拦请求。页面正文是**不可信输入**——提示词把它明确框成数据，但那道防线在提示词层：降低风险，不是消除。

### 抽取与预算契约

- `scrapling_extract` / `scrapling_locate` / `scrapling_links` 的 `maxContentChars` 计的是**整个 sidecar 响应帧**（`id` / `ok` / `result` 外壳与标点都算），范围 128–8 MiB；超预算时先缩最长字符串，再按 `rawNextCandidates → nextCandidates → links → matches → rows → hits` 从尾部删项并置 `truncated`；仍放不下回 `RESULT_TOO_LARGE`。同一道整帧预算也覆盖 `search.discover`（按默认预算；MCP 搜索调用没有单独的 `maxContentChars`）。
- 字段表的子选择器默认**相对当前记录**；`/`、`//` 开头的文档级 XPath 必须显式写 `selectorType: "xpath-document"`，`.//` / `./` 走相对 XPath；`all: true` 的列表用 `null` 占位保持下标对齐。
- `links` 的 `nextCandidates` 与主链接列表同规则过滤；`rawNextCandidates` 是页面里所有看起来像分页的链接，带 `unfiltered: true` / `autoFollowable: false`，不能直接自动跟随。过滤版与原始版各有独立的 `*Truncated` 标志。原因覆盖 `rel=next`、`aria-label`、`area[alt]`、`class`、中文分页词与 URL 形态。
- `limit` 只封顶返回条数，不是选择器引擎的工作量上限：Scrapling 在切片前就会物化命中集合。超大 HTML 应先收窄选择器或拆分后再调用；`maxContentChars` 管的是响应帧，不是解析内存。
- 选择器/正则语法错误归 `BAD_ARGS`；抓取或存储失败仍是 `FETCH_FAILED`（adaptive 存储失败会降级并带 notice）。
- 这三种方法之外的成功响应一旦超过 8 MiB 协议帧，直接回 `FRAME_TOO_LARGE`，绝不静默截成 `ok: true`；事件帧只允许缩自己的 `text` 并加显式截断说明。

### 浏览器会话、ARIA 与拖放

`sessionType=remote` 只在 sidecar 报告支持 `RemoteSession` 且部署配置把 `browserCdpUrl` 设成 `ws://`、`wss://`、`http://` 或 `https://` 端点时出现。它连到一个已在跑的 Chromium 并默认建隔离上下文（部署可显式改为复用该浏览器已有的登录态）；端点是强能力，绝不进模型输入。

`scrapling_session_read` 收 `snapshotType: "text" | "aria"`（默认 `text`）。ARIA 用 Patchright 的 AI 模式无障碍快照，可用 `cssSelector` 收窄。

`scrapling_session_act` 的动作是有序对象数组，`type` 取 `click`、`move`、`wheel`、`textbox`、`checkbox`、`radio`、`combobox`、`press_key`、`dialog`、`wait_time`、`wait_element`、`wait_load` 或 `drag`；选择器字段名是 `target`（不是 `selector`）。`drag` 有两种互斥形态：选择器（`from`/`to`）或坐标（`fromX`/`fromY`/`toX`/`toY`）；`wait_time` 的 `ms` 上限为 60000。仍然要求 `allowBrowserActions: true`。`retries` 接受 `0` 表示只请求一次不重试，浏览器路径会映射到上游最小值 `1`。`scrapling_read_document` 对非 PDF 或损坏文件返回 `PDF_INVALID`，不再归入 `FETCH_FAILED`。

### 渲染还是静态

`scrapling_render` 比 `scrapling_fetch` 慢一个量级也更重，先静态。两条判据：

- **渲染结果比静态抓取还短，就退回静态。** 先给搜索引擎和无 JS 用户可读文本、再把自己的容器掏空换 canvas / Lottie 动画的站点，渲染只会更亏——那是站点行为，不是插件缺陷。
- **`waitSelector` 等的是元素出现，不是内容就位。** 元素命中后可能被移走。

一条不算判据但值得知道：SVG 里的坐标轴刻度**任何工具都抓不到**——Markdown 转换不产出 `<svg>` / `<text>` 节点。要真实数值，走 `scrapling_capture_xhr` 定位那个 JSON 端点。

## 接管内置的 fetch 与 search

插件把自己注册成 `ctx.web` 的 **fetch provider** 与 **search provider**，内置工具因此可以改由 Scrapling 执行。sidecar 没起来时两个 provider 也保持注册（宿主的 provider 列表不按可用性过滤、歧义判定只数可用的 provider），并且都声明了 `title` / `description` 供 provider 列表展示。

1. `provideWebFetch` / `provideWebSearch` 保持默认（`true`）；
2. 在**部署配置**里把 `fetchProvider` / `searchProvider` 设为 `"scrapling"`。

两条正文读取路径共用 `webFetchStrategy`（默认 `auto`）：`static` 始终静态读取；`auto` 先静态读取，正文少于 200 字符时才渲染；`browser` 直接渲染。没有浏览器时 `auto` 保持静态读取。

配了 id 就以它为准，这就是第 2 步必须做的原因——两个可用的 provider 又没点名时，`ctx.web` 会给 `WEB_PROVIDER_AMBIGUOUS`，对应工具直接不可用。把那一行指向本插件后有两个后果：

- **sidecar 起不来时，内置 `web_fetch` 报 `WEB_PROVIDER_CONFIGURED_UNAVAILABLE`**，而不是悄悄退回纯 HTTP；日后卸掉插件却留着那一行，内置工具报 `WEB_PROVIDER_CONFIGURED_MISSING`——要回去把 `fetchProvider` / `searchProvider` 一并撤掉。
- **fetch provider 会真正执行输出预算**，失败保留 sidecar 的错误码前缀（`URL_BLOCKED`、`SIDECAR_TIMEOUT`、`SIDECAR_UNAVAILABLE`），策略拒绝、进程崩溃与超时可以区分。

搜索拆成两半：**发现**走 `searchBackend`（Tavily、Bing HTML、Brave、Serper、DuckDuckGo HTML、SearXNG，或经可选 `ctx.deepseekAuth` 走 DeepSeek 直连 Search API）；**读取**仍是本插件的——前 `searchRenderTopN` 条结果按 `webFetchStrategy` 抓回正文。`offset` 始终是条目偏移：固定页大小的后端按整页取回再在页内跳过；窗口补不满时置 `truncated`，能说明原因的后端再附 `note`，而不是拿错页冒充。`auto` 保持 Tavily → SearXNG → 显式放行的公共引擎顺序。来源 URL 在引用前先归一化（去 fragment 与跟踪参数）并去重，发现结果在内存缓存 300 秒、至多 128 条（缓存键不含 key 值），每条要返回的 URL 都过与抓取同一个闸门；读不到正文的那条单独跳过。

## MCP 模式

`integrationMode` 在三个互斥的工具面里选一个。它是部署配置，装配时读一次，改完必须重启。

| 模式 | 注册什么 |
|---|---|
| `native`（默认） | 上面列的 `scrapling_*` 工具 |
| `mcp` | 不注册原生工具；同一份工具表改经 MCP 提供 |
| `official-mcp` | 原生工具与自己的 server 都不起；只接官方 `scrapling-mcp`——宿主有 `mcpManager` 时动态注册，否则落 `dsh-mcp-client` 条目。它跑在自己的进程里、用自己的会话，**没有本插件的 URL 闸门** |

`browserExecutablePath` 会以 `SCRAPLING_EXECUTABLE_PATH` 送达本插件自己的 sidecar、动态注册的官方 server，以及 `setup` 生成的条目里的 `env:` 块。手工改过的条目若要用自定义 Chromium，仍需自己设置这个变量。

`mcpToolLoading` 是部署级，默认 `eager`：server 的工具直接进工具列表。定义太大不想每轮都发时设 `on-demand`：提示词里只列裸工具名与描述首行，模型经 `mcp__scrapling__load_tools` 按需加载。加载的工具只进发起调用的那个 agent 的列表；子代理、fork 与恢复的会话从空表开始。该值同时交给动态注册与手工条目作 `toolLoading`；改它要重启，手工条目还得用 `setup --mode <mode> --profile <profileDir> --apply` 重新生成。

- **`mcp` 模式**的 server 跑在插件自己的宿主进程里、调同一个 sidecar——URL 闸门、会话、作业与 adaptive 存储与原生工具同一套。端点 `http://127.0.0.1:<mcpPort>/mcp`（默认 `39217`），只绑回环；声明体积超 1 MiB 得 `413`，其余路径 `404`。鉴权：设 `DSH_SCRAPLING_MCP_TOKEN` 后每个请求必须带 `Authorization: Bearer <token>`；token 只从环境读。工具就是原生注册的那批 `ToolDefinition`；`scrapling_answer` 不外供（外部客户端没有会话模型），`search` 工具只存在于这个面上。MCP 裸名去掉 `scrapling_` 前缀（`mcp__scrapling__fetch`，依此类推）。
- **宿主有 `mcpManager` 时**（`web-app` 与 `sdk-app` 组合包挂载）插件装载即注册 server：不需要装 `dsh-mcp-client`、也不需要 profile 条目。升级后仍留着手工条目的，改用动态注册时要把它删掉——否则 manager 拒收重名的 server。
- **手工接入（CLI/headless）** 需要 `@deepseek-ai/dsh-mcp-client` 钉与宿主逐字同版的构建（默认 `0.4.1-alpha.2`；被豁免的旧宿主用 `0.4.0-rc.2` / `0.4.0-rc.1` / `0.4.0-alpha.3` / `0.4.0-alpha.2` / `0.4.0-alpha.1` / `0.3.0-rc.5` / `0.3.0-rc.4` / `0.3.0-rc.2` / `0.2.3-alpha.4` / `0.2.3-alpha.3` / `0.2.2-rc.5` / `0.2.2-rc.1`；`alpha` dist-tag 当前指向 `0.4.1-alpha.2`）：

```bash
dsh plugin --profile <name> add @deepseek-ai/dsh-mcp-client@0.4.1-alpha.2
```

```yaml
- insert:
    - id: scrapling-mcp
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: scrapling
        transport: streamable-http
        url: http://127.0.0.1:39217/mcp
        failOnStartupError: false
        toolLoading: eager
```

`failOnStartupError` 刻意是 `false`：端口要等插件与 Python sidecar 握手完才开始监听，宿主启动时的第一次连接注定失败，由客户端的 reconnect 吸收。`mcpPort` 与那条 URL 必须说同一件事；改了端口就要重落条目。

### `setup --mode` 与 `doctor`

`dsh-scrapling setup --mode mcp [--port <端口>] [--with-auth] [--apply]` 打印或把条目文本写进 `<dataDir>/mcp/<mode>.patch.yml`（绝不改 profile 本体——应用到 `cordis.patch.yml` 归你）；`dsh-scrapling doctor --mode mcp --profile <profileDir>` 读 profile 实际写下的东西，每处问题打一行（`serverName` 重复、模式不符、端口对不上、`dsh-mcp-client` 缺失或钉版不对、`officialMcpEnabled` 关着却留官方条目）。退 `0` 一致、`1` 点名问题、`2` 参数不对。

`setup` 在 `official-mcp` 档要先收齐两项表态才落笔：profile 里 `officialMcpEnabled: true` 加命令行 `--accept-risk`（缺任一项报 `OFFICIAL_MCP_DISABLED` / `RISK_NOT_ACCEPTED`）。官方条目与动态注册都带 `startupTimeoutMs: 60000`（`OFFICIAL_MCP_STARTUP_TIMEOUT_MS`）：托管 server 是个 Python 进程，首启要 import 整条 scrapling 依赖链，慢机器上宿主默认的 30s 会先到期。二进制来自 `mcp` 能力包（`setup --feature mcp --apply`）。

## 设置

设置在插件详情页的 **scrapling** 卡上，卡片就是它们的说明：每个字段按用途分组、各带一句「改了会怎样」的本地化提示，所以这份 README 不再维护一份会过期的旋钮清单。卡片语言跟随宿主 locale；取值校验与渲染用的是同一份 schema。

卡片没法替你说清的是**生效时机**这一层：多数取值每次调用现读，改完下一次工具调用就生效，包括 `pythonBin`、`dataDir`、超时两位、闸门与 sidecar 进程环境值——启动参数变化会让 sidecar 优雅换代，闸门配置会热同步到运行中的 Python 进程。只有十六个工具开关、`provideWebFetch` / `provideWebSearch` 与 `failFastOnMissingPython` 要让宿主重新装配。少数开关还要配部署侧的对应项——见[接管内置的 fetch 与 search](#接管内置的-fetch-与-search)与下面的部署表。

**部署级旋钮**（不在卡上；写在 `cordis.patch.yml` 的 `config:` 块）：

| 字段 | 默认 | 用途 |
| --- | --- | --- |
| `integrationMode` | `native` | 工具面选择器——见 [MCP 模式](#mcp-模式) |
| `mcpPort` | `39217` | 本插件 MCP server 的端口；与手工客户端条目里的 URL 同值 |
| `officialMcpEnabled` | `false` | 接上游 `scrapling-mcp` 的总闸 |
| `mcpToolLoading` | `eager` | `eager` 直接注册 MCP 工具；`on-demand` 经 `mcp__scrapling__load_tools` 按需加载。改完要重启 |
| `requestTimeoutSeconds` / `maxUrlLength` | `120` / `2048` | Python 侧单次请求上限；URL 长度上限与内置 fetch 对齐 |
| `allowWriteMethods` | `false` | 模型能不能改远端状态——见[安全](#安全) |
| `browserExecutablePath` / `browserInitScript` | `""` | 强能力：把一个文件交给 Chromium 执行，或向每个页面注入一段 JS。浏览器路径以 `SCRAPLING_EXECUTABLE_PATH` 交付（Scrapling 0.5.2 起只从环境变量读它）；留空表示不写这个变量。只从部署配置来，模型入参到不了 |
| `browserCdpUrl` | `""` | `sessionType=remote` 的 CDP 端点；收 ws/wss/http/https。留空隐藏远程会话 |
| `browserRemoteReuseLogin` | `false` | remote 会话复用远端浏览器已有的默认 context（登录态、cookie、已开标签页），而不是新建隔离 context。部署级强能力：模型工具会继承那台浏览器当前的登录身份 |
| `browserRealChrome` / `browserDnsOverHttps` | `false` | 改用本机 Google Chrome；浏览器 DNS 走 DoH（配代理时防 DNS 泄露） |
| `recordRequests` / `maxRecordedRequests` | `false` / `100` | 会话是否默认记录网络历史，以及每会话保留多少条 |
| `sessionStateDir` | `""` | Playwright 兼容登录态文件的目录。模型只能给**纯文件名**；留空禁用存取这对工具 |
| `adaptiveStorage` | `sqlite` | `adaptive` 指纹库放哪：`sqlite`（`dataDir` 下一个文件）或 `redis`（跨进程/跨机共享） |
| `redisUrl` | `redis://127.0.0.1:6379/0` | `adaptiveStorage: redis` 时读的连接串。口令不进日志；Redis 不可达时抽取降级为非 adaptive，结果带 `ADAPTIVE_STORAGE_FAILED` 说明 |
| `crawlMaxRuntimeSeconds` | `1800` | 一次爬虫的墙钟上限——页数上限管不了「一页等一分钟」的站点 |
| `crawlRespectRobots` | `false` | 遵守 robots.txt；robots.txt 抓取**失败**的域按禁止处理，**缺失**（HTTP 404）视作允许全部 |
| `crawlDownloadDelayMs` / `crawlConcurrentRequests` / `crawlAutothrottle` / `crawlStrategy` | `0` / `4` / `false` / `bfs` | 请求间隔、并发数、自适应限速、广度/深度优先 |
| `crawlCheckpointDir` | `""` | 落爬虫断点，重启后从队列续跑而不是从起始 URL 重来 |
| `tavilyApiEndpoint` / `bingEndpoint` / `duckduckgoEndpoint` / `deepseekSearchEndpoint` | 各家默认 | 发现层端点，测试或代理可覆盖；仅 HTTPS |
| `searchRenderTopN` | `3` | 搜索结果里真正按 `webFetchStrategy` 抓回正文的前几条（`0` = 只给链接列表） |
| `allowBrowserActions` / `allowFileDownloads` / `downloadMaxBytes` | `false` / `false` / `10485760` | 结构化动作与持久下载的部署级门禁，加单次下载字节上限。两道门默认关，且关着时工具不注册给模型 |
| `screenshotMaxBytes` | `6291456` | 单张截图的原始字节上限。base64 是原始字节的 4/3，6 MiB 是加上 JSON 外壳后仍能放进宿主 8 MiB 帧的最大档 |
| `documentMaxBytes` / `documentMaxPages` | `20971520` / `200` | PDF 读取的硬上限。页数超限只读前 N 页并截断。模型参数只能往下收 |

单次读取的输出上限在设置卡上：`documentMaxOutputChars`（UTF-8 字节，默认 `200000`），不是部署级旋钮。

## 代理

一次抓取从哪儿出去，按这个顺序取第一个命中的：

1. `proxyBypass` 或环境里的 `NO_PROXY` 命中这台主机 -> 直连。
2. 设置卡上的 `proxyList` 非空 -> 至少两项时静态抓取、爬虫与一次性浏览器抓取逐请求轮换，任一项还会用于流式下载按跳取代理；浏览器会话、登录态存取与附件回退会话固定用第一项。`proxyRotationStrategy` 选择 `cyclic`（默认，按列表顺序）或 `random`（均匀独立抽取，可重复命中）。
3. 设置卡上的 `proxyUrl` 非空 -> 用它。
4. 环境里的 `http_proxy` / `https_proxy` / `all_proxy` -> 用对应槽位。
5. 操作系统的代理设置（macOS `scutil --proxy`、Windows Internet Settings）-> 用它。
6. 都没有 -> 直连。

**配不配代理，工具都开箱即用，没有必填项**——解析出的代理会显式交给浏览器引擎，因为 Chromium 不读 `HTTP_PROXY`。值得知道的：

| 你的环境 | 静态抓取 | 渲染 / XHR |
| --- | --- | --- |
| 无代理 | 直连 | 直连 |
| TUN 模式（全局接管） | 直连，由 TUN 转发 | 同左 |
| shell 里 export 了 `HTTPS_PROXY` | 自动跟随 | 自动跟随 |
| macOS / Windows「系统代理」开关 | **自动跟随** | 自动跟随 |
| 内网目标 / 内部 Git | 用 `proxyBypass` 排除 | 用 `proxyBypass` 排除 |
| PAC（自动配置脚本） | 不求值；stderr 提示去设 `proxyUrl` | 浏览器按系统设置原生跟随 |

- **代理与合成 DNS 是两个问题。** fake-ip 型代理把所有域名解析进非公共段，闸门本会全拒；闸门自己能认出这类解析器，但只自动放宽 `198.18.0.0/15`，而私网、回环与链路本地地址在配了代理的机器上照样拒绝。其他段（包括 `100.64.0.0/10`）必须显式写进 `syntheticDnsRanges`。
- **浏览器会话的代理在 `scrapling_session_open` 时定死**——换代理要新开上下文，等于丢掉会话的 cookie 与登录态。静态会话逐请求决定；`proxyList` 在浏览器会话里只用固定第一项。
- **有代理时 WebRTC 泄露一并堵上**（强制 `blockWebrtc`，不经模型输入）。
- **凭据不进日志也不进能力帧**：代理摘要只回 `scheme://host:port` 加命中的那一档；安装器的 stderr 与下载 URL 走同一道脱敏闸门。

## 安全

- **SSRF。** Scrapling 本身没有 SSRF 防护；本包在宿主侧加了一道 URL 策略——协议白名单、拒绝带凭据的 URL、长度上限、DNS 全量应答集的公网地址判定、IPv4-mapped 与 NAT64 地址按内嵌 IPv4 重判——并在 Python 侧再判一遍。**判的就是发出去的**：闸门按 WHATWG 归一后的形式判定，sidecar 转发的就是同一个串。模型交来的一切「要抓的地址」都过这道闸，覆盖每个工具与 `web_fetch` provider，判否抛 `URL_BLOCKED` 且请求根本不进管道；`web_search` provider 对要返回的 URL 跑同一道闸。浏览器侧守卫覆盖导航、子资源、XHR 与 WebSocket 握手。已知缺口如实列出：文件下载、静态 `scrapling_fetch` 与 `scrapling_crawl` 背后的 Spider 会话都用 `CURLOPT_RESOLVE` 钉扎 guard 刚判过的地址；它们的重定向改为手动逐跳，每一跳都复核地址并跨源剥离凭据。async Playwright 页被显式 fail-closed 拒绝：同步守卫遇到返回 awaitable 的 `route` / `route_web_socket` / `new_cdp_session` 会直接拒绝，而不是带着一条从未装上的路由继续跑。标准 `64:ff9b::/96` 之外的 NAT64 前缀要经 `nat64Prefixes` 声明（RFC 8215 本地用途 `/48` 默认整体判拒，只有显式更具体的 `/96` 才归约）、无端口白名单（与 dsh 自带 provider 一致）、WebSocket 覆盖取决于 Playwright 版本：握手能力里报 `websocketGuard`，运行时装不上 `route_web_socket` 就拒绝整条浏览器路径。
- **浏览器自定义请求头按 origin 收放。** `scrapling_render` / `scrapling_capture_xhr` / `scrapling_session_fetch` 的 `extraHeaders` 由 CDP `Fetch` 逐跳过滤：同源请求保留，跨源重定向收走；会话页复用时不会把上一轮的头留给下一次请求。同一层 CDP 过滤器还对每一跳执行 URL 判定；Service Worker 被禁用，拿不到这套守卫的 popup 直接关闭，而不是只留第一跳的路由检查。没有 CDP 或安全回调装不上时拒绝整条浏览器路径（失败关闭），不静默降级。
- **模型输入换不来代码执行。** `page_action`、`page_setup`、`selector_config`、`proxy`、`executablePath` 绝不出现在任何工具 schema，浏览器侧网络守卫由插件代码安装。
- **写动词默认关。** `allowWriteMethods` 关着时，`method` 与 `body` 不在 `scrapling_fetch` 的参数面上，sidecar 独立硬拒非 GET 报 `WRITE_DISABLED`——两道判断互不依赖。闸门管的是**去哪**，不管**到了之后干什么**；确要提交数据再开。
- **防提示注入的清洗无条件执行**于三条抽取路径；没有模型可见的开关。

## 数据与隐私

| 方面 | 内容 |
| --- | --- |
| 落盘 | sidecar 工作目录（`dataDir`，默认 `~/.dsh-scrapling`）下：`adaptive` 指纹库（默认 SQLite；`adaptiveStorage: redis` 时改存 `redisUrl` 那台 Redis）、`downloads/`、`setup` 装的托管运行时、`setup --mode … --apply` 写的 MCP 条目。爬虫断点只在 `crawlCheckpointDir` 设了才落；登录态文件在 `sessionStateDir`；截图交宿主 attachment 服务 |
| 网络 | 抓取去模型给的 URL，按配置走代理。检索查询发给 `searchBackend` 选中的那一个后端——Tavily（`api.tavily.com`，`Authorization: Bearer`）、Bing（`www.bing.com`，无 key）、Brave（`api.search.brave.com`，`X-Subscription-Token`）、Serper（`google.serper.dev`，`X-API-KEY`）、DuckDuckGo（`html.duckduckgo.com`，无 key）、`searxngEndpoint` 指的 SearXNG 实例、或 `deepseekSearchEndpoint` 的 DeepSeek 直连 Search API。一个后端只拿到它自己的凭据加查询串；key 不进日志。`scrapling_answer` 把页面正文与问题经宿主 `llm` 服务送出——路由到的模型是远端时，这些内容就离开了本机 |
| 日志 | 选中的解释器、探测到的能力、代理摘要（`scheme://host:port` 加命中的那一档——绝无凭据） |
| 内存 | 会话、cookie 与网络历史住在 sidecar 进程里，随进程消失 |
| 遥测 | 无 |

## 已知边界

如实登记，一类一条。

- **对「先给可读文本、再换成画布」的站点，渲染只会更亏**——见[渲染还是静态](#渲染还是静态)。
- **SVG 里的坐标轴刻度任何工具都抓不到**；用 `scrapling_capture_xhr` 定位 JSON 端点。
- **浏览器会话的代理在 `session_open` 时定死**，`proxyBypass` 在会话内不逐条生效。
- **`scrapling_session_fetch` 的 `headers` 与 `retries` 只属于静态会话**；上游对浏览器会话静默丢弃这两项，本包以 `BAD_ARGS` 拒绝并点名该用哪一位。
- **浏览器身份类参数只在用得上的工具上可见**（`useragent` / `locale` / `timezoneId` / `headless` 在会话构造时生效）。
- **网络历史是会话级的**：没开记录的会话报错，而不是回一个空列表。
- **`scrapling_screenshot` 不经文本清洗**——它拍下页面渲染的一切，包括从不出现在 DOM 文本里的视觉敏感信息。
- **`scrapling_extract`、`scrapling_locate`、`scrapling_links` 是离线解析器。** `scrapling_links` 只在给了 `baseUrl` 时保留相对链接——`baseUrl` 为空时返回空列表，而不是猜绝对地址。
- **adaptive 重定位是尽力而为。** 原始属性变化后可能选中近乎相同的兄弟元素；把重定位结果当线索去核实——`scrapling_locate` 从不存指纹。
- **TLS 信任来自 certifi，不是裸托管解释器的 OpenSSL 默认**（`SSL_CERT_FILE` / `CURL_CA_BUNDLE` 只在两者都未设置时才指向 `certifi.where()`，企业 MITM 代理或你自钉的私有根仍然优先）。
- **`maxPages` 封的是收集到的页数，不是爬虫发出的请求数**；对目标站的礼貌由部署旋钮管（`crawlRespectRobots`、`crawlDownloadDelayMs`、`crawlConcurrentRequests`、`crawlAutothrottle`）。
- **重页面可能让浏览器路径永远等不完**；缓解参数按次传（`waitSelector`、`disableResources`）。
- **能力包只在 macOS arm64 与 Windows x64 验证**；其他平台每个包都报 `blocked`。

## 开发

```sh
pnpm install
pnpm run check     # check:pre（门禁，只要源码）→ client 构建 → host 构建 → 测试 → EOL 门，然后跑 Python 链，最后 check:post（覆盖率、装配）
pnpm run check:ci  # 同一条链去掉末尾 check:post —— CI 跑的就是这条；装配证据要真起宿主，由 node scripts/gates.mjs record --live 本地现取
pnpm run test:py   # Python sidecar 端到端检查
```

- **三件前置缺一件，套件就不跑，并点名缺的是谁。** `test/global-setup.ts` 在收集任何用例之前判：仓内 `_env/.venv` 的解释器、`py/bridge.py`、以及同一支解释器经 `patchright` 报出的 Chromium 可执行文件（软链在、目标缺同样算缺）。缺任何一件整套件退出码 1、零个用例——全仓用例体内没有任何自报跳过。伞根跑 `pnpm py:setup` 只建 venv，**不装**浏览器，所以只跑过它的机器还要补一条：

```sh
node py-launcher.mjs -m patchright install chromium
```

- **Python 半边与 TypeScript 半边同规格门禁。** `check` 末段是 `check:py`：解释器播报、面数核对、依赖一致性、ruff check/format、mypy、bandit（收全部 severity），以及只量**随包发布模块**的覆盖率地板。
- **Python 套件有墙钟上限，所有 Python 命令都能单独设上限。** `py/tests/test_bridge.py` 装了 20 分钟的 `faulthandler` 看门狗（`DSH_TEST_DEADLINE_SECONDS` 可覆盖，`0` 关闭），到点打印全部线程栈并退出，不把挂起留给人。`py-launcher.mjs` 对所有 Python 命令默认 25 分钟，超时连整个进程组一起收掉并以 `124` 退出；`--timeout=<秒>` 可覆盖（`0` 关闭）。测试输出默认点号加完整失败详情，`DSH_TEST_VERBOSE=1` 恢复逐条 PASS。
- **Python 3.14 地板是写在多处的一个事实：** 两份 README、ruff target、mypy target、`py/bridge.py` 的运行时硬闸（在任何 Scrapling import 之前退出——stdout 只能是协议帧），再加 CI 的 `python-version` 钉版。
- 源码是 TypeScript。`host.js` 与 `client.js` 是**构建产物**且刻意是 `.js`：Node 不肯为 `node_modules` 里的包剥离类型，而 dsh 恰恰从那里装载插件。
- **构建编排在 shared 的四个切面里；本仓只留三份薄脚本。** 三份产物（`host.js`、`client.js`、`bin/dsh-scrapling.mjs`）都**不入库**；产物存在时由 `test/artifacts/*-artifact.test.ts` 逐字节比对，缺席时由 `vitest.config.ts` 把该文件移出收集面（用例正文不自报跳过）。同一个文件也判平台分工：`test/platform/posix/**` 只在可执行位、权限位与 POSIX rename 语义真成立的地方被收集，`test/platform/win32/**` 只在 Windows 上被收集——各自把对方的目录移出收集面，而不是在用例体内跳过。
- `host.js` 让 shared 保持**外部化**；`bin/dsh-scrapling.mjs` 反向把 CLI 入口可达的全部模块内联（CLI 必须自包含），并带一条结构化断言：没有 `@deepseek-ai/*` 包被打进去。
- 钉发布形状的门禁：`test/publish-manifest.test.ts` 与 `test/readme-parity.test.ts`（两份 README 点名每个工具与每个部署级旋钮、章节结构同步，且详情文档引用的每张图都存在）。
- 发布走 [`.github/workflows/publish.yml`](./.github/workflows/publish.yml)（手动触发，OIDC trusted publishing 加 `--provenance`）。

## 反馈

欢迎提 issue 与 PR：[https://github.com/JayYuen666/dsh-scrapling/issues](https://github.com/JayYuen666/dsh-scrapling/issues)。

插件起不来时请附上 dsh 宿主版本、profile 安装形态与浏览器控制台那行报错。`missed the module table` 这一句尤其有用：它说明 shared 客户端供应行有没有被物化。

## 许可

MIT。源码在 [github.com/JayYuen666/dsh-scrapling](https://github.com/JayYuen666/dsh-scrapling)，issue 也到那个仓库。

本包除单文件 CLI bundle 外不内嵌第三方源码：Scrapling 与浏览器引擎是运行期依赖，CLI 内联了 `zod` 与 `ipaddr.js`（宿主侧 bundle 保持 `zod` 外部化）。包内的第三方内容是图标（Scrapling 官方标记，BSD 3-Clause）加那两个内联库。[`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md) 记录这条边界与各许可证。
