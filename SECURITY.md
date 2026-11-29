# Security Policy / 安全策略

## Supported versions / 受支持的版本

Only the latest published version on npm receives security fixes; the host support window (`engines.dsh`) rolls with it. / 只有 npm 上的最新发布版会收到安全修复；`engines.dsh` 声明的宿主支持窗口随它滚动。

## Reporting a vulnerability / 报告漏洞

Please report security issues privately through GitHub's private vulnerability reporting for this repository (<https://github.com/JayYuen666/dsh-scrapling/security/advisories/new>) — do **not** open a public issue with exploit details. / 安全问题请通过本仓库的 GitHub 私密漏洞上报提交（勿带利用细节开公开 issue）。

Include: the dsh host version, the profile install shape, the tool / settings involved, and a minimal reproduction. / 请附上：dsh 宿主版本、profile 安装形态、涉及的工具或设置项，以及最小复现。

## Scope / 范围

- The SSRF URL gate (host side in `lib/url-policy.ts`, Python side in `py/guard.py`) and its documented gaps. Known gaps are stated in the README's Security section; a report that a documented gap is exploitable is still welcome, with context. / SSRF 出站闸门及其文档写明的缺口（README 的 Security 一节）。文档已声明的缺口如可被利用，仍欢迎带上下文报告。
- The MCP server surface (`integrationMode: mcp`): loopback binding, body limits, bearer-token handling.
- The installer and CLI (`bin/dsh-scrapling.mjs`): offline assets, hash checks, URL redaction.
- Secrets exposure through logs, error text, capability frames, or artifacts.

## What is out of scope / 不在范围内

- Issues that require a deployment config that deliberately disables a guard (`allowedHosts` pointed at internal hosts, `allowWriteMethods: true`, `syntheticDnsRanges`, `officialMcpEnabled` without reading the risk statement).
- The upstream `scrapling-mcp` server's own tool surface in `official-mcp` mode — it is upstream's process and tool set, and the README already states it runs without this plugin's guard.

## Hardening notes / 加固说明

The MCP server binds loopback only and is unauthenticated unless `DSH_SCRAPLING_MCP_TOKEN` is set; startup prints a stderr notice to that effect. Deployments that expose it beyond loopback must set the token. / MCP server 只绑回环，未设 `DSH_SCRAPLING_MCP_TOKEN` 时无鉴权（启动时 stderr 有告知）；端口要出本机就必须设 token。
