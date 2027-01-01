# Changelog

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循
[语义化版本](https://semver.org/lang/zh-CN/)。最新版本在最上。这里的偏离是刻意的：版本标题
不写发布日期（各版发布时间以 npm registry 为准，`npm view <包名> time` 取得到），并按需增设
标准六类之外的小节（本仓的 `Boundaries` 收各版本的验证范围与能力边界，即哪些平台/档位真跑过、
哪些只到本地夹具为止）。

## 0.3.6

### dsh `0.4.1-alpha.2` 宿主线适配与图片搜索契约

#### Added

- **接入宿主 Web 图片搜索契约。** `lib/search-provider.ts` 实现 `searchImages(request, signal)`：支持 `deepseek` 直连的 `text_to_image` 文搜图与 `image_to_image` 图搜图（URL / bytes 查询图、区域参数、可选 query、最多 50 条结果），以及 sidecar `search.images` 的 `auto` / `tavily` / `bing` / `brave` / `serper` / `duckduckgo` / `searxng` 图片后端；统一做 URL 过闸、去重、截断与错误分类。非 `deepseek` 后端携带查询图时以 `WEB_IMAGE_SEARCH_UNSUPPORTED` 明确拒绝；`deepseek` 遇到不可达查询图的 HTTP 400 结构化错误映射为 `WEB_SEARCH_IMAGE_UNREACHABLE`。
- **Python sidecar 图片搜索后端。** `py/search.py` 新增 `search_images` 与六条图片后端实现，`py/adapters.py` 注册 `search.images`，`py/frame_budget.py` 纳入数组键；返回 `sources`、可选 `note`、`truncated` 与 `backend`，非 `deepseek` 传入 `image` 时返回 `BAD_ARGS`。`py/tests/contract_probe.py` 增加 `search.images` 的读取键探针，`test/protocol-conformance.test.ts` 纳入图片搜索调用对表。

#### Changed

- **无状态宿主工具迁入 `dependencies`。** 按官方「无状态 dsh 工具放 dependencies、仅共享实例放 peerDependencies」口径，将 `@deepseek-ai/schemastery`、`@deepseek-ai/dsh-output-retention` 与 `@deepseek-ai/dsh-typert-protocol` 移入 `dependencies`；`@deepseek-ai/dsh-llm` 只服务类型增强与测试，降为 `devDependencies`；peer 表保留 `dsh-auxiliary-model`、`dsh-error`、`dsh-tools`、`dsh-web`、兼容性 `dsh` 与可选 `react`/`react-dom`。门禁测试、双语文档与 `THIRD_PARTY_NOTICES.md` 同步。
- **宿主线前移到 `0.4.1-alpha.2`。** `engines.dsh`、dsh 家族 peer 与精确 devDependencies 统一到 `0.4.1-alpha.2`，cordis 家族与 schemastery 同步到 `alpha.3` 线；`MCP_DEFAULT_CLIENT_PIN` 改为 `0.4.1-alpha.2`（放行名单保留 `0.4.1-alpha.1` 及更早版本），`MCP_SERVER_VERSION` 与包版本同步到 `0.3.6`。两份 README 与 `THIRD_PARTY_NOTICES.md` 的宿主窗口、MCP 钉版与 shared 下限叙述更新。
- **适配 `ctx.get` 单参、实例锁与服务注册口。** `host.ts`、`lib/runtime-remote.ts`、`src/runtime-reader.ts`、`src/client-entry.ts` 去掉 `ctx.get` / `remoteMounterOf` 的 strict 第二参并改为按次读取；`claimInstance` 直接接收原始上下文；`installScraplingRemote` 改用 `hasCordisServiceRegistry(ctx)`。
- **路由提供方改为按次读取。** `host.ts` 的 `currentLlmProviderOf(ctx)` 从 `agents.currentInitiator().session.requestContext().provider` 读取当前模型提供方，并在 `searchProviderOf` 中按次传入，不再在装配时固化。
- **测试与门禁同步。** `test/answer-slot.test.ts` 改用 `await ctx.fiber`；`test/contract-plugin-surface.test.ts` 按 alpha.2 的 `FiberError(PENDING)` 处理缺 inject 的装载；`test/deepseek-search.test.ts`、`test/search-provider.test.ts`、`test/host.test.ts` 与 `py/tests/test_bridge.py` 覆盖新增图片后端、错误映射、路由读取与 sidecar 协议。

## 0.3.5

### Windows x64 托管能力包

#### Added

- **Windows x64 进入已验托管平台。** `runtime-manifest.json` 新增 `win32X64` 资产（CPython 3.14.11 / release 20261215，URL、体积与 SHA256 钉死），安装器、解释器解析、CLI 安装计划与设置卡文案按平台选资产；Windows 归档根部是 `python.exe`、venv 是 `Scripts/python.exe`，跳过 POSIX shebang 重写，`py/runtime-requirements.txt` 为 `mcp` 补上 `pywin32` 的环境标记钉版 wheel。
- **两份 README 与 `THIRD_PARTY_NOTICES.md` 同步；Windows x64 真机离线冒烟通过**（托管 Python + `core` 包 + 51 个钉版 wheel），单测补 Windows 布局、资产解析与平台白名单用例。

### dsh `0.4.1-alpha.1` 宿主线适配

#### Changed

- **宿主线前移到 `0.4.1-alpha.1`。** `engines.dsh`、dsh 家族 peer 与精确 devDependencies 统一到 `0.4.1-alpha.1`；`@deepseek-ai/cordis` 到 `4.3.1-alpha.1`、`@deepseek-ai/schemastery` 到 `3.21.1-alpha.1`；`MCP_DEFAULT_CLIENT_PIN` 改为 `0.4.1-alpha.1`，放行名单保留 `0.4.0-rc.2`、`0.4.0-rc.1` 与更早版本；两份 README 与 `THIRD_PARTY_NOTICES.md` 同步，`lib/runtime-remote.ts` 的宿主作业注释同步到 alpha.1。
- **shared 下限抬到 `^0.3.11`。** 两份 README 与 `THIRD_PARTY_NOTICES.md` 声明 shared `0.3.11` 为对齐 `0.4.1-alpha.1` 宿主线的版本。
- **测试迁移到 Cordis `ctx.use()`。** `test/answer-slot.test.ts`、`test/contract-plugin-surface.test.ts`、`test/host.test.ts`、`test/loader-composition.test.ts` 中的 `ctx.plugin()` 改为 `ctx.use()`。
- **MCP 服务版本与包版本同步到 `0.3.5`。** `lib/mcp-server.ts` 的 `MCP_SERVER_VERSION` 与 `package.json` 版本一致。

## 0.3.4

### dsh `0.4.0-rc.1` 与 Scrapling 0.5.4 契约修复

#### Changed

- **宿主线前移到 `0.4.0-rc.1`。** `engines.dsh`、dsh 家族 peer 与精确 devDependencies 统一到 `0.4.0-rc.1`；`@deepseek-ai/cordis` 到 `4.3.0`；`MCP_DEFAULT_CLIENT_PIN` 改为 `0.4.0-rc.1`，放行名单保留 `0.4.0-alpha.3`、`0.4.0-alpha.2`、`0.4.0-alpha.1` 与更早版本；两份 README 与 `THIRD_PARTY_NOTICES.md` 同步，`lib/runtime-remote.ts` 的宿主作业注释同步到 rc.1。

#### Fixed

- **静态 POST 响应的元数据方法。** `py/adapters.py` 的 `_response_metadata` 优先读取 `Response.method`，仅在该字段缺失或为空时回退 `response.request.method`，避免一次性静态抓取的 `Response.request` 为空时把 POST 报成 GET。
- **同步浏览器会话的 `max_pages` 未进入页池。** 会话启动前把已校验的 `max_pages` 同步到实例与 `page_pool.max_pages`（存在时），本机 `StealthySession` 与 `RemoteSession` 共用；未传时不改变上游默认值。
- **Python 测试新增元数据方法、无 `page_pool` 兼容分支、页池容量与无参数早退断言；测试数增至 2354 项，13 份发布源文件覆盖率保持 100%。**

## 0.3.3

### 审查修复：volatile 设置热更新、守卫与生命周期收口

#### Changed

- **宿主线前移到 `0.4.0-alpha.2`，修复干净目录 npm 安装的 peer 解析冲突。** `engines.dsh`、dsh 家族 peer 与精确 devDependencies 统一到 `0.4.0-alpha.2`，`@deepseek-ai/cordis` 4.2.2-alpha.4、`@deepseek-ai/schemastery` 3.20.2-alpha.4；MCP 客户端默认钉版改为 `0.4.0-alpha.2`，`0.4.0-alpha.1` 与 `0.3.0-rc.5` / `0.3.0-rc.4` / `0.3.0-rc.2` / `0.2.3-alpha.4` / `0.2.3-alpha.3` / `0.2.2-rc.5` / `0.2.2-rc.1` 留在显式放行名单。`^0.4.0-alpha.1` 同时覆盖 alpha.1 与 alpha.2，npm 在干净目录会把 `dsh-auxiliary-model` 落到 `latest=0.4.0-alpha.1`、把 `dsh-tools` 落到 `0.4.0-alpha.2`，两条 peer 链分别锁死 `dsh-llm` 的 alpha.1 与 alpha.2，触发 `ERESOLVE`；前移到 alpha.2 宿主线与根 catalog/overrides、七仓锁文件及两份 README、`THIRD_PARTY_NOTICES.md` 同步后解析恢复单线。
- **volatile 设置按当前值生效。** 设置卡修改 `pythonBin`、`dataDir`、`allowedHosts`、`nat64Prefixes`、`syntheticDnsRanges`、`proxyList`、`proxyUrl`、`proxyBypass` 等字段后不再停留在装配期快照：Host 侧 URL 闸门按当前策略参数重建；`runtimeRemote` 的 `status` 与装包路径、设置视图的 `downloadDir` 每次现读；sidecar 的启动参数（解释器、工作目录、环境变量）变化时优雅回收旧代并按新参数拉起；守卫环境变量变化时经新增 `guard.configure` RPC 热同步到运行中的 Python 进程。
- **守卫配置支持热更新。** `guard.configure` / `guard.configure_from_env` 可在进程运行期重复调用；新增 `guard.configure` RPC 只接受已知的 10 个 `DSH_SCRAPLING_*` 键且值必须为字符串，环境写入、重算与集中写回在同一把可重入锁内完成；重建轮换代理缓存时同步清空策略与浏览器轮换缓存。macOS `scutil --proxy` 的全局 `ExceptionsList` 与 Windows `ProxyOverride` 并入系统绕过清单，`<local>`、`*.example.com` 与含 `*` 的通配符按主机名匹配；仅在确实启用系统代理时并入系统绕过项。sidecar 拉起新进程时把守卫环境变量并入初始环境，改值只走热同步而不触发换代；启动期环境变量变化则计入启动键并触发优雅换代。
- **爬虫增量轮询改为分步循环。** `drainCrawl` 拆出单拍 `drainStep`，保留 `more` 立即续取与 `wait` 轮询间隔语义，长爬取不再累积递归调用栈。

#### Fixed

- **会话关闭异常隔离。** `_close_entry` 在浏览器属主线程已停止时仍释放本地句柄并收尾 worker；`close_all_sessions` 逐条隔离单条会话关闭失败，不再让一条坏会话中断其余会话关闭。
- **参数校验顺序与上限。** 浏览器参数与 `session.act` 的 `timeout` 统一按上限 `MAX_TIMEOUT_MS` 校验；`download` 在创建目录前完成超时与 `useBrowser` + `cookies` 冲突校验。
- **搜索 `truncated` 与分页语义。** 六条后端统一按宿主契约标记 `truncated`：仅当结果被窗口或后端上限截断、可能还有更多未返回时为真；短页或空页说明结果已取尽，不再把「少于请求量」误报成截断。Brave 分页固定按 20 条页大小请求，修复 offset 达到一页后配合较小 `maxResults` 时页边界错位；Tavily 窗口越过 20 条上限时带说明；SearXNG 区分自然到头、结果不足 offset 与页数上限，空结果说明不再把 offset 超界误报为引擎不可用。
- **JSON 与文档边界。** JSON 抽取递归剥掉字符串值里的裸 `data:image/...`（含嵌套数组/对象），代码围栏内文本原样保留；`_parse_pdf` 在只读前几页空白且已截断时返回带 `truncated` 的成功结果，不再误报整份为扫描件。`scrapling_read_document` 对非 PDF 或损坏文件返回独立错误码 `PDF_INVALID`，不再归入 `FETCH_FAILED`；仅有子进程包装失败保留 `FETCH_FAILED`。
- **工具契约自描述与 `retries=0`。** `scrapling_session_act` 的 `actions` 描述列出全部动作类型与字段（明确选择器字段是 `target`）及 `wait_time` / `wait_element` / `wait_load` / `dialog` 的边界与默认值；`retries` 在静态路径接受 `0` 表示只请求一次不重试并原样交上游，浏览器会话路径把 `0` 映射到上游 `RetriesCount` 的最小值 `1`，两份 fetch/session/browser 描述同步。
- **会话与爬虫竞态收口。** `session_open` 构造失败清理占位前核对仍是原占位，不误删同名新会话；`_SessionWorker` 的关闭检查/入队与停止/投哨兵分别串行化，任务不会再落到哨兵之后；会话状态临时/备份文件清理失败不再覆盖真实结果；固定代理会话运行中热切轮换时用空 `proxies` 覆盖会话默认代理，避免上游 `proxy_rotator` 冲突。
- **关机与清理预算。** `bridge._shutdown_budget` 把余量夹在总宽限内，极小宽限下不再硬抬出超出约定的预算；`media` 取消或异常路径删除临时文件失败不再掩盖原始错误。
- **文档内嵌子进程收尾。** `document` 的 `sys.path` 去重不堆叠；子进程退出检测先 `join` 再取结果队列，避免结果已写入而子进程先退出的竞态。
- **搜索中继与 CLI 诊断。** `search` 的偏移与条数统计、`links` 的 `maxContentChars`、`session_open` / `session_fetch` 的参数复用、`profileRoute` 的当前模型单次读取均按当前调用或设置计算；`scrapling_links` 的截断提示同时提到 `limit` 与 `maxContentChars`；`doctor` 与 `--status` 按宿主同口径展开 profile 里的 `dataDir`（包括无斜杠的相对目录名）并提示相对路径歧义。
- **端到端脚本收尾。** `eol-gate` 判不出是否被当脚本调起时按“是”处理并输出说明，不再静默跳过检查。

#### Boundaries

- 验证范围：`typecheck`、`lint`、`fmt:check`、`vitest` 全量与 `check:py`（含 Python 覆盖率 100% 地板）在本机通过；真实宿主 profile 中的设置卡保存与进程换代、20 个工具的沙箱 harness 验证与 Web UI 设置卡保存流程已在 `0.3.3` 上通过，`ctx.web.fetch` / `ctx.web.search` 的 scrapling provider 接管也已验证。

## 0.3.2

### dsh 0.4.0-alpha.1 宿主线适配与 Scrapling 0.5.4 运行时修复

本版跟随 dsh `0.4.0-alpha.1` 宿主线，并修复 Scrapling 0.5.4 上静态抓取逐次传 `curl_options` 导致的 `TypeError`。

#### Added

- **`scrapling_answer` 接入宿主辅助模型。** 注册 `scrapling-answer` 任务并随分布式补丁挂出偏好行；每次调用都解析「跟随主模型 / 共享辅助模型 / 固定路由」的当前值，`answerProvider` / `answerModel` 只在跟随主模型时作为主路由使用。新增 `@deepseek-ai/dsh-auxiliary-model` 宿主线 peer；模型目录校验针对最终解析出的路由。
- **原生工具注册前区分重复装配与外部同名冲突。** 装配期用 `ctx.tools.getRegistration` 查询同名工具：命中同一注册对象（本插件重复装配）时记 info 并幂等跳过；命中另一份定义（外部同名冲突），或查询本身抛错（含宿主的多定义歧义错误）时，记 error 级结构化诊断，带稳定错误码、工具名与既有定义摘要，再跳过这一枚，其余工具与设置面继续装配；`register()` 自身抛出的错误仍交给宿主。
- **首页头条加入运行环境注记。** 客户端注册 `conversation.hero.headline`；在宿主默认标题后追加可用能力包数量与 Python 版本，核心能力包未就绪或读取失败时不夸大就绪状态。
- **承接 Scrapling 0.5.4 新参数。** `scrapling_crawl` 的站点地图模式支持 `sitemapAlternateLinks`，feed 模式支持 `feedNamespaces`；`scrapling_links` 支持有序的 `process` URL 改写与丢弃步骤；代理设置新增 `proxyRotationStrategy`（`cyclic` / `random`），静态抓取与浏览器轮换器按当前策略重建。

#### Changed

- **宿主线前移到 `0.4.0-alpha.1`。** `engines.dsh`、`@deepseek-ai/dsh-*` peer 与精确 devDependencies 统一到 `0.4.0-alpha.1`，`@deepseek-ai/cordis` 4.2.2-alpha.3、`@deepseek-ai/schemastery` 3.20.2-alpha.3；MCP 客户端默认钉版改为 `0.4.0-alpha.1`，`0.3.0-rc.5` / `0.3.0-rc.4` 留在显式放行名单；两份 README 与 `THIRD_PARTY_NOTICES.md` 同步。
- **remote 服务键改用 `remote:<namespace>`。** 客户端运行期读取器（`src/runtime-reader.ts`）改从规范后的新键解析，旧 host 的 `remote.<namespace>` 键不再读取；键构造随后收口到 shared `remoteServiceKey(namespace)`，测试以独立字面量 `remote:scraplingRuntime` 钉住线上键。该导出由 shared 0.3.8 首次提供；shared 0.3.8 已发布，伞根 catalog 现为 `^0.3.8`。
- **peerDependencies 新增辅助模型宿主包。** 本版新增运行期按值导入的 `@deepseek-ai/dsh-auxiliary-model` peer（`^0.4.0-alpha.1`；装配与类型校验用的精确版本同时钉在 `devDependencies`），`cordis.patch.yml` 注册的 `auxiliary-model` 槽位由它提供。`@deepseek-ai/dsh-llm` 不是本版新增的直接 peer：它在本仓源码中只以类型出现，但 `@deepseek-ai/dsh-auxiliary-model` 的 `peerDependencies` 把 `@deepseek-ai/dsh-llm` 钉在 `0.4.0-alpha.1`，运行期共享同一个 LLM 模块，因此作为传递 peer 继续保留。其余 peer 随宿主线统一抬到 `0.4.0-alpha.1`；仅类型、测试、CLI 或装配校验使用的宿主包继续精确钉在 `devDependencies`。
- **作业描述与重载恢复。** 爬虫作业与运行时安装作业带上 `description`；运行时安装器在插件重载后可按 kind 从 jobs 注册表恢复对上一次安装作业的跟踪，作业输出视图的字符窗口按字节估算放宽。
- **工具声明收敛。** `session_fetch` 的 `form` / `json` 只在 `allowWriteMethods` 开启时进入 schema 与请求载荷；浏览器工具执行前快照当前设置，去掉孤立注释与重复的共享参数块。
- **`trim` 后的搜索 `truncated` 语义。** `WebSearchProvider` 的 `truncated` 只反映发现结果或来源条数被截断，正文被截断由 `content` 自身承担，不再混入宿主的 `WebSearchResult.truncated`。

- **第三方依赖、Python 运行时与 CI 工具链升级。** `@modelcontextprotocol/sdk` 1.32.2→1.32.3、`fast-check` 5.0.0→5.0.1；根 catalog 工具链与 overrides 同步到 registry 最新；Python 运行期钉版 `mcp` 2.3.0→2.4.1、`redis` 8.2.0→8.2.1，dev 钉版 `ruff` 0.17.6→0.17.8、`mypy` 2.4.1→2.5.0、`pypdf` 7.2.0→7.4.2，托管 Python 资产升到 CPython 3.14.11（python-build-standalone 20261215），两份闭包与 `runtime-manifest.json` 重新生成，`THIRD_PARTY_NOTICES.md` 与 runtime-packs SVG、README、测试同步；pnpm 版本升到 12.30.1，CI Node 矩阵覆盖 24.22.3 与 26.15.1，`engines.node` 对齐宿主支持范围 `^24.22.3 || >=26.13.1`（24.x 线为 24.22.3 及以上，或 26.13.1 及以上），workflow 的 `codeql-action` 锁版升到 v4.39.7。

#### Fixed

- **静态抓取恢复 DNS 钉扎。** `_static_follow` 与爬虫的 `_PinnedAsyncSession` 改为在构造期/会话选项上写 `curl_options`（必要时逐跳恢复会话级 `curl_options`），不再把 `curl_options` 传给逐次 `Session.request`；curl_cffi 0.17.1 的 `Session.request` 不接受该参数，原先所有直连主路径都会抛 `TypeError`。测试假 session 的签名与 curl_cffi 对齐，契约探针补上对应断言与覆盖。
- **`scrapling_answer` 收尾诊断。** `max-tokens` 按正常截断收尾；失败原因（`code` / `status` / `message` / `requestId` / `traceId`）并入 `ANSWER_FAILED` 文案。
- **安装器连接超时。** 下载请求拆出独立的连接阶段超时，连接阶段无响应报 `INSTALL_NETWORK`，总超时仍由整体预算约束。
- **设置卡拒写判定。** mutate 被拒后按宿主重读后的最新快照判定 `stale` / `rejected`，不再用点击时闭包里的旧 revision。
- **宿主分区段位缺失可观测。** `getSectionOrder` 取不到已知段名时写 warn 日志，不再静默放弃常驻指引。

#### Boundaries

- 本版未引入 MCP SDK 2.x。
- 验证范围：`dsh-scrapling` 的 `typecheck`、`lint`、`vitest` 全量与 `check:py` 在本机通过；宿主侧装配与设置卡未在本机真实 profile 中另验。

## 0.3.1

### rc.3 宿主线、弃用 API 清理与工具链同步

本版跟随 dsh `0.3.0-rc.3` 宿主线，清退 MCP SDK 的弃用装配路径，并同步共享 oxfmt 基线、fast-check 5。

#### Changed

- **宿主线前移到 `0.3.0-rc.3`。** `engines.dsh`、`@deepseek-ai/dsh-*` peer 与精确 devDependencies 统一到 `0.3.0-rc.3`，`@deepseek-ai/cordis` 4.2.1、`@deepseek-ai/schemastery` 3.20.1；MCP 客户端默认钉版改为 `0.3.0-rc.3`，`0.3.0-rc.2` 留在旧 profile 的显式放行名单中；两份 README 与 `THIRD_PARTY_NOTICES.md` 同步。
- **MCP server 改用 `McpServer` 与外部请求头校验。** 移除低层 `Server` 构造与 `StreamableHTTPServerTransport` 的 `enableDnsRebindingProtection` / `allowedHosts` / `allowedOrigins` 弃用字段；新增 `requestAllowed` 中间件在创建会话与读取正文前逐字校验 `Host` 并校验 `Origin`（缺席或在白名单内），配套单测覆盖。
- **工具链与共享配置。** `oxfmt.config.ts` 改用 `@jayyuen66/dsh-plugin-shared/config/oxfmt`，保留 `bin/**` 例外；`fast-check` 升到 `5.0.0`，属性测试改为具名导入、`property` 与异步 `await fc.assert`；`vitest.config.ts` 注释改为四项 100% 由 gates 的 coverage 门判；锁文件与 `.gates/baseline.json` 随根 catalog 重算。

### Scrapling 0.5.4 对齐与代理轮换

#### Added

- **多代理轮换（`ProxyRotator`）。** 设置卡新增 `proxyList`（`DSH_SCRAPLING_PROXY_LIST`，逗号或换行分隔多个代理地址），至少两项时静态抓取、爬虫与一次性浏览器抓取按请求/重试轮换，流式下载按跳取代理；浏览器会话、登录态存取与附件回退会话固定用第一项（上游轮换模式每次 fetch 新建 context 并禁用 `save_state` / `load_state`）。`proxyList` 非空时压过 `proxyUrl`、环境代理变量与系统代理。

#### Changed

- **浏览器代理轮换完整支持 `socks5h://`。** 新增独立的浏览器 `ProxyRotator`，每项经 `split_proxy` 折成 Playwright 代理字典（`socks5h` 折成 `socks5`、凭据 percent-decode），与 curl 原始字符串轮换器分开缓存；静态抓取、爬虫与流式下载继续把原始 `socks5h://` 交给 libcurl。
- **清理 0.5.0/0.5.1 兼容残留。** 删除 `adapters` 中恒为 no-op 的 `_executable_path_arg_supported` / `_apply_executable_path` 及其测试与契约探针字段；修正 `guard` 顶部关于必须关闭 `block_ads` 的过期说明（0.5.3 起由 `route.fallback()` 与上游拦截叠加），以及广告拦截归属版本（0.5.3 起移入 `playwright_blocker`，0.5.4 升到 v1.2）。

## 0.3.0

### rc.2 宿主适配与 Scrapling 0.5.4

本版跟随 dsh `0.3.0-rc.2` 宿主线，并把 Python 运行期抬到 Scrapling `0.5.4`。两件事都带
破坏面：宿主窗口不再覆盖 `0.2.3` 及更早，登录态存取的落点规则与 `googleSearch` 的默认值
也变了。

### Changed

- **宿主窗口抬到 `^0.3.0-rc.2`。** `engines.dsh`、`@deepseek-ai/dsh*` peer 与 devDependencies、
  `@deepseek-ai/cordis` / `schemastery` 的开发钉版随 rc.2 一起抬；`0.2.3-alpha.4` 及更早的
  宿主会拒绝装载，出路是宿主侧的 `dsh plugin allow-version` 逐版豁免。
- **纯出站工具改按执行宿主登记。** 0.3.0 把工具定义里的 `environment` 改名为 `host`
  （`ToolHostMode` / `HOST_UNSUPPORTED`），本包 9 枚只按 URL 与参数出站的工具
  （`fetch` / `extract` / `locate` / `links` / `render` / `capture_xhr` / `answer` /
  `session_fetch` / `session_network`）跟着写 `host: "independent"`；不跟着改名的话，
  远端执行宿主的会话调用它们会被 `HOST_UNSUPPORTED` 挡下。
- **Python 运行期抬到 Scrapling 0.5.4。** `py/runtime-requirements.in` 与哈希闭包重编：
  `scrapling[rag]==0.5.4`、`curl-cffi` 0.17.1、`playwright` 1.66.0、新增
  `playwright-blocker` 1.2.0。0.5.4 的浏览器引擎在导入期就要 `playwright_blocker`，
  它已进 `py/bridge.py` 的可选依赖表，缺包会报成安装问题而不是内部异常。
- **去掉 `orjson`，Redis 指纹串改用标准库 `json`。** 0.5.4 的官方 changelog 说明它因
  未修复的严重漏洞被上游移除，而 PyPI 上 3.13.0 仍是当时最新版（发布于漏洞披露之前），
  所以本包不再为存一份指纹把它装回来：`py/redis_storage.py` 的编解码改成标准库 `json`，
  运行期闭包里不再有 `orjson`。
- **Scrapling 地板抬到 0.5.4。** `adapters` 在首次调用时比对安装版本，低于 0.5.4 或读不出
  版本一律回 `SCRAPLING_UNSUPPORTED` 并点名升级命令；不再保留 0.5.0–0.5.3 的第二条路径。
- **登录态存取改按上游的状态目录约定。** 0.5.4 的 `save_state` / `load_state` 只接受状态
  目录（`SCRAPLING_STATE_DIR`）下的裸文件名且后缀必须是 `.json`。Host 拉起 sidecar 时把
  `sessionStateDir` 写进这枚环境变量（空值不写），Python 侧改为传文件名、临时文件与原子
  替换仍按绝对路径做；两处目录不一致时直接回 `STATE_FAILED` 并点名重启宿主，不静默写到
  别处。改 `sessionStateDir` 需要重启宿主。
- **`loadDom` / `googleSearch` 的默认值由本包钉住。** 0.5.4 把上游默认从 `true` 翻成
  `false`；本包在 fetch 层恒发 `load_dom`（默认 `true`）与 `google_search`（默认
  `false`），使同一份参数在 0.5.x 各补丁版上行为一致。`googleSearch` 的实际默认值因此从
  `true` 变成 `false`，模型侧说明同步改写。
- **`SCRAPLING_INTERNAL_REQUESTS` 保持上游默认。** 0.5.3 起的私网拦截由上游再加一道，
  而本包的守卫已经按 `allowedHosts` 判过；把它设成 `0` 会让被放行的内网目标在浏览器
  路径上全部失败，所以不设，判定仍由 `py/guard.py` 独揽。
- **文档与产物同步 0.5.4。** README（双语）、`THIRD_PARTY_NOTICES`、两张 runtime-packs
  配图与 CLI/安装器测试夹具里的版本号一起改；`py/adapters.py` 里描述广告拦截的注释改写为
  0.5.4 的 `playwright_blocker.inject`（命中 `abort`、未命中 `fallback`，与守卫的
  `fallback` 叠加）。
- **安装提示与 README 的版本下限对齐现量。** `warnScraplingMissing` 与契约探针的安装命令
  从 `scrapling[rag]>=0.5` 改为 `>=0.5.4`（与 README、`adapters` 的运行时地板同一口径）；
  两份 README 的 shared 下限从 `^0.3.4` 改为 `^0.3.5`（catalog 现量）。
- **仓库锁文件按 rc.2 与 shared 0.3.5 重算。** `pnpm-lock.yaml` 的 `catalogs` 与
  `overrides` 仍停在 `0.3.4` / `0.2.3-alpha.4`，冻结安装会报
  `ERR_PNPM_LOCKFILE_CONFIG_MISMATCH`；已用 `pnpm install --lockfile-only` 重算，
  `--frozen-lockfile` 复验通过。

### Fixed

- **状态目录不一致不再写成「文件不存在」。** 旧实现把绝对路径交给上游，0.5.4 会以
  `ValueError` 拒掉；现在先在落点判定这一层点名目录分叉，错误码仍是 `STATE_FAILED`，
  文案能分清「目录没对齐」「目录不可用」「文件还没存过」。

### Tests

- Python 侧：状态存取的取消/备份/覆盖/自动建目录各挡都换成「替身按状态目录解析裸文件名」，
  并新增「目录与上游不一致时被拒」与「版本低于地板时 `SCRAPLING_UNSUPPORTED`」两条；
  `session.state_*` 的端到端段改为用带着本次 `SCRAPLING_STATE_DIR` 单独拉起的 sidecar。
- TypeScript 侧：契约探针的 `session.fetch.stealth` 发出键数由 9 改为 11（两枚默认键恒发），
  其余站点仍按下限判；`sidecarEnvOf` 增两条状态目录用例。

### Boundaries

- Scrapling 0.5.4 的真实浏览器路径只在 macOS arm64 本机跑过；Windows / Linux 仍由 CI 的
  Python 腿覆盖到导入与静态抓取，浏览器二进制不在 CI 里安装。
- 上游 0.5.4 的私网拦截（`SCRAPLING_INTERNAL_REQUESTS=0`）未启用，因此「上游拦不拦得住
  重定向后的私网目标」不在本包的验证面内；本包的守卫逐跳复核，不依赖它。

## 0.2.3

### alpha.4 宿主适配

本版跟随 dsh `0.2.3-alpha.4` 宿主线，并把纯出站工具登记为远端可调度。

### Added

- **门禁入口与三枚脚本。** `scripts/gates.mjs` 调 `gatesCli()`；`package.json` 增 `check:gates`（`node scripts/gates.mjs run --all`）、`check:close`（`run --close`，另跑 tests 与 lockfile）与 `check:report`（`run --report`，只报不阻塞）。`check` 链改成两段式：`check:pre`（`run --pre`，16 道只要源码的门）排在 `build` 之前；`check:post`（`run --post`，coverage 与 assembly-smoke）排在既有的 `gate:eol`、`check:py` 之后——覆盖率门读的是 `test` 写出的 `coverage/coverage-summary.json`，排在它之前会把「产物旧于源码」判成红。`check:gates`（`run --all`）保留为一次跑全 18 道门的入口。
- **检查器表。** `typecheckChecks` 为 `presetTsc` × 3（`tsconfig.json` / `tsconfig.client.json` / `tsconfig.build-scripts.json`）加 `presetMypy(PY_LAUNCHER, { exclude: ["_env/"] })`；`lintChecks` 为 `presetOxlint()` + `presetMarkdownlint(markdownlintConfigPath())` + `presetSvglint()` + `presetRuffCheck(PY_LAUNCHER)` + `presetToml(PY_LAUNCHER)`；`formatChecks` 为 `presetOxfmt()` + `presetRuffFormat(PY_LAUNCHER)`。`PY_LAUNCHER = "py-launcher.mjs"` 与 `py` / `check:py` 那几条共用同一份解释器解析规则，不另起一份。
- **`.gates/baseline.json` 入库，装配证据改为运行时生成。** 前者是 13 道门的棘轮基线（`lint` 不落条目，四道报告门只报不阻塞；本仓逐门为 0）。装配冒烟的证据（真实宿主启动、探针 HTTP 200 且 JSON `ok` 为真、子进程存活）现在由 `node scripts/gates.mjs record --live` 现场取证写进 `.gates/assembly.json`，该路径已进 `.gitignore`、不再入库——证据证明的是「这台机器上的这一次」，提交进来只会让别人继承一份与自己产物无关的读数。CI 不跑这一段：它跑的是 `check:ci`（`check` 去掉末尾 `check:post`），装配证据由本机 `record --live` 现取现写。
- **`devDependencies` 增 `markdownlint-cli2` 与 `svglint`**（走根 catalog）。
- **`unchecked` 白名单登记 10 条。** 除九仓通用的 `.gitattributes` / `.gitignore` / `.npmrc` / `LICENSE` / `pnpm-lock.yaml` 外，另加五份 Python 依赖清单（`py/requirements-dev.in`、`py/requirements-dev.txt`、`py/runtime-requirements.in`、`py/runtime-requirements.txt`、`py/documents-requirements.txt`）：它们是 `uv pip compile` 的输入主钉源或哈希钉版产物，pip 的 requirements 语法没有活跃第三方解析器可挂，因此只能锁字节、由生成器负责形状。
- **Python 门禁的墙钟上限与栈证据。** `py-launcher.mjs` 新增 `--timeout`（默认 1500s，`0` 关闭）：非交互跑法把 Python 放进独立进程组，超时先 SIGTERM、5s 后 SIGKILL，退出码 `124`；主进程退出后若组里仍有 sidecar / 浏览器，2s 后补 SIGKILL。`py/tests/test_bridge.py` 加 20 分钟 `faulthandler` 看门狗（`DSH_TEST_DEADLINE_SECONDS` 覆盖，`0` 或负值关闭），并加 `join_threads` deadline、四组并发线程 daemon 化、`Sidecar.close` 关 stdin 后 terminate/wait/kill 收尾、两处探针 `subprocess.run` 补 `timeout=60`、浏览器 launch 补 `timeout=30_000`。

### Changed

- **发布 workflow 与 CI 同口径。** `publish.yml` 的验证步从完整 `check` 改为 `check:ci` + `node scripts/gates.mjs run --only coverage`：干净检出没有 `.gates/assembly.json`，完整 `check` 会在 assembly-smoke 判「无证据」而挡住发布；覆盖率仍由 coverage 门在打包前把关。
- **Markdown 首次进 lint 面，存量 2 条清零。** `CHANGELOG.md` 里两条 MD036（用加粗当标题的「**TS 侧**」「**Python 侧**」）改成合法的强调句式，`markdownlint-cli2` 与 oxlint、svglint、ruff 并列在 `lint` 门里。
- **类型逃逸逐处写理由。** 61 处 `as unknown as` 在同一行注释里补 `type-escape: <理由>`；`type-escapes` 门四类各自计数、各自只降不升，缺理由即红。
- **静默吞异常的豁免显式化。** 45 处 catch 补 `gates-allow: <理由>`，集中在安装器与解释器探测这类「失败即降级成缺失」的路径；被免掉的命中仍进 `facts`，不再无声放过。
- **用例体内的自报跳过全部改到配置层，39 处清零。** 这是本轮改动面最广的一处：POSIX 权限位与符号链接语义那批搬到 `test/platform/posix/`（`gate-scripts-symlink` / `installer-posix` / `managed-runtime-posix` / `probe-not-executable` / `py-launcher-posix` / `python-choice-posix`），Windows 解释器布局那批搬到 `test/platform/win32/python-choice-win32.test.ts`。`vitest.config.ts` 用 `excludedTestFiles` 表达门控：`posixPermissionSuiteAvailable()`（来自 `test/platform/posix/env.ts`，win32、root 或 0644 居然可执行的挂载上都为假）决定 POSIX 目录收不收，平台对另一侧同理；三份产物（`host.js` / `client.js` / `bin/dsh-scrapling.mjs`）各自缺失时，对应的 `test/artifacts/<名>-artifact.test.ts` 整文件移出收集面。报告里的 `skipped` 因此恒为 0：不满足前置是「没跑」，不是「跑了并跳过」。
- **CI 的 Python 前置说明补齐。** `test/global-setup.ts` 的 `setup()` 在收集用例之前 fail-closed 判三件前置——仓内 venv 的解释器、`py/bridge.py`、以及该解释器真跑一次 patchright 拿到的 Chromium 可执行文件，缺任何一件就是零个用例、退出码 1。`ci.yml` 的步骤名与注释随之改为「备 sidecar 解释器与 bridge.py」，并写明浏览器那一件由「装 Chromium」两步负责。
- **Node.js 下限统一为 `>=24.22.3`。** `engines.node` 从 `^24.22.3 || >=26.13.1` 改为 `>=24.22.3`，两份 README 与生成物口径同步；宿主自身仍按自己的 `engines.node` 决定能否启动。
- **`environment: 'independent'` 覆盖 A 组 9 枚纯出站工具。** `fetch` / `extract` / `locate` / `links` / `render` / `capture_xhr` / `answer` / `session_fetch` / `session_network` 不再被远端绑定会话的 `ENVIRONMENT_UNSUPPORTED` 挡下；依赖本机 sidecar、浏览器上下文、下载目录与文档文件的 B 组仍保持省略（只在本机执行）。
- **MCP 客户端钉版抬到 `0.2.3-alpha.4`。** 默认 pin 与放行名单同步，`0.2.3-alpha.3` 仅作为旧 profile 的豁免项保留；两份 README 与第三方声明同步。
- `engines.dsh`、`@deepseek-ai/dsh-*` peer 与 devDependencies 统一到 `0.2.3-alpha.4`；cordis / schemastery 到 `4.2.0-alpha.3` / `3.20.0-alpha.3`。`host.js` / `client.js` / `bin/dsh-scrapling.mjs` 重建。
- **Python 测试默认输出改为点号。** 每 25 条一个点，失败仍完整打印；`DSH_TEST_VERBOSE=1` 恢复逐条 PASS。全量输出从约 65 KB 降到约 46 KB，降低 stdout 管道背压的风险。

### Fixed

- **搜索后端统一分页、失败与信任边界。** `search.discover` 的 `offset` 固定为条目偏移：Brave / Serper / SearXNG / DuckDuckGo 按固定页大小换算页号并在页内跳过，Tavily 超出 20 条窗口时回空窗口加 `truncated` / `note`，不再用第 1 页冒充第 N 页；DDG 第二页起先取 `vqd` 再提交表单。所有后端共用 `adapters.static_request`，复用逐跳重定向、跨源凭据剥离与 DNS 钉扎，不再各自直连 `Fetcher`。HTTP 401/403 按后端给出可执行的排查方向，429 读取 `Retry-After`；200 回包里的错误对象、非数组结果与坏形状不再被吞成空结果；结果 URL 只接受无凭据的 http(s)，相对日期不再冒充 ISO-8601。Tavily 改用 `Authorization: Bearer`，请求体不再携带 `api_key`。`search.discover` 也纳入整帧预算（`hits` 可截断）。新增搜索调用相对宿主预算提前 5s 的协议超时，宿主 `tool-web.searchTimeoutMs` 与本插件 `fetchTimeoutMs` 在部署里对齐到 120s。Python 全量 2173 passed，13 个源文件覆盖率 100%；TS 全量 1553 passed，`search-provider.ts` 四项覆盖率 100%。
- **MCP server 自述版本对齐 `0.2.3`；错误文本改按 `{ code, message }` 结构格式化。** 不再用 `instanceof HarnessError` 判是否带码——测试图或打包副本里的跨模块类身份会让它静默退回 `String(error)`，把 `SEARCH_TIMEOUT` 这类机器可读码丢掉。
- **浏览器 render / capture / 会话抓取的 `extraHeaders` 也按 CDP 逐跳收放。** 三条路径此前仍走上游 `set_extra_http_headers` 的页面级语义，A→B 跨源 302 时会把 `X-Secret` / `Authorization` 带到 B；现在与下载路径共用同一套 `Fetch.requestPaused` handler，按请求 origin 收放自定义头，并在 handler 内重做 `guard.url_allowed`。会话页复用时会更新同一份拦截状态（含「本次不带自定义头」的清理），无 CDP 或 `page_setup` 失败则关页并失败关闭。真实浏览器探针覆盖 render、session 与「同页第二次不带头」三种路径。
- **PDF 阅读与下载的边界收紧。** 重定向改为逐跳 `guard.url_allowed` 复核（拒绝私网/`file://`/`ftp://`，兼容 `ALLOWED_HOSTS`），每一跳用 `CURLOPT_RESOLVE` 钉住 guard 刚判过的地址，跨源时丢弃自定义 headers 与 cookies；`headers` 统一走白名单（拒绝 Host / Content-Length / Transfer-Encoding / CRLF 等），URL 错误与成功结果均脱敏。浏览器下载路径改由 CDP `Fetch` 逐跳收放自定义头，并在同一 handler 内重做 SSRF 判定（`Fetch.continueRequest` 会绕过 Playwright 路由）；没有 CDP 时拒绝自定义头而不是静默降级，Scrapling 吞掉 `page_setup` 异常时也会先关页再拒绝落盘。pypdf 解析移入独立进程，`requestTimeoutSeconds` 同时约束下载与解析，超时或取消直接 kill；`scrapling_read_document` 的 `timeoutSeconds` 在工具边界夹到部署值，模型只能下调。页数超限改为读前 N 页并置 `truncated`，空用户密码自动解密，输出预算按 UTF-8 字节计，`MemoryError` / `LimitReachedError` 分别映射为 `RESOURCE_EXHAUSTED` / `PDF_TOO_LARGE`。
- **取消落在「检查通过之后、资源交付之前」的窗口时，不再泄漏资源或留下未确认产物。** `CancellationToken` 增加 `on_cancel` 清理回调；`crawl.run` 在占位、构造、启动线程与返回前逐段收尾并异步叫停，`session.open` 覆盖注册临界区与关闭墓碑，`document` 不再把 `RequestCancelled` 改写成 `FETCH_FAILED`；`media.download` 的流式/浏览器路径在提交前后检查并删除已提交目标，`session.state_save` 改为临时文件加原子替换，取消时恢复旧状态或删除新文件、清理 `.part` / `.bak`。新增对应回归；`select` 与 `screenshot` 补收尾检查点。
- **关机预算跟着宿主 grace 走。** `dispose` 的 `shutdown` 帧现在带 `params.graceMs`；bridge 按 `drain 35% / 关爬虫 20% / 关会话 45%` 切分并留 10% 退出余量，默认 5s 下三段分别约 1.58s / 0.90s / 2.03s。此前 `SHUTDOWN_CLOSE_TIMEOUT=10` 大于宿主默认 5s，drain 又独占 5s，默认配置下关会话拿不到预算，最后被宿主强杀。
- **`_shutdown_all` 成为唯一收尾入口且幂等。** `read_loop` 的 EOF、`shutdown` 帧与 `main` 的 `finally` 走同一条路；`read1` 的 `OSError`、`emit` 的 `BrokenPipe`、`Thread.start` 的 `RuntimeError` 不再跳过关爬虫 / 关会话。
- **超长残帧后丢弃到下一个换行，避免坏行尾巴被当成新帧。** 宿主 `FrameSplitter` 与 Python 读循环同解；完整超长行仍只丢那一行。帧长判据改为不含分帧换行，与宿主 `line.length` 同边；纯空白的长行不再因为 `strip()` 为空而绕过上限。
- **`cancel` 应答回报真实是否命中**：未知或已完成的 id 回 `cancelled: false`，不再一律报 `true`。
- **三条抽取路径补上 `[hidden]` / `input[type=hidden]` 过滤。** Scrapling 0.5 / 0.5.1 的 `_HIDDEN_XPATH` 不覆盖这两个标准隐藏面；markdown 路径不再绕过本仓的 `_sanitized_page`，html/text 同步生效。class 对应的 CSS 隐藏需要解析样式表，不在本轮范围。
- **markdown 返回 `None` 时不再写成字符串 `"None"`。** `to_payload` 显式报 `EXTRACTION_FAILED`；回归覆盖 `None`、CSS 选择器收窄与 hidden 根节点/祖先。
- **`maxContentChars` 改为整帧合同。** `select` / `locate` / `links` 的预算现在由 `bridge.handle()` 在最终响应帧上执行，`id` / `ok` / `result` 外壳与标点一起计量；先缩最长字符串，再按 `rawNextCandidates → nextCandidates → links → matches → rows` 从尾部删项并置 `truncated`，仍放不下回 `RESULT_TOO_LARGE`。修掉了旧的「按正文长度估算、属性与 HTML 不计预算、截断标志与实际不符」三类问题。
- **字段选择器默认相对当前记录。** 以 `/` 或 `//` 开头的文档级 XPath 必须显式写 `selectorType: "xpath-document"`；`.//` / `./` 走相对 XPath。`all: true` 的列表用 `null` 占位保持下标对齐，`all: false` 取首个命中节点而不是首个非空值。
- **`links` 候选拆成过滤版与原始版。** `nextCandidates` 与主链接列表同规则过滤；`rawNextCandidates` 带 `unfiltered: true` / `autoFollowable: false`，并新增 `nextCandidatesTruncated` / `rawNextCandidatesTruncated`。删掉了候选扫描的硬编码 20 条上限。
- **错误码与上界。** 选择器/正则语法错误归 `BAD_ARGS`，抓取/存储故障继续 `FETCH_FAILED`；`limit` 上限 10000，`maxContentChars` 收在 128–8 MiB；`_resolve_url` 只吞 URL 解析错误，`page` 没有 `urljoin` 时回退标准库。
- **超协议成功帧不再静默截断。** 不在整帧预算内的成功响应一旦越过 8 MiB 协议上限，`_fit_frame` 直接回 `FRAME_TOO_LARGE`；只有事件帧允许收缩 `text` 并附截断说明，避免把被砍过的内容伪装成完整结果。
- **`links` 候选与主列表按同一规范化 URL 对齐。** 过滤版候选先走 `canonicalize_url` + `safe_url_string` 再比主列表成员，并输出规范化 URL；查询参数顺序不同不再把合法候选误过滤。坏 URL 只留在原始候选并标 `autoFollowable: false`；候选识别补齐 `aria-label`、`area[alt]`、`class` 与中文分页词。
- **`limit` 的边界写进文档。** 它只封顶返回条数，Scrapling 在切片前仍会物化选择器命中；超大 HTML 应先收窄选择器或拆分，`maxContentChars` 不承担解析内存上限。
- **属性与 HTML 的序列化。** 指定 `attribute` 时缺失属性省略 `value`，`includeHtml` 不再被 `attribute` 短路，`resolveUrls` 同时作用于 `attributes` 里的 URL 属性。
- **Python 运行时统一到 3.14.10 + Scrapling 0.5.2。** `runtime-manifest.json` 的 macOS arm64 资产、SHA256 与体积同步；托管 venv 与工作区 `_env/.venv` 均已重建并核验。

- **URL 脱敏覆盖畸形 URL、片段与 crawl/错误文本的旁路。** `py/redact.py` 改为结构化兜底：解析失败时只处理 authority 边界，再按 `?`/`#` 与 `&`/`;` 逐段判名；查询/片段参数名支持百分号编码与 `+` 归一，嵌套 `scheme://user:pass@`、协议相对 `//user:pass@`、无 scheme 代理查询、相对路径查询、opaque `mailto:` 代理、C0 控制字符、裸代理与 `;jsessionid=` 路径矩阵参数一并覆盖，并补齐 PHP/Java 会话与 CSRF 参数名。`lib/url-policy.ts` 同步片段 head、编码判名、opaque URI 与路径矩阵策略；`lib/crawl-output.ts` 的 `pageToText` / `rowToText`、`py/crawl.py` 的 page/event/status/feed 行、`py/bridge.py` 与 `py/media.py` 的错误文本都改走同一套脱敏。新增回归后 Python 2119 passed、13 个文件覆盖率 100%，TS 全量用例通过。
- **Python 测试不再无界等待。** 线程 join、sidecar 关闭、解释器 / CA 探针与浏览器启动都有上限；整轮由 20 分钟看门狗兜底，任何未知阻塞都会打印全部线程栈后退出，而不是把挂起留给人。

#### Tests

- 新增「纯出站工具登记为 independent、读本机路径的六枚仍按本地环境裁决」用例，双向覆盖 15 枚工具名；MCP 契约测试同步 alpha.4 与 alpha.3 豁免线。全量 vitest 通过。
- **三平台 CI 的测试环境差异收口。** 测试期只把 `*.test` 固定解析到公网地址，避免开发机与 runner 的 DNS 通配差异改变 `guard` 判定；crawl 淘汰用例显式把 `last_read` 设到空闲阈值之前，不再依赖 CI 新机的 `monotonic()` 已超过 300 秒；SearXNG 异常翻译夹具改用 `.test` 端点，不再被 URL policy 提前拦下。
- **Windows 上的 Python 检查器补两项适配。** `shared 0.3.4` 的 Python 预设以 `[^:]+` 取诊断路径，盘符 `C:` 会让违规样本「退出非零但没有可识别诊断」；`presetToml` 的 `-c` 多行脚本在 cmd 默认 shell 下会被拆坏，表现为空扫描假绿。`scripts/gates.mjs` 对四枚 Python 检查器显式关 shell 并把路径段放宽为贪婪匹配，其余声明仍取自 shared。`py/document.py` 的 `resource` 改按模块名动态导入——Windows 的 typeshed 没有 `RLIMIT_*`，静态 import 会让 mypy 在探针修好之后继续判错。Windows 的 `document.read` 同时改走本模块 `--pdf-worker` 子进程：sidecar 工作线程里 `multiprocessing.spawn` 会重新 import `bridge.py` 并在导入阶段挂住，独立解释器入口保留硬超时与内存上限，POSIX 仍走原来的队列路径。

本轮接入统一的仓库门禁体系。新增 `scripts/gates.mjs` 作为仓内唯一入口，类型检查、lint、格式、依赖环、密钥、静默跳过、静默吞异常、覆盖率、运行期 DDL、相对引用越界、I/O 容错、类型逃逸与装配冒烟统一交给 `@jayyuen66/dsh-plugin-shared/tool/gates` 的引擎，本仓只声明检查器表、豁免面与白名单。本仓是九仓里唯一同时挂着 Python 面检查器的：`presetMypy` 进类型检查、`presetRuffCheck` 与 `presetToml` 进 lint、`presetRuffFormat` 进格式门，四者与 JS 侧共用同一个解释器来源 `py-launcher.mjs`。

- Python 侧补齐字段选择器、整帧预算、候选截断、错误分支与边界用例；`coverage:floor` 的 `--fail-under=100` 在 13 个文件上全绿。
- TypeScript 侧补齐 `links` 原始候选、渲染与兼容读法；`lib/output.ts` / `lib/tools.ts` 四项覆盖率均为 100%。

### Boundaries

- 搜索六条后端（Tavily / Bing / Brave / Serper / DuckDuckGo / SearXNG）的分页、失败与凭据边界由本地夹具覆盖；Brave、Serper、SearXNG 与 DuckDuckGo 的真实端点与真实 key 未做在线冒烟，Tavily 的 `Authorization: Bearer` 对旧代理的兼容性也未验证。
- browser profile 的 `searchProvider` 只做了 `dsh --profile browser --dump-config` 合并验证；尚未启动宿主做运行态 `web_search` 回环。

### Docs

- **README 精简。** 删除与设置卡重复的字段清单、内部装配细节与重复的 shared 下限段落；目录（TOC）退役，章节按「它做什么 → 安装 → 验证 → 不提供什么 → 用法/边界 → 设置 → 数据与隐私 → 已知边界 → 开发」收敛。
- **去重与版本修正。** `scrapling_answer` 在工具段重复出现两次，删去一份；dsh 徽标从 `^0.2.3-alpha.3` 改为 `^0.2.3-alpha.4`；shared 下限升为独立小节并写明 `^0.3.4`。

## 0.2.2

shared 经 catalog 抬到 `^0.3.3`（两份 README 与第三方声明同步）；开发工具链 catalog 与 CI 同步到当期现量（oxfmt 0.81.0 / oxlint 1.96.0 / vite 8.4.1，pnpm 12.25.1）。

### Changed

- **Python 依赖按哈希重新锁定**：`redis` 8.2.0、`httpx2` / `httpcore2` 2.17.0、`apify-fingerprint-datapoints` 0.17.0、`coverage` 7.18.0，运行时依赖 `fs-native-extensions` 抬到 1.6.0；两份 requirements 的哈希表随版本一起重算。
- **包级 lint 豁免清零**：`oxlint.config.ts` 的 `OFF_REASONS` 空表化，`typescript/dot-notation` 用 `allowIndexSignaturePropertyAccess` 打开（索引签名上的方括号访问是 TS4111 的要求），其余五条改成命中处的行内 `oxlint-disable-next-line` 并写明理由，规则在其余位置仍生效。

### Fixed

- **指引 skill 的注册面不再多包一层 catch**：shared 0.3.3 起 `registerSkill` 自己接住「取服务」那一步的抛错（它的 `ctx.get` 在 try 里），函数契约就是「任何失败形态都回 false」。本仓原先在 `registerGuidanceSkill` 外面又包了一层 `try/catch`，那层从此不可达——留着只会让覆盖率把「有分支保护」记在本仓，而真正保护它的是 shared。现在直接转发。宿主装配期 `ctx.get` 打在正在卸载的 fiber 上仍会抛，接住它的是 shared。
- **MCP server 自述版本对齐 0.2.2**：`MCP_SERVER_VERSION` 与 `package.json` 的 version 同源门禁（`test/publish-manifest.test.ts`）之前停在 0.2.1。

### Tests

- `test/instance-lock.test.ts` 的单实例锁用例按 shared 0.3.3 的 `claimInstance` 契约拆成两条：`provide` 抛错但锁名随后读得到（被另一份抢走）→ 让路；`provide` 抛错且锁名读不到 → 原样上抛，异常实例保持同一性。`test/skill.test.ts` 的注释同步到「接住抛错的是 shared」。新增 `py/tests/test_coverage_extra.py` 补齐随包源码的未覆盖行。
- **Python 覆盖率地板抬到 100%**：`coverage-floor.mjs` 从「整包平均 74」改为两级判据——`coverage json` 的原始总数（`TOTAL_FLOOR`）与每份随包 Python 源文件（`PER_FILE_FLOOR`）都必须 100%；`package.json` 的 `--fail-under=100` 只作显示档门面，与 `TOTAL_DISPLAY_FLOOR` 不一致时先判红。

## 0.2.1

### Changed

- **Python 依赖改为哈希锁定安装**：新增 `py/requirements-dev.in` 作为开发工具主钉源，`py/requirements-dev.txt` 改由 `uv pip compile --generate-hashes --universal` 生成完整传递闭包与全平台 wheel 哈希；发布工作流的 sidecar 与检查工具安装都改用 `--require-hashes`，不再用未锁定范围的 `pip install "scrapling[rag]>=0.5,<0.6"`。
- **Scrapling 抬到 0.5.2 并重生成运行时闭包**：新增 `py/runtime-requirements.in` 作为托管 venv 的主钉源，`py/runtime-requirements.txt` 改由 `uv pip compile --generate-hashes --python-version 3.14 --upgrade` 生成（49 个包）。这次抬版连带 `lxml 6.2.1`、`curl_cffi 0.17.0`、`patchright 1.64.4`、`playwright 1.65.2`、`msgspec 0.23.0`、`markdownify 1.2.4`、`apify-fingerprint-datapoints 0.16.0` 与 `w3lib 2.6.0`（后者以 `frostwork` 替代 `six`）；干净 venv 的 `--require-hashes` 安装、`uv pip check` 与关键导入都已复验。
- **`browserExecutablePath` 改走 `SCRAPLING_EXECUTABLE_PATH`**：Scrapling 0.5.2 删除了构造参数 `executable_path`，只从环境变量读浏览器二进制。Host 在拉起 sidecar 时把部署值解析成绝对路径写进该变量，空串不写以免覆盖宿主已有值；Python 侧按安装的上游版本决定是否再转成旧的构造参数，0.5.0/0.5.1 因此继续可用，0.5.2 不再收到必然被丢弃的键。能力探测也改为用同一路径启动，只装了自定义 Chromium 的机器不再把浏览器能力误报为 false。
- **文档与配图同步**：中英 README、DETAIL 与架构 / 部署边界 / 工具选型 SVG 更新，部署边界图新增随包发布版本；README、DETAIL、THIRD_PARTY_NOTICES 的 Scrapling 与相关 wheel 版本同步到 0.5.2 闭包。
- `MCP_SERVER_VERSION` 对齐包版本 `0.2.1`，`publish-manifest` 的版本同值判据恢复。

- 客户端的样式注入迁到 `meta.stylesheets`；能力包安装的运行时作业补不确定态 `ProgressBar`。

### Fixed

- **PDF 依赖缺失的回执报了一个过期的版本号**：`py/document.py` 里写死的 `pypdf 7.1.1` 与能力包实际钉的 7.2.0 不一致。回执改为只点名包与安装命令，不再维护第二份会漂移的版本常量。
- **official-mcp 也拿到部署浏览器路径**：动态注册的官方 server 与 `setup --mode official-mcp` 生成的条目都会写 `env.SCRAPLING_EXECUTABLE_PATH`；空配置不写，相对路径在生成时按 `OFFICIAL_MCP_EXECUTABLE_PATH` 拒绝，避免宿主按自己的 cwd 解析到另一份文件。
- **新增部署开关 `browserRemoteReuseLogin`**：默认 `false` 仍为每个 remote 会话新建隔离 context；开启后 `RemoteSession(new_context=False)` 复用远端浏览器已有的默认 context（登录态、cookie、已开标签页）。这是部署级强能力，只从 profile 来，模型入参到不了；非布尔值直接 `BAD_ARGS`。
- **契约探针与门禁随 0.5.2 调整**：`py/tests/contract_probe.py` 不再把浏览器路径放进 `deployment`，改为设置 `SCRAPLING_EXECUTABLE_PATH`；`test/contract-scrapling.test.ts` 的 `browser.render` 键数下限由 19 调到 18，并按上游是否仍声明 `executable_path` 分别断言“旧版必须发、0.5.2 必须不发”。

### Boundaries

- 本轮在 0.5.1 与 0.5.2 两套解释器环境各跑了一次 `py/tests/test_bridge.py`：均为 1241 passed / 0 failed（浏览器档）。契约探针在 0.5.1 上报 `executableArgSupported=true`、0.5.2 上报 `false`，两边 `violations` 都是空集。
- 新闭包在 `/tmp` 的干净 venv 用 `--require-hashes` 安装通过，`uv pip check` 报 49 个包全部兼容，`markdownify / mcp / patchright / playwright / redis / scrapling` 均可导入。
- 真宿主回路没有在本轮重跑；`~/.dsh/profiles/web` 上的工具调用与设置卡验收仍是 0.2.0 的记录。

## 0.2.0

### Added

- **问答前的模型目录预校验**：`ctx.llm` 提供 `listModels` / `isModelInCatalog`（alpha.3）时，先用目录核 `answerProvider/answerModel`；目录非空且明确不含该模型时报 `ANSWER_MODEL_UNKNOWN` 并点名 `provider/model`，不再打一次注定失败的请求。目录为空、取不到或探测抛错都照常发请求（宿主原文：目录成员资格是参考性的，不控制路由）；结论按路由缓存，同一进程不重复查目录。
- **官方 MCP 条目的 `startupTimeoutMs: 60000`**：动态注册与 `setup` 生成的手工条目共用 `OFFICIAL_MCP_STARTUP_TIMEOUT_MS`。官方 server 是托管 venv 起的 Python 子进程，冷启要 import scrapling 的依赖链，宿主默认的 30s 在慢机器上会先到期。

### Changed

- **构建编排全部迁到 shared 的四个切面，本仓不再自带 `build-helpers.ts`。** `build-host.ts` / `build-client.ts` / `build-cli.ts`（330 行）连同 559 行的 helper 换成三份薄脚本 `build-host.mjs` / `build-client.mjs` / `build-cli.mjs`：入口、产物名、生成头、外置清单由本仓声明；输出校验、`moduleIds` 结构检查、依赖段外部化与原子写盘全部由 `@jayyuen66/dsh-plugin-shared/lib/build-{host,client,artifacts}` 承担。`tsconfig.build-scripts.json` 给三份 `.mjs` 开 `checkJs`，`build-*.d.mts` 供测试带类型导入。
- **`host.js` 不再内联 shared。** 旧脚本用 `externalNames.delete("@jayyuen66/dsh-plugin-shared")` 把 shared 整包打进产物，理由是「shared 把宿主包声明成 dependencies，hoisted profile 会物化第二份并分裂 `TOOL_RUNTIME_SCHEDULER` 的 Symbol 身份」。该理由自 shared 0.1.3 起已不成立（`dependencies` 只剩无状态的 `@deepseek-ai/dsh-fs-patch`），八仓 external shared 后已在宿主 0.2.3-alpha.3 实测跑通。现在 shared 按依赖段外部化，`./tool` 由 `toolImportTransform` 拆成 `internal/tool/<module>` 的具名外部导入（`dist/tool-map.json` 是改名表）：同一进程只保留一份 shared 模块实例。产物里不再出现 `isRecord` 一类 shared 实现正文。
- **`minify` 改为对象档 `{ compress: true, mangle: { reserved: ["request", "_request"] } }`**（需 shared 0.3.1 起新增的 `MinifyOption` / `MangleTuning`）。宿主 Typert 网关在没有 strict 定义时按 `Function.prototype.toString` 读 Remote 方法的参数名当 wire 名，所以 `installPack` 的 `request` 必须留在原名上；`mangle.reserved` 只挡「不许改名」，其余标识符照压。实测宿主产物 compress-only 250,106 → 206,441 B（raw）、70,593 → 63,028 B（gzip），与完全不保留名单的 206,188 / 63,712 只差 253 字节。`test/build-signature.test.ts` 继续按字面钉四个方法的 wire 名——reserved 漏补一个名字时它会先红。
- **三张产物都不再入库。** `host.js` / `client.js` / `bin/dsh-scrapling.mjs` 全部由 `npm run build`（`prepack` 同一条链）生成；`.gitignore` 补 `/bin/` 与 `/.tmp/`，`bin/dsh-scrapling.mjs` 从索引移除（磁盘文件保留，`chmod 0755` 由构建脚本补）。`test/artifact-freshness.test.ts` 改成条件判据：磁盘上存在就必须与内存构建逐字节一致，不存在则显式 skip —— 干净检出里「没有产物」是正常态，「有但陈旧」才是缺陷。
- **`bin` 产物的宿主包内联判据从文本扫描改成结构化断言。** 旧 helper 的 `assertNoHostPackageInlined` 在产物文本里找痕迹；新脚本按 `buildHostEntries` 交回的 `inlinedModules`（rolldown 的 `moduleIds`）逐个判 `node_modules/@deepseek-ai/`，命中即构建失败，与压缩档位无关。
- **`MCP_SERVER_VERSION` 与包版本对齐 `0.2.0`**（此前停在 `0.1.18`，`publish-manifest` 的版本同值判据因此红）。
- **宿主基线抬到 `dsh 0.2.3-alpha.3`**（Node 地板不变 `^24.22.3 || >=26.13.1`）：devDependencies 全族对齐 alpha.3，`engines.dsh` 与 dsh 家族 peer 同窗口收到 `^0.2.3-alpha.3`；MCP 客户端默认钉版（`MCP_DEFAULT_CLIENT_PIN`）与 doctor 的放行名单对齐 alpha.3，`bin/dsh-scrapling.mjs` 随新常量重建。
- **工具扩展接口随宿主迁移到根注册表**：`@deepseek-ai/dsh-tool-executor-native` 改名 `@deepseek-ai/dsh-tool-registry-native`（devDependencies 同步，shared 侧的类型来源 `dsh-tool-executor-ptc/types` 同步改名 `dsh-tool-registry-ptc/types`）；常驻指引段改挂在每条工具定义的 `guidance` 上（`section` / `order` / 文本三样），`inject` 随之去掉 `systemPrompt` —— 详见 Fixed 第一条。
- **shared 经 catalog 抬到 `^0.3.1`**：运行期入口收敛为 `./tool` / `./client`，本仓导入全部迁移。客户端产物只按 `dsh.client.external` 的精确子路径外置 shared 的 `/client` 行，其余 shared 子路径内联（客户端不取 `/tool`，因此不经 `toolImportTransform`；host 侧的内联取消见本版 Changed 第二条）。本地 `escapeRegExp` 副本删除，改用 shared 的实现；`isRecord` / `fieldOf` / `asText` 等统一从 `./tool` 取，Remote 读取器接入 `parseOrThrow` / `remoteMounterOf`。devDependencies 补 `@deepseek-ai/dsh-fs-patch`（只给 shared 类型面用；宿主以普通依赖携带它，本包不设 peer）。
- **ctx.web 的两个 provider 补齐宿主新面**：fetch provider 实现 `ready()`（与 available 同解；宿主拿它给内置 web_fetch 装可见门），两个 provider 声明 `title` / `description` 供 provider 列表展示。
- **两个 web provider 改为始终注册**：sidecar 未就绪（或 auto 发现路径全无）时也注册，只是 available() 为假——宿主的 provider 列表按注册面展示、歧义判定只数可用的 provider，注册一条不可用的不改变内置 web_fetch / web_search 的选择结果，却让列表里看得见 scrapling。
- 宿主客户端运行时升到 React 19（本仓客户端只用 `createElement` 与既有 hooks，无需代码改动；真宿主里的控制台复验属于发布前的实机回路）。
- **文档改版：配置说明收归设置卡，README 与详情文档瘦身并配图。** 每枚设置卡旋钮的说明本来就长在卡上（`src/settings-fields.ts` 的双语 hint，语言跟随宿主），README 不再维护第二份会过期的旋钮表——「Settings」节只留生效时机（热改 vs 要重启）与部署级旋钮表。Proxies / Security / Data-and-privacy / Known boundaries 压缩到要点，FAQ 删除（答案本就分散在对应章节），MCP 章节减半但保留全部语义句。`docs/DETAIL.md` / `docs/DETAIL.zh.md` 重写为概览形态，嵌入四张手绘 SVG（架构图与工具选型流程，各出中英两份，`docs/images/` 下随包发布；宿主详情页对文档旁的相对图片按扩展名取件，SVG 在支持列）并自适应明暗主题。`test/readme-parity.test.ts` 的判据随之换轴：删掉「卡片表恰是 volatile 面」与「每枚旋钮在两份 README 可发现」，改为「每枚 volatile 键在卡片字段表里有非空双语 hint」（卡片完整性归门禁）加「每枚部署级键在两份 README 可发现」（README 只对卡上没有的键负责）；新增「DETAIL 引用的每张图存在、是宿主支持的格式、且不逃出 docs/」判据。README 双语各从约 79KB / 74KB 降到 41KB / 36KB。
- 文档与注释纠偏：宿主超时判据现读 `exec.definition?.timeoutMs`（alpha.3），`mcpManager` 的覆盖范围改为「web-app 与 sdk-app 两个组合包」，`test/loader-composition.test.ts` 里的错误码名从 `TOOL_EXECUTOR_UNAVAILABLE` 改为 `TOOL_REGISTRY_UNAVAILABLE`。
- 去掉 `@deepseek-ai/dsh-fs-patch` 的 peer 声明（源码、`host.js`、`client.js` 与 `bin` 都不引用它；shared 自己以普通依赖带着它，devDependencies 保留给类型面，单仓安装与 CI 形状不变）。

### Fixed

- **PTC 档里常驻指引整段消失**：`tool-registry-ptc` 的根只把 `run_code` 交给 `ctx.tools.get()`（`getAll()` 也只列它），旧实现按 `ctx.tools.get(名字, scope)` 判「这个 scope 看得见哪些工具」，于是在 `web-app/presets/ptc.patch.yml` 那一档里摘要恒为空。常驻段迁到每条工具定义的 `guidance`，可见性改由宿主 `ToolsService.guidanceText` 读注册层判定 —— 原生声明、PTC 程序绑定、`restrict()` 与更近同名定义四种情况一并覆盖。
- **`mcp` / `official-mcp` 两档的常驻段补回**：这两档工具由 MCP 装进宿主，本地没有定义可挂 `guidance`，摘要改由插件直接注册同一段（`ctx.get("systemPrompt")` 取不到就不说）；两处不会同时注册同一段名。
- **`build:cli` 仍指向已删除的 `build-cli.ts`**：三份脚本改名后这一行没跟着改，`npm run build:cli` 会以 `MODULE_NOT_FOUND` 失败。门禁只跑 `build` 与 `build:client`，不校验脚本名指向的文件是否存在，所以构建、测试与打包全绿也发现不了。
- **五份门禁脚本的 `argv[1]` 守卫在整仓 lint 下判红**：`const [, argvPath] = process.argv` 被推成 `string`，`argvPath === undefined` 于是成了「无重叠比较」，而单文件扫描又不报——判据跟着扫描范围漂移。改用 `process.argv.at(1)`（类型是 `string | undefined`）后语义不变、判定消失。`test/install-probe.mjs` 的 `promisify(execFile)` 属于另一类：规则在无 program 的 `.mjs` 上选错了重载，改由 shared 的 `UNTYPED_SCRIPT_OVERRIDES` 豁免（见 shared 0.3.1），同文件在 tsc 下 0 错。
- **文档与注释按新构建面对齐**：`README.md` / `README.zh-CN.md` 的 Node 前提不再声称构建入口是 `.ts` 且依赖类型剥离，开发章节补上「编排在 shared 四个切面、三份产物都不入库」；`THIRD_PARTY_NOTICES.md`、`cli-main.ts`、`oxfmt.config.ts` 里的 `build-*.ts` 引用改 `.mjs`；`oxlint.config.ts` 里「构建脚本已转成 `.ts`、`.mjs` 豁免对它们不成立」那段说明改回现状（`.mjs` 两个 scope 都命中）。
- **覆盖率门禁挡在两条运行期到不了的分支与一份纯类型模块上**：`registerRemoteGuidance` 的 `typeof guidance.text !== "string"` 与 `guidance.section ?? "scrapling-usage"` 两处——前者是 `ToolGuidance` 类型面（`string | 函数`）留的宽度、`usageGuidanceOf` 只产字符串态，后者恒有 `section`；两处按仓内既有先例标 `/* v8 ignore next -- 理由 */`。另外三条防御早退（缺 `getSectionOrder`、缺 `section`、`getSectionOrder` 返回非数字）补了装配级用例：走 official-mcp 档且开关关着，不碰任何子进程，判据落在「section 有没有被调用」。`lib/config-reader.ts` 只有一条 `export type Reader`、运行期零语句，从覆盖率分母排除（`coverage.exclude` 逐字抄 shared 基线八条 + 这一条，传 exclude 会整体替换基线）。修完四项 100%，`npm run check` 整链绿。

### Security

- **新增 `SECURITY.md`**：私密漏洞上报入口、受支持版本口径、范围内/外清单与 MCP 端点的加固说明——回应 Scorecard 的 SecurityPolicy 一项。
- **Scorecard 的 OSV 扫描点名了 9 个漏洞公告，本轮修掉 2 个**：`opentelemetry-api` 1.45.1 → 1.45.2（GHSA-mf5v-w3w3-f6cg，traceparent 解析二次方复杂度 DoS）与 `soupsieve` 3.0.4 → 4.1.3（GHSA-mmhr-3c5m-f64f，后代选择器多项式 DoS）——两枚都是纯 Python 单 wheel，哈希取自 PyPI；dev venv 本就松解析到 soupsieve 4.1.3 并跑通全套契约测试，出货组合经 runtime-closure job 的 `--require-hashes` 安装验证。剩余 7 条公告全部指向 `hono` 4.13.14（`@modelcontextprotocol/sdk` 1.32.2 的传递依赖，修复版 4.13.16+ 在 SDK 自己声明的 `^4.11.4` 范围内）——抬它需要动根真源的 overrides 表，归用户决定。
- **CI 里三行 `pip install --upgrade pip` 删除**：venv 自带的 pip 足以执行 `--require-hashes` 安装，升级 pip 本身是一次无钉版的第三方拉取（Scorecard 的 PinnedDependencies 以 pipCommand/npmCommand not pinned by hash 点名）。Dependabot PR 的依赖审查改为跳过（其受限 token 对审查 API 一律 403，实测 run 46184481727）。
- **全量依赖审计后的两枚补漏**：`certifi` 2026.10.23 → 2026.11.20（CA 根证书库刷新；sidecar 的 TLS 信任来自 certifi，是运行时钉版里唯一与 scrapling API 无耦合、可独立抬升的一枚），`pypdf` 7.1.1 → 7.2.0（documents 能力包与 dev 钉版、`runtime-manifest.json` 的 requirements 文件哈希、双语 README 与 THIRD_PARTY_NOTICES 同步）。其余 22 枚落后的运行时 wheel 属刻意的 scrapling 0.5.1 验证组合冻结——其中 patchright/playwright 必须成对动、pyee 14→16 是 playwright 的传递依赖大版本，整体抬升需重新生成哈希并按契约探针重验，归发布级决定。
- **五处 workflow `uses:` 钉版抬到最新**：`github/codeql-action` v4.39.3 → v4.39.5（init / analyze / upload-sarif 三行），`ossf/scorecard-action` v2.5.0 → v2.6.0，`actions/dependency-review-action` v5.0.0 → v5.0.1（SHA 经 `git ls-remote` 的 annotated 解引用逐个取得，轻量 tag 取其引用对象）。根上 `upgrade-actions --check` 对本仓清零。Code Scanning 里五条 PinnedDependencies 告警的行号与 HEAD 的实际内容不符（那几行已是 SHA 钉版或 `run:` 块），属陈旧扫描结果，下次 Scorecard 运行会自行清除。

- **依赖升级（逐枚核对过上游最新）**：`fs-native-extensions` 1.5.4 → 1.5.5（安装锁的原生 tryLock），`fast-check` 4.10.3 → 4.11.0（属性测试）；Python 开发工具 `ruff` 0.17.0 → 0.17.6、`mypy` 2.4.0 → 2.4.1、`coverage` 7.16.2 → 7.17.5（requirements-dev 的钉版注释写明升级是显式动作——本轮即按此跑通全链，零新违规）。`@modelcontextprotocol/sdk` 1.32.2、`ipaddr.js` 2.5.0 与运行时 `scrapling` 0.5.1 核对时已是上游最新；根 catalog 七枚（vitest / vite / rolldown / typescript / oxlint / oxfmt / zod）同为最新，无需动真源。

### Tests

- `test/build-helpers.test.ts` 随 helper 一起删除：它钉的是 shared 已承接的判据（`invokedDirectly`、`externalizePackages`、`assertNoHostPackageInlined`、原子写）。`test/artifact-freshness.test.ts` 保留五条内存构建判据（外壳 id、严格模式指令、`require` 清单、导出名单、`CLIENT_EXTERNALS`），三张产物的逐字节比对改为条件式。
- `test/host.test.ts` 新增三条装配级用例钉住远端档用量指引的早退（缺 `getSectionOrder`、缺 `section`、`getSectionOrder` 返回非数字）。变异验证过：删掉 `|| typeof section !== "function"` 只红「缺 section」那一条，删掉 `order` 守卫的 `return` 只红第三条，其余保持绿。

### Boundaries

- 工具面、Python sidecar 协议与设置项不变。本轮实跑覆盖 JS 全量 vitest、typecheck、`check:py`（1233 passed、覆盖率 90%）、`gate:eol`、`fmt:check` 与 `smoke`。真宿主回路已在 `~/.dsh/profiles/web` 上跑过一次：link 安装 0.2.0、设置卡字段全部是实时值（托管解释器、能力包 5/7、组件区「共 2 个 · 2 运行中」）、改值 → 保存 → `POST /api/settings/mutate` 200 → 刷新后值持久；随后由 ark 的 `deepseek-v4.1-flash-economy` 真实调用 `scrapling_fetch` 一次，toolview 结果行渲染出 `scrapling_fetch / 200 / result` 与 URL / HTTP / 正文三个字段。覆盖面只有这一个插件、这一条 profile，其余仓与 profile 未重跑。
- 跨大版 MCP 互通未验证：本包服务端用 `@modelcontextprotocol/sdk@1.32.2`（其 `LATEST_PROTOCOL_VERSION` 已到当前最新一版），宿主客户端是 `@modelcontextprotocol/client@2.2.0` 一线，而本机 `node_modules` 里那枚是悬空链接，2.x 客户端没落地。
- PTC 档的端到端（真 `ptcRuntime` + 真程序调用）未跑：回归判据跑到「PTC 形状的根 + 真 ToolRuntime + 真装配」为止。
- Windows 沿用上版清单：生成物里的路径与可执行位相关分支未在 Windows 上实测。

## 0.1.17

### Added

- MCP 搜索输出契约、按需工具加载、PDF 阅读、DeepSeek Auth 搜索后端，以及 RemoteSession、ARIA 快照与选择器/坐标拖放。
- 搜索 URL 归一化、去重、元数据保留、offset 分页与有界 TTL 缓存；DeepSeek 直接调用按单 provider 实例每秒 5 次节流。

### Changed

- 搜索正文总预算改为可热改的 `searchMaxOutputBytes`，默认仍为 24000 字节；默认结果数对齐宿主 `web_search` 的 10 条。
- 官方 `web_search` / `web_fetch` 的 scrapling provider 共用静态优先策略、URL 闸门、逐请求取消与输出预算。

### Fixed

- 搜索与网络历史的结构化总预算、分页锚点、截断标记和异常回包语义；普通超时不再销毁共享 sidecar。
- 搜索发现请求共用抓取代理策略；Bing 按中英文设置 `setlang` 并解包 `ck/a` 跳板 URL。

## 0.1.16

宿主基线切到 `dsh 0.2.3-alpha.2`（Node `^24.22.3 || >=26.13.1`），shared 经 catalog 抬到 `^0.2.13`。MCP 客户端默认钉版与 doctor 的放行名单对齐 alpha.2（rc.5 / rc.1 只留给显式 `allow-version` 的旧 profile）；设置卡随 shared v3 视觉层更新，并新增 `ScraplingPanelSection` 与「就绪能力包 / 解释器」两项 KPI，客户端注册数与解释器测试同步。

## 0.1.15

宿主基线抬到 `0.2.2-rc.5`；mcp server 自述版本对齐包版本；mcp-server 的字段读取收编 shared。

### Changed

- **宿主依赖线抬到 `0.2.2-rc.5`**：devDependencies 全族精确钉 rc.5，`engines.dsh` 与 dsh 家族 peer 同一条窗口；bin 产物随 rc.5 常量重建，MCP 默认客户端 pin（`MCP_DEFAULT_CLIENT_PIN`）与宿主窗口注释同步，THIRD_PARTY_NOTICES 的 shared 行更新 catalog 现量。
- **`MCP_SERVER_VERSION` 对齐包版本 `0.1.15`**（mcp server 自述版本与包版本同值的门禁）。
- **`lib/mcp-server.ts` 的本地 `fieldOf` 收编 shared**（同构副本）：shared 版多一层 getter/Proxy 抛错保护；调用点的键无一撞原型成员、输入全为 JSON 数据，行为不变。
- **runtime-reader 的 `RemoteHost` / `isMounter` 与 url-policy 的 `withTimeout` 竞速骨架收编 shared**（`./lib/typert-client` / `./lib/with-timeout`；超时文案的 label 拼串留在调用方回调里）。shared 经 catalog 抬到 `^0.2.12`，`pnpm-lock.yaml` 经 `pnpm install --lockfile-only` 重解到 registry 现量；devDependencies 补 `react-dom`（`^19.3.0`，与 react 相邻）——shared 0.2.12 的 card-ui 经 `createPortal` 引 `react-dom`，客户端测试经 ESM 链解析到它（与 danger-guard / dir-prep / session-rescue 的既有供应同形）；THIRD_PARTY_NOTICES 的 shared 行随伞根 catalog 改 `^0.2.12`。

## 0.1.14

设置卡上按次读取的那些设置从下一次调用起生效（此前装配期就把配置收成了快照，改完要重启宿主才看得见）；market 热挂与 bundle 层双路径装载时第二份 `apply` 整份让路；卡片样式改用 shared 的共享 `<style>`；`@deepseek-ai/dsh-error` 与 `@deepseek-ai/dsh-tools` 从 optional peer 改成普通 peer（干净目录里装出来的包原先装载即 `ERR_MODULE_NOT_FOUND`）；托管解释器改选 `runtime/venv`（此前十九个工具一个都不注册）；TLS 证书链用 certifi 兜底；另有十三处独立缺陷（查询串 `;` 分隔符与 pip 索引地址的凭据泄漏、win32 解释器路径、引号标量的 `#`、doctor 的数据目录与 `patchScalar` 的取值顺序、move 空 selector、`deps-check` 静默退 0、安装进度写入、坏 `state.json` 让安装按钮变灰、失败回执缺字段、`--profile` 指向普通文件在 Windows 被当成空 profile、验证服务器单线程被空闲连接堵死）；shared 抬到 `^0.2.10`。十九个工具与 MCP 面的行为不变。

### Fixed

- **shared 抬到 `^0.2.10`**：设置卡吸底保存条的旧固定 id 冲突与底色随 shared 修复；`registerSkill` 在 effect 挂不上时立即撤销注册并回 `false`；client bundle 按新 shared 重建。
- `_env/v5_spa.py` 的验证服务器原来是单线程 `socketserver.TCPServer`：一条只连上、不发数据的空闲连接就能把后续请求堵死（实测 2 秒超时），而 handler 也没有读超时。改成 `ThreadingMixIn + TCPServer` 并置 `daemon_threads`，与同目录 `_env/v6_guard.py` 的 `ThreadingHTTPServer` 一致；改动后同一组探针下「空闲连接 + 正常请求」由 `TimeoutError` 变 200。
- **设置卡改完要重启才生效**：宿主的 `_commitVolatile()` 在 volatile 字段被改写时只 `updateVolatile(ref, source)`、**不重跑 `apply`**，而本包在装配期把 `config` 里的抽取类字段（`extractionType` / `mainContentOnly` / `fetchTimeoutMs` / `fetchMaxOutputChars` 等）一次性收进了常量。现在 `depsFor` 交出去的是 `settingsViewOf(config, dataDir, toolName)` 返回的**活视图**：`lib/live-view.ts` 的 `liveView(read)` 给每个键挂 getter、每次访问现读。不用 Proxy 是因为 `const { x } = proxy` 对非自有键只会取到 `undefined`，而十四个 builder 第一行就是 `const { settings } = deps;`。
- **工具级墙钟停在装配时的值**：`defineTool` 把 `options.timeoutMs` 一次性拷进产物对象，所以只改取值函数没有用——那次求值发生在装配时。`lib/tools.ts` 新增 `bindLiveTimeout(tool, settings)`，用 `Object.defineProperty(tool, "timeoutMs", { get: () => toolTimeoutOf(settings) })` 换成 getter；宿主 `tool-call-timeout-policy` 每次 `tools/execute` 都现读 `ctx.tools.get(name, agent)?.timeoutMs`，于是改设置后下一次调用即用新值。
- **干净目录里装出来的包装载即失败**：`host.js` 顶层以**值**导入 `@deepseek-ai/dsh-error` 与 `@deepseek-ai/dsh-tools`，而它们在 `peerDependenciesMeta` 里被标成 `optional`。npm 不会替消费者安装 optional peer，于是 `npm install <tarball>` 之后 `import` 直接 `Cannot find package '@deepseek-ai/dsh-error'`。两枚改成普通 peer（`@deepseek-ai/dsh` 仍 optional——它不是值导入，且 profile 里必须由宿主供给）；`test/publish-manifest.test.ts` 加一条守卫：**`host.js` 里按包名值导入的宿主包，一枚都不许被标成 optional peer**。
- **托管解释器选错了那一支，十九个工具"一个都不注册"**：`resolveRuntime` 的托管档只探 `dataDir/runtime/python/<版本>/bin/python3`（裸托管 CPython），而安装器 `installCore` 先落这份 CPython、再用它 `-m venv` 出 `dataDir/runtime/venv`，所有 wheel（Scrapling、patchright、官方 MCP server）都装在 **venv** 里。裸解释器里一个包都没有，之所以一直没被发现：`import scrapling` 在**子进程里**失败，插件侧看到的是 `capabilities` 全 false ⇒ `planTools` 不注册工具、`guidanceFor` 正文为空 ⇒ 虚拟 skill 也不注册，而装载日志里那行「Python 解释器：<绝对路径>（managed）」看起来完全正常。新增 `managedVenvPythonPath(dataDir)`，托管档按 **venv → 裸解释器** 顺序探（venv 不在才回落，那是装了一半的机器），`test/runtime.test.ts` 补三条用例钉住优先序、回落与层级。真宿主判据：`ps -eo pid,command | grep bridge.py` 的路径从 `runtime/python/3.14.9/bin/python3` 变成 `runtime/venv/bin/python3`。
- **`scrapling_fetch` 对一类公网站点一律 `unable to get local issuer certificate`**：托管 CPython 没有自己的 OpenSSL 配置，macOS 上 `ssl.get_default_verify_paths()` 落到系统库 `/private/etc/ssl/cert.pem`，那份库缺若干公开根 —— 实测 `example.com` 的 SSL.com 链在它下面 `verify error:num=20`，同一张链条用 certifi 的 bundle 则 `Verify return code: 0`。`py/bridge.py` 新增 `configure_ca_bundle()`，在模块导入期把 `SSL_CERT_FILE` 与 `CURL_CA_BUNDLE` 指向 `certifi.where()`（两条链各喂一支：前者给 Python 的 `ssl`，后者给 libcurl／curl_cffi），**且只在两者都没被设过时才动**——企业 MITM 代理与用户自钉的私有根照旧优先。`py/tests/test_bridge.py` 补 8 条判据（显式指定时让路 / 原值保留 / 干净进程兜底到 certifi 的 cacert.pem（按宿主路径分隔符判定，Windows 原生反斜杠不再判假） / 两条链同值 / stdout 只有那三行 / 显式指定后不再兜底 / 空值的两枚变量按没设处理并真的写入环境）；落值从 `setdefault` 改成直接赋值，与「空值算没设」的早退判据同口径。
- **输入控件撑出容器**（shared 侧）：`.dsu-form` 整棵子树统一 `border-box`，否则 `.dsu-input` 的 `width:100%` 会连同左右 padding 一起撑出容器 26px。
- **小节内相邻元素间距为 0**（shared 侧）：`.dsu-form .dsu-section>*+*` 给 10px，`.dsu-sectionHint` 4px，`.dsu-field` 之间仍 0。
- **`?a=1;token=abc` 这类查询串把凭据原样打进日志**：`py/redact.py` 的 `_redacted_query` 走 `parse_qsl`，而 Python 3.10 起它**不再把 `;` 当参数分隔符**——整串被读成一个名字 `a`、值 `1;token=abc`，参数名判据命中不了。改成按 `[&;]` 自己切：分隔符原样拼回（重排会让日志里的 URL 与真实请求对不上），每段用 `fullmatch` 取名字判 `_SECRET_QUERY_KEYS`。
- **pip 的索引地址会把凭据回显进错误文案**：`spawn` 继承父进程环境，用户在企业镜像里把 token 写进 `PIP_INDEX_URL` 之后，pip 失败时会把地址原样打回 stderr（实测 `WARNING: The index url "ht!tp://user:SECRETTOKEN123@host/simple" seems invalid` 与 `InvalidURL: … 'https://user:SECRETTOKEN123@/requests/'` 两种形态都是**明文**），而这条 stderr 截断 400 字符后进 `InstallError` 消息、再进作业输出与模型上下文。两层修：`lib/url-policy.ts` 的 `URL_USERINFO` 去掉 `^` 锚点（原先只认「整串就是一个 URL」，而诊断里的地址都夹在句子中间）并把 `redactUrlSecrets` 改成 `replaceAll`；`lib/installer.ts` 新增 `safeStderr()` 闸门，六处 stderr 通路（curl / HTTP 状态 / tar / venv / pip / chromium）与两处下载 URL 全部走它。`test/installer.test.ts` 补一条用例，并断言脱敏不能把诊断本身抹掉（`INSTALL_FAILED` 那一支仍带 `seems invalid`）。
- **win32 上托管 venv 的解释器路径永不存在**：`managedVenvPythonPath` 照 POSIX 名字拼成 `Scripts/python3.exe`，而 CPython 的 `venv/__init__.py` 在 Windows 上只造 `python.exe` / `python<ver>.exe` / `pythonw*.exe`（`link_sources` 里没有 `python3.exe`）。`executable()` 因此判假 ⇒ 静默回落裸托管解释器（那里一个包都没有），症状与「托管 venv 没装」一模一样。改成 `python.exe`，与同文件 `repoPythonPath` 一致。
- **带 `#` 的引号标量被截断**：`lib/mcp-profile.ts` 的 `scalarOf` 先剥行尾注释再识引号，于是 `serverName: "scrapling # mine"` 被切成 `"scrapling`（引号不配对）。改成两段式：先认「整段被引号包住」，否则剥注释后再认一次——`"scrapling # mine"` 与 `'scrapling' # 注释` 两个方向都要覆盖。
- **`doctor` 与 `showStatus` 读的不是同一个数据目录**：`runDoctor` 用的是 `deps.dataDir`，而 `showStatus` 用的是 `patchScalar(patchText, "dataDir") ?? deps.dataDir`。同一个 profile 在两处得出相反答案，且 `doctor` 那侧永远看不到用户在 patch 里改过的目录。
- **`patchScalar` 取第一条而不是最后一条**：YAML 重复键后者生效，同仓 `lib/mcp-profile.ts` 的 `switchScalar` 早就按这条走并写明理由，而 `lib/cli.ts` 的 `patchScalar` 用 `.find()` 取第一个非空值——profile 聚合多层 patch（示例 / 用户手改 / market force-enable）时两处判据自相矛盾。
- **move 动作的空 selector 校验与执行错位**：`py/session_page.py` 的 `_validate_actions` 用 `isinstance(target, str) and bool(target)` 放行空串（等于没校验），而执行侧判的是 `not isinstance(..., str)`，空串于是落到 `_require_selector` 抛 `ACTION_INVALID`、再被外层包成 `ACTION_FAILED`。抽出 `_has_target()` 三处共用（`press_key` / `move` / `_validate_actions`），补 `bool(target)` 那一半。
- **`deps-check.mjs` 可能静默退 0 通过**：`invokedAsScript()` 内层 `catch { return false }` 让 realpath 比较失败时 `main` 根本不跑，进程退 0 且零输出——正是那段 JSDoc 自己警告的「门禁静默放行」。改成在调用点包 try，判不出时**按「是」处理**（多跑一次的代价远小于静默放行）并打一行说明。
- **取消安装后进度写入失败会把成功写成失败**：`lib/runtime-remote.ts` 的 `progress` 回调裸调 `job.updateProgress` / `job.append`，抛错会从 `installPackFn` 的 await 冒泡进 `done` 的 catch——输出环形缓冲读过上限、作业被 kill 收走都会让 `append` 抛，于是**已经装完的能力包被记成 failed**。两处各包一层 try/catch。
- **`state.json` 坏掉时四个安装按钮一起变灰**：`status()` 直接 `await packStates(...)`，而 `readRuntimeState` 对 `INSTALL_STATE_CORRUPT` 显式抛 ⇒ `snapshot === null` ⇒ 卡片里安装/修复按钮全被禁，恰好在最需要它修复时不可点。`packs` 这一位降级成空对象（`packsOrEmpty`），安装器自己处理坏状态文件。
- **失败回执没带 `error` 字段时抛 `Cannot read properties of undefined`**：`src/runtime-reader.ts` 的 `unwrapWire` 只凭 `isWireResult`（只校验 `ok` 是 boolean）就读 `result.error.code`。改成先 `isRecord` 判形态，缺字段时给 `REMOTE_BAD_ENVELOPE` 占位码与一句人读说明。
- **`--profile` 指向普通文件时两个平台给出相反结论**：POSIX 读 `<文件>/cordis.patch.yml` 报 `ENOTDIR`，Windows 报 `ENOENT` —— 那正是 `readText` 用来表示「目录里没有这份配置」的错误码，于是同一份输入在 Windows 上被当成空 profile，`--status` 静默退 0。`readProfileSnapshot` 现在先判路径是不是目录，不是就报 `profile 不是目录：<路径>`；目录不存在仍按空 profile 处理（`--status` 对还没建的 profile 照旧可用）。

### Added

- **单实例锁**：`apply` 最前面用 shared 的 `claimInstance` 抢 `INSTANCE_LOCK_KEY = "@jayyuen66/dsh-scrapling/instance"`，抢不到就 `ctx.logger.warn` 一行「本次装配让路，工具与设置卡由在册的那一份提供」并整份返回。**让路那一份不该起 sidecar、不该建数据目录、不该做任何不可回退的事**，所以抢锁必须在这些之前。`get` 包一层箭头（成员的 `this` 不能丢）；`reflect` **整个传对象本身**——再包一层 `{ provide }` 会让「这台上下文根本没有注册口」伪装成「有 provide 但它抛错」，让路判据当场误判而把插件整个关掉（这是本轮落地时实测踩到的真缺陷）。
- **回归测试**：`test/live-view.test.ts`（7 条：属性每次访问现算 / 键集是真实自有属性可解构 / **对象展开会把 getter 求值成快照——调用侧必须避开的坑** / `bindLiveTimeout` 改引用后 `timeoutMs` 跟着变 / `settingsViewOf` 两个抽取类字段与输出预算 / 工具跑到执行期才读设置，含变异验证）、`test/instance-lock.test.ts`（6 条）、`test/host.test.ts` 的装配级让路用例（判据落在「第二遍连数据目录都不该去建」）。

### Changed

- **两处逐字重复收进 shared**：`lib/skill.ts` 的注册正文换成 shared 的 `registerSkill(ctx, spec)`（本文件原先那条「正文为空不注册」的判断现在是统一行为，仍在本包生效），只剩 `SKILL_NAME` 与收 spec 的那一层；`lib/messages.ts` 的 `format()` 换成 shared 的 `fillPlaceholders`。
- **`format()` 的缺值语义从「替空串」改成「保留原文」**：漏传参数时原样留着的 `{xxx}` 一眼可见。`test/messages.test.ts` 那条断言随之改判。
- **卡片样式改用 shared 的 `ensureCardUiCss(doc)`**：不再把 `CARD_UI_CSS` 整段拼进本仓的 `<style>`，改为固定 id `dsh-card-ui-css` 的幂等注入 + 引用计数。
- **运行时 shared 抬到 `^0.2.10`**（`devDependencies`，构建期内联）。

## 0.1.13

模型可见面全量双语化（中文仍是默认，跟随宿主 locale 偏好切英文）；工具选型的完整指引从常驻提示词搬进按需加载的虚拟 skill；search provider 补上 `ready()`、两个 web provider 的可热改项改成取值函数；十九个工具补调用态卡片与工具级墙钟；设置页多出一级分区与官方标记。

### Added

- **模型可见面的英文**：新增 `lib/messages.ts`，`ScraplingMessages` 236 键双语（工具描述、参数说明、十五条抓取指引、问答系统提示与六条回执、截断提示、MCP search 四句）。`ToolDeps` 多一个可选 `messages`，`messagesOf(deps)` 落回中文；`host.ts` 的 `localeMessagesOf` 读官方 locale 命名空间的偏好，装配期解析一次并注入全部工具、问答与 MCP 面。此前这些文本全部硬编中文——非中文模型读到的说明与报错是另一种语言。八张工具参数表与五张共享参数表随之从 `as const` 常量改成箭头函数 + `as const`（标宽返回类型会让 `defineTool` 推不出 `ParameterSchemaSpec`）。
- **虚拟 skill `scrapling`**：十五条逐工具指引的**全文**经 `ctx.skills.register()` 注册，常驻 system prompt 只留一段跨工具摘要（`usageSummary`）。中文全文 2324 B 缩到常驻 505 B、英文 2869 B 缩到 699 B。正文按 `plan.ready` 现算：没装浏览器的机器那枚 skill 里不会出现 render / capture_xhr 那几句。指路句（`skillPointer`）只在 skill 真注册上时才追加——精简 profile 没有 `dsh-skill` 时把模型指向一个不存在的 skill 比不说更糟。
- **search provider 的 `ready()`**：按官方契约实现 `ready(llmProvider)`，只查配置不发网络——没有可用凭据时返回 false，宿主的内置 `web_search` 因此整个不出现，而不是出现后每次调用都报鉴权错。凭据判据与 `available()` 刻意分成两套：`available()` 答「本 provider 进不进 `ctx.web` 的候选」（显式指定后端时恒 true，key 缺了留给 `search()` 报 `SEARCH_AUTH`，用户才知道补哪一项），`ready()` 答「内置工具要不要露给模型」。`auto` 看全部三条发现路径，名单外的旧后端名取保守侧 false。`fetch` 侧不加 `ready()`——官方 fetch provider 也没有，它没有凭据可判。
- **调用态卡片**：十九个工具全部声明 `presentCall`，标题取入参里已有的值、取不到回落工具名。三个会话工具（`session_open` / `session_list` / `session_close`）此前落默认卡片，与检索类工具在时间线上分不出来。
- **工具级墙钟**：每处注册的 `timeoutMs` 改成 `toolTimeoutOf(settings)` = 部署的 `timeoutMs` + 60 秒余量（17 处）。此前注册级与内层取同一个数，而宿主的截止在 `execute` 之前就装好、起点更早 ⇒ 永远是宿主先到期，本包带出路说明的 `SidecarError`（`BROWSER_TIMEOUT` / `REQUEST_TIMEOUT`）没机会说话。
- **设置页一级分区与官方标记**：`settings.section` 注册 `id: "dsh-scrapling"`、`order: 30`（排在宿主既有的 account/general/models/plugins/agent-presets 之后），`settings.section.icon` 用同一 id 挂官方章鱼标记。图标是把官方图按「绿色高光 / 其余」拆成两张 alpha 遮罩叠出来的：本体走 `currentColor` 跟主题、眼睛与吸盘保留官方的 `#B3FB2A`，形状零改动。`plugins.bundle.config` 那一份保留，插件详情页与设置页两处显示同一张卡片；分区里显式传 `view: "page"` —— 不传时卡片会早退成空表单且不报错。

### Changed

- **可热改的部署项改成取值函数**：`SearchProviderDeps` / `WebProviderDeps` 里的后端名、四把 key、searxng 端点、publicFallback、输出预算与超时全部改成 `Reader<T> = () => T`（新增 `lib/config-reader.ts`），`host.ts` 抽出 `providerReadersOf(config)` 一处构造。原因：这些字段在设置卡上是 `.volatile()` 的，改值不会重跑 `apply`，装配时抄进闭包的那一份会永远停在旧值。一次操作只取一次快照，同一笔请求内不会出现「协议层按 30 秒等、回执里写 45 秒」。
- **下载回执补提示**：`scrapling_download` 的文本多一句 `downloadSavedHint`（文件落在哪、下一步通常是什么），不再只是一行字节数与 sha256。
- **宿主开发基线抬到 `0.2.2-rc.2`**：`devDependencies` 整组 `@deepseek-ai/dsh-*` 抬到 `0.2.2-rc.2` 并补 `@deepseek-ai/dsh-skill`；`peerDependencies` 与 `engines.dsh` 的支持窗口由 `^0.2.2-rc.1` 收到 `^0.2.2-rc.2`；`@deepseek-ai/dsh-error` 由 devDependency 改为 optional peer（`SidecarError` 继承宿主的 `HarnessError`，`instanceof` 要的是同一份类身份，内联成第二份就等于没有错误码）。
- **两份 README 与两份 DETAIL 的指引段叙述同步**：从「关掉某个工具时它的 system prompt 指引段一并消失」改成「常驻只有一段跨工具摘要、逐工具十五句在虚拟 skill 里」，并说明侧车没起来时既不注册 skill 也没有常驻段。

### Fixed

- **`MCP_SERVER_VERSION` 与包版本同步**到 `0.1.13`。

### Boundaries

- 英文面只覆盖模型可见的文案（工具描述、参数说明、指引、回执、截断提示）。装配期日志、配置错误提示与 CLI 输出仍是中文：它们给部署者看，不进模型上下文。
- `ctx.skills` 是可选服务。精简 profile（没装 `dsh-skill`）下插件照常装配、工具照常可用，只是十五条指引按需加载不了，常驻段也不会出现指路句。

## 0.1.12

设置卡的下拉候选与说明浮层不再漂到浏览器最左边；shared 抬到 `^0.2.8`（含运行时几何自检），CI 的 action 钉版升到最新。`MCP_SERVER_VERSION` 随包版本同步。

### Fixed

- **下拉候选与说明浮层被钉在视口左边缘**：`.dsu-menu` 与 `.dsu-tip` 的 `position-area: block-end span-inline-start` 选中的是「行内起始列 + 中间列」，而 `position: fixed` 下该区域的起始边是**视口左边缘**、不是触发器左边缘，再叠一条 `justify-self: start`，浮层就落在 `x=0`。改为 `block-end span-inline-end`——真实 Chromium（patchright headless，156.0.8078.4）实测：1440px 视口、触发器左边缘 860px，改前浮层左边缘 0，改后 860；触发器贴到右侧时 `flip-inline` 会改成右边缘对齐，贴到视口底部时 `flip-block` 翻到上方。
- **锚定没兑现时改回 JS 矩形定位**：`select.ts` 与 `field.ts` 的 `place()` 此前只要 `CSS.supports("position-area: block-end")` 为真就直接 `return`，方向性错误没有任何兜底。现在锚定后先量一次浮层矩形，用 shared 0.2.8 的 `anchorPlacementOff` 判它是否真贴在触发器上（行内起始边或结束边任一在 2px 容差内贴住，且块向落在触发器下方或上方），不通过才把 `position-area` 显式置 `none` 再写 `left` / `top`。顺序是承重的：实测同时留着 `position-area` 只写坐标时块向仍由锚定决定（浮层 `y` 落在 314 而不是 160），必须先关。回退是单向的——同一个浮层一旦走过 JS 路径，后续 `resize` 不再尝试锚定，避免两个定位源来回抢。
- **回归测试**：`test/card-ui.test.ts` 新增 `anchorPlacementOff` 的四种对齐形态（左边缘对齐、`flip-inline` 右对齐、`flip-block` 翻上方、两轴都不沾）与容差边界，以及三条锚定用例（浮层真贴住时不写 JS 坐标、被钉到视口左侧时改写坐标并关掉 `position-area`、回退过的浮层不再重试锚定）。

### Changed

- **运行时依赖 shared 抬到 `^0.2.8`**：`pnpm-workspace.yaml` 的 catalog 由根 `sync` 投影，`pnpm-lock.yaml` 随 `sync:lock` 重解；`client.js` 按新 shared 重建，内联的 `CARD_UI_CSS` 逐字节等于已装 shared 导出的那一份。0.2.8 新增的 `anchorPlacementOff` / `ANCHOR_PLACEMENT_TOLERANCE` 只被卡片内部使用，本包对外工具与 Remote 方法名单不变。
- **CI 的 action 钉版升到最新**：`github/codeql-action` 的 `init` / `analyze` / `upload-sarif` 由 `v4.39.2` 升到 `v4.39.3`（`33d7b85da1a04171e211befe2c739303b9a4c066`）。钉版仍是 40 位 commit SHA + 版本注释，由根 `scripts/upgrade-actions.mjs` 现量比对上游 tag 后改写，`--check` 可复跑。

## 0.1.11

Scrapling 钉版抬到 `0.5.1`；MCP 接入支持宿主 mcpManager 动态注册；宿主开发基线抬到 `0.2.2-rc.2`，支持窗口收到 `^0.2.2-rc.1`。

### Changed

- **Scrapling 钉版抬到 `0.5.1`**：`py/runtime-requirements.txt` 的 scrapling 由 `0.5` 抬到 `0.5.1`（wheel 哈希重算，传递依赖地板已满足）；契约探针与 sidecar 端到端在 0.5.1 上取证通过（调用面零违规、零静默丢弃）。`bridge.py` 的版本闸 `>=0.5,<0.6` 不变。
- **MCP 动态注册**：`mcp` 模式起好自有 HTTP server 后、`official-mcp` 模式启用时，探测宿主 `ctx.get("mcpManager")` 并动态注册（streamable-http / stdio），注册项随插件生命周期撤除；取不到 mcpManager（CLI/headless 无此服务）或注册失败（重名等）时回退既有接入方式（手配 dsh-mcp-client / setup 产 patch）。`MCP_SERVER_VERSION` 同步到包版本。
- **宿主开发基线抬到 `0.2.2-rc.2`**：`devDependencies` 整组 `@deepseek-ai/dsh-*` 抬到 `0.2.2-rc.2`；rc.2 新增的 `@deepseek-ai/dsh-error` 作为 devDependency 直接钉到 `0.2.2-rc.2` —— 它是 `dsh-llm` / `dsh-jobs` / `dsh-subprocess` 的字面 peer，本仓 `autoInstallPeers: false`，不显式声明就装不进来，`dsh-llm` 的 `HarnessError` 类型会解析失败。
- **MCP 客户端默认钉版抬到 `0.2.2-rc.2`**：`@deepseek-ai/dsh-mcp-client` 对宿主各包的 peer 是逐字同版，rc.2 宿主上装 rc.1 客户端会被宿主按 peer 不匹配拒绝装载；`setup` 打印的安装命令与 `official-mcp` 的安装提示随开发基线走到 rc.2。放行名单同时保留 `0.2.2-rc.1`（窗口内仍停在 rc.1 的宿主）与 `next`，`doctor` 三档都认。
- **支持窗口收到 `^0.2.2-rc.1`**：`engines.dsh` 与 `@deepseek-ai/dsh*` peer 由 `^0.2.1-rc.5 || ^0.2.2-alpha.3` 改为 `^0.2.2-rc.1`（单条 0.2.2 线）；`@deepseek-ai/schemastery` peer 由 `^3.18.5 || ^3.18.6-alpha.1` 收到 `^3.19.0`。devDependencies 仍精确钉版。

## 0.1.10

真机验收（dsh 宿主 0.2.2-rc.1，标准/PTC/极简/创造四种 Agent 预设 × native/mcp/official-mcp 三种集成模式）发现的两处功能缺陷与两处排障缺口：登录态存取在目录缺失时的失败形态，与宿主侧 DNS 停摆时抓取全部挂到工具超时的形态。工具与设置界面不变。

### Fixed

- **登录态存取自动创建 `sessionStateDir` 目录**：部署配了 `sessionStateDir` 但目录不存在时，`scrapling_session_state_save` 此前以 `STATE_FAILED: state file does not exist` 失败——那是 Playwright `save_state` 不创建父目录、而 `FileNotFoundError` 被统一映射成给 load 路径写的「文件不存在」那句。现在 save 路径先按 `downloads/` 的同一待遇自建目录；目录在创建之后仍不可用（竞态、权限）时报 `state directory is not usable`，与 load 路径「文件还没存过」分开说。
- **DNS 解析加超时**：宿主侧 URL 闸门对每个抓取目标做 DNS 解析，此前没有超时——系统解析器间歇停摆时（国内网络环境实测复现），并行的抓取会全部挂到宿主的工具超时（默认 120 秒）而看不出成因。现在单次解析 5 秒到点按 `resolve-failed` 拒绝，错误消息带超时说明，调用方可立刻重试；底层的 lookup 不可中止，到点后仍在后台跑完只是不再等它。

### Changed

- **设置卡的「保存被宿主拒绝」补上常见成因**：宿主的写接口只回布尔，卡片此前只显示「保存被宿主拒绝了」。补充的文案点名两类真实成因：条目配置被部署 patch 或命令行 overlay 压制（写下的值会在下次启动被覆盖回，宿主因此拒绝），或值没有通过 schema 校验。
- **`setup --status --profile` 同时读条目里的 `dataDir`**：此前只读 `pythonBin`，`packs` 与 `state` 恒报 CLI 默认目录上的状态——非默认 dataDir 部署下「宿主装没装」会答错对象。现在这两项跟随 profile 声明的目录，条目未写 `dataDir` 时才回落默认。

### Boundaries

- README「已知边界」补两条实测：`maxPages` 只收敛收页数、发现层请求量由部署侧礼貌性旋钮控制（一次 `maxPages=3` 的爬取实测发出约 680 个请求）；重资源站点在浏览器支路可能等不到 `load` 事件（默认 30 秒页面超时），用 `waitSelector` 或 `disableResources` 缓解。

## 0.1.9

修复 0.1.8 引入的 web 启动隐患：设置卡组件收回 `client.js` 内联，移除对 `@jayyuen66/dsh-plugin-shared/client` 的模块表外置与 `cordis.patch.yml` 里的 shared 供应行。工具与设置界面不变。

### Fixed

- **设置卡组件内联进 `client.js`，产物自足**：0.1.8 把 `@jayyuen66/dsh-plugin-shared`（含其 `./client` 子路径）按包名外部化给宿主模块表，靠 `cordis.patch.yml` 插入的一条**不写 id** 的 shared 组件行把 shared 装载成供应方。这份供应链在 shared 只作为传递依赖装进 profile 时（`dsh plugin add` 的正常结果）没有保证——宿主侧可以既不报错也不把 shared 的 client 产物排进启动图，页面启动时 `require("@jayyuen66/dsh-plugin-shared/client")` 落进 `missed the module table`，整窗「应用无法启动或已意外停止」（dsh-ocr-review 仓 issue #2，宿主 0.2.2-rc.1 dsh desktop 实报）。`build-client.ts` 的外部化清单收回 react / zod 两族（宿主 `PLATFORM_MODULES` 供给，内联反而会产生第二份身份），设置卡组件全部内联；`package.json` 的 `dsh.bundle.client.external` 与 patch 里的 shared 供应行随之移除，`cordis.patch.yml` 回到只声明本包一行。`test/artifact-freshness.test.ts` 的运行期解析面断言改为恰好 react / zod 两枚。

## 0.1.8

宿主开发基线抬到 `0.2.2-rc.1`（支持窗口 `^0.2.1-rc.5 || ^0.2.2-alpha.3` 未变），`engines.node` 下限抬到 `>=24.9.0`；MCP 客户端默认钉版随开发基线走到 `0.2.2-rc.1`，放行名单补上窗口内第三条线；卡片组件改由 shared 的 `./client` 供。工具与设置界面不变，需要留意的是 `engines.node` 抬高后 node 22 装不上本包，以及 `setup` / `doctor` 交回的默认钉法变了。

### Changed

- **shared 抬到 0.2.4**：catalog、生成物与 lockfile 随之同步；shared 新增的普通依赖 `@deepseek-ai/dsh-fs-patch` 由 shared 自己安装，本包不重复声明。
- **宿主开发基线**：`devDependencies` 的 dsh 家族抬到 `0.2.2-rc.1`，`@deepseek-ai/cordis` 抬到 `4.1.0`，cordis 插件组两枚抬到 `1.1.0`，`@deepseek-ai/schemastery` 抬到 `3.19.0`；`@deepseek-ai/dsh-ptc-runtime` 从 devDependencies 移除（源码与测试都不再引用它）。`engines.dsh` 与 `@deepseek-ai/dsh*` peer 保持 `^0.2.1-rc.5 || ^0.2.2-alpha.3` 未动；`@deepseek-ai/schemastery` 的 peer 放宽为 `^3.18.5 || ^3.18.6-alpha.1`，与两条宿主线各自的实装版本对齐。`engines.node` 由 `>=22.18.0` 抬到 `>=24.9.0`，取值取自宿主自己的下限。
- **MCP 客户端默认钉版走到 `0.2.2-rc.1`**：`MCP_DEFAULT_CLIENT_PIN` 随开发基线抬版，`MCP_CLIENT_PIN_VALUES` 由三条变四条（`0.2.2-rc.1`、`0.2.2-alpha.3`、`0.2.1-rc.5`、`next`）——默认钉法只覆盖一条线时，停在 alpha.3 或 rc.5 上的部署拿到的安装命令会把宿主对字面 peer 的确切版本校验撞上去，条目「装得上、永不生效」；放行名单的规则因此由「两条宿主线」改为「本包宿主窗口覆盖到的每条线」。MCP server 自述版本同步 `0.1.8`。
- **卡片组件改由 shared 的 `./client` 供**：`src/settings-card.ts`、`src/runtime-reader.ts` 与 `src/client-entry.ts` 的运行期值导入从 `./lib/card-ui`、`./lib/record` 迁到 `./client`，`build-client.ts` 的外置清单加入 `@jayyuen66/dsh-plugin-shared`，`package.json` 新增 `dsh.bundle.client.external`；`cordis.patch.yml` 因此插入一条**不写 id** 的 `@jayyuen66/dsh-plugin-shared` 组件行（写 id 会在插件页多出一个可关闭的组件，关掉后设置卡失去组件供应）。
- **CI 的 node 矩阵收敛**：`ci.yml` 的 `node: [22, 24]` 加 macOS 排除改为单格 `node: [24.9]`，`node-version` 由 `24` 改为 `24.9`，与 `engines.node` 同值；`python-version` 仍是 `"3.14"`，与该仓写明 Python 解释器下限的四处同值（三格 runner 上取得到 3.14）。

### Removed

- **CDP 端点旋钮（`browserCdpUrl` → 上游 `cdp_url`）撤掉**：Scrapling 0.5.1 把 `cdp_url` 与 `new_context` 收归 `RemoteSession` / `AsyncRemoteSession`，递给非远端会话会 `TypeError`（`engines/_browsers/_validators.py` 的 “cdp_url and new_context require RemoteSession”），而本包没有远端会话模式。留在 `SESSION_ONLY_KEYS` 与 `_DEPLOYMENT_KNOBS` 里等于让同一条文档范围 `>=0.5,<0.6` 里两个上游版本行为分叉：0.5 上能用、0.5.1 上直接把会话构造炸掉。撤的位置：`host.ts` 的 `Config` 字段与 schema 默认、`lib/tools.ts` 的 deployment 两处交回、`py/adapters.py` 的旋钮表与会话键表、探测脚本与 TS 两侧测试数据。要接已在运行的 CDP 浏览器，需要的是新增远端会话模式，不是把这枚键偷偷递回去。
  - 随撤的账面：部署值由三十项变**二十九项**（`Config` 当场实测 79 枚、其中 volatile 50 枚不变），两份 README 的部署表与两份 DETAIL 的计数同改；隐私段那条「绝不进入工具 schema」的名单去掉 `cdpUrl`（该键已不存在，列着它等于让读者去找一个没有的开关）。
  - 门禁侧：`test/contract-scrapling.test.ts` 的驱动覆盖下限由 20 调到 **19**（少发一枚键是预期结果，不是驱动退化，理由写在那张表旁）。这条红是本轮 CI 首次用 0.5.1 跑出来的——本仓 `_env/.venv` 钉的是 `scrapling==0.5`（`py/runtime-requirements.txt` 带哈希），而 CI 的 Python 腿装 `scrapling[rag]>=0.5,<0.6`，两者本来就是两个版本。两侧现在都验过：0.5 与 0.5.1 下 `violations` 均为空集。

### Docs

- 两份 DETAIL 的「卡上四十九个取值 / Forty-nine card values」改为**五十**：`host.ts` 的 `Config` 接口里标 `Volatile<…>` 的字段当场实测 50 枚，与两份 README 的卡片表逐键相等（`test/readme-parity.test.ts` 钉的是 README 那侧，DETAIL 这个数字没有门）；核对时另有一处坑——用 `grep -c '\.volatile()'` 数会得到 52，因为 `host.ts` 上方那段注释里就写着 `.volatile()` 这个字面量。
- dsh 徽章由 `^0.2.1-rc.3` 抬到 `^0.2.1-rc.5`，与 `engines.dsh` 首条同值；`cordis.patch.yml` 的注册行由「唯一一行」改写为「两条条目」并说明 shared 那行为何不写 id；`build-client.ts` 的头注释原写「只 import react 与 zod」，与它自己下一行的外置清单（含 shared）矛盾，改为三条并说明内联会得到第二份卡片状态。

## 0.1.7

宿主支持窗口抬到 `0.2.1-rc.5 || 0.2.2-alpha.3`，MCP 客户端钉版、设置卡取值与输出预算
一起统一处理；构建与检查补齐产物一致性、行尾与 lint 偏差三条判据，Python 侧补上有界关机。

### Changed

- **宿主与发布元数据**：devDependencies 里的 @deepseek-ai/* 整组抬到 `0.2.2-alpha.3`（cordis `4.0.6-alpha.2`、schemastery `3.18.6-alpha.2`）；`engines.dsh` 与 dsh 家族 peer 写 `^0.2.1-rc.5 || ^0.2.2-alpha.3`；MCP 客户端默认钉版改为 `0.2.2-alpha.3`，`doctor` 同时放行 rc 线的 `0.2.1-rc.5`；MCP server 自述版本同步 0.1.7。
- **搜索后端**：名单收进 `lib/search-backends.ts` 单一定义（CLI 判配置与设置卡 enum 同源），Brave/Serper 端点与 `auto` 的分流提示一起显式化；`searxngEndpoint` 改为遮罩输入。
- **输出预算**：浏览器抓取的网络历史单独封顶；正文被对端 `maxContentChars` 截断而本地未再截时也给出恢复指引，`scrapling_answer` 的截断落到同一条尾巴。
- **会话参数**：`cookies` / `blockedDomains` 给了非数组时报 `ToolArgsError`；`sessionType=static` 时递进来的浏览器档旋钮直接报错，不再静默丢掉；网络历史的方法名与说明常量收成单一定义。
- **运行环境与配置**：托管 runtime 只在 macOS arm64 尝试，其余平台报 `INSTALL_PACK_BLOCKED`；Windows 解释器名与根脚本统一为 `python`；`setup` / `doctor` 的 MCP 端口改为显式 `--port`；`nat64Prefixes` 非法时拒绝装载（`CONFIG_INVALID`），`stripInlineImages` 进卡；逗号串统一去空白，空列表不交空数组。
- **构建与门禁**：`build-helpers.ts` 收拢三份构建脚本的入口判定、原子写与「宿主包被内联」断言；新增 `eol-gate.mjs`、`test/artifact-freshness.test.ts`、`test/build-helpers.test.ts`、`test/lint-deviations.test.ts`，`check` 串上 `gate:eol`；oxlint 的每处规则收窄逐条登记理由并由测试双向核对。
- **Python门禁**：ruff 开 RUF100（失效的 `noqa` 判红）；mypy 去掉全局 `ignore_missing_imports`，只对 `lxml` 与可选依赖 `redis` 逐模块放行；coverage 开分支统计，下限仍由 `coverage-floor.mjs` 施加。
- **CI**：pnpm 对齐到 `12.11.2`（与伞根 `packageManager` 同源）；工作树改写判据先打印再判红；产物探测脚本按 tarball 声明的 peer 范围解析 `dsh-tools`。
- **文档**：双语 README 与 DETAIL 对齐实测数字（49 个卡上取值、19 个工具、15 个开关、MCP 端口显式 `--port`、官方 MCP 工具集归上游）。

### Fixed

- **Python 关机**：`close-crawls` / `close-sessions` 放进有界线程（10 秒），超时只留日志；drain 超时时把队列里还排着的帧逐条点名，不再静默丢。
- **协议与运行时**：`runtime-reader` 的 pack/job/拒绝码枚举改从 `runtime-shape.ts` 派生，四个 typert 描述符共用骨架；网关回包先判「对象且带布尔 `ok`」，坏形状报协议错误而不是读属性崩溃；空白 jobId 不再上网关。
- **错误与路径**：`sidecarErrorWithCode` 把 `details` 排在 `options` 之前，避免把 details 当成 cause 静默吞掉；runtime manifest 的定位以实际文件所在目录为准，`repoPythonPath` 单独抽出。
- **抽取**：`_query_type` 去掉不使用的 selector 参数，显式 `queryType` 优先于 `useXpath` 的语义写进函数本身。
- **探针**：`_env` 六份脚本同步到当前 Scrapling 0.5 API，失败按「缺依赖 / 抓取失败 / 探针自身」分类并汇总，不再一条异常中断整份探针。

### Added

- `lib/search-backends.ts`、`eol-gate.mjs`、`test/artifact-freshness.test.ts`、`test/build-helpers.test.ts`、`test/lint-deviations.test.ts`。
- `py/tests/test_bridge.py` 补爬虫 worker 收尾与关机边界的用例；`contract_probe.py` 跟随新 API。

## 0.1.6

一轮跨模块审查修复，TS 与 Python 两侧一起统一处理：协议边界、安装器与 sidecar 生命周期、
Python 子命令判据；检查脚本与发布链同步加固。

### Changed

- **门禁脚本硬化**：`py-launcher.mjs`（usable 先判 isFile、parseArgs 严格化、`--bin` 无 venv 退 1、信号映射 128+n）；`coverage-floor.mjs` / `deps-check.mjs` / `face-py.mjs`（realpath 主模块判据、地板两处互校、uv/pip 失败点名、py/ 缺失判红）。`check:py` 移除独立 `test:py` 步（coverage run 即 sidecar 端到端）。
- **构建与测试面**：`build-cli.ts` 的 bin 产物改 tmp+rename 原子写并加 `invokedDirectly` 守卫；vitest 并行化（fileParallelism + maxWorkers 50%）、coverage include 收进 `src/runtime-reader.ts`；CI 注释同步 `check:py` 新链，actionlint 改按文件豁免。
- **依赖与元数据**：`engines.node` 下限 22.12→22.18（build 脚本用 node 直接跑 .ts 需要类型剥离）；peer 五个宿主包从双范围统一成单范围 `^0.2.1-rc.3`，`@deepseek-ai/schemastery` 放宽为 `^3.18.6-alpha.1`；新增依赖 `fs-native-extensions` 1.5.3（安装锁的 OS 级实现）、devDep fast-check 4.10.2；catalog 的 shared 抬到 0.2.2；MCP server 自述版本同步 0.1.6。
- **`_env/` 四份探测脚本**改到 Scrapling 0.5 真实 API（StealthySession / network.search / wait_selector）。

### Fixed

#### TS 侧

- **answer**（`lib/answer.ts`）：URL 先过 `escapePageText` 再属性转义，`§page_end§`/`</page>` 边界不再被页面 URL 伪造；AbortError 原样重抛不再包成 ANSWER_FAILED；重复 finish 不再误判失败。
- **协议**（`lib/jsonl.ts`、`py/bridge.py`）：`FrameSplitter.clear()`、单帧回调异常不再丢同 chunk 后续帧、stop 后摘除 end/error 并挂吞错监听、切行后超长帧即报 FrameError；bridge 的 stdin 改 read1 增量切帧、超长残帧弃缓冲报 BAD_FRAME（与宿主 FrameSplitter 同解）、emit 失败补发 INTERNAL 兜底帧。
- **MCP server**（`lib/mcp-server.ts`）：缺 Content-Length 的 POST 回 411；token 比较改 `timingSafeEqual`；截图 sink 加 16 份/60s 上限；非回环绑定且无 token 直接拒启。
- **安装器**（`lib/installer.ts`）：还原失败时保留旧 venv（`restoreFailed`）；安装锁由 pid 文件改为 OS 级锁；卸载只摘被卸包的状态位，不再连带触发 browser 重下；offline 归档 URL 百分号编码防御。
- **MCP profile**（`lib/mcp-profile.ts`）：兼容双引号、列表项与行尾注释，URL 端口按 scheme 默认值比对，消除 doctor 误报。
- **sidecar 稳定性**（`lib/browser-tools.ts`、`lib/tool-params.ts`、`lib/sidecar.ts`）：act/screenshot 的 `timeoutMs` 夹进调用截止，单动作超时不再拆掉整个 sidecar 进程；调用级取消不再传给 spawn。
- **runtime**（`lib/runtime.ts`、`lib/runtime-remote.ts`、`lib/official-mcp.ts`）：解释器候选先判 isFile、win32 PATH 名与 py-launcher 统一为 `python`、manifest 强校验 sha256/pythonVersion；用 `list()` 区分「作业已不存在」与「读失败」，修安装状态永久 500；补 Windows `Scripts/scrapling-mcp.exe` 入口；CLI 未知旗标不再吞参。

#### Python 侧

- `py/redis_storage.py`：非法端口/IPv6 补方括号，客户端按 (url, timeout) 复用，close 同步清缓存与客户端表。
- `py/session_page.py`：dialog handler 批次结束即摘；动作校验全部先 isinstance 再白名单。
- `py/media.py`：下载先 stat 后读、流式下载先判后写；非 download 异常如实上报。
- `py/extraction.py`：`queryType` 缺省不再压掉 `useXpath`；预算按 json 序列化长度二分收缩，locate 按整条载荷计预算。
- `py/adapters.py`：session.fetch 的 static 分支改 `_static_method`，PUT/DELETE 与只带 body 的请求不再静默变 GET；closed 条目持锁前复判。
- `py/crawl.py`：crawl_started 播报失败撤占位；allowed_domains 统一小写；域判定源唯一来源化；crawl_status 快照移出全局锁；未 start 线程可 stop。
- `py/guard.py`：urlparse 包 try 返回 malformed；`NO_PROXY=*` 三路同解；NAT64 前缀配置校验；PAC 串脱敏；合成池只在单一池命中时放宽。
- 其余：`py/redact.py` 畸形 URL 按参数名兜底脱敏并扩 key 表；`py/search.py` DDG 跳板按 host 精确/后缀匹配。

### Added

- **测试三层**：`test/gate-scripts.test.ts`、`test/mcp-contract.test.ts`、`test/platform/interpreter.platform.test.ts`、`test/property/protocol.property.test.ts`（fast-check）、`test/e2e/byte-pipe.e2e.test.ts`（真进程字节层回路）、`test/readme-parity.test.ts`；`py/tests/test_bridge.py` 加 662 行。
- **扩展点**：`lib/mcp-server.ts` 新增 `McpSessionFactory`/`McpSession` 装配缝与 `MCP_AUTH_REQUIRED` 错误码；`src/settings-fields.ts` 新增 `schemes` 协议白名单（proxyUrl、searxngEndpoint 录入期统一处理）。

## 0.1.5

这一版把设置卡与读取接口校验统一到 shared 组件和 zod，让提示指引跟随宿主的步骤准入视图，
并把插件页展示收进包。宿主开发线抬到 0.2.2-alpha.2。

### Changed

- **设置卡迁到 shared 组件**：字段版式、保存条与状态条改用 `@jayyuen66/dsh-plugin-shared/lib/card-ui`，
  本卡只保留运行环境区样式；布尔、数字、枚举与 URL 输入改由 zod schema 校验，非法原文留在控件里并
  挡住保存。
- **读取接口形状校验改 zod**：`src/runtime-reader.ts` 的 strict codec、`lib/sidecar.ts` 的 capabilities、
  `lib/runtime.ts` 的 manifest 都改用 zod；client 对 `status` / 动作回执也按 schema 收，坏形状不再当
  合法值渲染。
- **runtime 状态里的能力包改为可选**：旧宿主少报某个包时整份状态照常解析，不再因为一个缺键把整张
  运行环境区判成坏数据。
- **提示指引跟随步骤准入**：宿主提供 `toolSet` 时，指引按 `view(scope)` 的实际可见集生成，受限子代理
  与条件工具不再沿用全量注册表；没有准入时退回原判据。
- **`zod` 进入运行期依赖**：client 产物按宿主 `PLATFORM_MODULES` 外置；CLI 单文件产物包含 zod。
- **宿主开发线抬到 `0.2.2-alpha.2`**：devDependencies 与 catalog/overrides 同值；`engines.dsh` 与
  peer 范围同为 `^0.2.1-rc.3`（见下方 Fixed），README 补滚动窗口说明；
  MCP server 自述版本同步到 0.1.5。
- **插件页展示进包**：新增 `locale/en.json`、`locale/zh.json` 与 `docs/DETAIL.md`、`docs/DETAIL.zh.md`；
  `exports` 增加 `./locale/*.json`，`files` 收进 locale 与 docs。
- **正则常量与迭代写法统一处理**：CLI、安装器、MCP profile、URL 策略与测试里的内联正则提取为命名常量，
  展开迭代器改用 `Array.from`，行为不变。

### Fixed

- **单仓安装态下设置卡测试拿到真实 React hook**：registry 版 shared 的 `dist/card-ui.js` 被 vitest
  外部化，它内部的 `require("react")` 绕过 `vi.mock("react")`；vitest 配置把
  `@jayyuen66/dsh-plugin-shared` 内联，测试架重新走 mock。
- **pack-probe 的 `npm pack` 留下未解析的 `catalog:`**：`zod` 以 `catalog:` 写进运行期依赖，
  npm pack 原样保留这个协议，干净目录 `npm install` 直接 `EUNSUPPORTEDPROTOCOL`；探针改用
  pnpm pack（发布同款，会落成版本号）。
- **pack-probe 安装可选 peer 时解析出互斥的宿主版本**：探针原先只显式装 `dsh-tools`，npm 按
  peer 范围解析出 rc.3，而 `dsh-web` 同一次安装里解析到 rc.4，两者要求不同的 `dsh-llm`；
  探测脚本改按 devDependency 的精确版装同一宿主线，安装树回到同一档。
- **`@deepseek-ai/dsh*` 的 peer 范围覆盖 alpha.2**：`^0.2.1-rc.3` 的预发布语义不含
  `0.2.2-alpha.2`（不是同一 patch 元组），而本包装配和测试正是对着 alpha.2；范围改为
  `^0.2.1-rc.3`，与 README 的三版窗口一致。

## 0.1.4

### Fixed

- **`scrapling_fetch` 的 `form` / `json` 不再静默落地**：`allowWriteMethods=false` 时这两个参数与 `method` / `body` 走同一道闸，模型参数表里根本不出现；写方法开启时，给了 `form` / `json` 而没给 `method` 会隐含 `POST`（与静态会话抓取一致），显式 `GET` 配请求体判 `BAD_ARGS`。此前请求照发、对端收到空体，而回包上没有任何一行能看出这件事。
- **离线解析器的 `url` 不再被出站闸门误拦**：`scrapling_extract` / `scrapling_locate` / `scrapling_links` 的 `url` 只作相对地址基准，不做 DNS 解析也不连网；此前它被当成取回目标，给一个内网基准地址就会报 `URL_BLOCKED`。
- **URL 守卫错误文案不再回显凭据**：`https://user:pass@host` 在 `URL_BLOCKED` 里脱敏成 `***@`，判定与连接仍用原串。
- **`sessionStateDir` 未配置时不再注册登录态存取工具**：`scrapling_session_state_save` / `scrapling_session_state_load` 现在与 jobs / attachments 同一种门，目录为空时那两只注定回 `SESSION_STATE_DISABLED` 的工具不会出现在工具目录里，并给一条点名修法的告警。
- **模型可见渲染补齐**：`includeHtml` 真正输出每条匹配的 `html`；`scrapling_locate` 的 `attributes`、`ancestors`、`full css` / `full xpath` 与 `truncated` / 截断提示进入模型文本；`session_network` 印出 `id` 与（`includeHeaders` 时）`headers`，`requestId` / `afterId` / `includeHeaders` 不再是无可见效果的旋钮；`capture_xhr` 零捕获时给一条「页面可能没有 XHR，也可能抓早了」的提示。
- **原生工具错误带回错误码**：sidecar 的错误不再只剩 `Error: <message>`，模型能看到 `BAD_ARGS: …` / `URL_BLOCKED: …` 前缀。
- **非法 `impersonate` 报 `BAD_ARGS`**：curl_cffi 在请求时才校验浏览器预设，过去把 `ImpersonateError` 泄漏成一次抓取失败；现在点名可用预设。
- **爬虫作业结算行保留错误码并区分取消与失败**：`BAD_ARGS` / `URL_BLOCKED` 以 `CODE: message` 进入作业最终 detail；`job_kill` 落 `killed` + `cancelled`，异常落 `failed`，不再一律 `killed`。
- **爬虫结果里的 `notice` 能到模型眼前**：`mode=shopify` 遇到 404 / 非 JSON / 非店铺 JSON、`mode=sitemap` 发现期被 `maxPages` 截断时，作业输出多一行 `crawl notice:`（此前 Python 侧有这份原因、JS 侧从不读）。
- **`sitemapFollow` 不再放大抓取**：发现期抓子 sitemap 与 sitemap URL 各自按 `maxPages` 封顶，`maxPages=2` 不会再打出几百次请求。
- **浏览器页面超时与工具调用预算解耦**：`scrapling_render` / `scrapling_capture_xhr` / 会话抓取 / `session_act` 在模型未给 `timeoutMs` 时不再下发页面超时（交给 Python 的 30s），显式值只按 `min(调用值, pageTimeoutMs)` 下发；坏选择器与永不 idle 的页面因此能返回 `ACTION_FAILED` / 结构化超时，而不是把整次调用拖到宿主外层 120s。
- **静态会话的 `extraHeaders` 生效**：此前只有浏览器会话合并它、静态路径静默丢掉；现在与 `headers` 合并，同名以 `extraHeaders` 为准。
- **浏览器下载走附件回退**：`useBrowser=true` 抓二进制响应时 Chromium 会报 `Page.goto: Download is starting`，现在改为先开会话取 URL、再经附件链路写到磁盘；`DOWNLOAD_FAILED` 也补回原始原因。
- **登录态文件错误不再泄漏宿主绝对路径**：`state_load` 的 `FileNotFoundError` / JSON 解析错误只点名模型自己给的文件名。
- **文档与 CLI 同步**：随包 `cordis.patch.yml` 的工具数从 13 改到 19；`setup --status --profile <目录>` 读该 profile 的 `pythonBin`（不再永远回 `python3/path/unknown`）；README 设置卡表把 `duckduckgoEndpoint` 从 volatile 栏移出，并新增 README 与 config schema 的一致性测试。

## 0.1.3

### Added

- **新增 `scrapling_locate` 与 `scrapling_links`**：前者按文本、正则或相似元素定位并返回生成的 CSS/XPath 选择器，后者列出链接与下一页候选。两者只解析调用方给的 HTML，不发网络请求；对应设置开关 `locateEnabled` / `linksEnabled` 默认开启。
- **抓取参数与响应元数据**：`scrapling_fetch` / `scrapling_render` / 会话抓取支持查询参数、表单/JSON 请求体、HTTP/3、编码回退、重试间隔、安全响应元数据与 `extractionType=json`；网络历史支持方法、状态、类型、静态资源与时间窗过滤。
- **爬虫 sitemap / feed / Shopify 模式**：`mode=sitemap` 只抓 sitemap（或匹配 `sitemapFollow` 的子 sitemap）里的 loc，不跟随页面内链接；`mode=feed` 读 XML/CSV feed 并按 `fields` 映射出结构化行。三种模式沿用 content 模式的 URL/域闸门与部署级待站策略。`mode=shopify` 走店铺的 `/collections.json` + `/products.json`（上游 `ShopifySpider`）按变体出行；本地夹具店已跑通，真实 Shopify 店铺未验。
- **爬虫内容选项与统计**：`scrapling_crawl` 支持 CSS 选择器与内容规则、`mainContentOnly`、页数/时长上限；作业状态带已抓页数与跳过原因。
- **搜索 provider**：`ctx.web` 的 `web_search` 可由 Scrapling 的 Tavily/Bing 发现层接管（`searchBackend`），搜索结果可选择性渲染。
- **浏览器与媒体工具**：`scrapling_session_read`、`scrapling_session_act`、`scrapling_download`、`scrapling_screenshot`；动作与下载有部署级门禁，截图经宿主 attachment 服务。
- **`mcp` 模式（`integrationMode: mcp`）**：插件在宿主进程内起一个 streamable-http 的 MCP server，默认 `http://127.0.0.1:39217/mcp`（端口走部署项 `mcpPort`），端出与 native **同一份** `ToolDefinition` 表：19 个原始名去掉 `scrapling_answer`，再加 MCP 独有的 `search`。URL 闸门、会话、作业与 adaptive 存储全部复用，检查一致（`allowBrowserActions=false` 就没有 `session_act`）。只绑回环，声明正文超过 1 MiB 判 `413`，非 `/mcp` 路径 `404`；token 只从环境变量 `DSH_SCRAPLING_MCP_TOKEN` 读，不写进 profile；截图以 MCP image content 交出而不是宿主附件。新增运行期依赖 `@modelcontextprotocol/sdk@1.32.2`，它只在真的起 server 时才动态载入，`native` 模式一行都不执行。
- **`setup --mode` 与 `doctor`**：`dsh-scrapling setup --mode native|mcp|official-mcp [--port N] [--with-auth] [--accept-risk] [--profile 目录] [--apply]` 产出 `dsh-mcp-client` 的条目文本；不带 `--apply` 只打印，带上就写到 `<dataDir>/mcp/<模式>.patch.yml` 并打出路径，profile 本体一个字都不改（宿主没有安全追加 `cordis.patch.yml` 的接口）。`dsh-scrapling doctor --mode <模式> --profile <目录> [--port N]` 读那份 profile 自己写下的 `cordis.patch.yml` 与 `package.json`，逐条点名：同一 `serverName` 两条例目、本插件条目与官方 `stdio` 条目并存、条目类型与模式不符、条目端口与 `--port` 不一致、客户端缺失或钉的不是 `0.2.1-rc.3`/`next`、`officialMcpEnabled` 关着却留着官方条目；一致退 0、有点名退 1、参数不对退 2。`official-mcp` 需要 profile 的开关与命令行的 `--accept-risk` 两处分别表态，缺任一处只打错误码不写文件；官方二进制尚未由 `mcp` 包提供时，它额外打一行说明这条条目起不来。
- **运行时能力包安装器与 CLI**：`core` 装托管 Python 3.14.10 + Scrapling 0.5，`browser` 装完整 Chromium；`dsh-scrapling setup --status|--feature|--repair|--uninstall|--purge` 是唯一安装入口，设置卡显示包状态并可在有 remote/作业后端时发起安装、修复与取消。

### Fixed

- **两道 URL 闸门不再一边宽一边严**：Python 侧此前在每条发出请求的路径上都接受 `ws:`/`wss:`（那只有 WebSocket 握手判定该认），也不看 URL 内嵌的凭据。现在请求侧只认 `http`/`https`，内嵌凭据一律判拒 —— Host 侧 `url-policy` 的这两条在 Python 侧同样成立。放行名单只豁免「地址必须公网」这一条，不豁免这两条。
- **crawl 的第二、第三个 URL 现在过宿主闸门**：`SidecarClient.call` 原先只筛 `params.url`，模型给的 `sitemapUrl` / `feedUrl` 原样进 payload；现在三处都筛，归一过的写进同一份新的参数对象，判否即止、不再为后面的 URL 继续解析。
- **浏览器参数越界不再被报成一次抓取失败**：上游把会话的这两个键收在 `RetriesCount`（1..10）与 `PagesCount`（1..50）里，越界值不在 Scrapling 的参数校验里被拒，而是在它的类型层炸成 `TypeError: Invalid argument type: Expected int <= 10 - at $.retries`，本包再把它归成一次失败。现在 `retries` 与 `maxPages` 在浏览器路径上先判，超限直接 `BAD_ARGS` 并点名上限；静态抓取那一侧的 `retries` 仍不设上限（上游那张表里它是裸 `Optional[int]`）。
- **检索后端扩到六条**：新增 Brave（API）、Serper（API）、DuckDuckGo HTML 与 SearXNG（JSON API）四条发现路径，部署新增 `braveApiKey` / `serperApiKey` / `searxngEndpoint` / `duckduckgoEndpoint`，`searchBackend` 的取值域随之扩大；每条后端只把自己那把 key 递给 sidecar（拼错后端名不会把 Tavily 的 key 递出去），选中却没配凭据的后端报 `SEARCH_AUTH` 而不是静默换后端。四条后端按各家文档的请求/响应形状实现，用本地 stub 验证形状态与错误（命中映射、401/429、无效 JSON、DDG 的 `uddg` 跳板解码、无结果带 note）；**真实端点与真实 key 未验证**。
- **adaptive指纹库可放 Redis**：新增 `py/redis_storage.py`（`StorageSystemMixin` 子类，按键 `<prefix>:<注册域>:<sha256(identifier)>` 落、值是该元素的 orjson指纹；口令不进日志与错误文本），部署新增 `adaptiveStorage`（`sqlite`/`redis`，默认 sqlite）与 `redisUrl`；`adaptive-redis` 能力包解除 blocked，`redis==8.1.0` 连同哈希钉进 `py/runtime-requirements.txt`。真机：本机 redis-server 上 save/retrieve 往返、经 sidecar 的 `select` 真的把指纹写进 Redis；连不上与缺客户端各有一条点名的 `ADAPTIVE_STORAGE_UNAVAILABLE`。
- **离线安装可用**：`setup --feature <包> --offline <目录> --apply` 全程不联网完成安装 —— 目录里放 Python 归档（名字同清单 URL 最后一段，解码与转义两种写法都认）与 `wheels/`（每条钉版一枚 wheel）。归档哈希照旧按清单校验，pip 带 `--no-index --find-links`；缺归档或缺 wheelhouse 报 `INSTALL_OFFLINE_ASSETS`，不再是一句「未验证」。真机：在代理指向死端口的进程里用 130 MB 资产包装出 core，venv 里 `scrapling` 与 `mcp` 可导入、`scrapling-mcp --help` 可跑。
- **`mcp` 能力包上线**：安装器过去只装 `scrapling==0.5`，而官方 server 的依赖挂在 Scrapling 的 `ai` extra 上（`mcp>=2.0.0`），托管 venv 里因此没有可跑的 `scrapling-mcp`。现在把 `mcp==2.3.0` 及 22 个传递依赖连同哈希钉进 `py/runtime-requirements.txt`，`setup --feature mcp --apply` 走与 `core` 同一条安装/卸载路径。真机验证：CLI 装出的 venv 里 `scrapling-mcp --help` 可用、stdio `tools/list` 回 16 枚工具，宿主在 `integrationMode=official-mcp` 下按本插件生成的条目把 16 枚全部注册成 `mcp__scrapling__*`。
- **venv 里的 console script 不再因为暂存目录改名而失效**：venv 建在 `runtime/.tmp/venv-<uuid>` 再整体 rename 到 `runtime/venv`，而 pip 把解释器绝对路径写进入口脚本的 shebang，于是 `scrapling-mcp` 一跑就是 `bad interpreter: .../.tmp/venv-…/bin/python3`（装 `mcp` 包时真机撞到）。安装后现在会把 `bin/` 下以暂存路径开头的 shebang 改到最终路径；判据是一条用假 pip 写出暂存 shebang 的单测。
- **`mcp` 模式的客户端条目首装不再会被启动顺序打死**：真宿主沙箱实测，`failOnStartupError: true` 时客户端在第一趟 `connect ECONNREFUSED 127.0.0.1:<mcpPort>` 就抛掉 fiber，宿主报「1 entry did not activate」—— 而端口要等插件与 sidecar 握手完成才 listen。`setup --mode mcp` 生成的条目与两份 README 的示例都改成 `false`，让宿主 MCP 客户端自带的重连（默认开启，500ms 起退避、上限 10 次）去吸收这一次竞态；官方 `stdio` 那条相反，server 由客户端自己 spawn，连不上是真坏，仍留 `true`。
- **设置卡的安装 / 修复 / 取消按钮点了必报 `arguments-invalid`**：宿主 gateway 对源码态 Remote 描述符按**参数名**组包（`methodParameterNames` 读方法的形参表），而 `build-host.ts` 用 `minify: true` 把 `installPack(request)` 的形参压成了单字母，线上名字与客户端描述符声明的 `request` 对不上，`assertExactArguments` 直接拒。现在改为 `minify: { compress: true, mangle: false }`（体积 +25%，注释里写明原因），新增 `test/build-signature.test.ts` 对内存构建产物断言四个方法的形参名与 `src/runtime-reader.ts` 的 `RUNTIME_DESCRIPTORS` 逐字一致，防止将来重新打开标识符压缩又静默坏掉。
- **MCP server 可以被伪造 Host / Origin 打到**：`streamable-http` 默认不校验来源，本机浏览器里的任意页面都能对本机端口发请求。现在按绑定地址推导 `allowedHosts` / `allowedOrigins`（通配绑定时列回环三枚 + 各网卡非 internal 地址；显式绑定只认该字面量），并在 transport 上开 `enableDnsRebindingProtection`；没设 `DSH_SCRAPLING_MCP_TOKEN` 时往 stderr 打一行「无鉴权」警告，但不阻断（回环可达性是既有契约）。
- **`uninstall` 没有 dry-run、也不走安装锁**：现在默认只打印计划，必须显式 `--apply` 才落地，且落地在 `withInstallLock` 里做——安装进行中撤包会拿到 `INSTALL_BUSY` 而不是把 venv 从安装器脚下抽走。
- **安装锁按「写了一小时」判陈旧会接管活进程**：一次正常 pip 安装要下载几百 MB，跑过一小时很常见；接管一把活进程持有的锁等于让两个安装同时写同一个 venv。判据改成 pid 优先（本进程、`kill(pid, 0)` 成功、EPERM 都算活，ESRCH 才算死），锁里读不出 pid 时才退回 mtime 宽限；释放时也只在锁里写的是本进程 pid 时才删，避免把别人的新锁删掉。
- **venv 安装过程中有一段「没有解释器」的窗口，state.json 也可能留下半截**：旧实现先删旧 venv 再 rename 暂存目录，中途失败就两头空。现在先把暂存的 `bin/` shebang 改到最终路径，再把旧 venv 挪到 `.tmp/venv-previous-<uuid>`、暂存目录 rename 进正位；**「落地」以 `state.json` 写成功为准**——rename 之后、状态还没写成就失败时，`finally` 会把新 venv 撤掉、把旧 venv 搬回原位（以前这种半完成状态会留下「新 venv + 旧状态」，且旧 venv 已被删）。`state.json` 改成同目录临时文件 + `rename` 原子替换，内容坏掉时报 `INSTALL_STATE_CORRUPT` 并点名文件（以前当成空态，下一次写入会把 `browser: ready` 抹掉）。
- **runtime 目录权限**：`dataDir/runtime` 建出来即 `0700`、已存在也重收（早期按 umask 建成的 0755 因此能修好），Windows 上跳过；登录态文件保存后 `0600`。见 spec §11.6。
- **会话抓取会替调用方决定浏览器参数**：`session_fetch` 此前把 `blocked_domains` / `disable_resources` 以空值发下去，等于强制覆盖上游默认；现在只有调用方显式给了才出现在 payload 里。浏览器下载补上 `page_setup` 与 `guard.browser_proxy(url)`（后者在配了代理的机器上防止下载走直连泄露出口 IP）。
- **下载上限可以被调用方绕过**：部署的 `downloadMaxBytes` 现在与调用值取 `min`，浏览器路径也按同一上限夹取；部署项本身不是正整数时报 `BAD_ARGS` 并点名键。`crawl` 超预算时不再丢掉已经抓到的页（已收页与 `more=true` 一起回）；`mode=shopify` 的 `sitemapUrl` 现在同样过 URL 闸门，并按 `sitemapUrl` 的源主机解析店铺（以前只按 `url` 主机，跨主机必然抓空）。
- **MCP 条目文本与 profile 读取的边界**：`setup --mode` 写的 `command` 行改成双引号标量 + 转义（含空格、`#`、冒号、引号、换行），往返 `JSON.parse === command`；`mcp-profile` 读 `cordis.patch.yml` 时认 `\r\n` 行尾，开关只认 `true` / `True` / `TRUE`，不再把裸 `yes`/`on` 当开启。
- **日志与错误文本里仍有可用的凭据碎片**：无 scheme 的 `user:pass@host` 形式此前被 `urlsplit` 读成 scheme、authority 落进 path，脱敏正则抓不到；现在单独处理这一段。`py/guard.py` 里一段重复的死块也已删掉（真正的分支仍在，日志过 `redact_url_secrets`）。
- **Redis 超时是死参数，feed / Shopify 到点不暂停**：`_default_client` 以前收了 `timeout_seconds` 却从不使用，现在同时设 `socket_timeout` 与 `socket_connect_timeout`（默认 2.0s）；sitemap / feed / shopify 收集行时按 `crawlMaxRuntimeSeconds` / 每页 `pause` 到点停下，不再在一个不响应的端点上把预算烧完。
- **读不到上次安装作业时被当成「没有作业」**：`runtime-remote` 的状态读取改成 fail-closed——读失败回 500 并说明读不出什么，不再静默显示「无作业」让用户以为可以重装。`web-provider` 的 `describeRaw` 兜住 `JSON.stringify` 返回 `undefined`（循环引用、`undefined`）时 `.slice` 抛 `TypeError`。
- **`includeHtml` 被 `oneMatch` 路径丢掉**：抽取命中单条时结果对象不带 HTML，调用方要原文只能再抓一次；现在按参数透传。
- **旧代 sidecar 的退出回调会拆掉新一代**：上一代进程延迟触发的 `error` / `done` 事件会把刚起来的进程收尾掉（表现为工具偶发 `SIDECAR_CLOSED`）。`#teardown` 增加第三参 `origin` 做代际判定，非当前句柄的事件记一行 `[sidecar] ignoring stale teardown` 后返回。
- **搜索的公共回退默认被打开**（D10）：`searchPublicFallback` 现在默认 `false`，`auto` 在既没有 Tavily key、也没有 SearXNG 端点、又没开回退时抛 `SEARCH_BACKEND_MISSING`，不再擅自把查询词发给公共引擎；`available()` 同步把这个开关当作发现路径的输入。打开时只发 Bing（两级 DDG → Bing 链等 B4 真实端点验证后再接，见 spec §6.2）。
- **adaptive 存储故障连正文一起失败**：指纹库写/读失败现在返回正文并附 `ADAPTIVE_STORAGE_FAILED: <异常类型>: <原因>` notice，与 spec §7.2 对齐；`extractionType=json` 的结果先剥 `data:` URI 再按 `maxContentChars` 截断（内嵌 base64 之前会把预算吃光）。
- **`scrapling_locate` 参数表与 spec A14 对齐**：新增 `by`（`text`/`regex`/`similar`，与旧名 `queryType` 互认）与 `query`，两者都缺时报 `BAD_ARGS`；抓取 / 渲染 / 抽取 / 定位支持每次调用的 `timeoutSeconds` / `timeoutMs` / `maxContentChars`（仍受设置里的上限封顶）；`session_list` 透传 `alive` / `settings` / `poolStats`。
- **`doctor` 不提示搜索接管**：现在按 spec §6.4 检查 `searchProvider`：未设时提示 `SEARCH_PROVIDER_NOT_CONFIGURED`；设成 `scrapling` 但 `auto` 没有任何发现路径（或显式后端缺凭据）时给 `SEARCH_BACKEND_MISSING` / `SEARCH_AUTH` 与修法；发现「指向 scrapling 但能力包未就绪 / 后端不可用」时计入退出码（`WEB_PROVIDER_CONFIGURED_UNAVAILABLE`）。
- **测试基建：探测脚本起不来时给的是 spawn 自己的错误**：`test/probe.ts` 现在先做两道路径预检、再 `await once(child, "close")`，失败转成「探针起不来：<python>（<message>）」并带 `cause`；`test/probe.test.ts` 用假 python 路径钉住这条拒绝。`py/tests/test_bridge.py` 里那条超长 `# nosec` 注释按 bandit 要求拆行。
- **能力报告缺 WebSocket 覆盖面**：两份 README 承诺「日志与能力报告都如实标出」，实际只有 `guard.install` 往 stderr 记的那一行 —— 握手时的 `capabilities` 里根本没有这一位，装载阶段的日志看不出这台机器到底拦不拦得住握手。现在报 `websocketGuard`（不启浏览器，按 Page 类上有没有 `route_web_socket` 判），`install` 与能力报告共用同一条判据。
- **sidecar 收尾不停爬虫**：`bridge` 的两条关机路径只关会话，蜘蛛线程留给进程退出带走，而那段里它们还在往 stdout 推事件帧 —— 宿主已经不读这一路了。`close_all_crawls` 现在逐只叫停、按 `SHUTDOWN_JOIN_SECONDS` 有界等地等线程退出（等不到的记一行 stderr，不拖成假关机），并接进两条收尾路径的会话关闭之前。
- **MCP 无鉴权警告指了一处不存在的设置**：警告写「Set `DSH_SCRAPLING_MCP_TOKEN` (or the mcpToken setting)」，而本包刻意没有 `mcpToken` 这一项 —— token 只从环境读、绝不进 profile。文案改成只说环境变量。

### Removed

- **协议下线 `extract`**：`scrapling_extract` 自始至终走 `select`，离线正文归一的 `extract` 方法没有任何调用方，留着等于给「已有 HTML → 正文」多开一条可以绕开清洗的入口。清洗只剩 `to_payload` 一条口（`scrapling_session_read` 走的就是它）：判据改钉在进程内的 `to_payload` 调用上，上游键名对照由 `contract_probe` 直接摆到同一处调用点，协议侧只钉「`extract` 回 `UNKNOWN_METHOD`」。

### Changed

- **检查与 Python 启动器改成跨平台**：`py` / `py:which` 从 `sh -c` 换成 `py-launcher.mjs`（POSIX 找 `_env/.venv/bin/python`，Windows 找 `_env/.venv/Scripts/python.exe`；都没有才落 PATH 上的 `python3` / `python`），`face:py` 从 `python -c` 移到 `face-py.mjs`，覆盖率链不再用 `DSH_PY_COVERAGE=1` 这种前缀式赋值与 `mkdir -p`。CI 矩阵因此加了一格 `windows-latest`（node 24）：验的是插件与检查在 Windows 上跑得通，运行时能力包仍只在 macOS arm64 提供。
- **`pythonBin` 留空时的回落文案说清平台**：POSIX 上的回落名是 `python3`，Windows 上是 `python`（`resolveRuntime` 交给宿主的是 `python.exe`）；两份 README 与设置卡提示同步。

### Boundaries

- 运行时能力包只在 **macOS arm64** 验证；Windows、Linux 与 macOS x64 的包状态为 `blocked`。
- `adaptive-redis` 与 `mcp` 包均已可用：`redis==8.1.0` 与 `mcp==2.3.0` 连同传递依赖（带哈希）钉在 `py/runtime-requirements.txt`，装进与 `core` 同一个 venv，官方 `scrapling-mcp` 由此可起。`integrationMode` 有 `native` / `mcp` / `official-mcp` 三档：前两档直接可用；`official-mcp` 只由 `setup` 生成条目配置，设成它既不注册原生工具也不起本插件的 server（B10 是这条条目背后的风险确认）。
- Shopify 档只在本地夹具店上验过，真实店铺未跑；official-mcp 的条目文本可生成，依赖 `mcp` 包。

## 0.1.2

这一版统一处理协议边界、sidecar 生命周期与 Windows 路径/编码三类只在真实部署里才暴露的缺陷；工具清单与设置项未增。

### Changed

- **宿主线抬到 `0.2.1-rc.3`**：`engines.dsh`、peer/dev 依赖、overrides 与 README 徽标/正文同值；shared 下限随根唯一来源投影。
- **构建脚本薄化**：host/client 构建统一走 shared 的 `lib/build-*`，产物仍落 `dist/`；CI/CodeQL/Scorecard/Dependabot 同步。
- **`dataDir` 建不出来时按 `failFastOnMissingPython` 处置**：开着拒绝加载并点明路径，关着降级为不注册任何工具，不再留下「设置卡能开、工具全没有」的空壳。
- **crawl 作业的同步异常落成拒绝**：`attachController` / `start` 在调用那一刻抛错时也走 `JOBS_UNAVAILABLE`，不再从 Promise 的声明缝里漏出宿主原样的报错。

### Fixed

- **问答边界可被页面正文伪造**：`</PAGE>`、`</ page>` 等写法能冒充闭合标签；现在按大小写与空白无关匹配，替换成不含标签语法的 〔page-close〕 / 〔page-end〕，系统提示同步改。
- **搜索后端不响应时永久挂起**：请求加 `AbortSignal.timeout` 并与调用方 signal 合并；超时原样抛出，不误报成「后端回了坏东西」。
- **sidecar 正常退出不触发收尾**：`done` 的 resolve 分支现在也走 `SIDECAR_CLOSED`，`alive`、能力缓存与在途请求不再停在陈旧状态；`onEvent` 回调抛错只记日志，不再拆掉整个常驻进程；`#starting` 只清同代；先编码后登记 pending；stdin 失效即收尾。
- **帧错误分类与序列化**：新增 `frame-too-large`；`JSON.stringify` 返回 `undefined` 的值也判帧失败，不再写出字面量 `undefined`。
- **输出预算非法时绕过截断**：`NaN`、0、负数与小数回落到 200000 字节并取整，不再把 `NaN` 传给 `TextRetainer`。
- **错误文本可能是空串或 `[object Object]`**：`asText` 对空白串回退，对数字/布尔/bigint 取 `String`。
- **属主线程停止后转交永久阻塞**：会话 worker 加 `_closed` 标记与 600 秒兜底，分别报 `NO_SUCH_SESSION` / `SESSION_CLOSED`。
- **构造中被关闭的浏览器会话跨线程 close 抛 greenlet 且被吞**：改在属主线程关闭后再停线程，墓碑与 `pop` 放在同一临界区，防会话复活。
- **capture 的会话路径漏部署代理与 `block_webrtc`**：配了代理的机器上这条路径会直连、泄露真实出口 IP；现在补 proxy，走代理时强制 `block_webrtc`。
- **Windows 管道按本地 ANSI 编码**：非 ASCII 帧编码失败会被 worker 吞掉、调用方只能等超时；stdout/stderr 强制 UTF-8。反斜杠 `bridgePath` 下 `py/` 目录解析失败，改用 `os.path.dirname`。
- **单页超过回包预算会顶破宿主切帧线**：新增 `_shrink_page` 把单页压到预算内并标 `truncated`，不再让整个 sidecar 被判成坏帧拆掉。
- **NAT64 的 /40、/48、/56 内嵌 IPv4 读取错误**：IPv4 被第 9 个字节切断，按连续 4 字节切会把私网地址读成公网；改取 5 字节窗口并剔除 u 字节。
- **Windows 系统代理的 REG_DWORD 写法 `0x1` 不被识别**，畸形端口或方括号会抛错；现在接受 `0x1`，`ValueError` 一律按「地址不可用」返回 `None`。
- **`web_fetch` 只标记 `truncated` 而不真裁**：超长正文仍会进上下文；改为 `capText` 真正头尾截断，失败保留 sidecar 错误码前缀（`URL_BLOCKED`、`SIDECAR_TIMEOUT`、`SIDECAR_UNAVAILABLE`），取消原样抛出。
- **设置卡数字输入用 `type=number` 会把 `-` 或粘贴的非数字洗成空串**，再被当成 clear 静默删掉覆盖；改为 text + `inputMode=numeric`，回显非法原文，非法时删掉该字段草稿。

### Added

- 帧错误分类 `frame-too-large` 与会话错误码 `SESSION_CLOSED`。没有新增工具或设置项。

## 0.1.1

### Fixed

- **默认 profile 下 crawl 作业必挂**：`dsh-jobs-local` 的 `servesOwner` 先看宿主那一层有没有 controller，而 web profile 把宿主那一层的 `tool-jobs` 显式 disabled。现在起作业时自挂 controller、`start()` 后立即 detach；只挂一瞬是刻意的，常驻会替全宿主打开那道闸门。
- **`planTools` 增加 jobs 维度**：后端不可用时不注册 `scrapling_crawl`，其余工具照常，并给出可读的跳过原因。
- **夹具不再让 `start` 无条件成功**：改为复刻真注册表的闸门，并用真 `LocalJobRegistry` 钉住「不带凭据的 start 被拒 / attach 后成功 / detach 后回到被拒」三态。
- **URL 准入闸门此前只被自身测试引用**：生产路径上无人构造策略对象，Host 侧 SSRF 防线实际未生效；现在 crawl/adapters 与输出环一并接上。

## 0.1.0

### Changed

- **跟上 Scrapling 0.5**：普通 Playwright 后端删除，浏览器抓取只剩 patchright；`scrapling_stealth_fetch` 并进 `scrapling_render`；`capture_xhr` 变成会话级记录，新增 `scrapling_session_network` 与 `scrapling_session_state_save` / `_load`；`extra_flags` 从「替换」改为「叠加」，本包一条都不发。
- **爬虫礼仪改成部署级 knobs**：robots、delay、并发、autothrottle、strategy、checkpoint 目录；默认值沿用上游。
- **宿主族依赖与 peer 升到 `0.2.1-rc.2`**，`engines.node >=22.12.0`；Python门禁走八步链，解释器下限 3.14 同时落在两份 README、`pyproject.toml` 与 `bridge.py` 的运行时硬闸。
- **结果行改用宿主官方 `ToolCallViewProps`**：此前自己抄的 props 把 `phase` 放在 `block` 里，结果侧字段永远不渲染；现在按顶层 `phase` 与 `result` 分支的 `block.meta` 投影。
- 补 `dsh-client-ui-tool` 与三枚 provider 作 devDependencies，修掉新检出里类型感知 lint 的 4 条 `no-unsafe-*`；清理注释里的文件行号引用。

### Fixed

- 发布链装的是 0.4 的 Scrapling 而本仓声明 `>=0.5,<0.6`，契约测试与 mypy 在 0.4 上红；发布链改为读本仓自己的声明。
- 结果行字段从不渲染的 props 形状错误。
- 官方类型自身未声明的宿主包在干净检出里使 `block` 退化成 error 类型，`tsc` 不红而类型感知 lint 红。

## 0.0.3

### Changed

- **契约测试改用上游判据**：新增 `py/tests/contract_probe.py`，把三套引擎换成记录器驱动 adapters 的真实路径，并用记录型字典问运行时「到底读了哪个键」；静态扫源码会把按表驱动的读法误判成没读。
- **写方法默认关**：新增部署开关 `allowWriteMethods`（默认 false，只走 `cordis.patch.yml`）。关着时参数表里没有 `method` / `body`，Host 与 Python 两侧各判一次。
- **系统提示的降级路按装配 scope 现问 `ctx.tools.get`**：没装浏览器或 Python 起不来时，模型不再读到一串点了就报 `UNKNOWN_TOOL` 的建议。

### Fixed

- 配代理时 stealth 的 53 条反检测启动参数被 `extra_flags` 整段冲掉；改为只加在 Playwright 侧，并用与上游 `block_webrtc` 等价的两条 flag。
- 会话路径上 `capture_xhr` / `block_ads` / `executable_path` / `cdp_url` / `locale` / `timezone_id` / `useragent` / `headless` 只在构造期生效；参数按层级分家，部署级设置从 `session.open` 发出。
- stealth 会话的 `block_webrtc` 强制开启取错代理结论，`proxyBypass=*` 时「直连却强制屏蔽」，用户明确填的 `false` 被静默盖掉；改为只认 `_make_session` 自己算出的代理。
- `requestTimeoutSeconds` / `maxUrlLength` 是发了没人读的死键（连同 `ToolSettings` 上没人读的字段删除）；22 个「Python 实现而 Host 从不发」的入参接成模型可见。
- 上游把工具参数编译成开放根对象，写意图被悄悄改成 GET；Host 侧就地抛 `WRITE_DISABLED`，Python 侧对手搓帧再拒一次。
- 非 dict/str 的 body（数组、数字）两个分支都不进，请求照发而对端收到空体；其余非 `None` 一律走 `json=`。
- 开放写方法后 `scrapling_fetch` 仍声明可并发；改为按本次调用的动词判，读并发、写串行。
- `crawlStarted` 在 `thread.start()` 之后才发，快蜘蛛可能先推 progress；改为先发帧再 start，start 抛错时摘掉占位并归还名额。
- 测试之间互相污染：并发名额那节的蜘蛛只清登记表不停 daemon 线程，进度事件写进后续用例的替身；改为按 id 逐只叫停并有界 join。

### Added

- 真站点端到端正例、真 `curl_cffi` 写方法往返、能力帧与注入一致性门禁；两份构建与 Python门禁全绿。

## 0.0.2

### Fixed

- **设置卡与结果行一起静默消失**：模块级 `inject` 只有 `["slots"]`，`apply` 却从同一个 ctx 读 `ctx.locale` 与 `ctx.configForms`；cordis 对没注入的名字抛错，异常落在 `ctx.effect` 体内只进 logger，后面的 `slots.register` 一次都没跑。现在清单交齐三枚服务，`apply` 平铺。
- **卡片值改成可订阅的 FormSource**：原先每帧读一次快照、不订阅宿主变化；现在走 `useSyncExternalStore`。
- **测试替身按声明的清单放行服务**：未注入的名字抛与宿主逐字相同的错，不再无条件交出整套服务。

## 0.0.1

### Fixed

- 会话专属执行线程：browser/stealth 的 open/fetch/close 固定在属主线程，消除 Playwright sync 的 greenlet 跨线程崩溃与 close 静默失败导致的浏览器泄漏。
- WHATWG IPv4 精确解析替换字符形态正则：八进制/整数/十六进制写法照拦，真实域名不再误杀。
- `adaptive` 自愈选择器落地 `scrapling_extract`，指纹库按 `dataDir` 写到磁盘；`cssSelector` 在 html/text 路径生效。
- sidecar 优雅关闭：dispose 发 shutdown 帧，bridge 关会话后退出。
- 会话注册表原子化、爬虫总时长上限与 `crawl.stop`、XHR 摘要脱敏、协议严格校验、截断标记合并、构建原子写；依赖升到 dsh 0.2.1-alpha.2，Python 侧 ruff/mypy 门禁。
- CI 的 Python 门禁在 hostedtoolcache 解释器上找不到 ruff；备检查工具一步把 `_env/.venv/bin` 写进 `GITHUB_PATH`。

## 0.0.1-rc.3

首个发布。把 Scrapling 的抓取能力封装成 11 个模型工具，由一个常驻 Python sidecar 驱动：静态抓取、CSS/XPath 抽取、选择器自愈、浏览器渲染与 capture_xhr、stealth 抓取、会话类工具与 Spider 爬虫、`scrapling_answer`；同时接管 `ctx.web` 的 fetch / search provider。

安全面：Host 侧 URL 闸门与 Python 侧 `guard.py` 两侧同解；`page_action`、`page_setup`、`selector_config`、`proxy`、`executablePath`、`cdpUrl` 绝不进入任何模型 schema。兼容 fake-IP / TUN 代理的 `allowSyntheticDns` 默认关；放宽只作用于解析结果，URL 里写死的 IP 字面量照旧严格判定。

产物压缩：源码注释不随包发布，`host.js` 与 tarball 明显缩小；新增门禁让压缩后的产物自己跑一遍注册计划。测试不允许 skipped；缺可选依赖报 `DEPENDENCY_MISSING` 并给出 `pip install "scrapling[rag]>=0.5,<0.6"`。
