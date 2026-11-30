# Scrapling 网页抓取

![常驻 sidecar 分层栈：宿主、SidecarClient、bridge.py、Scrapling 各层、目标站点；右缘 SSRF 边墙。](images/architecture.zh.svg)

## 抓取策略

![先静态、按需渲染的判据链与七种特殊情形。](images/tool-selection.zh.svg)

`webFetchStrategy`：`static` 只静态；`auto` 先静态，少于 200 字符才渲染；`browser` 直接渲染。没有浏览器时 `auto` 保持静态。

## 部署值留在卡外

![三种 integrationMode、解释器五档解析、协议地板与 MCP 面守卫。](images/deploy-boundaries.zh.svg)

`mcpToolLoading` 默认 `eager`，`on-demand` 经 `mcp__scrapling__load_tools`；`toolLoading` 共用这一档，改完重启。其余部署表见 README。

![设置卡七组五十四字段：解释器与目录、工具开关、抽取与输出、浏览器行为、超时与回收、网络与安全、页面问答。](images/settings-card.zh.svg)

![两个来源与七块能力包：core、browser、search、media、documents、mcp、adaptive-redis。](images/runtime-packs.zh.svg)

问题与 PR：https://github.com/JayYuen666/dsh-scrapling/issues
