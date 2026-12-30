// lib/cli.ts —— 能力包 CLI 的参数编排（安装细节用替身）。

import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { mockPlatform } from "./managed-host.ts";
import { runCli } from "../lib/cli.ts";
import type { CliDeps } from "../lib/cli.ts";
import { acquireLock, InstallError } from "../lib/installer.ts";
import { MCP_DEFAULT_CLIENT_PIN } from "../lib/mcp-contract.ts";

const created: string[] = [];
const SETUP = "setup";
const DOCTOR = "doctor";
const STATUS = "--status";
const APPLY = "--apply";
const REPAIR = "--repair";
const FEATURE = "--feature";
const MODE = "--mode";
const UNINSTALL = "--uninstall";
const PURGE = "--purge";
const OFFLINE = "--offline";
const PROFILE = "--profile";
const PORT = "--port";
const DRY_RUN = "--dry-run";
const WITH_AUTH = "--with-auth";
const ACCEPT_RISK = "--accept-risk";
const CORE = "core";
const BROWSER = "browser";
const MCP = "mcp";
const DOCUMENTS = "documents";
const CLIENT_KEY = "@deepseek-ai/dsh-mcp-client";
const OFFICIAL = "official-mcp";
const ENABLED_LINE = "        officialMcpEnabled: true\n";
const PLAIN_PATCH = "serverName: scrapling\n";
const PINNED_CLIENT = { [CLIENT_KEY]: MCP_DEFAULT_CLIENT_PIN };
const SERVER_LINE = "        serverName: scrapling";
const HTTP_LINE = "        transport: streamable-http";
const HTTP_URL_LINE = "        url: http://127.0.0.1:39217/mcp";
const STDIO_LINE = "        transport: stdio";
const TOOL_LOADING_EAGER_LINE = "        toolLoading: eager";
const TOOL_LOADING_ON_DEMAND_LINE = "        toolLoading: on-demand";

/** 一条与本插件模式一致的 streamable-http 条目，外加钉版客户端。 */
const CLEAN_MCP_ENTRY = [
  "- insert:",
  "    - id: scrapling-mcp",
  `      name: '${CLIENT_KEY}'`,
  "      config:",
  SERVER_LINE,
  HTTP_LINE,
  HTTP_URL_LINE,
  "        failOnStartupError: true",
  "",
].join("\n");

const SEARCH_ENTRY_ID = "- id: scrapling";
const ON_DEMAND_CONFIG = `${SEARCH_ENTRY_ID}\n  config:\n    mcpToolLoading: on-demand\n`;

/** 把内置 web provider 指向本插件的那一段（`- id: web` 是宿主的 web 条目）。 */
const WEB_POINTS_HERE = ["- id: web", "  config:", "    searchProvider: scrapling", ""].join("\n");

/** 本插件自己的设置块：auto 后端 + 一枚 Tavily key。 */
const SEARCH_WITH_KEY = [
  SEARCH_ENTRY_ID,
  "  config:",
  "    searchBackend: auto",
  '    tavilyApiKey: "tvly-test"',
  "",
].join("\n");

/** 本插件自己的设置块：auto 后端、没有 key，公开回退也关着（机器的默认态）。 */
const SEARCH_WITHOUT_KEY = [
  SEARCH_ENTRY_ID,
  "  config:",
  "    searchBackend: auto",
  "    searchPublicFallback: false",
  "",
].join("\n");

/** 造一份「core 能力包已就绪」的 dataDir 当场实测：状态文件与解释器文件都要在。 */
/**
 * 与 `py/runtime-requirements.txt` 的钉版一致。这两个版本号要独立写在测试里：
 * 如果从被测文件反推，版本校验写错时测试会跟着一起错。
 */
const CORE_DIST_INFO = ["scrapling-0.5.4.dist-info", "lxml-6.2.1.dist-info"] as const;

function readyCoreData(dataDir: string): void {
  const bin = path.join(dataDir, "runtime", "venv", "bin");
  mkdirSync(bin, { recursive: true });
  writeFileSync(path.join(bin, "python3"), "#!/bin/sh\n", { mode: 0o755 });
  const sitePackages = path.join(dataDir, "runtime", "venv", "lib", "python3.14", "site-packages");
  for (const marker of CORE_DIST_INFO) {
    mkdirSync(path.join(sitePackages, marker), { recursive: true });
  }
  writeFileSync(
    path.join(dataDir, "runtime", "state.json"),
    JSON.stringify({ packs: { core: "ready" } }),
  );
}

/** 本插件条目与官方条目并存。 */
const TWO_ENTRIES = `${CLEAN_MCP_ENTRY}${[
  "- insert:",
  "    - id: scrapling-official-mcp",
  `      name: '${CLIENT_KEY}'`,
  "      config:",
  SERVER_LINE,
  STDIO_LINE,
  "        command: /tmp/x/bin/scrapling-mcp",
  "",
].join("\n")}`;

function tempDir(): string {
  const dir = mkdtempSync(path.join(os.tmpdir(), "dsh-cli-"));
  created.push(dir);
  return dir;
}

/** 造一个真的 profile 目录：doctor 与 setup 都按文件读，不给自己留替身。 */
function profileDir(
  base: string,
  patchText: string,
  dependencies: Record<string, string> = {},
): string {
  const dir = mkdtempSync(path.join(base, "profile-"));
  created.push(dir);
  writeFileSync(path.join(dir, "cordis.patch.yml"), patchText, "utf8");
  writeFileSync(
    path.join(dir, "package.json"),
    JSON.stringify({ name: "sandbox-profile", dependencies }),
    "utf8",
  );
  return dir;
}

/** 造一个只带 runtime-requirements 钉版的包根，避免测试误用仓内 `_env/.venv`。 */
function repoRootFixture(): string {
  const root = tempDir();
  mkdirSync(path.join(root, "py"), { recursive: true });
  writeFileSync(
    path.join(root, "py", "runtime-requirements.txt"),
    "scrapling==0.5.4\nlxml==6.2.1\n",
  );
  return root;
}

function harness(): { deps: Partial<CliDeps>; lines: string[]; calls: string[]; dataDir: string } {
  const lines: string[] = [];
  const calls: string[] = [];
  const dataDir = tempDir();
  return {
    lines,
    calls,
    dataDir,
    deps: {
      dataDir,
      repoRoot: repoRootFixture(),
      log: (line) => {
        lines.push(line);
      },
      installPackFn: async (pack) => {
        calls.push(pack);
      },
      repairPackFn: async (pack) => {
        calls.push(`repair:${pack}`);
      },
      uninstallPackFn: async (pack, options) => {
        calls.push(options.purge ? `${pack}:purge` : pack);
      },
    },
  };
}

/** `--status` 打出的那份 JSON 里，本文件会读到的字段。 */
interface Status {
  readonly dataDir: string;
  readonly profile: {
    readonly path: string | null;
    readonly pythonBin: string | null;
    readonly dataDir: string | null;
    readonly note?: string;
  };
  readonly runtime: {
    readonly pythonPath: string;
    readonly via: string;
    readonly version: string;
  };
  readonly packs?: Partial<
    Record<"core" | "browser" | "search" | "media" | "documents" | "adaptive-redis" | "mcp", string>
  >;
}

/**
 * 把一次 `--status` 的日志读成一份 Status。
 *
 * 整份日志必须恰好是那一份 JSON：这里不做「取最后一个 JSON 块」的宽容，因为
 * 「status 之前多打了一行提示」本身就是该让用例变红的漂移。
 *
 * @param lines - 这次调用收下的日志行
 * @returns 解析后的 status
 */
function parseStatus(lines: readonly string[]): Status {
  return JSON.parse(lines.join("\n")) as Status;
}

/**
 * 在一次调用里临时改 `DSH_SCRAPLING_DATA_DIR`，并把默认输出口（`console.info`）收成行。
 *
 * 变量赋值落在 try 内侧而不是 spyOn 之后：先赋值再 spyOn 时，spyOn 自己抛错就走不到还原，
 * 这份环境变量会泄漏给同进程后面的用例。
 *
 * @param value - 这一条用例要写的取值
 * @param run - 要跑的调用
 * @returns 调用结果与收到的日志行
 */
async function withEnvDataDir<Result>(
  value: string,
  run: () => Promise<Result>,
): Promise<{ readonly result: Result; readonly lines: string[] }> {
  const previous = process.env["DSH_SCRAPLING_DATA_DIR"];
  try {
    process.env["DSH_SCRAPLING_DATA_DIR"] = value;
    const lines: string[] = [];
    const info = vi.spyOn(console, "info").mockImplementation((...args: unknown[]) => {
      lines.push(args.join(" "));
    });
    try {
      return { result: await run(), lines };
    } finally {
      info.mockRestore();
    }
  } finally {
    if (previous === undefined) {
      delete process.env["DSH_SCRAPLING_DATA_DIR"];
    } else {
      process.env["DSH_SCRAPLING_DATA_DIR"] = previous;
    }
  }
}

describe("runCli", () => {
  let restorePlatform: (() => void) | undefined;

  beforeAll(() => {
    restorePlatform = mockPlatform("darwin", "arm64");
  });

  afterEach(() => {
    for (const dir of created.splice(0)) {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  afterAll(() => {
    restorePlatform?.();
  });

  it("--status 只读状态，不安装", async () => {
    const { deps, lines, calls } = harness();

    await expect(runCli([SETUP, STATUS], deps)).resolves.toBe(0);
    expect(calls).toStrictEqual([]);
    expect(lines.join("\n")).toContain("runtime");
    expect(lines.join("\n")).toContain('"core": "missing"');
  });

  // 宿主按 profile 的 pythonBin 起 sidecar；CLI 不读 profile 时只能走自己的链，于是
  // --status 会报 python3/path，而部署用的是别的解释器。没给 --profile 时不能假装
  // 那个结果就是宿主会用的，必须在输出里说清「未读 profile」。
  it("--status 没给 --profile 时明说没读 profile", async () => {
    const { deps, lines } = harness();

    await expect(runCli([SETUP, STATUS], deps)).resolves.toBe(0);

    const status = parseStatus(lines);

    expect(status.profile.path).toBeNull();
    expect(status.profile.pythonBin).toBeNull();
    expect(status.profile.note ?? "").toContain("未读 profile");
    expect(status.runtime.via).toBe("path");
  });

  it("--status --profile 用该 profile 的 pythonBin 解析解释器", async () => {
    const { deps, lines, dataDir } = harness();
    const configured = path.join(dataDir, "venv", "bin", "python");
    const profile = profileDir(
      dataDir,
      `- id: scrapling\n  name: "@jayyuen66/dsh-scrapling"\n  config:\n    pythonBin: ${configured}\n`,
    );

    await expect(runCli([SETUP, STATUS, PROFILE, profile], deps)).resolves.toBe(0);

    const status = parseStatus(lines);

    expect(status.profile.path).toBe(profile);
    expect(status.profile.pythonBin).toBe(configured);
    expect(status.profile.note).toBeUndefined();
    // patch 里没写 dataDir：状态仍按 CLI 自己的数据目录报，profile 段如实标 null。
    expect(status.profile.dataDir).toBeNull();
    expect(status.dataDir).toBe(dataDir);
    expect(status.runtime).toStrictEqual({
      pythonPath: configured,
      via: "configured",
      version: "unknown",
    });
  });

  it("--status --profile 读 patch 里的 dataDir，能力包状态跟着那份数据目录走", async () => {
    // 宿主把运行时放在 profile 声明的 dataDir 下：status 报家目录那份包状态就等于
    // 在回答「另一台部署装没装」。期望值独立写明：顶层 dataDir 取 patch 值，且
    // 那个目录里手工布置好的 core 包被报成 ready。
    const { deps, lines, dataDir } = harness();
    const deployed = path.join(dataDir, "deployed-data");
    readyCoreData(deployed);
    const configured = path.join(dataDir, "venv", "bin", "python");
    const profile = profileDir(
      dataDir,
      `- id: scrapling\n  name: "@jayyuen66/dsh-scrapling"\n  config:\n    pythonBin: ${configured}\n    dataDir: ${deployed}\n`,
    );

    await expect(runCli([SETUP, STATUS, PROFILE, profile], deps)).resolves.toBe(0);

    const status = parseStatus(lines);

    expect(status.dataDir).toBe(deployed);
    expect(status.profile.dataDir).toBe(deployed);
    expect(status.packs?.core).toBe("ready");
  });

  it("--status 的 profile 没写 pythonBin 时回落并说明", async () => {
    const { deps, lines, dataDir } = harness();
    const profile = profileDir(dataDir, `- id: scrapling\n  name: "@jayyuen66/dsh-scrapling"\n`);

    await expect(runCli([SETUP, STATUS, PROFILE, profile], deps)).resolves.toBe(0);

    const status = parseStatus(lines);

    expect(status.profile.path).toBe(profile);
    expect(status.profile.pythonBin).toBeNull();
    expect(status.profile.note ?? "").toContain("没有 scrapling 的 pythonBin");
    expect(status.runtime.via).toBe("path");
  });

  it("--status 的 profile 只写 dataDir 不写 pythonBin 时，两段各自如实", async () => {
    // 解释器回落 CLI 链与数据目录改报 profile 声明的那份，是两条独立的事实：
    // 只有 pythonBin 缺席时的提示，不该把 dataDir 已声明这件事也吞掉。
    const { deps, lines, dataDir } = harness();
    const deployed = path.join(dataDir, "only-datadir");
    const profile = profileDir(
      dataDir,
      `- id: scrapling\n  name: "@jayyuen66/dsh-scrapling"\n  config:\n    dataDir: ${deployed}\n`,
    );

    await expect(runCli([SETUP, STATUS, PROFILE, profile], deps)).resolves.toBe(0);

    const status = parseStatus(lines);

    expect(status.profile.pythonBin).toBeNull();
    expect(status.profile.note ?? "").toContain("没有 scrapling 的 pythonBin");
    expect(status.profile.dataDir).toBe(deployed);
    expect(status.dataDir).toBe(deployed);
  });

  it("--status 跳过只写了键名的 pythonBin，取后面那条真值", async () => {
    // profile 的 cordis.patch.yml 是多层 patch 的聚合：别的条目先落一个空 `pythonBin:` 时，
    // 「第一次出现」读到的是那一条空值，于是 status 只能说没配，而宿主起的是后面那一条。
    const { deps, lines, dataDir } = harness();
    const configured = path.join(dataDir, "venv", "bin", "python");
    const profile = profileDir(
      dataDir,
      `- id: other\n  config:\n    pythonBin:\n- id: scrapling\n  name: "@jayyuen66/dsh-scrapling"\n  config:\n    pythonBin: ${configured}\n`,
    );

    await expect(runCli([SETUP, STATUS, PROFILE, profile], deps)).resolves.toBe(0);

    const status = parseStatus(lines);

    expect(status.profile.pythonBin).toBe(configured);
    expect(status.runtime.via).toBe("configured");
  });

  it("--status 遇到相对路径时按 CLI 的 cwd 展开，并说明宿主可能落在别处", async () => {
    // 宿主用 path.resolve 按**它自己**的 cwd 展开，CLI 的 cwd 不是同一个；CLI 修不了这个
    // 差别，但必须按一个确定的基准展开（否则每次调用的读法随 cwd 漂），并在输出里点明。
    const { deps, lines, dataDir } = harness();
    const profile = profileDir(
      dataDir,
      `- id: scrapling\n  name: "@jayyuen66/dsh-scrapling"\n  config:\n    pythonBin: venv/bin/python\n`,
    );

    await expect(runCli([SETUP, STATUS, PROFILE, profile], deps)).resolves.toBe(0);

    const status = parseStatus(lines);

    // profile 段报的是**原始文本**（用户写下的那一份），展开值只用于解析。
    expect(status.profile.pythonBin).toBe("venv/bin/python");
    expect(status.profile.note ?? "").toContain("相对路径");
    expect(status.runtime.via).toBe("configured");
    expect(status.runtime.pythonPath).toBe(path.resolve("venv/bin/python"));
  });

  it("--status 遇到裸命令名时不当路径展开", async () => {
    // path.resolve("python3") 会变成 <cwd>/python3 —— 那是另一个东西，解析链找的是 PATH。
    const { deps, lines, dataDir } = harness();
    const profile = profileDir(
      dataDir,
      `- id: scrapling\n  name: "@jayyuen66/dsh-scrapling"\n  config:\n    pythonBin: python3\n`,
    );

    await expect(runCli([SETUP, STATUS, PROFILE, profile], deps)).resolves.toBe(0);

    const status = parseStatus(lines);

    expect(status.profile.pythonBin).toBe("python3");
    expect(status.profile.note ?? "").not.toContain("相对路径");
    expect(status.runtime.pythonPath).not.toBe(path.resolve("python3"));
  });

  it("--feature core --apply 交给 installer 的包安装入口", async () => {
    const { deps, calls, lines } = harness();

    await expect(runCli([SETUP, FEATURE, CORE, APPLY], deps)).resolves.toBe(0);
    expect(calls).toStrictEqual([CORE]);
    expect(lines.join("\n")).toContain("installed core");
  });

  it("browser 包原样交给 installer", async () => {
    const { deps, calls } = harness();

    await expect(runCli([SETUP, FEATURE, BROWSER, APPLY], deps)).resolves.toBe(0);
    expect(calls).toStrictEqual([BROWSER]);
  });

  it("默认 dry-run 不落地", async () => {
    const { deps, calls, lines } = harness();

    await expect(runCli([SETUP, FEATURE, CORE], deps)).resolves.toBe(0);
    expect(calls).toStrictEqual([]);
    expect(lines.join("\n")).toContain("dry-run");
  });

  it("未验证平台的安装计划使用 macOS arm64 清单资产", async () => {
    const { deps, calls, lines } = harness();
    const restore = mockPlatform("linux", "x64");
    try {
      await expect(runCli([SETUP, FEATURE, CORE], deps)).resolves.toBe(0);
    } finally {
      restore();
    }

    expect(calls).toStrictEqual([]);
    expect(lines.join("\n")).toContain("python 3.14.11（清单声明 24283713 字节");
  });

  // --apply 只表示允许落地，--dry-run 表示这一次仍然别落地；两个一起给时后者生效。
  // 判据要看安装入口有没有被调用以及 dataDir 里有没有新东西，不能只看退出码。
  it("--apply 与 --dry-run 同时给出时按 dry-run 走：不下载、也不写 runtime", async () => {
    const { deps, calls, lines, dataDir } = harness();

    await expect(runCli([SETUP, FEATURE, CORE, APPLY, DRY_RUN], deps)).resolves.toBe(0);
    expect(calls).toStrictEqual([]);
    expect(readdirSync(dataDir)).toStrictEqual([]);
    expect(lines.join("\n")).toContain("dry-run");

    // --repair 走的是另一个入口（repairPackFn），同一个门也得挡住它。
    const repaired = harness();

    await expect(
      runCli([SETUP, REPAIR, FEATURE, CORE, APPLY, DRY_RUN], repaired.deps),
    ).resolves.toBe(0);
    expect(repaired.calls).toStrictEqual([]);
    expect(readdirSync(repaired.dataDir)).toStrictEqual([]);
  });

  it("--repair 默认 dry-run，--apply 时交给 repair 入口", async () => {
    const { deps, calls, lines } = harness();

    await expect(runCli([SETUP, REPAIR, FEATURE, CORE], deps)).resolves.toBe(0);
    expect(calls).toStrictEqual([]);
    expect(lines.join("\n")).toContain("dry-run");
    await expect(runCli([SETUP, REPAIR, FEATURE, CORE, APPLY], deps)).resolves.toBe(0);
    expect(calls).toStrictEqual([`repair:${CORE}`]);
  });

  it("documents 能力包走安装入口并打印独立 requirements", async () => {
    const packs = harness();

    await expect(runCli([SETUP, FEATURE, DOCUMENTS], packs.deps)).resolves.toBe(0);
    expect(packs.calls).toStrictEqual([]);
    expect(packs.lines.join("\n")).toContain("documents-requirements.txt");
    await expect(runCli([SETUP, FEATURE, DOCUMENTS, APPLY], packs.deps)).resolves.toBe(0);
    expect(packs.calls).toStrictEqual([DOCUMENTS]);
  });

  it("offline 走资产目录；adaptive-redis 与 mcp 都走安装入口", async () => {
    const packs = harness();

    await expect(runCli([SETUP, FEATURE, "adaptive-redis"], packs.deps)).resolves.toBe(0);
    expect(packs.lines.join("\n")).toContain("dry-run");

    const offline = harness();
    const assets = tempDir();
    const seen: boolean[] = [];
    const withAssets = {
      ...offline.deps,
      installPackFn: async (_pack: string, options: { assets?: string }) => {
        seen.push(options.assets === assets);
      },
    };

    await expect(runCli([SETUP, FEATURE, CORE, OFFLINE, assets, APPLY], withAssets)).resolves.toBe(
      0,
    );
    expect(seen).toStrictEqual([true]);

    const empty = harness();

    await expect(runCli([SETUP, FEATURE, CORE, OFFLINE, ""], empty.deps)).resolves.toBe(2);
    expect(empty.lines.join("\n")).toContain("资产目录");

    const promoted = harness();

    await expect(runCli([SETUP, FEATURE, MCP], promoted.deps)).resolves.toBe(0);
    expect(promoted.lines.join("\n")).toContain("dry-run");
    await expect(runCli([SETUP, FEATURE, MCP, APPLY], promoted.deps)).resolves.toBe(0);
    expect(promoted.calls).toStrictEqual([MCP]);
  });

  it("参数错误退 2，--mode 非法时点名合法取值", async () => {
    const { deps, lines } = harness();

    await expect(runCli(["nope"], deps)).resolves.toBe(2);
    expect(lines.join("\n")).toContain("用法：dsh-scrapling");
    await expect(runCli([SETUP, FEATURE, "unknown"], deps)).resolves.toBe(2);
    await expect(runCli([SETUP, MODE, "x"], deps)).resolves.toBe(2);
    expect(lines.join("\n")).toContain("native / mcp / official-mcp");
    await expect(runCli([SETUP, CORE], deps)).resolves.toBe(2);
    await expect(runCli([SETUP, FEATURE], deps)).resolves.toBe(2);
    await expect(runCli([SETUP, FEATURE, APPLY], deps)).resolves.toBe(2);
    await expect(runCli([SETUP, UNINSTALL], deps)).resolves.toBe(2);
    // 拼错的取值旗标不能被当成「未知但合法的取值旗标」吞掉后面那一项：
    // `--ofline /assets` 若被接受，离线安装会静默退化成在线安装。
    await expect(runCli([SETUP, "--ofline", "/assets"], deps)).resolves.toBe(2);
    await expect(runCli([SETUP, "--nope", "x"], deps)).resolves.toBe(2);
    await expect(runCli([SETUP, UNINSTALL, "unknown"], deps)).resolves.toBe(2);
  });

  it("--mode mcp 默认 dry-run：打印条目与安装命令，不写文件", async () => {
    const { deps, lines, dataDir } = harness();

    await expect(runCli([SETUP, MODE, MCP], deps)).resolves.toBe(0);

    const text = lines.join("\n");

    expect(text).toContain(HTTP_LINE);
    expect(text).toContain(HTTP_URL_LINE);
    expect(text).toContain(TOOL_LOADING_EAGER_LINE);
    expect(text).toContain(
      `dsh plugin --profile <profile> add @deepseek-ai/dsh-mcp-client@${MCP_DEFAULT_CLIENT_PIN}`,
    );
    expect(text).toContain("dry-run");
    expect(existsSync(path.join(dataDir, "mcp"))).toBe(false);
  });

  it("--mode mcp --apply 写到数据目录下，profile 一个字都不碰", async () => {
    const { deps, lines, dataDir } = harness();

    await expect(runCli([SETUP, MODE, MCP, APPLY], deps)).resolves.toBe(0);

    const written = path.join(dataDir, "mcp", "mcp.patch.yml");

    expect(readFileSync(written, "utf8")).toContain(HTTP_LINE);
    expect(lines.join("\n")).toContain(written);
  });

  it("--mode mcp 从 --profile 的 mcpToolLoading 派生条目，不新增第二真源", async () => {
    const { deps, lines, dataDir } = harness();
    const profile = profileDir(dataDir, ON_DEMAND_CONFIG);

    await expect(runCli([SETUP, MODE, MCP, PROFILE, profile], deps)).resolves.toBe(0);
    expect(lines.join("\n")).toContain(TOOL_LOADING_ON_DEMAND_LINE);
  });

  it("--port 与 --with-auth 跟着进条目文本", async () => {
    const ported = harness();

    await expect(runCli([SETUP, MODE, MCP, PORT, "45991"], ported.deps)).resolves.toBe(0);
    expect(ported.lines.join("\n")).toContain("        url: http://127.0.0.1:45991/mcp");

    const authed = harness();

    await expect(runCli([SETUP, MODE, MCP, WITH_AUTH], authed.deps)).resolves.toBe(0);
    expect(authed.lines.join("\n")).toContain(
      `          Authorization: !!js '\`Bearer \${process.env.DSH_SCRAPLING_MCP_TOKEN}\`'`,
    );
    // 生成阶段看不到宿主进程环境，只能把前提写进输出，避免 Bearer undefined 静默失效。
    expect(authed.lines.join("\n")).toContain("DSH_SCRAPLING_MCP_TOKEN");
  });

  it("--dry-run 压过 --apply；端口不合法退 2", async () => {
    const { deps, dataDir } = harness();

    await expect(runCli([SETUP, MODE, MCP, APPLY, DRY_RUN], deps)).resolves.toBe(0);
    expect(existsSync(path.join(dataDir, "mcp"))).toBe(false);

    const bad = harness();

    await expect(runCli([SETUP, MODE, MCP, PORT, "abc"], bad.deps)).resolves.toBe(2);
    await expect(runCli([SETUP, MODE, MCP, PORT, "70000"], bad.deps)).resolves.toBe(2);
    await expect(runCli([SETUP, MODE, MCP, PORT, "0"], bad.deps)).resolves.toBe(2);
  });

  it("--mode native 不留条目", async () => {
    const { deps, lines, dataDir } = harness();

    await expect(runCli([SETUP, MODE, "native"], deps)).resolves.toBe(0);
    expect(lines.join("\n")).not.toContain("- insert:");
    await expect(runCli([SETUP, MODE, "native", APPLY], deps)).resolves.toBe(0);

    const written = path.join(dataDir, "mcp", "native.patch.yml");

    expect(readFileSync(written, "utf8")).not.toContain("- insert:");
  });

  it("official-mcp 要 profile 里开开关、命令行认风险，两样缺一退 1", async () => {
    const enabled = harness();
    const on = profileDir(
      enabled.dataDir,
      `${ENABLED_LINE}    mcpToolLoading: on-demand\n${SERVER_LINE}\n`,
    );

    await expect(runCli([SETUP, MODE, OFFICIAL, PROFILE, on], enabled.deps)).resolves.toBe(1);
    expect(enabled.lines.join("\n")).toContain("RISK_NOT_ACCEPTED");

    const noSwitch = harness();
    const plain = profileDir(noSwitch.dataDir, PLAIN_PATCH);

    await expect(
      runCli([SETUP, MODE, OFFICIAL, ACCEPT_RISK, PROFILE, plain], noSwitch.deps),
    ).resolves.toBe(1);
    expect(noSwitch.lines.join("\n")).toContain("OFFICIAL_MCP_DISABLED");

    await expect(
      runCli([SETUP, MODE, OFFICIAL, ACCEPT_RISK, PROFILE, on], enabled.deps),
    ).resolves.toBe(0);
    expect(enabled.lines.join("\n")).toContain(STDIO_LINE);
    expect(enabled.lines.join("\n")).toContain(TOOL_LOADING_ON_DEMAND_LINE);
    expect(enabled.lines.join("\n")).toContain("现在还不存在");
    expect(enabled.lines.join("\n")).toContain("setup --feature mcp --apply");
  });

  it("setup 把 profile 里的浏览器路径写进官方条目 env", async () => {
    const { deps, lines, dataDir } = harness();
    const profile = profileDir(
      dataDir,
      `${ENABLED_LINE}    browserExecutablePath: /tmp/custom chromium\n${SERVER_LINE}\n`,
    );

    await expect(
      runCli([SETUP, MODE, OFFICIAL, ACCEPT_RISK, PROFILE, profile], deps),
    ).resolves.toBe(0);

    const output = lines.join("\n");

    expect(output).toContain("        env:");
    expect(output).toContain('          SCRAPLING_EXECUTABLE_PATH: "/tmp/custom chromium"');
  });

  it("setup 拒绝相对浏览器路径：写进 patch 后会被宿主按自己的 cwd 解析", async () => {
    const { deps, lines, dataDir } = harness();
    const profile = profileDir(
      dataDir,
      `${ENABLED_LINE}    browserExecutablePath: bin/chromium\n${SERVER_LINE}\n`,
    );

    await expect(
      runCli([SETUP, MODE, OFFICIAL, ACCEPT_RISK, PROFILE, profile], deps),
    ).resolves.toBe(1);
    expect(lines.join("\n")).toContain("OFFICIAL_MCP_EXECUTABLE_PATH");
  });

  it("官方 server 已装在托管 venv 里时不再报缺二进制", async () => {
    const { deps, lines, dataDir } = harness();
    const bin = path.join(dataDir, "runtime", "venv", "bin");
    mkdirSync(bin, { recursive: true });
    writeFileSync(path.join(bin, "scrapling-mcp"), "#!/bin/sh\n", { mode: 0o755 });
    const profile = profileDir(dataDir, `${ENABLED_LINE}${SERVER_LINE}\n`);

    await expect(
      runCli([SETUP, MODE, OFFICIAL, ACCEPT_RISK, PROFILE, profile], deps),
    ).resolves.toBe(0);
    expect(lines.join("\n")).toContain(STDIO_LINE);
    expect(lines.join("\n")).not.toContain("现在还不存在");
  });

  it("doctor 缺 --profile 退 2；一致时退 0", async () => {
    const { deps } = harness();

    await expect(runCli([DOCTOR, MODE, MCP], deps)).resolves.toBe(2);
    await expect(runCli([DOCTOR], deps)).resolves.toBe(2);
    await expect(runCli([DOCTOR, MODE, "nope"], deps)).resolves.toBe(2);

    const ok = harness();

    await expect(
      runCli(
        [DOCTOR, MODE, MCP, PROFILE, profileDir(ok.dataDir, CLEAN_MCP_ENTRY, PINNED_CLIENT)],
        ok.deps,
      ),
    ).resolves.toBe(0);
    expect(ok.lines.join("\n")).toContain("一致");
  });

  it("无斜杠的相对 dataDir 也按当前 cwd 展开，status 与 doctor 都提示歧义", async () => {
    const relativeEntry = [
      CLEAN_MCP_ENTRY,
      "- id: scrapling",
      '  name: "@jayyuen66/dsh-scrapling"',
      "  config:",
      "    dataDir: relative-data",
      "",
    ].join("\n");
    const statusRun = harness();
    const profile = profileDir(statusRun.dataDir, relativeEntry, PINNED_CLIENT);

    await expect(runCli([SETUP, STATUS, PROFILE, profile], statusRun.deps)).resolves.toBe(0);

    const status = parseStatus(statusRun.lines);

    expect(status.dataDir).toBe(path.resolve("relative-data"));
    expect(status.profile.note ?? "").toContain("相对路径");

    const doctorRun = harness();

    await runCli([DOCTOR, MODE, MCP, PROFILE, profile], doctorRun.deps);

    expect(doctorRun.lines.join("\n")).toContain("相对路径");
  });

  it("doctor 拿 --port 比条目里的端口；端口写坏退 2", async () => {
    const { deps, lines, dataDir } = harness();
    const profile = profileDir(dataDir, CLEAN_MCP_ENTRY, PINNED_CLIENT);

    await expect(runCli([DOCTOR, MODE, MCP, PROFILE, profile, PORT, "45991"], deps)).resolves.toBe(
      1,
    );
    expect(lines.join("\n")).toContain("MCP_PORT_MISMATCH");

    const drift = harness();

    await expect(
      runCli([DOCTOR, MODE, MCP, PROFILE, profile, PORT, "abc"], drift.deps),
    ).resolves.toBe(2);
  });

  it("doctor 把冲突与未钉版都点名并退 1", async () => {
    const { deps, lines, dataDir } = harness();
    const profile = profileDir(dataDir, TWO_ENTRIES, {
      "@deepseek-ai/dsh-mcp-client": "0.0.1-rc.1",
    });

    await expect(runCli([DOCTOR, MODE, MCP, PROFILE, profile], deps)).resolves.toBe(1);

    const text = lines.join("\n");

    expect(text).toContain("MCP_MODE_CONFLICT");
    expect(text).toContain("MCP_CLIENT_UNPINNED");
    expect(text).toContain(MCP_DEFAULT_CLIENT_PIN);
  });

  it("doctor 提示 searchProvider 没配，并把「后端缺失」说成预期行为", async () => {
    const { deps, lines, dataDir } = harness();
    const profile = profileDir(dataDir, CLEAN_MCP_ENTRY, PINNED_CLIENT);

    await expect(runCli([DOCTOR, MODE, MCP, PROFILE, profile], deps)).resolves.toBe(0);

    const text = lines.join("\n");

    expect(text).toContain("SEARCH_PROVIDER_NOT_CONFIGURED");
    expect(text).toContain("searchProvider: scrapling");
    expect(text).toContain("SEARCH_BACKEND_MISSING");
    expect(text).toContain("预期行为");
    expect(text).toContain("一致");
  });

  it("doctor 在配了 tavilyApiKey 时不再报后端缺失", async () => {
    const { deps, lines, dataDir } = harness();
    const profile = profileDir(dataDir, `${CLEAN_MCP_ENTRY}${SEARCH_WITH_KEY}`, PINNED_CLIENT);

    await expect(runCli([DOCTOR, MODE, MCP, PROFILE, profile], deps)).resolves.toBe(0);

    const text = lines.join("\n");

    expect(text).not.toContain("SEARCH_BACKEND_MISSING");
    // searchProvider 仍然没写，所以接管提示还在：它说的是另一件事，不该被 key 挡住。
    expect(text).toContain("SEARCH_PROVIDER_NOT_CONFIGURED");
  });

  it("searchProvider 指向本插件而后端没配时，doctor 退 1 并点名不能静默回退", async () => {
    const { deps, lines, dataDir } = harness();
    readyCoreData(dataDir);
    const profile = profileDir(
      dataDir,
      `${CLEAN_MCP_ENTRY}${WEB_POINTS_HERE}${SEARCH_WITHOUT_KEY}`,
      PINNED_CLIENT,
    );

    await expect(runCli([DOCTOR, MODE, MCP, PROFILE, profile], deps)).resolves.toBe(1);

    const text = lines.join("\n");

    expect(text).toContain("WEB_PROVIDER_CONFIGURED_UNAVAILABLE");
    expect(text).toContain("searchPublicFallback");
    // 已经指名道姓指向本插件时，不再是「预期行为」那条提示，而是一条真配置错。
    expect(text).not.toContain("SEARCH_BACKEND_MISSING");
    expect(text).toContain("1 处搜索配置不一致");
    // 这几位不归 setup --mode 写，收尾那句不能把用户支到那条命令上去。
    expect(text).not.toContain("setup --mode");
  });

  it("searchProvider 指向本插件而能力包没装好时，doctor 点名先装能力包", async () => {
    const { deps, lines, dataDir } = harness();
    const profile = profileDir(
      dataDir,
      `${CLEAN_MCP_ENTRY}${WEB_POINTS_HERE}${SEARCH_WITH_KEY}`,
      PINNED_CLIENT,
    );

    await expect(runCli([DOCTOR, MODE, MCP, PROFILE, profile], deps)).resolves.toBe(1);

    const text = lines.join("\n");

    expect(text).toContain("WEB_PROVIDER_CONFIGURED_UNAVAILABLE");
    expect(text).toContain("setup --feature core --apply");
  });

  it("searchProvider 指向本插件而能力包被标成 blocked 时，doctor 不把用户支去重装", async () => {
    const { deps, lines, dataDir } = harness();
    // 平台在 runCli 期间临时改成 linux：packStates 见 installerSupported() 为假就无条件全报
    // blocked，而这与「没装」是两件事 —— 那些平台上 resolveRuntime 仍能回落 PATH 的 python3。
    const restore = mockPlatform("linux", "x64");
    try {
      const profile = profileDir(
        dataDir,
        `${CLEAN_MCP_ENTRY}${WEB_POINTS_HERE}${SEARCH_WITH_KEY}`,
        PINNED_CLIENT,
      );

      await expect(runCli([DOCTOR, MODE, MCP, PROFILE, profile], deps)).resolves.toBe(1);
    } finally {
      restore();
    }
    const text = lines.join("\n");

    expect(text).toContain("WEB_PROVIDER_CONFIGURED_UNAVAILABLE");
    expect(text).toContain("blocked");
    // 关键：不能出现那条在这台机器上永远修不好的命令。
    expect(text).not.toContain("setup --feature core --apply");
    expect(text).toContain("pythonBin");
  });

  it("能力包与后端都就绪时 doctor 退 0 并报一致", async () => {
    const { deps, lines, dataDir } = harness();
    readyCoreData(dataDir);
    const profile = profileDir(
      dataDir,
      `${CLEAN_MCP_ENTRY}${WEB_POINTS_HERE}${SEARCH_WITH_KEY}`,
      PINNED_CLIENT,
    );

    await expect(runCli([DOCTOR, MODE, MCP, PROFILE, profile], deps)).resolves.toBe(0);
    expect(lines.join("\n")).toContain("一致");
  });

  it("searchBackend 写成本包没有的后端时 doctor 判红并给可写名单", async () => {
    // provider 不拒未知后端：它按 deps.backend 走到 endpointOf 的 switch，落空之后连对端都取不到，
    // 坏要等到每次查询才现形。doctor 此前对这一位完全沉默（既不算 auto 也不在凭据表里）。
    const { deps, lines, dataDir } = harness();
    readyCoreData(dataDir);
    const profile = profileDir(
      dataDir,
      `${CLEAN_MCP_ENTRY}${WEB_POINTS_HERE}${SEARCH_ENTRY_ID}\n  config:\n    searchBackend: brve\n`,
      PINNED_CLIENT,
    );

    await expect(runCli([DOCTOR, MODE, MCP, PROFILE, profile], deps)).resolves.toBe(1);

    const text = lines.join("\n");

    expect(text).toContain("SEARCH_BACKEND_INVALID");
    expect(text).toContain("searchBackend=brve 不是本包实现的后端");
    expect(text).toContain(
      "auto / tavily / bing / brave / serper / duckduckgo / searxng / deepseek",
    );
    // 名单里的一档写对时不该被这条判据波及。
    expect(text).not.toContain("SEARCH_AUTH");
  });

  it("searchBackend 只写了键名时按 auto 解释，不判成未知后端", async () => {
    const { deps, lines, dataDir } = harness();
    readyCoreData(dataDir);
    const profile = profileDir(
      dataDir,
      `${CLEAN_MCP_ENTRY}${WEB_POINTS_HERE}${SEARCH_ENTRY_ID}\n  config:\n    searchBackend:\n`,
      PINNED_CLIENT,
    );

    // 空值 ⇒ 未配置 ⇒ auto，于是走的还是「指向本插件而后端没配」那一条判据（退 1）。
    await expect(runCli([DOCTOR, MODE, MCP, PROFILE, profile], deps)).resolves.toBe(1);

    const text = lines.join("\n");

    expect(text).not.toContain("SEARCH_BACKEND_INVALID");
    expect(text).toContain("WEB_PROVIDER_CONFIGURED_UNAVAILABLE");
  });

  it("显式指定后端却缺凭据时按 SEARCH_AUTH 退 1", async () => {
    const { deps, lines, dataDir } = harness();
    readyCoreData(dataDir);
    const patch = `${CLEAN_MCP_ENTRY}${WEB_POINTS_HERE}${[
      SEARCH_ENTRY_ID,
      "  config:",
      "    searchBackend: brave",
      "",
    ].join("\n")}`;
    const profile = profileDir(dataDir, patch, PINNED_CLIENT);

    await expect(runCli([DOCTOR, MODE, MCP, PROFILE, profile], deps)).resolves.toBe(1);

    const text = lines.join("\n");

    expect(text).toContain("SEARCH_AUTH");
    expect(text).toContain("braveApiKey");
  });

  it("引号没闭合的标量不被当成 scrapling，doctor 仍按没指向本插件解释现状", async () => {
    const { deps, lines, dataDir } = harness();
    readyCoreData(dataDir);
    const patch = `${CLEAN_MCP_ENTRY}${[
      "- id: web",
      "  config:",
      '    searchProvider: "scrapling',
      "",
    ].join("\n")}`;
    const profile = profileDir(dataDir, patch, PINNED_CLIENT);

    await expect(runCli([DOCTOR, MODE, MCP, PROFILE, profile], deps)).resolves.toBe(0);

    const text = lines.join("\n");

    // 没闭合的引号读不成 scrapling：不该判「已指向本插件却不可用」，仍按「没配」解释。
    expect(text).not.toContain("WEB_PROVIDER_CONFIGURED_UNAVAILABLE");
    expect(text).toContain("SEARCH_BACKEND_MISSING");
  });

  it("显式后端缺凭据但没指向本插件时只提示 SEARCH_AUTH，不判红", async () => {
    const { deps, lines, dataDir } = harness();
    const patch = `${CLEAN_MCP_ENTRY}${[
      SEARCH_ENTRY_ID,
      "  config:",
      "    searchBackend: brave",
      "",
    ].join("\n")}`;
    const profile = profileDir(dataDir, patch, PINNED_CLIENT);

    await expect(runCli([DOCTOR, MODE, MCP, PROFILE, profile], deps)).resolves.toBe(0);

    const text = lines.join("\n");

    expect(text).toContain("SEARCH_AUTH searchBackend=brave");
    expect(text).toContain("braveApiKey");
    expect(text).toContain("一致");
  });

  it("安装失败按 InstallError 的 code 报出并退 1", async () => {
    const { deps, lines } = harness();

    await expect(
      runCli([SETUP, FEATURE, CORE, APPLY], {
        ...deps,
        installPackFn: async () => {
          throw new InstallError("INSTALL_NETWORK", "no network");
        },
      }),
    ).resolves.toBe(1);
    expect(lines.join("\n")).toContain("INSTALL_NETWORK: no network");
  });

  it("未知错误也统一处理为退 1", async () => {
    const { deps, lines } = harness();

    await expect(
      runCli([SETUP, FEATURE, CORE, APPLY], {
        ...deps,
        installPackFn: async () => {
          throw new Error("boom");
        },
      }),
    ).resolves.toBe(1);
    expect(lines.join("\n")).toContain("command failed: Error: boom");
  });

  it("dataDir 默认读 DSH_SCRAPLING_DATA_DIR，并走默认输出口", async () => {
    const dir = tempDir();
    const { lines } = await withEnvDataDir(dir, async () => {
      await expect(runCli([SETUP, STATUS])).resolves.toBe(0);
    });
    // 读字段而不是比子串：输出是 JSON，Windows 的路径反斜杠在 JSON 里是转义过的
    // （`C:\\Users\\…`），拿原始路径去 toContain 只在 POSIX 上成立。
    const parsed = JSON.parse(lines.join("\n")) as { dataDir?: string };

    expect(parsed.dataDir).toBe(dir);
  });

  it("dataDir 环境变量写相对路径时按当前目录归一", async () => {
    // 这一位最后会拼成写进 cordis.patch.yml 的 `command:`，而相对路径是按**宿主进程**的
    // cwd 解析的：setup 打出来的那条与宿主真正起的那条不是同一个文件，失败要等宿主启动那次才现形。
    const { lines } = await withEnvDataDir("scratch-data", async () => {
      await expect(runCli([SETUP, STATUS])).resolves.toBe(0);
    });
    const parsed = JSON.parse(lines.join("\n")) as { dataDir?: string };

    // 期望值独立写死：绝对化就是「按当前工作目录接上这一段」。
    expect(parsed.dataDir).toBe(path.join(process.cwd(), "scratch-data"));
    expect(path.isAbsolute(parsed.dataDir ?? "")).toBe(true);
  });

  it("空的 DSH_SCRAPLING_DATA_DIR 落回家目录", async () => {
    const { lines } = await withEnvDataDir("", async () => {
      await expect(runCli([SETUP, STATUS])).resolves.toBe(0);
    });

    // 空串按「没设」处理，落回的就是 defaultDataDir() 那一支：断的是字段值，
    // 不是「有没有输出」——任何一行非空输出（含错误行）都能过后半句。
    expect(parseStatus(lines).dataDir).toBe(path.join(os.homedir(), ".dsh-scrapling"));
  });

  it("uninstall 把包与 purge 原样交给 installer", async () => {
    const { deps, lines } = harness();

    await expect(runCli([SETUP, UNINSTALL, CORE, PURGE, APPLY], deps)).resolves.toBe(0);
    expect(lines.join("\n")).toContain("uninstalled core (purged data)");

    const browser = harness();

    await expect(runCli([SETUP, UNINSTALL, BROWSER, APPLY], browser.deps)).resolves.toBe(0);
    expect(browser.lines.join("\n")).toContain("uninstalled browser");
  });

  it("uninstall 的假实现收到 purge 位", async () => {
    const { deps, calls } = harness();

    await expect(runCli([SETUP, UNINSTALL, CORE, PURGE, APPLY], deps)).resolves.toBe(0);
    await expect(runCli([SETUP, UNINSTALL, MCP, APPLY], deps)).resolves.toBe(0);
    expect(calls).toStrictEqual([`${CORE}:purge`, MCP]);
  });

  // 卸载与安装是同一类写动词：不带 --apply 时只能是计划，不能删文件。
  it("uninstall 默认只打印计划，一个文件都不动", async () => {
    const { deps, lines, calls, dataDir } = harness();

    await expect(runCli([SETUP, UNINSTALL, CORE], deps)).resolves.toBe(0);
    expect(calls).toStrictEqual([]);
    expect(lines.join("\n")).toContain("dry-run; add --apply to uninstall");
    // 计划行必须点名包与位置，否则「dry-run」三个字等于什么都没说。
    expect(lines.join("\n")).toContain(`uninstall core from ${path.join(dataDir, "runtime")}`);
  });

  it("--apply 与 --dry-run 同时给出时卸载也按 dry-run 走", async () => {
    const { deps, lines, calls } = harness();

    await expect(runCli([SETUP, UNINSTALL, CORE, APPLY, DRY_RUN], deps)).resolves.toBe(0);
    expect(calls).toStrictEqual([]);
    expect(lines.join("\n")).toContain("dry-run：--dry-run 压过 --apply");
  });

  it("安装锁被占时 uninstall 报 INSTALL_BUSY 且不调用卸载", async () => {
    const { deps, lines, calls, dataDir } = harness();
    mkdirSync(path.join(dataDir, "runtime"), { recursive: true });
    // 活进程（就是本进程）持锁：与 install 同一把 runtime/install.lock。
    const held = await acquireLock(path.join(dataDir, "runtime", "install.lock"));
    try {
      await expect(runCli([SETUP, UNINSTALL, CORE, APPLY], deps)).resolves.toBe(1);
      expect(lines.join("\n")).toContain("INSTALL_BUSY");
      expect(calls).toStrictEqual([]);
    } finally {
      await held.release();
    }
  });
});
