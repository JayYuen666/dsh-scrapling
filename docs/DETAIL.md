# Scrapling web scraping

Fetches and extracts web pages — JavaScript rendering, CSS/XPath extraction with self-healing selectors, sessions with login state, a background crawler and page question-answering — all served by one resident Python process whose cookies, browser pages and selector fingerprints stay alive across every call.

![One resident Python sidecar behind the dsh host: the tool surface, SidecarClient, and the Scrapling layers](images/architecture.svg)

## How a fetch picks its path

Start static, escalate only when the page demands it:

![Tool selection: static first, render on demand, and six special cases](images/tool-selection.svg)

The built-in `web_fetch` / `web_search` can also run through this plugin: the shared reading strategy is `webFetchStrategy` — `static` never renders; `auto` reads statically first and renders only when the body is under 200 characters; `browser` renders directly. Without a browser, `auto` stays static. Network and protocol failures remain failures instead of triggering rendering.

## What the card covers

Every settings field explains itself on the **scrapling** card — grouped by purpose, each with a one-line "what changes if you edit this", in the host's language. The card is the reference; there is no second list to cross-read. Values read on every call take effect on the next tool call; values read once at assembly need the host assembled again.

A few card switches pair with a deployment-side setting before they do anything: `provideWebFetch` / `provideWebSearch` need `fetchProvider` / `searchProvider` pointed at this plugin, session actions and downloads need `allowBrowserActions` / `allowFileDownloads`, and login-state save / load needs `sessionStateDir`.

## Deployment values stay off the card

They wire the plugin rather than steer a session, are read once at assembly, and changing one means a restart:

- `integrationMode` — `native` (default) registers the twenty tools with the host; `mcp` serves the same tool table over MCP instead; `official-mcp` registers neither and hooks the upstream `scrapling-mcp` server — dynamically via `mcpManager`, or as a `dsh-mcp-client` entry on CLI/headless hosts. It runs in its own process with its own sessions and **without this plugin's URL guard**.
- `mcpToolLoading` (default `eager`) reaches both dynamic registration and manual entries as `toolLoading`. `on-demand` keeps tool definitions out of each agent's tool list; the prompt catalogs raw names plus description first lines, and `mcp__scrapling__load_tools` loads only what the calling agent needs. Subagents, forks and resumed sessions start empty; manual entries must also be regenerated with `setup --mode --profile`.
- `officialMcpEnabled` (off) plus the `setup` `--accept-risk` flag are both required before an official entry is generated, because the upstream server exposes actions this plugin's guard does not see.
- `allowWriteMethods` (off) — reading pages is this plugin's job; changing remote state is a deployment statement.
- The rest — browser binary path, CDP endpoint, real-Chrome and DNS-over-HTTPS, Redis and adaptive storage, crawler politeness, search endpoints — is listed in the package README's deployment table.

Write them in the `config:` block of this plugin's row in `cordis.patch.yml`.

## What it needs from outside

Python and Scrapling come from one of two places: the `core` capability pack installs a managed CPython 3.14.9 and a venv holding Scrapling 0.5.1 and every pinned wheel, or you point `pythonBin` at an interpreter you built yourself — the plugin never installs into your system interpreter. Capability packs exist only on **macOS arm64**; on any other platform every pack reports `blocked` and the interpreter really is yours to provide. Chromium comes from `python -m patchright install chromium`; the `documents` pack adds pinned pypdf for `scrapling_read_document`. Search backends: Tavily, Brave and Serper need their own key, SearXNG needs an instance URL, `bing` and `duckduckgo` are public, and `auto` only reaches a public engine once `searchPublicFallback` is on.

Failures are named, not hidden: `SIDECAR_*`, `INSTALL_*`, `SEARCH_AUTH`, `JOBS_UNAVAILABLE`, `SESSION_STATE_DISABLED`, `OFFICIAL_MCP_DISABLED`, `RISK_NOT_ACCEPTED`. An MCP token is read from `DSH_SCRAPLING_MCP_TOKEN` in the host's environment only — never from the profile file, which is plain text.

## Further detail

The sidecar protocol, capability-pack installer internals, the proxy resolution order, the security model and the full deployment table are in the package README (`README.md` / `README.zh-CN.md`).

## Feedback

Issues and pull requests are welcome: [https://github.com/JayYuen666/dsh-scrapling/issues](https://github.com/JayYuen666/dsh-scrapling/issues).

If a plugin fails to boot, include the dsh host version, the profile install shape, and the browser console line. The `missed the module table` line is especially useful: it tells us whether the shared client row was materialized.
