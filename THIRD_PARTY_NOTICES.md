# Third-party notices

本包自身编写的代码以 MIT 发布，见 [`LICENSE`](./LICENSE)。本文件记录**与第三方的边界**：
哪一部分来自第三方、在什么意义上「来自」，以及本包自身代码与第三方代码的分界在哪里。

## 结论：随包分发的第三方内容有三处

`py/`、`lib/`、`host.ts`、`src/` 下全部是本仓原创代码，不含任何第三方源码、词表或文案。
Scrapling 及浏览器引擎都是**运行期依赖**——本包调用它们暴露的接口，其中反注入清洗用的
`Convertor._strip_noise_tags` 与 `Convertor._sanitize_for_ai` 是上游的私有下划线方法，不在上游文档
里（见「机制与接口来源」）。它们不由本包分发，许可文本也随各自的包走，本文件不重复。

随包分发的第三方内容有三处：**图标**（`icon.svg`，Scrapling 官方标记，BSD 3-Clause）、
**CLI 单文件产物内联的 zod**（`bin/dsh-scrapling.mjs`，MIT）与**同一产物内联的
`ipaddr.js`**（MIT）。本包在下方保留各自的版权与许可声明。

## 图标：Scrapling 官方标记

- 上游项目：`Scrapling`
- 上游仓库：https://github.com/D4Vinci/Scrapling
- 上游资源：https://scrapling.readthedocs.io/zh-cn/latest/assets/logo.png（486×480 PNG，带 alpha）
- 上游许可：BSD 3-Clause，Copyright (c) 2024 Karim shoair

`icon.svg` 的图形**全部来自这张官方标记**：形状与 alpha 通道逐像素同源，没有重新绘制的部分。
本包只做了一件渲染期的事——把官方图拆成「本体」与「高光」两张遮罩分别上色：本体取
`currentColor`（跟随 DSH 导航行的前景色，深色主题为浅色、浅色主题为深色），高光保留官方绿
（`#B3FB2A`，取自官方图的眼睛与吸盘）。这样两种主题下都与官方标记一致，而形状本身一个像素
都没改。同一份遮罩字节也内联在 `client.js` 里，作为设置页导航图标的 `mask-image`。

BSD 3-Clause 允许再分发与修改，唯一的实质义务是保留版权声明与本许可条件——也就是这一节。
以下是许可正文：

```text
BSD 3-Clause License

Copyright (c) 2024, Karim shoair
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.

2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.

3. Neither the name of the copyright holder nor the names of its
   contributors may be used to endorse or promote products derived from
   this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```

## CLI 单文件产物内联的 zod

- 上游项目：`zod`
- 上游仓库：https://github.com/colinhacks/zod
- 上游许可：MIT，Copyright (c) 2020 Colin McDonnell
- 版本：伞根 catalog 4.6.7（`package.json` 写作 `catalog:`）

`bin/dsh-scrapling.mjs` 由 `build-cli.mjs` 用 rolldown 打成单文件、只外置 `node:` 内置模块，
因此 zod 的实现被内联进该产物；`client.js` 按宿主 `PLATFORM_MODULES` 外置 zod。
所以 zod 既是运行期依赖，也是 CLI 产物里的一份第三方代码，此处保留其版权与许可声明。

## CLI 单文件产物内联的 ipaddr.js

- 上游项目：`ipaddr.js`
- 上游仓库：https://github.com/whitequark/ipaddr.js
- 上游许可：MIT，Copyright (C) 2011-2017 whitequark <whitequark@whitequark.org>
- 版本：2.5.0（`package.json` 精确钉版）

`lib/installer.ts` 通过 `lib/url-policy.ts` 的 `redactUrlSecrets` 间接引用本包，而 CLI 的单文件
产物同样只外置 `node:` 内置模块，因此 `ipaddr.js` 的实现也被内联进 `bin/dsh-scrapling.mjs`。
host 侧的 `host.js` / `client.js` 仍把它当普通运行期依赖，不重复打包。

```text
Copyright (C) 2011-2017 whitequark <whitequark@whitequark.org>

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
```

## 机制与接口来源：Scrapling

- 上游项目：`Scrapling`
- 上游仓库：https://github.com/D4Vinci/Scrapling
- 上游许可：BSD 3-Clause，Copyright (c) 2024 Karim Shoair
- 验证版本：0.5.4

本包**使用**而非**包含**以下接口：

| 接口 | 用途 |
| --- | --- |
| `Fetcher` / `StealthyFetcher` / `FetcherSession` / `StealthySession` / `RemoteSession` / `Selector` / `Spider` / `SessionManager` | 各工具的抓取与抽取实现 |
| `Convertor._strip_noise_tags`、`Convertor._sanitize_for_ai` | 反注入清洗；`html` 路径的输出不再是字节级原始文档，代价在此 |

这些都不是稳定 API 面。README 把 Scrapling 版本上界钉在 `0.6` 之前，正是为了守住这一组接口：
装到范围外时守卫照常运行，但反注入清洗与爬虫链路可能不按文档描述工作。

## 运行期依赖

运行期依赖的许可由各自包随包分发，本包不重复其文本：

| 依赖 | 版本 | 许可 | 引入方 |
| --- | --- | --- | --- |
| `@jayyuen66/dsh-plugin-shared` | catalog（根 ^0.3.12） | MIT | 设置卡的共享组件供应行与 shared 子路径 |
| `@deepseek-ai/dsh-output-retention` | 0.4.1-alpha.2 | MIT | 无状态文本留存工具，`host.js` 按值导入 |
| `@deepseek-ai/dsh-typert-protocol` | 0.4.1-alpha.2 | MIT | 无状态 Remote 元数据声明库，`host.js` 按值导入 |
| `@deepseek-ai/schemastery` | 3.21.1-alpha.3 | MIT | 宿主 fork 的运行时校验器，设置 schema 按值导入 |
| `scrapling` | 0.5.4 | BSD-3-Clause | Python sidecar |
| `pypdf` | 7.4.2 | BSD-3-Clause | 可选 `documents` 能力包的 PDF 文本读取 |
| `browserforge` | 2.1.0 | MIT | Scrapling 静态抓取的浏览器头生成 |
| `apify-fingerprint-datapoints` | 0.17.0 | Apache-2.0 | browserforge 的指纹数据 |
| `playwright` | 1.66.1 | Apache-2.0（Microsoft） | 网络守卫 |
| `playwright-blocker` | 1.2.0 | BSD-3-Clause | Scrapling 浏览器引擎的请求拦截（广告与私网判定） |
| `patchright` | 1.64.4 | Apache-2.0（Microsoft，patch 由 Kaliiiiiiiiii-Vinyzu 提供） | 浏览器渲染与网络守卫 |
| `@modelcontextprotocol/sdk` | 1.32.3 | MIT | `lib/mcp-server.ts` 的 MCP server 实现 |
| `ipaddr.js` | 2.5.0 | MIT | Host 侧 URL 策略的地址分类；CLI 单文件产物也内联了它 |
| `fs-native-extensions` | 1.6.0 | Apache-2.0 | `lib/installer.ts` 的安装锁：OS 级 `flock`/`LockFileEx` 互斥，进程退出自动释放 |
| `zod` | catalog（伞根 4.6.7） | MIT | Host 侧 `lib/runtime.ts` / `lib/sidecar.ts` 的形状校验走本包 dependencies 里的 zod；设置卡 `src/runtime-reader.ts`、`src/settings-card.ts` 的 strict codec 由宿主 `PLATFORM_MODULES` 提供；CLI 单文件产物内联 |

其余随 venv 安装的固定版本（含 `click`、`protego`、`curl_cffi`、`lxml` 等）见
`py/runtime-requirements.txt`，每一行都带 SHA256；可选 pypdf 单独钉在
`py/documents-requirements.txt`，同样带 wheel 的 SHA256；本文件不复述整张表。

## 运行时下载的资产（不随 npm 分发）

安装器按需下载下面两项到 `dataDir/runtime`，它们**不在 npm tarball 内**，因此不属于本包
分发的第三方内容。这条下载路径只在 macOS arm64 与 Windows x64 上走到：`lib/installer.ts`
的 `installCapabilityPack` 先判平台，其余平台在任何下载之前抛 `INSTALL_PACK_BLOCKED`；
`runtime-manifest.json` 收录 `darwinArm64` 与 `win32X64` 两份资产，另列出未验证的平台。

- **Python 3.14.11**：来自 `astral-sh/python-build-standalone` 的
  `cpython-3.14.11+20261215-aarch64-apple-darwin-install_only.tar.gz`（macOS arm64）与
  `cpython-3.14.11+20261215-x86_64-pc-windows-msvc-install_only.tar.gz`（Windows x64）；
  URL、体积与 SHA256 钉在 `runtime-manifest.json`，下载后先校验再解压。
- **完整 Chromium**：由 `patchright install chromium` 从 Playwright 的 CDN 下载；不含
  `--only-shell`，因为 headless shell 的组件不足以跑 `StealthyFetcher`（V2）。

许可文本随这两个上游产物各自提供；本包只负责下载、校验与写到磁盘。

`patchright` 是 Playwright 的补丁分支，与 `playwright` 并存安装：两者是不同的 Python 包，
本包按能力探测判断浏览器抓取能不能用。

## Peer dependencies supplied by the host

这些包由 dsh 宿主提供，不随本包分发；范围与 `package.json` 的 `peerDependencies` 逐项一致。

| 包 | 声明范围 |
| --- | --- |
| `@deepseek-ai/dsh` | ^0.4.1-alpha.2 |
| `@deepseek-ai/dsh-auxiliary-model` | ^0.4.1-alpha.2 |
| `@deepseek-ai/dsh-error` | ^0.4.1-alpha.2 |
| `@deepseek-ai/dsh-tools` | ^0.4.1-alpha.2 |
| `@deepseek-ai/dsh-web` | ^0.4.1-alpha.2 |
| `react` | ^19.3.1 |
| `react-dom` | ^19.3.1 |

产物里 `host.js` 运行期按值 import 的是七枚：`@deepseek-ai/dsh-auxiliary-model`、
`@deepseek-ai/dsh-error`、`@deepseek-ai/dsh-output-retention`、`@deepseek-ai/dsh-tools`、
`@deepseek-ai/dsh-typert-protocol`、`@deepseek-ai/dsh-web` 与 `@deepseek-ai/schemastery`。
其中 `dsh-output-retention`、`dsh-typert-protocol` 与 `schemastery` 是无状态工具，作为普通
`dependencies` 安装；`dsh-auxiliary-model`、`dsh-error`、`dsh-tools` 与 `dsh-web` 需要共享宿主
实例，留在 `peerDependencies`。`@deepseek-ai/dsh` 是宿主版本与装配锚点。其余 `@deepseek-ai/*`
只用于类型检查、集成测试、CLI 与装配校验（含 `dsh-llm`），精确钉在 `devDependencies`，
本仓发布产物没有对它们的运行期 import。

## Client externals

`client.js` 的外置清单与 `build-client.mjs` 的 `CLIENT_EXTERNALS` 逐项一致：

| 说明符 | 供应方 |
| --- | --- |
| `react` | 宿主 `PLATFORM_MODULES` |
| `react/jsx-runtime` | 宿主 `PLATFORM_MODULES` |
| `react-dom` | 宿主 `PLATFORM_MODULES` |
| `react-dom/client` | 宿主 `PLATFORM_MODULES` |
| `zod` | 宿主 `PLATFORM_MODULES` |
| `@jayyuen66/dsh-plugin-shared/client` | `cordis.patch.yml` 插入的固定 id `dsh-plugin-shared` 供应行 |

shared 只外置精确的 `/client` 子路径；其余 shared 子路径仍由构建器内联。
