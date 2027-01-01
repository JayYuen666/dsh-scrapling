<p align="center">
  <img src="https://cdn.jsdelivr.net/gh/JayYuen666/dsh-scrapling@main/icon.svg" width="96" height="96" alt="dsh-scrapling logo" />
</p>

<h1 align="center">dsh-scrapling</h1>

<p align="center"><em>Scrapling web scraping for dsh: JavaScript rendering, structured extraction and a background crawler, behind one resident Python sidecar.</em></p>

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
  <a href="./README.zh-CN.md"><img src="https://img.shields.io/badge/lang-简体中文-658EFF?style=flat-square" alt="简体中文" /></a>
</p>

**A web-scraping extension for [dsh](https://github.com/deepseek-ai/deepseek-harness): [Scrapling](https://github.com/D4Vinci/Scrapling) as agent tools — JavaScript rendering, CSS/XPath extraction with self-healing selectors, sessions with login state, a background crawler and page Q&A. You supply the interpreter and the browser engine; native tool execution uses one resident Python process.**

## What it does

dsh ships `web_fetch` and `web_search`. The built-in `web_fetch` is deliberately honest and minimal: a plain HTTP(S) GET with no JavaScript execution and an honest User-Agent. That is a good default — and it means a single-page application yields only its loading shell. Measured on a page whose content exists only after JavaScript runs:

| Pipeline | Text obtained |
|---|---|
| raw HTML to text (no JS) | `SPA Shell / LOADING_PLACEHOLDER` |
| `Fetcher` (curl_cffi, still no JS) | `SPA Shell / LOADING_PLACEHOLDER` |
| browser render (patchright) | full rendered DOM, Markdown table, structured rows |

![Architecture: dsh host — plugin — resident Python sidecar — SSRF-gated fetch](docs/images/architecture.svg)

This package adds what the built-ins structurally cannot do:

- **Browser rendering** — JavaScript execution via patchright.
- **Structured extraction** — CSS/XPath selection returning data, not a wall of Markdown.
- **Self-healing selectors** — Scrapling's `adaptive` mode relocates an element after the site's markup changes; a selector that returns `None` after a class rename returns the relocated element with `adaptive` on.

In native and built-in `mcp` modes, tool calls run against **one long-lived Python process**; `official-mcp` starts the official MCP server as a separate Python process. Persistence keeps cookies, page pools and the fingerprint database available across calls. Tools are registered **conditionally**; only tools whose required runtime is available are registered, so the model does not see tools that cannot execute. Every tool renders its result row through the official tool-call view slot. `scrapling_answer` is the only tool that spends **another model call**.

## Install

```sh
dsh plugin --profile web add @jayyuen66/dsh-scrapling
```

Remove with `dsh plugin --profile web remove @jayyuen66/dsh-scrapling`. The package is on the public npm registry, so installation needs no credentials and no scoped-registry line.

- **Requires Node.js `^24.22.3 || >=26.13.1`.** The declared range matches the host's Node support range (24.22.3 or newer in the 24.x line, or 26.13.1 or newer), not the Node 22.18 type-stripping line; a runtime outside it is outside the support window. The host's own range still governs whether the host starts.
- **Requires host `dsh` at the `0.4.1-alpha.2` line or later.** The requirement the host actually reads is `engines.dsh` (`^0.4.1-alpha.2`), and it decides alone; a host outside that window is refused and needs the explicit risk grant `dsh plugin --profile <p> allow-version <pkg>@<ver> --dsh-version <exact> --accept-risk`. The support window rolls, so the version number in this bullet is not a standing promise.
- **Requires Python 3.14+ with Scrapling installed** — named by `pythonBin`, or found by the fixed chain (managed venv on macOS arm64 / Windows x64 → repository `_env/.venv` in a source checkout → `python3`/`python` on `PATH`). Whichever one is chosen is logged at load time, and a missing Scrapling reports an error carrying the install line to copy:

```sh
pip install "scrapling[rag]>=0.5.4,<0.6"
python -m patchright install chromium
```

- **Why `rag` and not `fetchers`:** `rag` is `fetchers` plus `markdownify`, and the default `extractionType` is `markdown` — with plain `fetchers` the first fetch raises `ModuleNotFoundError` at the Markdown conversion.
- **Version range:** developed and verified against Scrapling **0.5.4**, through interfaces that are not stable API surface (`Selector`, `Spider`, `SessionManager`, and the converter's noise-stripping helpers). The upper bound is pinned below `0.6`.
- **Without the installer, the browser engine is yours.** The optional CLI can install the verified macOS arm64 / Windows x64 set; the plugin itself downloads nothing at load time. Without a browser it simply does not register the browser-dependent tools.
- **Host packages follow the official split.** Stateless dsh runtime tools (`@deepseek-ai/schemastery`, `@deepseek-ai/dsh-output-retention`, `@deepseek-ai/dsh-typert-protocol`) are ordinary `dependencies`; packages whose runtime instances must be shared with the host (`@deepseek-ai/dsh-auxiliary-model`, `@deepseek-ai/dsh-error`, `@deepseek-ai/dsh-tools`, `@deepseek-ai/dsh-web`), the bare `@deepseek-ai/dsh` compatibility peer, and optional `react` / `react-dom` are `peerDependencies`. `test/publish-manifest.test.ts` asserts that no host package body is inlined and every value-imported host package is supplied by either group. Packages used only for types, tests, the local CLI or assembly checks (including `@deepseek-ai/dsh-llm`) stay pinned in `devDependencies`.
- **The artifact is ESM-only and never committed** — `prepack` rebuilds it, so what ships is always what the current source produces.

### Shared version floor

This package declares `^0.3.12` (shared `0.3.12` is the first release on the host `0.4.1-alpha.2` line). This release imports `remoteServiceKey` from `./client`, first exported in shared `0.3.8`; shared `0.3.12` is aligned with the host `0.4.1-alpha.2` line and the umbrella catalog carries `^0.3.12`. A lower `overrides` pin installs a copy without the names the sources import, and the host reports `N entries did not activate` with `does not provide an export named ...` at boot — the package installs fine and never loads, and single-repository CI cannot see it.

Bundle order decides it too: when several bundles insert the same `dsh-plugin-shared` row, the first bundle in `dsh.profile.bundles` that declares the dependency decides which copy loads. Keep that copy at or above the declared version, and upgrade mixed old/new plugin sets together. From this release on, the client stylesheets (`meta.stylesheets`), `ProgressBar` and the save-path `useInvalidFields.clear({ guard })` need `0.3.4` or later, and `./tool/gates` used by `scripts/gates.mjs` is not in `0.3.3`.

## Runtime packs (macOS arm64, Windows x64)

The package ships `bin/dsh-scrapling.mjs`. It installs the ability packs into `dataDir/runtime` (default `~/.dsh-scrapling`) — never into system Python and never into the user's Playwright cache. There is **no `postinstall`**; nothing is downloaded when the plugin loads.

```sh
dsh-scrapling setup --feature core --apply
dsh-scrapling setup --feature browser --apply
dsh-scrapling setup --status
```

- `core` installs managed Python 3.14.11, Scrapling 0.5.4 and its pinned wheels; `browser` adds the full Chromium build. `search`, `media`, `documents`, `mcp` and `adaptive-redis` use `core`'s venv. `documents` additionally installs pinned pypdf 7.4.2. The pinned `mcp` 2.4.1 package and Scrapling's `scrapling-mcp` entry are already in `runtime-requirements.txt`; installing or repairing the `mcp` feature runs the shared core dependency installation and records the feature state. `adaptive-redis` uses the pinned `redis` client in the same requirements file. The settings card reports each pack as `ready`, `missing`, `corrupt` or `installing` and can start the same install / repair / cancel actions as a background job.
- `--feature` is a dry run by default; `--apply` writes. `--repair` re-installs without touching user data, and `--uninstall <pack> [--purge]` removes runtime files.
- **After upgrading this plugin from an older release, repair the `core` pack** (`dsh-scrapling setup --feature core --repair --apply`): an existing venv keeps the Scrapling and `lxml` versions it was built with. Status checks the executable interpreter and the pinned distribution directories; a ready marker whose pinned metadata is missing or changed is reported as `corrupt`. Status does not execute the sidecar or recheck wheel hashes after installation.
- `--offline <dir>` installs with no network at all (Python archive + a hash-locked `wheels/` directory); a missing asset fails as `INSTALL_OFFLINE_ASSETS` instead of silently going online. `setup --status --profile <dir>` reads that profile's `pythonBin` / `dataDir` and reports the packs for that directory.
- **macOS arm64 and Windows x64** ship managed interpreters with verified Python 3.14.11 assets. Linux and macOS x64 are still blocked: every pack reports `blocked` and the installer refuses rather than guessing an asset path.

## Verify it is live

1. **The layer is mounted.** `dsh --profile web --dump-config` shows this package's layer line. That command is **not read-only** (it rewrites the profile's root assembly file); read stdout **and** stderr separately, and accept both `# == <layer>` and `# == <layer>, patched by <path>`.
2. **The startup log names the interpreter and the plan.** One line prints the probed capabilities and how many of the tools registered; the chosen interpreter path is logged at load.
3. **The settings card renders** on the plugin detail page, grouped by purpose; toggling a value enables Save, and the write returns 200.
4. **A tool round-trip.** Ask the model to fetch a JavaScript-heavy page: the result row renders in the chat through the official tool-call view. On a machine without a browser the render / capture_xhr tools are absent from the model's tool list and their guidance is gone from the skill body too — that absence is the conditional registration working, not a failure. If **every** tool is missing, the sidecar did not start: the startup log names the chosen interpreter, and a missing Scrapling carries the `pip install` line to copy.

## What it does not provide

- **It is not a search engine.** Discovery uses one of seven concrete backends, or `searchBackend: auto` to pick from the configured discovery paths. Six run in the Python sidecar; `deepseek` runs in Host through optional `ctx.deepseekAuth`. A selected backend without credentials reports `SEARCH_AUTH` instead of silently switching.
- **The npm tarball bundles no interpreter or browser.** They come from your machine or from the optional CLI installer; missing pieces remove the matching tools instead of being fetched at load time.
- **It adds no HTTP route on the host side.** The one socket that really listens is the MCP server under `integrationMode: mcp`, bound to `127.0.0.1`: any other path gets 404, a declared body over 1 MiB gets 411/413, and the bearer token is read only from `DSH_SCRAPLING_MCP_TOKEN` — with no token set, startup prints a stderr notice that the endpoint is unauthenticated and reachable from any local process.
- **It adds no dsh subcommand.** The package's own `dsh-scrapling` CLI manages runtime packs and the manual half of the MCP hookup (`setup --mode native|mcp|official-mcp`, `doctor --mode`).

## Enabling it in dsh

- `dsh.bundle.patch` points at `cordis.patch.yml`, which carries a `- id: dsh-plugin-shared` supplier row (keep it enabled; disabling it removes the cards' shared component supply) plus the `- id: scrapling` entry with the **bare package name**. The card components come from the shared client row, externalized as `@jayyuen66/dsh-plugin-shared/client`; the host module table provides `react`, `zod` and that shared row.
- The same patch carries `- id: auxiliary-model-scrapling-answer` (`@deepseek-ai/dsh-auxiliary-model/slot`), which registers the live preference row for the `scrapling-answer` auxiliary-model task.
- The client half registers the settings card (keyed by the bundle package name), the sidebar settings section, a `conversation.session.panel.section` runtime summary, one result row per tool on `tool.call.toolview` (drawn with the official tool-call view props), and — when the host renders the slot — a runtime-readiness note appended to the `conversation.hero.headline` default headline. The hero note is omitted when runtime status cannot be read.
- The settings namespace is the entry id `scrapling`; precedence is settings-card value > registration-line `config:` > schema default. Setting a field back to its default saves a **clear-override**, not a write of the same value.
- Most card values are read per call, so a saved change reaches the **next tool call**. That includes `pythonBin`, `dataDir`, the timeout pair, and the URL-gate / sidecar-environment values: a launch-settings change retires and relaunches the sidecar on the next call, and guard / proxy values are pushed to the running Python process before the call. The values still fixed at assembly need a host restart: the sixteen tool switches, `provideWebFetch` / `provideWebSearch`, and `failFastOnMissingPython`.
- Disabling a tool also removes its guidance, in two layers: the **resident section is a single summary** carried as `guidance` on every tool definition, while the sixteen per-tool lines are registered as a virtual skill `scrapling`. The host renders the section only while the viewing scope still resolves at least one of those definitions — which covers native declarations, PTC program bindings, `restrict()` and shadowing alike. In `mcp` and `official-mcp` the plugin registers the same summary as a plain section itself.
- `scrapling_crawl` registers its own job kind, so `job_list` labels its jobs as crawls rather than shell jobs.

## The tools

Twenty tools, behind sixteen settings switches (the nine session tools share five of those switches), all exercised by the test suite:

| Tool | Backend | Needs a browser | Concurrency |
|---|---|---|---|
| `scrapling_fetch` | `Fetcher` (curl_cffi) | no | concurrent; write verbs are serialised once `allowWriteMethods` is on |
| `scrapling_extract` | `Selector` + CSS/XPath + `adaptive` | no | concurrent |
| `scrapling_locate` | text / regex / similar-element lookup; returns generated selectors | no | concurrent |
| `scrapling_links` | `LinkExtractor` plus next-page candidates | no | concurrent |
| `scrapling_render` | `StealthySession` (patchright) | yes | serialised; the anti-detection switches (`solveCloudflare` / `hideCanvas` / `blockWebrtc`) live here |
| `scrapling_capture_xhr` | one throwaway session, page-level recording | yes | serialised |
| `scrapling_session_open` / `scrapling_session_fetch` / `scrapling_session_network` / `scrapling_session_state_save` / `scrapling_session_state_load` / `scrapling_session_list` / `scrapling_session_close` | Scrapling session classes | browser sessions only | serialised |
| `scrapling_session_read` | current DOM text or AI-mode ARIA snapshot of a browser session page | yes | serialised |
| `scrapling_session_act` | structured actions, including selector/coordinate drag, on a session page (deployment gate) | yes | serialised |
| `scrapling_download` | byte download into `dataDir/downloads` (deployment gate) | no | concurrent |
| `scrapling_read_document` | streamed PDF text via optional pypdf | no | concurrent; defaults to 20 MiB / first 200 pages (truncated) / 200000 UTF-8 bytes |
| `scrapling_screenshot` | PNG/JPEG screenshot handed to the attachment service | yes | serialised |
| `scrapling_crawl` | Scrapling Spider framework (`content` / `sitemap` / `feed` / `shopify`) as a job | no | serialised |
| `scrapling_answer` | any fetch path plus `ctx.llm` | with `render: true` | serialised |

![Tool selection: static first, render on demand, and seven special cases](docs/images/tool-selection.svg)

![Deployment shapes and boundaries: three integrationMode forms, the five-step interpreter rule, protocol floors, and MCP surface guards](docs/images/deploy-boundaries.svg)

- **Quotas.** At most 8 open sessions (3 of them browser sessions), 2 crawls in flight, per-page bodies clipped by `*MaxOutputChars`, 8 MB per protocol frame, 16 queued frames. A ceiling answers with a specific code (`SESSION_LIMIT` / `CRAWL_BUSY` / `BAD_FRAME`) the model can back off from.
- **`scrapling_crawl` returns a job id immediately.** Watch it with `job_list`, read it with `job_output`, stop it with `job_kill`; a profile without a jobs registry simply does not register it. The crawl has a wall-clock ceiling (`crawlMaxRuntimeSeconds`) and never leaves the start domain.
- **`scrapling_crawl` inputs follow the mode.** In `sitemap` mode, `sitemapAlternateLinks: true` also emits sitemap entries' `<link href>` alternates. In `feed` mode, `feedNamespaces` maps an XML prefix to its namespace URI when `itertag` uses that prefix; a non-empty map is rejected on CSV feeds, and an undefined prefix is `BAD_ARGS`.
- **`scrapling_links` can rewrite candidates before filtering.** `process` is an ordered array of at most 32 steps; each step is `{ pattern, replacement }` or `{ pattern, drop: true }` and patterns are capped at 2048 characters. Steps run after URL resolution and before allow/deny/extension filters; a dropped or emptied URL is omitted. Next-page candidates are matched against the same rewritten form. Invalid shapes or regular expressions are `BAD_ARGS`.
- **`scrapling_answer` fetches the page first, then hands the text plus your question to a model.** The task `scrapling-answer` (labelled "Page answers") is registered with the host's auxiliary-model service; its preference — follow primary (default), the shared auxiliary model, or a fixed route — is resolved on every call. When the task follows primary, the model is the one the current session is already using by default; pin `answerProvider` / `answerModel` to route page-reading elsewhere. When the host exposes a model catalog and that catalog is non-empty without the resolved route, the call is refused up front with `ANSWER_MODEL_UNKNOWN` naming the provider and model; an empty, unreachable or throwing catalog never blocks a request. Page text is **untrusted input** — the prompt frames it explicitly as data, but that defence is prompt-level: it lowers the risk, it does not remove it.

### Extraction and budget contract

- `maxContentChars` on `scrapling_extract` / `scrapling_locate` / `scrapling_links` measures the **whole sidecar response frame** (`id` / `ok` / `result` envelope and punctuation included), range 128–8 MiB. Over budget it shortens the longest strings first, then drops items from `rawNextCandidates → nextCandidates → links → matches → rows → hits` from the tail and sets `truncated`; if it still does not fit, it answers `RESULT_TOO_LARGE`. The same whole-frame gate also applies to `search.discover` under its default budget; the MCP search call has no separate `maxContentChars`.
- Field selectors are **relative to the current record** by default. Document-level XPath starting with `/` or `//` must opt in with `selectorType: "xpath-document"`; `.//` / `./` is relative XPath. Lists from `all: true` keep their indices with `null` placeholders.
- `links` filters `nextCandidates` with the same rules as the main link list. `rawNextCandidates` contains every pagination-looking link on the page with `unfiltered: true` / `autoFollowable: false`, so it must not be followed automatically. Filtered and raw arrays have separate `*Truncated` flags. Reasons cover `rel=next`, `aria-label`, `area[alt]`, `class`, Chinese pagination words and URL patterns.
- `limit` caps returned items, not the selector engine's work: Scrapling materializes matches before the slice. Very large HTML should be narrowed with a selector or split before the call; `maxContentChars` controls the response frame, not parsing memory.
- Selector/regex syntax errors are `BAD_ARGS`; fetch or storage failures stay `FETCH_FAILED` (adaptive storage failures degrade with a notice).
- Outside those three methods, a successful response larger than the 8 MiB protocol frame returns `FRAME_TOO_LARGE`; it is never silently shortened to an `ok: true` payload. Event frames may trim only their `text` and add an explicit truncation marker.

### Browser sessions, ARIA and drag

`sessionType=remote` appears only when the sidecar reports `RemoteSession` support and deployment config sets `browserCdpUrl` to a `ws://`, `wss://`, `http://` or `https://` endpoint. It connects to an already-running Chromium and creates an isolated context; the endpoint is a strong capability and never enters model input.

`scrapling_session_read` accepts `snapshotType: "text" | "aria"` (default `text`). ARIA uses Patchright's AI-mode accessibility snapshot and can be narrowed with `cssSelector`.

`scrapling_session_act` accepts an ordered array of objects whose `type` is one of `click`, `move`, `wheel`, `textbox`, `checkbox`, `radio`, `combobox`, `press_key`, `dialog`, `wait_time`, `wait_element`, `wait_load`, or `drag`. The selector field is `target` (not `selector`); `drag` has two exclusive forms: selectors (`from`/`to`) or coordinates (`fromX`/`fromY`/`toX`/`toY`). `wait_time` caps `ms` at 60000. It still requires `allowBrowserActions: true`. `retries` accepts `0` to make a single attempt without retries; the browser path maps it to the upstream minimum of 1. `scrapling_read_document` reports non-PDF or corrupt input as `PDF_INVALID` instead of `FETCH_FAILED`.

### Render or static

`scrapling_render` is much slower and heavier than `scrapling_fetch`, so start static. Two criteria:

- **If the rendered result is shorter than the static fetch, go back to static.** Sites that ship readable text and then swap it for canvas / Lottie animation can only lose content through rendering — that is site behaviour, not a plugin defect.
- **`waitSelector` waits for an element to appear, not for content to settle.** The element can be removed after it matched.

One thing that is not a criterion but worth knowing: axis ticks inside SVG **cannot be fetched at all** — the Markdown conversion emits no `<svg>` / `<text>` nodes. For actual values, go through `scrapling_capture_xhr` to locate the JSON endpoint.

## Replacing the built-in fetch and search

The plugin registers itself as a **fetch provider** and a **search provider** on `ctx.web`, so the built-in tools can run on Scrapling instead of dsh's plain-HTTP implementation. Both providers stay registered even while the sidecar is down (the host's provider list does not filter by availability, and its ambiguity check only counts usable providers), and both declare `title` / `description` for the provider picker.

1. leave `provideWebFetch` / `provideWebSearch` at their default (`true`);
2. set `fetchProvider` / `searchProvider` to `"scrapling"` in the **deployment** config.

Both content-reading paths share `webFetchStrategy` (default `auto`): `static` always reads statically; `auto` reads statically first and renders only when the body is under 200 characters; `browser` renders directly. Without a browser, `auto` stays static.

A configured id wins over auto-selection, which is why step 2 is required — with two usable providers and no id named, `ctx.web` answers `WEB_PROVIDER_AMBIGUOUS` and the tool becomes unavailable outright. Two consequences of pointing that line at this plugin:

- **If the sidecar cannot start, the built-in `web_fetch` reports `WEB_PROVIDER_CONFIGURED_UNAVAILABLE`** rather than quietly falling back to plain HTTP; if you remove the plugin but leave the line in, the built-in tools report `WEB_PROVIDER_CONFIGURED_MISSING` — go back and remove `fetchProvider` / `searchProvider` too.
- **The fetch provider really applies the output budget** and carries the sidecar error-code prefix (`URL_BLOCKED`, `SIDECAR_TIMEOUT`, `SIDECAR_UNAVAILABLE`), so a policy refusal is distinguishable from a crash or a timeout.

Search is split in two: **discovery** uses `searchBackend` (Tavily, Bing HTML, Brave, Serper, DuckDuckGo HTML, SearXNG, or DeepSeek's direct Search API through optional `ctx.deepseekAuth`); **reading** stays this plugin's — the first `searchRenderTopN` results are fetched according to `webFetchStrategy`. `offset` is always an item offset: fixed-page backends fetch whole pages and skip within them, and a window that cannot be filled sets `truncated` (plus a note where the backend can explain why) instead of returning the wrong page. `auto` keeps the Tavily → SearXNG → explicitly allowed public-engine order. Source URLs are canonicalized (fragments and tracking parameters removed) and deduplicated before citation, successful discovery is cached in memory for 300 seconds with at most 128 entries (cache keys never contain key values), and every returned URL goes through the same gate as a fetch; a page that fails to read is skipped alone.

## MCP mode

`integrationMode` selects one of three mutually exclusive tool surfaces. It is deployment configuration, read once when the plugin is assembled, and changing it requires a restart.

| Mode | What it registers |
|---|---|
| `native` (default) | the `scrapling_*` tools listed above |
| `mcp` | no native tools; the plugin serves the same tool table over MCP |
| `official-mcp` | no native tools and no server from this plugin; it hooks the official `scrapling-mcp` — dynamically via `mcpManager` where mounted, otherwise a `dsh-mcp-client` entry. Its own process, its own sessions, **no URL guard from this plugin** |

`browserExecutablePath` is forwarded as `SCRAPLING_EXECUTABLE_PATH` to this plugin's sidecar, to the dynamically registered official server, and to the `env:` block of the entry generated by `setup`. A manually edited entry that needs a custom Chromium must still set that variable itself.

`mcpToolLoading` is deployment-only and defaults to `eager`, which puts the server's tools directly into the tool list. Set it to `on-demand` when those definitions are too large to send with every request: the prompt then lists each raw tool name with the first line of its description, and the model loads what it needs through `mcp__scrapling__load_tools`. Loaded tools join only the calling agent's list; subagents, forks and resumed sessions start empty. The value is passed to both dynamic registration and manual entries as `toolLoading`; changing it requires a restart, and manual entries must be regenerated with `setup --mode <mode> --profile <profileDir> --apply`.

- **`mcp` mode** runs the server inside the plugin's own host process and calls the same sidecar — the URL guard, sessions, jobs and adaptive storage are the same ones the native tools use. Endpoint `http://127.0.0.1:<mcpPort>/mcp` (default `39217`), loopback only; a declared body over 1 MiB gets `413`, any other path gets `404`. Auth: set `DSH_SCRAPLING_MCP_TOKEN` and every request must carry `Authorization: Bearer <token>`; the token is only ever read from the environment. Tools are the same `ToolDefinition` objects native registers; `scrapling_answer` is not served (an external client has no session model), and a `search` tool exists only on this surface. MCP raw names drop the `scrapling_` prefix (`mcp__scrapling__fetch`, …).
- **On a host exposing `mcpManager`** (mounted by the `web-app` and `sdk-app` bundles) the plugin registers its server at load: no `dsh-mcp-client` install and no profile entry needed. If an upgraded profile still carries a manual entry, remove it when relying on dynamic registration — otherwise the manager refuses the duplicate server name.
- **Manual hookup (CLI/headless)** needs `@deepseek-ai/dsh-mcp-client` pinned to the host's exact build (`0.4.1-alpha.2` by default; `0.4.0-rc.2` / `0.4.0-rc.1` / `0.4.0-alpha.3` / `0.4.0-alpha.2` / `0.4.0-alpha.1` / `0.3.0-rc.5` / `0.3.0-rc.4` / `0.3.0-rc.2` / `0.2.3-alpha.4` / `0.2.3-alpha.3` / `0.2.2-rc.5` / `0.2.2-rc.1` for exempted old hosts; the `alpha` dist-tag currently tracks `0.4.1-alpha.2`):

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

`failOnStartupError` is `false` on purpose: the port only starts listening once the plugin has handshaked with the Python sidecar, so the first connect at host startup is bound to fail and the client's reconnect absorbs it. `mcpPort` and the URL have to say the same thing; after changing the port, re-apply the entry.

### `setup --mode` and `doctor`

`dsh-scrapling setup --mode mcp [--port <port>] [--with-auth] [--apply]` prints or writes the entry text to `<dataDir>/mcp/<mode>.patch.yml` (the profile itself is never touched — applying it stays your action); `dsh-scrapling doctor --mode mcp --profile <profileDir>` reads what the profile actually says and prints one line per problem (duplicate `serverName`, mode mismatches, port disagreement, a missing or wrongly pinned `dsh-mcp-client`, an official entry while `officialMcpEnabled` is off). Exit `0` is consistent, `1` names a problem, `2` is a bad argument.

`setup` for `official-mcp` asks for two separate statements before it writes anything: `officialMcpEnabled: true` in the profile and `--accept-risk` on the command line (`OFFICIAL_MCP_DISABLED` / `RISK_NOT_ACCEPTED` otherwise). Both generated and dynamically registered official entries carry `startupTimeoutMs: 60000` (`OFFICIAL_MCP_STARTUP_TIMEOUT_MS`): the managed server is a Python process that imports the scrapling dependency chain on first start, so the host default of 30s can expire on a slow machine. The binary comes from the `mcp` pack (`setup --feature mcp --apply`).

## Settings

Settings live on the **scrapling** card in the plugin detail page, and the card is their documentation: every field is grouped by purpose and carries a one-line "what changes if you edit this" in the host's language, so there is no second knob list in this README to drift out of date. The card's language follows the host locale; values are validated by the same schema that renders the card.

What the card cannot tell you is the **split that decides when a change takes effect**: most values are read on every call and reach the next tool call, including `pythonBin`, `dataDir`, the timeout pair, and the URL-gate / sidecar-environment values (the sidecar relaunches on launch-settings changes and replays guard settings into the running process). Only the sixteen tool switches, `provideWebFetch` / `provideWebSearch`, and `failFastOnMissingPython` need the host assembled again. A few switches also pair with a deployment-side setting — see [Replacing the built-in fetch and search](#replacing-the-built-in-fetch-and-search) and the deployment table below.

**Deployment-only knobs** (not on the card; set them in the `config:` block of `cordis.patch.yml`):

| Field | Default | Purpose |
| --- | --- | --- |
| `integrationMode` | `native` | Tool surface selector — see [MCP mode](#mcp-mode) |
| `mcpPort` | `39217` | Port of the plugin's MCP server; must equal the URL in a manual client entry |
| `officialMcpEnabled` | `false` | Gate for hooking the upstream `scrapling-mcp` server |
| `mcpToolLoading` | `eager` | `eager` registers MCP tools directly; `on-demand` loads them via `mcp__scrapling__load_tools`. Restart required |
| `requestTimeoutSeconds` / `maxUrlLength` | `120` / `2048` | Python-side per-request ceiling; URL length cap aligned with the built-in fetch |
| `allowWriteMethods` | `false` | Whether the model may change state on a remote host at all — see [Security](#security) |
| `browserExecutablePath` / `browserInitScript` | `""` | Strong capabilities: they hand Chromium a file to execute, or inject a JS file into every page. The executable path is delivered as `SCRAPLING_EXECUTABLE_PATH` (Scrapling 0.5.2 and later read it only from the environment); empty leaves the variable untouched. Deployment config only, unreachable from model input |
| `browserCdpUrl` | `""` | CDP endpoint for `sessionType=remote`; accepts ws/wss/http/https. Empty hides remote sessions |
| `browserRemoteReuseLogin` | `false` | Reuse the remote browser's existing default context (logins, cookies, open tabs) instead of creating an isolated one. Deployment-level strong capability: model tools inherit whatever that browser is signed into |
| `browserRealChrome` / `browserDnsOverHttps` | `false` | Use the locally installed Google Chrome; route the browser's DNS over HTTPS (useful with a proxy to avoid DNS leaks) |
| `recordRequests` / `maxRecordedRequests` | `false` / `100` | Whether browser sessions record network history by default, and how many entries a session keeps |
| `sessionStateDir` | `""` | Directory for Playwright-compatible login-state files. The model can only pass a **plain file name**; empty disables the state save / load pair |
| `adaptiveStorage` | `sqlite` | Where `adaptive` fingerprints live: `sqlite` (one file under `dataDir`) or `redis` (shareable across processes and hosts) |
| `redisUrl` | `redis://127.0.0.1:6379/0` | Connection string read when `adaptiveStorage: redis`. The password never reaches logs; an unreachable server degrades extraction to non-adaptive with an `ADAPTIVE_STORAGE_FAILED` notice |
| `crawlMaxRuntimeSeconds` | `1800` | Wall-clock ceiling of one crawl — the page cap says nothing about a site that takes a minute per page |
| `crawlRespectRobots` | `false` | Obey robots.txt; a domain whose robots.txt fetch **fails** is blocked, a **missing** one (HTTP 404) is treated as allowing everything |
| `crawlDownloadDelayMs` / `crawlConcurrentRequests` / `crawlAutothrottle` / `crawlStrategy` | `0` / `4` / `false` / `bfs` | Gap between requests, parallelism, adaptive throttling, breadth- or depth-first order |
| `crawlCheckpointDir` | `""` | Persist the crawl queue so a restarted crawl resumes instead of going back to the start URL |
| `tavilyApiEndpoint` / `bingEndpoint` / `duckduckgoEndpoint` / `deepseekSearchEndpoint` | vendor defaults | Discovery endpoints, overridable for tests or proxies; HTTPS only |
| `searchRenderTopN` | `3` | How many search results are actually read according to `webFetchStrategy` (`0` = link list only) |
| `allowBrowserActions` / `allowFileDownloads` / `downloadMaxBytes` | `false` / `false` / `10485760` | Deployment-only gates for structured actions and persistent downloads, plus the per-download byte cap. Both gates default off and also hide their tools from the model |
| `screenshotMaxBytes` | `6291456` | Per-screenshot raw-byte cap. Base64 is 4/3 the raw size; 6 MiB is the largest value that still fits the host's 8 MiB JSONL frame after the envelope |
| `documentMaxBytes` / `documentMaxPages` | `20971520` / `200` | Hard ceilings for PDF reads. Page overrun is truncated to the first N pages. Model arguments may only lower them |

The per-read output cap is a card field: `documentMaxOutputChars` (UTF-8 bytes, `200000` by default). It is not a deployment knob.

## Proxies

Where a fetch goes out, resolved in this order — **first hit wins**:

1. `proxyBypass` or the environment's `NO_PROXY` matches this host -> direct.
2. `proxyList` on the settings card is non-empty -> with two or more entries, static fetches, crawls and one-off browser fetches rotate per request, and streamed downloads pick one per hop; browser sessions, saved login state and the attachment fallback session use the first entry as a fixed proxy. `proxyRotationStrategy` selects `cyclic` (default, list order) or `random` (a uniform independent draw that may repeat).
3. `proxyUrl` on the settings card is non-empty -> use it.
4. `http_proxy` / `https_proxy` / `all_proxy` in the environment -> use the matching slot.
5. The operating system's proxy settings (macOS `scutil --proxy`, Windows Internet Settings) -> use them.
6. Neither -> direct.

**With or without a proxy, the tools just work, with no setting to fill in** — the resolved proxy is handed to the browser engine explicitly, because Chromium does not read `HTTP_PROXY`. What is worth knowing:

| Your setup | Static fetching | Render / XHR |
| --- | --- | --- |
| No proxy | direct | direct |
| TUN mode (system-wide) | direct, forwarded by the TUN | same |
| `HTTPS_PROXY` exported in the shell | follows it automatically | follows it automatically |
| macOS / Windows "system proxy" switch | **follows it automatically** | follows it automatically |
| Intranet targets / internal Git | exclude with `proxyBypass` | exclude with `proxyBypass` |
| PAC (auto-config script) | not followed; stderr says to set `proxyUrl` | followed natively by the browser |

- **A proxy and synthetic DNS are two different problems.** A fake-IP proxy resolves every domain into a non-public range, which the gate would reject; the gate detects that class of resolver on its own and relaxes only `198.18.0.0/15`, while private, loopback and link-local addresses stay blocked on a proxied machine. Other ranges, including `100.64.0.0/10`, require an explicit `syntheticDnsRanges` entry.
- **A browser session's proxy is fixed at `scrapling_session_open`** — switching it means a new context, which discards the session's cookies and login state. Static sessions decide per request; `proxyList` uses only its fixed first entry inside browser sessions.
- **WebRTC leaks are closed whenever a proxy is in play** (`blockWebrtc` forced on, no model input involved).
- **Credentials never reach a log or the capability frame**: the proxy summary echoes `scheme://host:port` plus which rung answered, and the installer's stderr and download URLs go through the same redaction gate.

## Security

- **SSRF.** Scrapling itself has no SSRF protection; this package adds a URL policy on the host side — scheme allowlist, embedded-credential rejection, length cap, DNS resolution with a whole-answer-set public-address check, IPv4-mapped and NAT64 addresses reclassified — and enforces it again on the Python side. **What is judged is what gets sent**: the gate decides on the WHATWG-normalised form and the sidecar forwards that same string. It screens every URL the model hands over as something to fetch, across every tool and the `web_fetch` provider alike, with a rejection throwing `URL_BLOCKED` before the request reaches the pipe; the `web_search` provider runs the same gate over the URLs it is about to return. The browser-side guard covers navigation, subresources, XHR and WebSocket handshakes. Known gaps, stated in the open: file downloads, static `scrapling_fetch` and the Spider sessions behind `scrapling_crawl` pin the guard-resolved addresses with `CURLOPT_RESOLVE`; their redirects are followed manually and rechecked at every hop, with cross-origin credentials stripped. Async Playwright pages are rejected fail-closed: the synchronous guard refuses an awaitable `route` / `route_web_socket` / `new_cdp_session` result instead of running with a route that was never installed. NAT64 prefixes beyond the standard `64:ff9b::/96` must be declared via `nat64Prefixes` (the RFC 8215 local-use `/48` is rejected by default; only an explicit more-specific `/96` is reduced), there is no port allowlist (matching dsh's own provider), and WebSocket coverage depends on the Playwright version: `websocketGuard` is reported in the handshake capabilities, and browser requests are refused when the runtime cannot install `route_web_socket`.
- **Browser custom headers are origin-scoped per hop.** `extraHeaders` on `scrapling_render` / `scrapling_capture_xhr` / `scrapling_session_fetch` goes through the CDP `Fetch` filter: kept for same-origin requests, stripped on cross-origin redirects, and never left behind when a session page is reused. The same CDP filter also enforces the URL guard on every hop; service workers are blocked, and a popup that cannot get the guard is closed instead of being left with only a first-hop route check. Without CDP, or when the safety callback cannot be installed, the browser path is refused (fail closed) rather than silently downgraded.
- **No code execution from model input.** `page_action`, `page_setup`, `selector_config`, `proxy` and `executablePath` never appear in any tool schema, and the browser-side network guard is installed by plugin code.
- **Write verbs are off by default.** With `allowWriteMethods` off, `method` and `body` are absent from `scrapling_fetch`'s parameter surface, and the sidecar independently refuses a non-GET with `WRITE_DISABLED` — two halves that do not rely on each other. The gate bounds **where** a request goes, not **what it does once there**; turn it on only where the task really is to submit data.
- **Prompt-injection scrubbing runs unconditionally** on all three extraction paths; there is no model-facing switch to turn it off.

## Data and privacy

| Aspect | Content |
| --- | --- |
| On disk | Under the sidecar working directory (`dataDir`, default `~/.dsh-scrapling`): the `adaptive` fingerprint database (SQLite by default; with `adaptiveStorage: redis` it goes to the Redis at `redisUrl` instead), `downloads/`, the managed runtime installed by `setup`, and the MCP entry written by `setup --mode … --apply`. Crawl queue only when `crawlCheckpointDir` is set; login-state files under `sessionStateDir`; screenshots go to the host attachment service |
| Network | Fetches go to the URLs the model supplies, through the configured proxy if any. Search queries go to the one backend `searchBackend` selects — Tavily (`api.tavily.com`, `Authorization: Bearer`), Bing (`www.bing.com`, no key), Brave (`api.search.brave.com`, `X-Subscription-Token`), Serper (`google.serper.dev`, `X-API-KEY`), DuckDuckGo (`html.duckduckgo.com`, no key), the SearXNG instance at `searxngEndpoint`, or DeepSeek's direct Search API at `deepseekSearchEndpoint`. A backend receives only its own credential plus the query string; keys are never logged. `scrapling_answer` sends page text and the question through the host `llm` service — that content leaves the machine when the routed model is remote |
| Logs | The chosen interpreter, the probed capabilities, and the proxy summary (`scheme://host:port` plus which rung answered — never credentials) |
| In memory | Sessions, cookies and recorded network history live in the sidecar process and disappear with it |
| Telemetry | None |

## Known boundaries

Registered honestly, one entry per class.

- **Rendering can only lose content on pages that ship readable text and then swap it out** — see [Render or static](#render-or-static).
- **Axis ticks inside SVG are unreachable in every tool**; locate the JSON endpoint with `scrapling_capture_xhr`.
- **A browser session's proxy is fixed at `session_open`**, and `proxyBypass` does not apply per URL inside it.
- **`headers` and `retries` on `scrapling_session_fetch` belong to static sessions**; upstream silently drops both for browser sessions, so this package refuses them with `BAD_ARGS` naming the knob to use instead.
- **Browser identity knobs only live on the tools that can apply them** (`useragent` / `locale` / `timezoneId` / `headless` take effect at session construction).
- **Network history is session-level**: a session that is not recording answers an error, not an empty list.
- **`scrapling_screenshot` bypasses text cleaning** — it captures whatever the page renders, including visual secrets that never appear in the DOM text the other tools clean.
- **`scrapling_extract`, `scrapling_locate` and `scrapling_links` are offline parsers.** `scrapling_links` keeps relative links only when `baseUrl` is supplied — with an empty `baseUrl` it returns no links rather than guessing absolute URLs.
- **Adaptive relocation is best-effort.** A near-identical sibling can be chosen when the original attributes change; treat a relocated match as a hint and verify it — `scrapling_locate` never saves fingerprints.
- **TLS trust comes from certifi, not the bare managed interpreter's OpenSSL defaults** (`SSL_CERT_FILE` / `CURL_CA_BUNDLE` are pointed at `certifi.where()` only when neither is already set, so a corporate MITM proxy or a private root you pin yourself still wins).
- **`maxPages` caps the pages collected, not the requests the spider makes**; politeness toward the target site is governed by the deployment knobs (`crawlRespectRobots`, `crawlDownloadDelayMs`, `crawlConcurrentRequests`, `crawlAutothrottle`).
- **Heavy pages can keep the browser path from ever settling**; mitigations are per-call parameters (`waitSelector`, `disableResources`).
- **Runtime packs are verified on macOS arm64 and Windows x64**; other platforms report every pack as `blocked`.

## Development

```sh
pnpm install
pnpm run check     # check:pre (gates, source only) → client build → host build → tests → EOL gate, then the Python chain, then check:post (coverage, assembly)
pnpm run check:ci  # same chain without the trailing check:post — what CI runs; assembly evidence needs a real host and is captured locally with node scripts/gates.mjs record --live
pnpm run test:py   # end-to-end check of the Python sidecar
```

- **The suite refuses to run without three prerequisites, and says which one is missing.** `test/global-setup.ts` checks them before a single case is collected: the repository `_env/.venv` interpreter, `py/bridge.py`, and the Chromium executable that the same interpreter reports through `patchright` (a shim whose target is gone counts as missing). Any one missing fails the whole run with exit 1 and zero cases — there is no in-test skip anywhere. `pnpm py:setup` at the umbrella root builds the venv but **does not** install a browser, so a machine that only ran it still needs:

```sh
node py-launcher.mjs -m patchright install chromium
```

- **The Python half is gated like the TypeScript half.** `check` ends with `check:py`: an interpreter report, a face count, a dependency consistency check, ruff check/format, mypy, bandit (all severities), and a coverage floor measured **only over the modules that ship**.
- **The Python suite has a wall-clock ceiling, and every Python command can be capped.** `py/tests/test_bridge.py` arms a 20-minute `faulthandler` watchdog (`DSH_TEST_DEADLINE_SECONDS` overrides it; `0` disables) that dumps every thread's stack and exits instead of hanging. `py-launcher.mjs` defaults to 25 minutes for all Python commands, kills the whole process group on expiry and exits `124`; `--timeout=<seconds>` overrides it (`0` disables). Test output is dots plus full failure detail, and `DSH_TEST_VERBOSE=1` restores the per-check lines.
- **The Python 3.14 floor is one fact stated in several places:** both READMEs, the ruff target, the mypy target, a runtime gate in `py/bridge.py` (exits before any Scrapling import — stdout is protocol frames), plus the `python-version` pin in CI.
- Sources are TypeScript. `host.js` and `client.js` are **build artifacts** and deliberately `.js`: Node refuses to strip types for packages inside `node_modules`, which is exactly where dsh loads the plugin from.
- **The build orchestration lives in shared's four facets; this repository keeps three thin scripts.** All three artifacts (`host.js`, `client.js`, `bin/dsh-scrapling.mjs`) are **not tracked**; `test/artifacts/*-artifact.test.ts` compares them byte for byte when present, and `vitest.config.ts` excludes that file from collection when the artifact is absent (there is no in-test skip). The same file also decides the platform split: `test/platform/posix/**` is collected only where executable bits, modes and POSIX rename semantics actually hold, and `test/platform/win32/**` only on Windows — each side drops the other's directory from collection rather than skipping cases inside it.
- `host.js` keeps shared **external**; `bin/dsh-scrapling.mjs` inlines every module reachable from the CLI entry (a CLI must be self-contained), with a structural assertion that no `@deepseek-ai/*` package ends up inside.
- Gates that pin the published shape: `test/publish-manifest.test.ts` and `test/readme-parity.test.ts` (the two READMEs name every tool and every deployment knob, keep their section structures in step, and the detail document's images all exist).
- Publishing runs through [`.github/workflows/publish.yml`](./.github/workflows/publish.yml) (manual, OIDC trusted publishing plus `--provenance`).

## Feedback

Issues and pull requests are welcome: [https://github.com/JayYuen666/dsh-scrapling/issues](https://github.com/JayYuen666/dsh-scrapling/issues).

If a plugin fails to boot, include the dsh host version, the profile install shape, and the browser console line. The `missed the module table` line is especially useful: it tells us whether the shared client row was materialized.

## License

MIT. Source at [github.com/JayYuen666/dsh-scrapling](https://github.com/JayYuen666/dsh-scrapling). Issues go to that repository's tracker.

This package vendors no third-party source outside the single-file CLI bundle: Scrapling and the browser engines are runtime dependencies, while the CLI inlines `zod` and `ipaddr.js` (the host-side bundles keep `zod` external). The third-party content in the package is the icon (the official Scrapling mark, BSD 3-Clause) plus those two inlined libraries. [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md) records that boundary and the licenses.
