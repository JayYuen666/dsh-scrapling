# Scrapling 网页抓取

抓取与结构化抽取网页——JS 渲染、CSS/XPath 抽取、选择器自愈、带登录态的会话、后台爬虫与页面问答，全部由一个常驻 Python 进程提供，cookie、浏览器页面池与选择器指纹库跨请求保活。

![dsh 宿主背后一个常驻 Python sidecar：工具面、SidecarClient 与 Scrapling 各层](images/architecture.zh.svg)

## 一次抓取怎么选路径

先静态，页面逼你升级时才升级：

![工具选型：先静态、按需渲染，外加六种特殊情形](images/tool-selection.zh.svg)

内置的 `web_fetch` / `web_search` 也可以经本插件执行：两条路径共用的正文读取策略是 `webFetchStrategy`——`static` 只静态抓取；`auto` 先静态抓取，正文少于 200 字符时才渲染；`browser` 直接渲染。没有浏览器时 `auto` 保持静态抓取。网络错误与协议违例按失败返回，不把它当成渲染理由。

## 设置卡上有什么

每一枚设置项都在 **scrapling** 卡上自带说明——按用途分组，每组一项「改了会怎样」的一句话提示，语言跟随宿主。卡片就是说明本体，没有第二份清单要对读。每次调用现读的取值，改完下一次调用就生效；只在装配时读一次的，改完要让宿主重新装配。

少数卡上开关要先有部署侧的对应表态才起作用：`provideWebFetch` / `provideWebSearch` 要部署配置把 `fetchProvider` / `searchProvider` 指到本插件；会话动作与下载要 `allowBrowserActions` / `allowFileDownloads`；登录态存取要 `sessionStateDir`。

## 部署值留在卡外

它们决定插件怎么接线，而不是某次会话怎么走；只在装配时读一次，改完要重启：

- `integrationMode`——`native`（默认）把二十个工具注册给宿主；`mcp` 把同一份工具表改经 MCP 提供；`official-mcp` 两样都不做，只接上游的 `scrapling-mcp`——宿主有 `mcpManager` 时动态注册，CLI/headless 宿主则落成一条 `dsh-mcp-client` 条目。它跑在自己的进程里、用自己的会话，**不经本插件的 URL 闸门**。
- `mcpToolLoading`（默认 `eager`）同时交给动态注册与手工条目作 `toolLoading`。`on-demand` 把工具定义挡在各 agent 的工具列表之外：提示词里只列裸名与描述首行，模型经 `mcp__scrapling__load_tools` 按需加载。子代理、fork 与恢复的会话从空表开始；手工条目还要用 `setup --mode --profile` 重新生成。
- `officialMcpEnabled`（关）与 `setup` 的 `--accept-risk` 两项表态齐备才会生成官方条目——上游 server 暴露的动作不经本插件的闸门。
- `allowWriteMethods`（关）——读网页是本插件的本职，改对端状态是部署方的表态。
- 其余——浏览器二进制路径、CDP 端点、真 Chrome 与 DNS-over-HTTPS、Redis 与 adaptive 存储、爬虫礼仪、搜索端点——列在包内 README 的部署表里。

写入位置是 `cordis.patch.yml` 里本插件那一行的 `config:` 块。

## 外部依赖

Python 与 Scrapling 来自两个来源之一：`core` 能力包装好托管 CPython 3.14.9 与一个 venv（Scrapling 0.5.1 与全部钉版 wheel 都在里面），或者你把 `pythonBin` 指到自己装的解释器——插件绝不写你的系统解释器。能力包只在 **macOS arm64** 提供；其他平台上每个包都报 `blocked`，解释器真的要自己给。Chromium 来自 `python -m patchright install chromium`；`documents` 能力包补钉版的 pypdf 给 `scrapling_read_document`。搜索后端：Tavily、Brave、Serper 各要自己的 key，SearXNG 要实例地址，`bing` 与 `duckduckgo` 是公开端点，而 `auto` 只在 `searchPublicFallback` 打开后才会碰公共引擎。

失败都有名字，不会被藏起来：`SIDECAR_*`、`INSTALL_*`、`SEARCH_AUTH`、`JOBS_UNAVAILABLE`、`SESSION_STATE_DISABLED`、`OFFICIAL_MCP_DISABLED`、`RISK_NOT_ACCEPTED`。MCP token 只从宿主环境变量 `DSH_SCRAPLING_MCP_TOKEN` 读——绝不从 profile 文件读，那是明文。

## 更多细节

sidecar 协议、能力包安装器内幕、代理解析顺序、安全模型与完整的部署表都在包内 README（`README.md` / `README.zh-CN.md`）。

## 反馈

欢迎提 issue 与 PR：[https://github.com/JayYuen666/dsh-scrapling/issues](https://github.com/JayYuen666/dsh-scrapling/issues)。

插件起不来时请附上 dsh 宿主版本、profile 安装形态与浏览器控制台那行报错。`missed the module table` 这一句尤其有用：它说明 shared 客户端供应行有没有被物化。
