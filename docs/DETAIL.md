# Scrapling web scraping

![Resident sidecar stack: host, SidecarClient, bridge.py, Scrapling layers, target site; the SSRF wall on the right edge.](images/architecture.svg)

## How a fetch picks its path

![Static-first, render-on-demand chain with seven special cases.](images/tool-selection.svg)

`webFetchStrategy`: `static` never renders; `auto` reads statically first and renders only when the body is under 200 characters; `browser` renders directly. Without a browser, `auto` stays static.

## Deployment values stay off the card

![Three integrationMode shapes, the five-step interpreter rule, protocol floors and MCP surface guards.](images/deploy-boundaries.svg)

`mcpToolLoading` defaults to `eager`; `on-demand` loads through `mcp__scrapling__load_tools`, and `toolLoading` shares that mode; restart after a change. The rest is in the README deployment table.

![The card in seven groups and fifty-four fields: interpreter and data, tool switches, extraction and output, browser behaviour, timeouts, network and security, page Q&A.](images/settings-card.svg)

![Two sources and seven capability packs: core, browser, search, media, documents, mcp, adaptive-redis.](images/runtime-packs.svg)

Issues and PRs: https://github.com/JayYuen666/dsh-scrapling/issues
