// test/installer.test.ts —— lib/installer.ts 的安装边界（下载、解压、锁、平台闸）。
//
// 头一行写本文件自己的路径：这几份测试的头注释是给读 test/ 的人定位用的，
// 写成被测模块的路径会被当成植入在 lib 里的注释。

import { createHash } from "node:crypto";
import { spawn } from "node:child_process";
import http from "node:http";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { mkdir, open, readFile, writeFile } from "node:fs/promises";
import { once } from "node:events";
import os from "node:os";
import path from "node:path";
import type { AddressInfo } from "node:net";
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { mockPlatform } from "./managed-host.ts";
import {
  acquireLock,
  loadNativeLock,
  lockFd,
  createCurlDownloader,
  defaultInstallerIO,
  errorCodeOf,
  installBrowser,
  installCapabilityPack,
  installCore,
  installPython,
  InstallError,
  packStates,
  readRuntimeState,
  rewriteShebangs,
  runOnce,
  repairCapabilityPack,
  uninstallCapabilityPack,
  withInstallLock,
} from "../lib/installer.ts";
import type { InstallerIO, NativeLock, SpawnResult } from "../lib/installer.ts";
import { managedPythonPath, runtimeManifest } from "../lib/runtime.ts";

// 还原阶段的 rename 会被单独打开：只有「从 .tmp/venv-previous-* 出发」的那一次失败，
// 其余文件操作全走真实实现。判的是「还原失败时旧 venv 不被收尾清理删掉」。
const renameGate = vi.hoisted(() => ({ failRestore: false, failCopy: false, failPromote: false }));
const fsGate = vi.hoisted(() => ({
  failRm: "",
  failStat: "",
  failRead: "",
  failWrite: "",
}));
const COPY_FAILURE = "simulated copy failure";
const documentsReaddirGate = vi.hoisted(() => ({ fail: false }));

function matchesPath(value: unknown, part: string): boolean {
  return typeof value === "string" && value.includes(part);
}

vi.mock("node:fs/promises", async (importOriginal) => {
  const actual = await importOriginal<typeof import("node:fs/promises")>();
  return {
    ...actual,
    rm: async (...args: Parameters<typeof actual.rm>) => {
      if (fsGate.failRm !== "" && matchesPath(args[0], fsGate.failRm)) {
        throw new Error("simulated rm failure");
      }
      return actual.rm(...args);
    },
    stat: async (...args: Parameters<typeof actual.stat>) => {
      if (fsGate.failStat !== "" && matchesPath(args[0], fsGate.failStat)) {
        throw new Error("simulated stat failure");
      }
      return actual.stat(...args);
    },
    readFile: async (...args: Parameters<typeof actual.readFile>) => {
      if (fsGate.failRead !== "" && matchesPath(args[0], fsGate.failRead)) {
        throw new Error("simulated read failure");
      }
      return actual.readFile(...args);
    },
    writeFile: async (...args: Parameters<typeof actual.writeFile>) => {
      if (fsGate.failWrite !== "" && matchesPath(args[0], fsGate.failWrite)) {
        throw new Error("simulated write failure");
      }
      return actual.writeFile(...args);
    },
    readdir: async (...args: Parameters<typeof actual.readdir>) => {
      if (documentsReaddirGate.fail && String(args[0]).endsWith(path.join("runtime", "venv"))) {
        throw new Error("simulated documents readdir failure");
      }
      return actual.readdir(...args);
    },
    cp: async (
      from: Parameters<typeof actual.cp>[0],
      to: Parameters<typeof actual.cp>[1],
      options?: Parameters<typeof actual.cp>[2],
    ) => {
      // 只打开「数字签名过了、解释器还没落地」的那一次拷贝：判的是暂存目录会被清掉、
      // 托管位置不留下半份（原先先 rm 再 cp，这一步失败就是两头空）。
      //
      // 失败前先真的把目标目录建出来并写一份文件：裸 `throw` 时 cp 一个字节都没写，
      // 「没有 .new-* 残留」这句话在**清理逻辑整段被删掉**时照样成立（变异实测：去掉 catch
      // 里那句 rm，这条用例仍然全绿）。半份目录在场，才轮到清理那一支说话。
      if (renameGate.failCopy && String(to).includes(".new-")) {
        const staging = String(to);
        await actual.mkdir(staging, { recursive: true });
        await actual.writeFile(path.join(staging, "half-copied-python"), "partial\n");
        throw new Error(COPY_FAILURE);
      }
      await actual.cp(from, to, options);
    },
    rename: async (
      from: Parameters<typeof actual.rename>[0],
      to: Parameters<typeof actual.rename>[1],
    ) => {
      if (renameGate.failRestore && String(from).includes("venv-previous-")) {
        throw new Error("simulated restore failure");
      }
      if (renameGate.failPromote && String(from).includes(".new-")) {
        throw new Error("simulated promote failure");
      }
      await actual.rename(from, to);
    },
  };
});

const created: string[] = [];

// 本文件的解压夹具按 macOS arm64 的 POSIX 布局写（`python/bin/python3`、
// `runtime/venv/bin/python3`）。在 Windows 跑这些用例时钉一次 darwin/arm64，
// 路径布局才与夹具对得上；显式验 win32 或其他平台的用例各自再套一层 mockPlatform。
function withDarwinFixturePlatform(): {
  beforeAll: () => void;
  afterAll: () => void;
} {
  let restore: (() => void) | undefined;
  return {
    beforeAll: () => {
      restore = mockPlatform("darwin", "arm64");
    },
    afterAll: () => {
      restore?.();
    },
  };
}

/**
 * 回收本文件登记的临时目录。
 *
 * 登记表是整个文件共享的，原先只有四个 describe 的 afterEach 顺手 `splice(0)`：单独跑某个
 * describe（`vitest -t installBrowser`）、用例在下一个钩子之前失败、或 describe 顺序调整时，
 * 目录就留在系统临时目录里。现在每个 describe 自己调一次，回收函数只有一份。
 */
function drainCreatedDirs(): void {
  for (const dir of created.splice(0)) {
    rmSync(dir, { recursive: true, force: true });
  }
}
/**
 * 解压桩的共同部分：在解压目标里造出一层 `python/bin/python3`。
 *
 * 八处用例原先各抄这三行（其中一处还是同步 fs），新增用例时容易复制出细微差异；
 * 布局不同的那一处（`python3.14` + 符号链接）自己写，不复用这里。
 *
 * @param destination - 解压目标目录
 */
async function stagePythonBin(destination: string): Promise<void> {
  const bin = path.join(destination, "python", "bin");
  await mkdir(bin, { recursive: true });
  await writeFile(path.join(bin, "python3"), "#!/bin/sh\n", { mode: 0o755 });
}

const MANAGED_PYTHON = "/managed/python3";
const STATE_FILE = "state.json";
const STORAGE_DB = "elements_storage.db";
const CHROMIUM_DIR = "chromium-1";
const CHROME_MAC = "chrome-mac";
const ASSET_URL = "https://example.invalid/asset";
const ARCHIVE_NAME = "python.tar.gz";
const NEW_PYTHON = "new-python\n";
const DOCUMENTS_REQUIREMENTS_FILE = "documents-requirements.txt";
const DOCUMENTS_MARKER = "pypdf-7.4.2.dist-info";
const RUNTIME_REQUIREMENTS = "runtime-requirements.txt";
const PYTHON_VERSION_DIR = "python3.14";
const DOCUMENTS_SITE = path.join("lib", PYTHON_VERSION_DIR, "site-packages");
const WIN32_SCRIPTS = "Scripts";
const WIN32_PYTHON = "python.exe";
const MCP_SCRIPT = "scrapling-mcp";
const DOCUMENTS_REQUIREMENTS =
  "pypdf==7.4.2 --hash=sha256:50c057d2928b337757944aff50d9da4f72666381f9f94f3684f490f1380bd3f7\n";
const INSTALL_LOCK = "install.lock";
const REPLACEMENT_JOURNAL = ".replacement.json";
const OLD_PYTHON = "old-python\n";
const BACKUP_FIXTURE = "python-previous-fixture";
const STAGING_FIXTURE = "python-staging-fixture";
const OLD_MARKER = "old-marker";
const OLD_MARKER_BODY = "still installed\n";

type RunStep = (
  argv: readonly string[],
  options?: { env?: NodeJS.ProcessEnv },
) => Promise<SpawnResult>;
const failedCurlRun: RunStep = async () => ({
  code: 22,
  stdout: "",
  stderr: "curl: (22) The requested URL returned error: 404",
});
const missingCurlRun: RunStep = async () => ({
  code: null,
  stdout: "",
  stderr: "spawn curl ENOENT",
});
const curlTooLargeRun: RunStep = async () => ({ code: 63, stdout: "", stderr: "" });

/**
 * 关掉测试用的 HTTP 服务并等到句柄真的释放。
 *
 * `server.close()` 不 await：还有 keep-alive 连接时它不会立即完成，句柄留给测试进程，
 * 部分环境会报 open handle 或把用例拖到超时。先切断连接再等 close 回调。
 *
 * @param server - 本用例起的那一个服务
 */
async function closeHttpServer(server: http.Server): Promise<void> {
  server.closeAllConnections();
  server.close();
  await once(server, "close");
}

function tempDir(): string {
  const dir = mkdtempSync(path.join(os.tmpdir(), "dsh-install-"));
  created.push(dir);
  return dir;
}

/** 跑一段必失败的调用并交回它抛出的值；不在测试里散写 try/catch。 */
function thrownBy(run: () => unknown): unknown {
  let thrown: unknown = null;
  try {
    run();
  } catch (error_: unknown) {
    // gates-allow: 用例要收抛出物再断言，不在这里重抛
    thrown = error_;
  }
  return thrown;
}

function writePackState(dataDir: string, packs: unknown): void {
  mkdirSync(path.join(dataDir, "runtime"), { recursive: true });
  writeFileSync(path.join(dataDir, "runtime", STATE_FILE), JSON.stringify({ packs }));
}

/** 造一份中断后的替换日志；路径相对 runtime/，与生产恢复协议一致。 */
function writeReplacementJournal(
  dataDir: string,
  paths: { target: string; backup: string; staging: string },
  phase: "prepared" | "promoted" = "prepared",
): void {
  const runtimeDir = path.join(dataDir, "runtime");
  mkdirSync(runtimeDir, { recursive: true });
  writeFileSync(
    path.join(runtimeDir, REPLACEMENT_JOURNAL),
    JSON.stringify({ version: 1, ...paths, phase }),
  );
}

function sha256(bytes: Uint8Array): string {
  return createHash("sha256").update(bytes).digest("hex");
}

/** 新的 InstallerIO 契约：把夹具字节直接写到调用方给出的目标文件。 */
function downloadTo(bytes: Uint8Array): InstallerIO["download"] {
  return async (_url, destination) => {
    await writeFile(destination, bytes);
  };
}

function installableAsset(): typeof runtimeManifest.darwinArm64 {
  const bytes = new TextEncoder().encode("archive");
  return { ...runtimeManifest.darwinArm64, sha256: sha256(bytes) };
}

function pythonTarget(dataDir: string): string {
  return path.dirname(path.dirname(managedPythonPath(dataDir)));
}

function preparedJournal(dataDir: string, phase: "prepared" | "promoted"): void {
  const runtimeDir = path.join(dataDir, "runtime");
  const backup = path.join(runtimeDir, ".tmp", BACKUP_FIXTURE);
  const staging = path.join(runtimeDir, ".tmp", STAGING_FIXTURE);
  mkdirSync(path.join(backup, "bin"), { recursive: true });
  writeFileSync(path.join(backup, "bin", "python3"), OLD_PYTHON, { mode: 0o755 });
  mkdirSync(staging, { recursive: true });
  writeReplacementJournal(
    dataDir,
    {
      target: path.relative(runtimeDir, pythonTarget(dataDir)),
      backup: path.relative(runtimeDir, backup),
      staging: path.relative(runtimeDir, staging),
    },
    phase,
  );
}

function fakeIO(overrides: Partial<InstallerIO> = {}): InstallerIO {
  return {
    download: downloadTo(new Uint8Array()),
    extract: async () => {
      await Promise.resolve();
    },
    spawn: async () => ({ code: 0, stdout: "", stderr: "" }),
    ...overrides,
  };
}

function pythonIO(): InstallerIO {
  return fakeIO({
    download: downloadTo(new TextEncoder().encode("archive")),
    extract: async (_archive, destination) => {
      await stagePythonBin(destination);
    },
  });
}

function markDocumentsInstall(argv: readonly string[]): void {
  if (!argv.includes("pip") || !argv.some((item) => item.endsWith(DOCUMENTS_REQUIREMENTS_FILE))) {
    return;
  }
  const staging = path.dirname(path.dirname(argv[0] ?? ""));
  const marker = path.join(staging, DOCUMENTS_SITE, DOCUMENTS_MARKER);
  mkdirSync(marker, { recursive: true });
}

function venvSpawner(calls: string[][], pip: SpawnResult): InstallerIO["spawn"] {
  return async (argv): Promise<SpawnResult> => {
    calls.push([...argv]);
    if (argv.includes("venv")) {
      const target = argv.at(-1) ?? "";
      mkdirSync(path.join(target, "bin"), { recursive: true });
      // 真 venv 的解释器是可执行的；这里给 0755，因为 `packStates` 用的判据现在与
      // `resolveRuntime` 同源（`executable()`：普通文件 + 可执行位）。造一份 0644 的
      // 假解释器会让「装好了」被读成「没装/坏了」。
      writeFileSync(path.join(target, "bin", "python3"), "#!/bin/sh\n", { mode: 0o755 });
      return { code: 0, stdout: "", stderr: "" };
    }
    markDocumentsInstall(argv);
    return pip;
  };
}

function requirementsRepoRoot(): string {
  const repoRoot = tempDir();
  mkdirSync(path.join(repoRoot, "py"), { recursive: true });
  writeFileSync(path.join(repoRoot, "py", RUNTIME_REQUIREMENTS), "scrapling==0.5\n");
  writeFileSync(path.join(repoRoot, "py", DOCUMENTS_REQUIREMENTS_FILE), DOCUMENTS_REQUIREMENTS);
  return repoRoot;
}

function browserSpawner(): InstallerIO["spawn"] {
  return async (_argv, options): Promise<SpawnResult> => {
    const browsers = options?.env?.["PLAYWRIGHT_BROWSERS_PATH"] ?? "";
    mkdirSync(path.join(browsers, CHROMIUM_DIR, CHROME_MAC), { recursive: true });
    writeFileSync(path.join(browsers, CHROMIUM_DIR, CHROME_MAC, "Chromium"), "");
    return { code: 0, stdout: "", stderr: "" };
  };
}

/**
 * 断言本机 PATH 上真的有可用的 curl。
 *
 * 下面两条用例钉的是 curl 的旗标组合（`--fail` 不吞 200、503 报 INSTALL_NETWORK），而
 * `createCurlDownloader` 在 curl 非零时退回 fetch：没有 curl 的机器上这两条走的是 fetch
 * 分支，断言照样绿而 curl 一次没跑。curl 缺不缺不是这条用例的判据，静默换路才是。
 * 分支本身由 `describe("createCurlDownloader")` 用假 runner 逐条钉住。
 *
 * @param io - 用哪一份 IO 去问
 */
async function expectCurlAvailable(io: InstallerIO): Promise<void> {
  const probe = await io.spawn(["curl", "--version"]);

  expect(probe.code, "本机 PATH 上没有可用的 curl：下面两条旗标组合用例落不到 curl 上").toBe(0);
}

describe("defaultInstallerIO", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    drainCreatedDirs();
  });

  it("download 走系统 curl 直接写入目标文件", async () => {
    // 真起一次本地 HTTP 服务：这一条钉的是旗标组合本身（--fail 不吞 200、--location
    // 不破坏本地回显），假 runner 的那组测不到它。
    await expectCurlAvailable(defaultInstallerIO);
    const bytes = new TextEncoder().encode("payload");
    const destination = path.join(tempDir(), "asset.bin");
    const server = http.createServer((_request, response) => {
      response.writeHead(200, { "content-type": "application/octet-stream" });
      response.end(bytes);
    });
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    try {
      const { port } = server.address() as AddressInfo;
      await defaultInstallerIO.download(
        `http://127.0.0.1:${String(port)}/asset`,
        destination,
        bytes.length,
      );

      expect(Buffer.from(readFileSync(destination)).equals(Buffer.from(bytes))).toBe(true);
    } finally {
      await closeHttpServer(server);
    }
  });

  it("download 遇 HTTP 错误报 INSTALL_NETWORK", async () => {
    await expectCurlAvailable(defaultInstallerIO);
    const destination = path.join(tempDir(), "asset.bin");
    const server = http.createServer((_request, response) => {
      response.writeHead(503);
      response.end();
    });
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    try {
      const { port } = server.address() as AddressInfo;
      const error = await defaultInstallerIO
        .download(`http://127.0.0.1:${String(port)}/asset`, destination, 1024)
        .catch((error_: unknown) => error_);

      expect((error as InstallError).code).toBe("INSTALL_NETWORK");
      expect(existsSync(destination)).toBe(false);
    } finally {
      await closeHttpServer(server);
    }
  });

  // 兜底超时：不结束的子进程必须被掐掉。判据是「拿到回执」而不是「等它自然结束」——
  // 卡住与失败在界面上是两回事，卡住更难自查（安装界面停在 installing，用户没有出路）。
  it("子进程不结束时报一条失败回执，而不是永远挂着", async () => {
    const started = Date.now();
    const result = await runOnce([process.execPath, "-e", "setInterval(() => {}, 1000);"], {
      timeoutMs: 200,
    });

    expect(result.code).toBeNull();
    expect(result.stderr).toContain("200ms");
    expect(Date.now() - started).toBeLessThan(10_000);
  });

  // 输出封顶：`pip install` 失败时能刷出几 MB，而调用方只取前 400 字符做归因。
  it("子进程输出超过上限时截尾并留标记", async () => {
    const result = await runOnce([
      process.execPath,
      "-e",
      "process.stdout.write('x'.repeat(200 * 1024));",
    ]);

    expect(result.code).toBe(0);
    expect(result.stdout.length).toBeLessThan(70 * 1024);
    expect(result.stdout).toContain("后续内容已丢弃");
  });

  it("spawn 收 stdout/stderr 与退出码，extract 解 tar 且坏包报 INSTALL_FAILED", async () => {
    const dir = tempDir();
    const source = path.join(dir, "source");
    mkdirSync(source, { recursive: true });
    writeFileSync(path.join(source, "hello.txt"), "hi");
    const archive = path.join(dir, "payload.tar.gz");

    const captured = await defaultInstallerIO.spawn([
      process.execPath,
      "-e",
      "process.stdout.write('out'); process.stderr.write('err'); process.exit(3);",
    ]);

    expect(captured).toStrictEqual({ code: 3, stdout: "out", stderr: "err" });

    // Windows 上 PATH 里先到的可能是 Git 的 GNU tar，它把 `C:\…` 当远端主机（要
    // --force-local 才认本地），于是 -f 收一个盘符路径就退 2。系统自带的 System32 是
    // bsdtar，没有这个坑；把那一格排到前面，测的仍是安装器真用的那支 tar。
    const savedPath = process.env["PATH"];
    if (process.platform === "win32") {
      const system32 = path.join(process.env["SystemRoot"] ?? String.raw`C:\Windows`, "System32");
      process.env["PATH"] = `${system32}${path.delimiter}${savedPath ?? ""}`;
    }
    try {
      const packed = await defaultInstallerIO.spawn(["tar", "-czf", archive, "-C", source, "."]);
      if (packed.code !== 0) {
        throw new Error(`tar -czf 失败（${String(packed.code)}）：${packed.stderr}`);
      }

      const destination = path.join(dir, "destination");
      mkdirSync(destination);
      await defaultInstallerIO.extract(archive, destination);

      expect(readFileSync(path.join(destination, "hello.txt"), "utf8")).toBe("hi");

      const broken = path.join(dir, "broken.tar.gz");
      writeFileSync(broken, "not a tarball");
      const error = await defaultInstallerIO
        .extract(broken, destination)
        .catch((error_: unknown) => error_);

      expect((error as InstallError).code).toBe("INSTALL_FAILED");
    } finally {
      if (savedPath === undefined) {
        delete process.env["PATH"];
      } else {
        process.env["PATH"] = savedPath;
      }
    }
  });

  it("空 argv 由 spawn 自己拒绝", async () => {
    await expect(defaultInstallerIO.spawn([])).rejects.toThrow(/cannot be empty/u);
  });

  it("spawn 失败时交回 code null 与原始错误", async () => {
    const result = await defaultInstallerIO.spawn(["dsh-scrapling-no-such-binary"]);

    expect(result.code).toBeNull();
    expect(result.stderr).toMatch(/ENOENT|no such file/iu);
  });
});

describe("createCurlDownloader", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    drainCreatedDirs();
  });

  it("curl 成功时直接写入目标文件", async () => {
    const bytes = new Uint8Array([1, 2, 3]);
    const destination = path.join(tempDir(), "asset.bin");
    const runStep: RunStep = async (argv) => {
      const output = argv[argv.indexOf("--output") + 1] ?? "";

      expect(output).toBe(destination);
      expect(argv[argv.indexOf("--max-filesize") + 1]).toBe("3");

      writeFileSync(output, bytes);
      return { code: 0, stdout: "", stderr: "" };
    };
    await createCurlDownloader(runStep)(ASSET_URL, destination, bytes.length);

    expect(Buffer.from(readFileSync(destination)).equals(Buffer.from(bytes))).toBe(true);
  });

  it("curl 退非零报 INSTALL_NETWORK，不再改走 fetch", async () => {
    const fetchSpy = vi.fn<typeof fetch>();
    vi.stubGlobal("fetch", fetchSpy);
    const destination = path.join(tempDir(), "asset.bin");
    const error = await createCurlDownloader(failedCurlRun)(ASSET_URL, destination, 1024).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_NETWORK");
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(existsSync(destination)).toBe(false);
  });

  it("curl 不在（spawn 失败）时退回 fetch 并写文件", async () => {
    const bytes = new Uint8Array([9]);
    const destination = path.join(tempDir(), "asset.bin");
    vi.stubGlobal("fetch", async () => new Response(bytes, { status: 200 }));
    await createCurlDownloader(missingCurlRun)(ASSET_URL, destination, bytes.length);

    expect(Buffer.from(readFileSync(destination)).equals(Buffer.from(bytes))).toBe(true);
  });

  it("curl 不在时 fetch 连接 20s 拿不到响应头报 INSTALL_NETWORK", async () => {
    vi.useFakeTimers();
    try {
      const waiting = Promise.withResolvers<Response>();
      vi.stubGlobal("fetch", (_url: string, init?: RequestInit) => {
        init?.signal?.addEventListener("abort", () => {
          const reason: unknown = init.signal?.reason;
          waiting.reject(reason instanceof Error ? reason : new Error("aborted"));
        });
        return waiting.promise;
      });
      const destination = path.join(tempDir(), "asset.bin");
      const pending = (async (): Promise<unknown> => {
        try {
          await createCurlDownloader(missingCurlRun)(ASSET_URL, destination, 1024);
          return null;
        } catch (error_: unknown) {
          return error_;
        }
      })();
      await vi.advanceTimersByTimeAsync(19_999);

      expect(vi.getTimerCount()).toBeGreaterThan(0);

      await vi.advanceTimersByTimeAsync(1);
      const error = await pending;

      expect(error).toBeInstanceOf(InstallError);
      expect((error as InstallError).code).toBe("INSTALL_NETWORK");
      expect((error as Error).message).toContain("20s");
      expect(existsSync(destination)).toBe(false);
    } finally {
      vi.useRealTimers();
      vi.unstubAllGlobals();
    }
  });

  it("curl 不在且 fetch 非 2xx 时报 INSTALL_NETWORK", async () => {
    const destination = path.join(tempDir(), "asset.bin");
    vi.stubGlobal("fetch", async () => new Response("", { status: 503 }));
    const error = await createCurlDownloader(missingCurlRun)(ASSET_URL, destination, 1024).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_NETWORK");
    expect((error as Error).message).toContain("503");
    expect(existsSync(destination)).toBe(false);
  });

  it("fetch 流超过字节上限时报 INSTALL_ASSET_TOO_LARGE 并删掉半份文件", async () => {
    const destination = path.join(tempDir(), "asset.bin");
    vi.stubGlobal("fetch", async () => new Response(new Uint8Array([1, 2, 3, 4]), { status: 200 }));
    const error = await createCurlDownloader(missingCurlRun)(ASSET_URL, destination, 3).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_ASSET_TOO_LARGE");
    expect(existsSync(destination)).toBe(false);
  });
});

describe("installPython", () => {
  const platform = withDarwinFixturePlatform();

  beforeAll(platform.beforeAll);

  afterAll(platform.afterAll);

  it("哈希不符时报 INSTALL_HASH_MISMATCH 且不留临时目录", async () => {
    const dataDir = tempDir();
    const io = fakeIO({ download: downloadTo(new Uint8Array([1, 2, 3])) });
    const error = await installPython(runtimeManifest.darwinArm64, dataDir, io).catch(
      (error_: unknown) => error_,
    );

    expect(error).toBeInstanceOf(InstallError);
    expect((error as InstallError).code).toBe("INSTALL_HASH_MISMATCH");
    expect(existsSync(path.join(dataDir, "runtime", ".tmp"))).toBe(false);
  });

  it("下载直接落到临时文件，并收到清单的字节上限", async () => {
    const dataDir = tempDir();
    const bytes = new TextEncoder().encode("archive");
    const asset = { ...runtimeManifest.darwinArm64, sha256: sha256(bytes) };
    const calls: unknown[][] = [];
    const io = fakeIO({
      download: async (...args: unknown[]) => {
        calls.push(args);
        const [, destination] = args;
        if (typeof destination === "string") {
          await writeFile(destination, bytes);
        }
      },
      extract: async (_archive, destination) => {
        await stagePythonBin(destination);
      },
    });
    await installPython(asset, dataDir, io);

    expect(calls).toHaveLength(1);
    expect(calls[0]?.[0]).toBe(asset.url);
    expect(calls[0]?.[1]).toContain(".tmp");
    expect(calls[0]?.[2]).toBe(asset.sizeBytes);
  });

  it("哈希读取下载文件，不信任 download 的返回值", async () => {
    const dataDir = tempDir();
    const bytes = new TextEncoder().encode("archive");
    const asset = { ...runtimeManifest.darwinArm64, sha256: sha256(bytes) };
    const io = fakeIO({
      download: downloadTo(bytes),
      extract: async (_archive, destination) => {
        await stagePythonBin(destination);
      },
    });

    await expect(installPython(asset, dataDir, io)).resolves.toMatchObject({
      pythonPath: managedPythonPath(dataDir),
    });
  });

  it("下载文件超过 asset.sizeBytes 时报 INSTALL_ASSET_TOO_LARGE", async () => {
    const dataDir = tempDir();
    const bytes = new TextEncoder().encode("12345");
    const asset = { ...runtimeManifest.darwinArm64, sizeBytes: 4, sha256: sha256(bytes) };
    const io = fakeIO({
      download: downloadTo(bytes),
      extract: async (_archive, destination) => {
        await stagePythonBin(destination);
      },
    });
    const error = await installPython(asset, dataDir, io).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_ASSET_TOO_LARGE");
    expect(existsSync(managedPythonPath(dataDir))).toBe(false);
  });

  it("替换晋升失败时从 backup 还原旧解释器", async () => {
    const dataDir = tempDir();
    const target = path.dirname(path.dirname(managedPythonPath(dataDir)));
    mkdirSync(path.join(target, "bin"), { recursive: true });
    writeFileSync(path.join(target, "bin", "python3"), OLD_PYTHON, { mode: 0o755 });
    const bytes = new TextEncoder().encode("archive");
    const asset = { ...runtimeManifest.darwinArm64, sha256: sha256(bytes) };
    const io = fakeIO({
      download: downloadTo(bytes),
      extract: async (_archive, destination) => {
        await stagePythonBin(destination);
      },
    });
    renameGate.failPromote = true;
    try {
      const error = await installPython(asset, dataDir, io).catch((error_: unknown) => error_);

      expect((error as InstallError).code).toBe("INSTALL_FAILED");
    } finally {
      renameGate.failPromote = false;
    }

    expect(readFileSync(path.join(target, "bin", "python3"), "utf8")).toBe(OLD_PYTHON);
    expect(existsSync(path.join(dataDir, "runtime", REPLACEMENT_JOURNAL))).toBe(false);
  });

  it("中断在 backup 就位后时，下一次安装先恢复旧解释器", async () => {
    const dataDir = tempDir();
    const target = path.dirname(path.dirname(managedPythonPath(dataDir)));
    const runtimeDir = path.join(dataDir, "runtime");
    const backup = path.join(runtimeDir, ".tmp", BACKUP_FIXTURE);
    const staging = path.join(runtimeDir, ".tmp", STAGING_FIXTURE);
    mkdirSync(path.join(backup, "bin"), { recursive: true });
    writeFileSync(path.join(backup, "bin", "python3"), OLD_PYTHON, { mode: 0o755 });
    mkdirSync(staging, { recursive: true });
    writeReplacementJournal(dataDir, {
      target: path.relative(runtimeDir, target),
      backup: path.relative(runtimeDir, backup),
      staging: path.relative(runtimeDir, staging),
    });
    const download = downloadTo(new Uint8Array([1]));
    const error = await installPython(
      runtimeManifest.darwinArm64,
      dataDir,
      fakeIO({ download }),
    ).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_HASH_MISMATCH");

    const restoredPython = path.join(target, "bin", "python3");

    expect(existsSync(restoredPython), "中断恢复应把 backup 还原到托管位置").toBe(true);
    expect(readFileSync(restoredPython, "utf8")).toBe(OLD_PYTHON);
    expect(existsSync(backup)).toBe(false);
    expect(existsSync(staging)).toBe(false);
    expect(existsSync(path.join(runtimeDir, REPLACEMENT_JOURNAL))).toBe(false);
  });

  it("中断在晋升后、校验前时按 prepared 日志回滚旧解释器", async () => {
    const dataDir = tempDir();
    const target = path.dirname(path.dirname(managedPythonPath(dataDir)));
    const runtimeDir = path.join(dataDir, "runtime");
    const backup = path.join(runtimeDir, ".tmp", BACKUP_FIXTURE);
    mkdirSync(path.join(target, "bin"), { recursive: true });
    writeFileSync(path.join(target, "bin", "python3"), "unvalidated-new-python\n", {
      mode: 0o755,
    });
    mkdirSync(path.join(backup, "bin"), { recursive: true });
    writeFileSync(path.join(backup, "bin", "python3"), OLD_PYTHON, { mode: 0o755 });
    writeReplacementJournal(dataDir, {
      target: path.relative(runtimeDir, target),
      backup: path.relative(runtimeDir, backup),
      staging: path.relative(runtimeDir, path.join(runtimeDir, ".tmp", "missing-staging")),
    });
    const download = downloadTo(new Uint8Array([1]));
    const error = await installPython(
      runtimeManifest.darwinArm64,
      dataDir,
      fakeIO({ download }),
    ).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_HASH_MISMATCH");

    const restoredPython = path.join(target, "bin", "python3");

    expect(readFileSync(restoredPython, "utf8")).toBe(OLD_PYTHON);
    expect(existsSync(backup)).toBe(false);
    expect(existsSync(path.join(runtimeDir, REPLACEMENT_JOURNAL))).toBe(false);
  });

  it("中断在新目录已晋升时保新目录并清理 backup 与日志", async () => {
    const dataDir = tempDir();
    const target = path.dirname(path.dirname(managedPythonPath(dataDir)));
    const runtimeDir = path.join(dataDir, "runtime");
    const backup = path.join(runtimeDir, ".tmp", BACKUP_FIXTURE);
    mkdirSync(path.join(target, "bin"), { recursive: true });
    writeFileSync(path.join(target, "bin", "python3"), NEW_PYTHON, { mode: 0o755 });
    mkdirSync(path.join(backup, "bin"), { recursive: true });
    writeFileSync(path.join(backup, "bin", "python3"), OLD_PYTHON, { mode: 0o755 });
    writeReplacementJournal(
      dataDir,
      {
        target: path.relative(runtimeDir, target),
        backup: path.relative(runtimeDir, backup),
        staging: path.relative(runtimeDir, path.join(runtimeDir, ".tmp", "missing-staging")),
      },
      "promoted",
    );
    const download = downloadTo(new Uint8Array([1]));
    const error = await installPython(
      runtimeManifest.darwinArm64,
      dataDir,
      fakeIO({ download }),
    ).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_HASH_MISMATCH");
    expect(readFileSync(path.join(target, "bin", "python3"), "utf8")).toBe(NEW_PYTHON);
    expect(existsSync(backup)).toBe(false);
    expect(existsSync(path.join(runtimeDir, REPLACEMENT_JOURNAL))).toBe(false);
  });

  it("校验通过后解压到托管路径", async () => {
    const dataDir = tempDir();
    const bytes = new TextEncoder().encode("archive");
    const asset = { ...runtimeManifest.darwinArm64, sha256: sha256(bytes) };
    let extracted = "";
    const io = fakeIO({
      download: downloadTo(bytes),
      extract: async (_archive, destination) => {
        extracted = destination;
        await stagePythonBin(destination);
      },
    });
    const result = await installPython(asset, dataDir, io);

    // 契约是「清单里的版本被原样带进结果」，不是「版本等于某个数」：把旧清单版本写死时清单升级
    // 会以「安装器坏了」的形态红。形状再单独钉一次，防止两边同时空掉还判过。
    expect(result).toMatchObject({ version: asset.pythonVersion });
    expect(result.version).toMatch(/^\d+\.\d+\.\d+$/u);
    expect(result.pythonPath).toBe(managedPythonPath(dataDir));
    expect(existsSync(result.pythonPath)).toBe(true);
    expect(extracted).toContain(".tmp");
  });

  it("归档根即解释器目录时直接拷该层", async () => {
    const dataDir = tempDir();
    const bytes = new TextEncoder().encode("archive");
    const asset = { ...runtimeManifest.darwinArm64, sha256: sha256(bytes) };
    const io = fakeIO({
      download: downloadTo(bytes),
      extract: async (_archive, destination) => {
        const bin = path.join(destination, "bin");
        await mkdir(bin, { recursive: true });
        await writeFile(path.join(bin, "python3"), "#!/bin/sh\n", { mode: 0o755 });
      },
    });
    const result = await installPython(asset, dataDir, io);

    expect(existsSync(result.pythonPath)).toBe(true);
  });

  // 落盘位置由清单版本决定（`managedPythonPath` 读它），而版本却能从入参来。两者脱钩时
  // 归档会被解到清单版本的目录、返回值却报另一个版本：版本说一套、文件在另一套，
  // `ensurePython` 再查清单路径就会重复下载。这条判据把两处钉在一起。
  it("入参版本与清单不一致时拒绝落盘", async () => {
    const dataDir = tempDir();
    const bytes = new TextEncoder().encode("archive");
    const asset = {
      ...runtimeManifest.darwinArm64,
      pythonVersion: "9.9.9",
      sha256: sha256(bytes),
    };
    const io = fakeIO({
      download: downloadTo(bytes),
      extract: async (_archive, destination) => {
        await stagePythonBin(destination);
      },
    });
    const error = await installPython(asset, dataDir, io).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_FAILED");
    expect((error as Error).message).toContain("9.9.9");
    expect(existsSync(managedPythonPath(dataDir))).toBe(false);
  });

  // 落盘是「先解到暂存名、再 rename 换上去」。拷贝这一步失败时必须把暂存目录清掉：
  // 留下来的 `.new-*` 是半份解释器，谁也不会再管它，而托管位置仍是上一版（或空着）。
  it("拷贝失败时清掉暂存目录，托管位置不留半份", async () => {
    const dataDir = tempDir();
    const bytes = new TextEncoder().encode("archive");
    const asset = { ...runtimeManifest.darwinArm64, sha256: sha256(bytes) };
    const io = fakeIO({
      download: downloadTo(bytes),
      extract: async (_archive, destination) => {
        await stagePythonBin(destination);
      },
    });
    renameGate.failCopy = true;
    try {
      const error = await installPython(asset, dataDir, io).catch((error_: unknown) => error_);

      expect((error as Error).message).toContain(COPY_FAILURE);
    } finally {
      renameGate.failCopy = false;
    }

    expect(existsSync(managedPythonPath(dataDir))).toBe(false);

    // 暂存名是 `<.../runtime/python/<ver>>.new-<uuid>`，所以残留只可能落在 <dataDir>/runtime/python 里。
    // 这里刻意按目录字面量取、不从 managedPythonPath 数 dirname 层数：层数写错时 dirname 会静默
    // 返回一个同样合法但不相干的目录（实测写成两级时读的是 <ver> 目录本身，ENOENT 掩盖了判据）。
    const installRoot = path.join(dataDir, "runtime", "python");

    expect(readdirSync(installRoot).filter((name) => name.includes(".new-"))).toStrictEqual([]);
  });

  it("归档里没有解释器时报 INSTALL_FAILED", async () => {
    const dataDir = tempDir();
    const bytes = new TextEncoder().encode("archive");
    const asset = { ...runtimeManifest.darwinArm64, sha256: sha256(bytes) };
    const error = await installPython(
      asset,
      dataDir,
      fakeIO({ download: downloadTo(bytes) }),
    ).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_FAILED");
  });

  it("清理临时目录时不撤掉别的安装的 .tmp", async () => {
    const dataDir = tempDir();
    const other = path.join(dataDir, "runtime", ".tmp", "other");
    mkdirSync(other, { recursive: true });
    const bytes = new TextEncoder().encode("archive");
    const asset = { ...runtimeManifest.darwinArm64, sha256: sha256(bytes) };
    const io = fakeIO({
      download: downloadTo(bytes),
      extract: async (_archive, destination) => {
        await stagePythonBin(destination);
      },
    });
    await installPython(asset, dataDir, io);

    expect(existsSync(other)).toBe(true);
  });

  it("安装锁被占用时报 INSTALL_BUSY（同一进程的第二个句柄也拿不到）", async () => {
    const dataDir = tempDir();
    mkdirSync(path.join(dataDir, "runtime"), { recursive: true });
    const lockPath = path.join(dataDir, "runtime", INSTALL_LOCK);
    const held = await acquireLock(lockPath);
    try {
      const error = await installPython(runtimeManifest.darwinArm64, dataDir, fakeIO()).catch(
        (error_: unknown) => error_,
      );

      expect((error as InstallError).code).toBe("INSTALL_BUSY");
    } finally {
      await held.release();
    }
  });

  const usableExtract = {
    extract: async (_archive: string, destination: string) => {
      await stagePythonBin(destination);
    },
  };

  function installableIO(): InstallerIO {
    const bytes = new TextEncoder().encode("archive");
    return fakeIO({
      download: downloadTo(bytes),
      ...usableExtract,
    });
  }

  it("持锁进程退出后，遗留的锁文件不再挡住安装", async () => {
    const dataDir = tempDir();
    mkdirSync(path.join(dataDir, "runtime"), { recursive: true });
    // OS 锁随进程退出释放；盘上残留的内容与互斥无关。
    writeFileSync(path.join(dataDir, "runtime", INSTALL_LOCK), "999999 0\n");
    const result = await installPython(installableAsset(), dataDir, installableIO());

    expect(result.pythonPath).toBe(managedPythonPath(dataDir));
  });

  it("跨进程：另一个进程持锁时 INSTALL_BUSY", async () => {
    const dataDir = tempDir();
    mkdirSync(path.join(dataDir, "runtime"), { recursive: true });
    const lockPath = path.join(dataDir, "runtime", INSTALL_LOCK);
    const script = [
      'const { open } = require("node:fs/promises");',
      'const { tryLock } = require("fs-native-extensions");',
      "(async () => {",
      '  const handle = await open(process.argv[1], "a+");',
      "  if (!tryLock(handle.fd)) process.exit(2);",
      String.raw`  process.stdout.write("locked\n");`,
      // 心跳里引用 handle：FileHandle 被 GC 时 fd 会随之关闭，Linux 的 OFD 锁跟着
      // 释放——子进程还活着、锁却没了，父进程就能拿锁走到安装目录，用例随机变红
      //（实测在 CI 上以 INSTALL_HASH_MISMATCH 露出）。句柄保持可达，「锁与子进程
      // 存活绑定」的语义才成立。
      "  setInterval(() => handle.fd, 1000);",
      "})();",
    ].join("\n");
    const child = spawn(process.execPath, ["-e", script, lockPath], {
      cwd: path.join(import.meta.dirname, ".."),
      stdio: ["ignore", "pipe", "inherit"],
    });
    try {
      child.stdout.setEncoding("utf8");
      const [first] = (await once(child.stdout, "data")) as unknown[];
      const chunk = typeof first === "string" ? first : "";
      if (!chunk.includes("locked")) {
        throw new Error(`child did not lock: ${chunk}`);
      }
      const error = await installPython(runtimeManifest.darwinArm64, dataDir, fakeIO()).catch(
        (error_: unknown) => error_,
      );

      expect((error as InstallError).code).toBe("INSTALL_BUSY");
    } finally {
      // 已经退场（或 spawn 失败只走到 error）时 kill 是空操作，而 once(child,"exit") 永远不
      // settle：用例只能等超时，且留下的判断信息比直接放过还少。
      if (child.exitCode === null && child.signalCode === null) {
        child.kill();
        await once(child, "exit");
      }
    }
  });

  it("锁路径被目录占住时报不可读，而不是让人反复重试的 BUSY", async () => {
    const dataDir = tempDir();
    mkdirSync(path.join(dataDir, "runtime", INSTALL_LOCK), { recursive: true });
    const error = await installPython(runtimeManifest.darwinArm64, dataDir, fakeIO()).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_LOCK_UNREADABLE");
  });

  it("lockFd 对坏 fd 报 INSTALL_LOCK_UNREADABLE", () => {
    expect((thrownBy(() => lockFd(-1)) as InstallError).code).toBe("INSTALL_LOCK_UNREADABLE");
  });

  it("release 幂等：第二次 unlock 的 EBADF 不影响收工", async () => {
    const dataDir = tempDir();
    mkdirSync(path.join(dataDir, "runtime"), { recursive: true });
    const handle = await acquireLock(path.join(dataDir, "runtime", INSTALL_LOCK));
    await handle.release();

    await expect(handle.release()).resolves.toBeUndefined();
  });
});

describe("withInstallLock", () => {
  it("同一调用链可重入：内层不再取同一把锁", async () => {
    const dataDir = tempDir();
    const result = await withInstallLock(dataDir, () =>
      withInstallLock(dataDir, async () => "nested"),
    );

    expect(result).toBe("nested");
  });

  // 重入判据必须是「这条异步链路已持锁」，不能是「进程里有人在持锁」：后者会把并发的
  // 第二条安装放进来，两条一起改同一份 venv 与 state.json —— 而那正是这把锁要挡的事。
  it("同进程的并发调用拿不到锁（并发不是重入）", async () => {
    const dataDir = tempDir();
    const release = Promise.withResolvers<undefined>();
    const entered = Promise.withResolvers<undefined>();
    const holding = withInstallLock(dataDir, async () => {
      entered.resolve(undefined);
      await release.promise;
      return "first";
    });
    // 等第一条真的进到锁内（不是睡一个猜出来的时长）：进到 `work` 里就说明 OS 锁已在手。
    await entered.promise;
    const second = await withInstallLock(dataDir, async () => "second").catch(
      (error_: unknown) => error_,
    );

    expect((second as InstallError).code).toBe("INSTALL_BUSY");

    release.resolve(undefined);

    await expect(holding).resolves.toBe("first");
  });

  it("win32 上跳过收权但目录照建", async () => {
    const restore = mockPlatform("win32", "x64");
    try {
      const dataDir = tempDir();
      await withInstallLock(dataDir, async () => "locked");

      expect(existsSync(path.join(dataDir, "runtime"))).toBe(true);
    } finally {
      restore();
    }
  });
});

describe("loadNativeLock", () => {
  afterEach(() => {
    drainCreatedDirs();
  });

  it("模块加载失败或形状不符时返回 null", () => {
    expect(
      loadNativeLock(() => {
        throw new Error("missing");
      }),
    ).toBeNull();
    expect(loadNativeLock(() => 42)).toBeNull();
    expect(loadNativeLock(() => ({}))).toBeNull();
    expect(loadNativeLock(() => ({ tryLock: 1, unlock: 2 }))).toBeNull();
  });

  it("真实模块可加载、加锁与解锁", async () => {
    const lock = loadNativeLock();

    expect(lock).not.toBeNull();

    const file = path.join(tempDir(), "native.lock");
    const one = await open(file, "a+");
    const two = await open(file, "a+");
    try {
      expect(lock?.tryLock(one.fd)).toBe(true);
      expect(lock?.tryLock(two.fd)).toBe(false);

      lock?.unlock(one.fd);

      expect(lock?.tryLock(two.fd)).toBe(true);
    } finally {
      lock?.unlock(two.fd);
      await one.close();
      await two.close();
    }
  });

  it("加锁失败时先关句柄再抛：不让每次失败漏一个 fd", async () => {
    // 这条与平台无关，因此不住 test/platform/posix/**：坏掉的是原生模块那一层，
    // 不是文件权限语义。句柄开着却不关，用户反复重试会把进程 fd 用尽，之后所有安装
    // 连带别的文件操作都以 EMFILE 失败，而报错还说是「锁不可读」——现场完全对不上。
    // 父目录必须先建出来：open(..., "a+") 自己失败会走另一条 catch（连 fd 都没有，谈不上漏），
    // 这里要的是「fd 已开、加锁那一步炸」，所以先把 runtime 目录造好。
    const runtimeDir = path.join(tempDir(), "runtime");
    mkdirSync(runtimeDir, { recursive: true });
    const lockPath = path.join(runtimeDir, INSTALL_LOCK);
    const exploded = new Error("native lock module exploded");
    const lock: NativeLock = {
      tryLock: () => {
        throw exploded;
      },
      unlock: () => {
        /* 解锁不会被走到：加锁就已经失败。 */
      },
    };

    await expect(acquireLock(lockPath, lock)).rejects.toBeInstanceOf(InstallError);
    // 句柄真被关掉的正相证据：同一个路径可以被再次以排他方式取用；
    // 没关的话 Windows 上这里会因占用而 EPERM/EACCES（POSIX 上删除仍会成功，所以要两判据）。

    const probe = await open(lockPath, "a+");
    await probe.close();
  });

  it("原生模块缺席时 acquireLock 与 lockFd 都报不可读", async () => {
    const lockPath = path.join(tempDir(), "runtime", INSTALL_LOCK);

    await expect(acquireLock(lockPath, null)).rejects.toMatchObject({
      code: "INSTALL_LOCK_UNREADABLE",
    });
    expect((thrownBy(() => lockFd(0, null)) as InstallError).code).toBe("INSTALL_LOCK_UNREADABLE");
  });
});

describe("installBrowser", () => {
  afterEach(() => {
    drainCreatedDirs();
  });

  it("命令与目录正确，且不带 --only-shell", async () => {
    const dataDir = tempDir();
    const calls: { argv: string[]; env?: NodeJS.ProcessEnv }[] = [];
    const io = fakeIO({
      spawn: async (argv, options): Promise<SpawnResult> => {
        calls.push(
          options?.env === undefined ? { argv: [...argv] } : { argv: [...argv], env: options.env },
        );
        const browsers = options?.env?.["PLAYWRIGHT_BROWSERS_PATH"] ?? "";
        mkdirSync(path.join(browsers, CHROMIUM_DIR, CHROME_MAC), { recursive: true });
        writeFileSync(path.join(browsers, CHROMIUM_DIR, CHROME_MAC, "Chromium"), "");
        return { code: 0, stdout: "", stderr: "" };
      },
    });
    const result = await installBrowser({ pythonPath: MANAGED_PYTHON, dataDir, io });

    expect(result.browsersPath).toBe(path.join(dataDir, "runtime", "browsers"));
    expect(calls[0]?.argv).toStrictEqual([
      MANAGED_PYTHON,
      "-m",
      "patchright",
      "install",
      "chromium",
    ]);
    expect(calls[0]?.argv).not.toContain("--only-shell");
    expect(calls[0]?.env?.["PLAYWRIGHT_BROWSERS_PATH"]).toBe(result.browsersPath);
  });

  it("非零退出报 INSTALL_BROWSER_FAILED", async () => {
    const error = await installBrowser({
      pythonPath: MANAGED_PYTHON,
      dataDir: tempDir(),
      io: fakeIO({ spawn: async () => ({ code: 1, stdout: "", stderr: "boom" }) }),
    }).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_BROWSER_FAILED");
  });

  it("认 macOS 完整 Chromium 的 Google Chrome for Testing 可执行文件", async () => {
    const io = fakeIO({
      spawn: async (_argv, options) => {
        const browsers = options?.env?.["PLAYWRIGHT_BROWSERS_PATH"] ?? "";
        const app = path.join(
          browsers,
          CHROMIUM_DIR,
          "chrome-mac-arm64",
          "Google Chrome for Testing.app",
          "Contents",
          "MacOS",
        );
        mkdirSync(app, { recursive: true });
        writeFileSync(path.join(app, "Google Chrome for Testing"), "");
        return { code: 0, stdout: "", stderr: "" };
      },
    });

    await expect(
      installBrowser({ pythonPath: MANAGED_PYTHON, dataDir: tempDir(), io }),
    ).resolves.toMatchObject({ browsersPath: expect.stringContaining("browsers") as string });
  });

  it("命令成功但目录里没有浏览器时报 INSTALL_BROWSER_FAILED", async () => {
    const error = await installBrowser({
      pythonPath: MANAGED_PYTHON,
      dataDir: tempDir(),
      io: fakeIO(),
    }).catch((error_: unknown) => error_);

    expect((error as InstallError).message).toContain("no chromium");
  });

  it("浏览器目录读不到时按未找到处理", async () => {
    const dataDir = tempDir();
    const browsers = path.join(dataDir, "runtime", "browsers");
    const io = fakeIO({
      // 在 mkdir 之后、readdir 之前把目录换成文件。`chmod 000` 在 Windows 上不拦访问，
      // 而「这个路径不是目录」在两边都让 readdir 抛 ENOTDIR——判据因此不再分平台。
      spawn: async () => {
        rmSync(browsers, { recursive: true, force: true });
        writeFileSync(browsers, "");
        return { code: 0, stdout: "", stderr: "" };
      },
    });
    const error = await installBrowser({
      pythonPath: MANAGED_PYTHON,
      dataDir,
      io,
    }).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_BROWSER_FAILED");
  });

  it("已有 state 的 packs 是坏形状时只写 browser 一包", async () => {
    const dataDir = tempDir();
    mkdirSync(path.join(dataDir, "runtime"), { recursive: true });
    writeFileSync(
      path.join(dataDir, "runtime", STATE_FILE),
      JSON.stringify({ packs: [], extra: true }),
    );
    const io = fakeIO({ spawn: browserSpawner() });
    await installBrowser({ pythonPath: MANAGED_PYTHON, dataDir, io });
    const state = await readRuntimeState(dataDir);

    expect(state["packs"]).toStrictEqual({ browser: "ready" });
    expect(state["extra"]).toBe(true);
  });
});

describe("installCore", () => {
  let restorePlatform: (() => void) | undefined;

  beforeAll(() => {
    restorePlatform = mockPlatform("darwin", "arm64");
  });

  afterAll(() => {
    restorePlatform?.();
  });

  it("建临时 venv、按 --only-binary/--require-hashes 安装，成功后替换", async () => {
    const dataDir = tempDir();
    const repoRoot = requirementsRepoRoot();
    const calls: string[][] = [];
    await installCore({
      pythonPath: MANAGED_PYTHON,
      dataDir,
      repoRoot,
      io: fakeIO({ spawn: venvSpawner(calls, { code: 0, stdout: "", stderr: "" }) }),
    });
    const pip = calls.find((argv) => argv.includes("pip"));

    // 先点名「没找到 pip 那一趟」并带上实收的调用表；否则传 undefined 给 toContain 只报
    // received value must be an array，看不出是顺序变了还是根本没调。
    expect(pip, `calls 里没有 pip 调用：${JSON.stringify(calls)}`).toBeDefined();
    expect(pip).toContain("--only-binary=:all:");
    expect(pip).toContain("--require-hashes");
    expect(pip).toContain("-r");
    expect(existsSync(path.join(dataDir, "runtime", "venv", "bin", "python3"))).toBe(true);
    expect(existsSync(path.join(dataDir, "runtime", STATE_FILE))).toBe(true);
  });

  it("win32/x64 跳过 POSIX shebang 重写，pip 使用 Scripts/python.exe", async () => {
    const dataDir = tempDir();
    const calls: string[][] = [];
    let staging = "";
    const io = fakeIO({
      spawn: async (argv) => {
        calls.push([...argv]);
        if (argv.includes("venv")) {
          staging = argv.at(-1) ?? "";
          mkdirSync(path.join(staging, "bin"), { recursive: true });
          mkdirSync(path.join(staging, WIN32_SCRIPTS), { recursive: true });
          writeFileSync(path.join(staging, WIN32_SCRIPTS, WIN32_PYTHON), "");
          return { code: 0, stdout: "", stderr: "" };
        }
        writeFileSync(
          path.join(staging, "bin", MCP_SCRIPT),
          `#!${staging}/bin/python3\nfrom scrapling.cli import mcp\n`,
        );
        return { code: 0, stdout: "", stderr: "" };
      },
    });
    const restore = mockPlatform("win32", "x64");
    try {
      await installCore({
        pythonPath: MANAGED_PYTHON,
        dataDir,
        repoRoot: requirementsRepoRoot(),
        io,
      });
    } finally {
      restore();
    }
    const pip = calls.find((argv) => argv.includes("pip"));
    const script = readFileSync(path.join(dataDir, "runtime", "venv", "bin", MCP_SCRIPT), "utf8");

    expect(pip?.[0]).toBe(path.join(staging, WIN32_SCRIPTS, WIN32_PYTHON));
    expect(script.split("\n")[0]).toBe(`#!${staging}/bin/python3`);
  });

  it("console script 的 shebang 从暂存路径改到最终 venv", async () => {
    const dataDir = tempDir();
    let staging = "";
    const io = fakeIO({
      spawn: async (argv) => {
        if (argv.includes("venv")) {
          staging = argv.at(-1) ?? "";
          mkdirSync(path.join(staging, "bin"), { recursive: true });
          writeFileSync(path.join(staging, "bin", "python3"), "#!/bin/sh\n", { mode: 0o755 });
          return { code: 0, stdout: "", stderr: "" };
        }
        // pip 写入口脚本时把当时（暂存）venv 的解释器绝对路径写进 shebang。
        writeFileSync(
          path.join(staging, "bin", MCP_SCRIPT),
          `#!${staging}/bin/python3\nfrom scrapling.cli import mcp\n`,
          { mode: 0o755 },
        );
        return { code: 0, stdout: "", stderr: "" };
      },
    });
    await installCore({
      pythonPath: MANAGED_PYTHON,
      dataDir,
      repoRoot: requirementsRepoRoot(),
      io,
    });
    const venv = path.join(dataDir, "runtime", "venv");
    const script = readFileSync(path.join(venv, "bin", MCP_SCRIPT), "utf8");

    expect(script.split("\n")[0]).toBe(`#!${venv}/bin/python3`);
    expect(script).toContain("from scrapling.cli import mcp");
  });

  it("pip 打印的索引地址里的凭据不进错误文案", async () => {
    // 用户在企业镜像里把 token 写进 PIP_INDEX_URL 是常规做法，而 spawn 把父进程的环境
    // 原样传下去。pip 失败时会把索引地址打回 stderr —— 实测三种形态里两种是明文
    // （`WARNING: The index url … seems invalid` 与 `InvalidURL: …`）。这条 stderr 截断
    // 400 字符后进 InstallError 的消息、再进作业输出与模型上下文，所以闸门要在文案之前。
    const leaked = [
      'WARNING: The index url "ht!tp://user:SECRETTOKEN123@mirror.invalid/simple" seems invalid',
      "pip._vendor.requests.exceptions.InvalidURL: Invalid URL 'https://user:SECRETTOKEN123@/requests/': No host supplied",
    ].join("\n");
    const error = await installCore({
      pythonPath: MANAGED_PYTHON,
      dataDir: tempDir(),
      repoRoot: requirementsRepoRoot(),
      io: fakeIO({
        spawn: venvSpawner([], { code: 1, stdout: "", stderr: leaked }),
      }),
    }).catch((error_: unknown) => error_);
    const { message, code } = error as InstallError;

    expect(message).not.toContain("SECRETTOKEN123");
    expect(message).toContain("***@mirror.invalid");
    // 脱敏不能把诊断本身抹掉：`INSTALL_FAILED` 那一支把 stderr 原文带下去，失败原因仍要读得出来。
    expect(message).toContain("seems invalid");
    expect(code).toBe("INSTALL_FAILED");
  });

  // movedAside 之后任何一步失败都不能让用户装好的环境消失或留成半成品：旧 venv 必须搬回来。
  // 这里让 state.json 被目录占住，使 readRuntimeState 在换装完成之后炸在回滚分支上。
  it("换装失败时把旧 venv 还原并清掉半成品", async () => {
    const dataDir = tempDir();
    const runtimeDir = path.join(dataDir, "runtime");
    const venv = path.join(runtimeDir, "venv");
    mkdirSync(path.join(venv, "bin"), { recursive: true });
    const marker = path.join(venv, "bin", OLD_MARKER);
    writeFileSync(marker, OLD_MARKER_BODY);
    mkdirSync(path.join(runtimeDir, STATE_FILE), { recursive: true });
    const error = await installCore({
      pythonPath: MANAGED_PYTHON,
      dataDir,
      repoRoot: requirementsRepoRoot(),
      io: fakeIO({ spawn: venvSpawner([], { code: 0, stdout: "", stderr: "" }) }),
    }).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_STATE_CORRUPT");
    expect(readFileSync(marker, "utf8")).toBe(OLD_MARKER_BODY);
    expect(readdirSync(path.join(runtimeDir, ".tmp"))).toStrictEqual([]);
  });

  it("重装 core 保留已有包的 state", async () => {
    const dataDir = tempDir();
    writePackState(dataDir, { browser: "ready" });
    const calls: string[][] = [];
    await installCore({
      pythonPath: MANAGED_PYTHON,
      dataDir,
      repoRoot: requirementsRepoRoot(),
      io: fakeIO({ spawn: venvSpawner(calls, { code: 0, stdout: "", stderr: "" }) }),
    });
    const state = await readRuntimeState(dataDir);

    expect(state["packs"]).toStrictEqual({ browser: "ready", core: "ready" });

    const malformed = tempDir();
    writePackState(malformed, []);
    await installCore({
      pythonPath: MANAGED_PYTHON,
      dataDir: malformed,
      repoRoot: requirementsRepoRoot(),
      io: fakeIO({ spawn: venvSpawner([], { code: 0, stdout: "", stderr: "" }) }),
    });
    const malformedState = await readRuntimeState(malformed);

    expect(malformedState["packs"]).toStrictEqual({ core: "ready" });
  });

  // 旧实现先 rm 旧 venv 再 rename：rename 失败就是「旧包没了、新包没进来」，
  // 用户看到的是一次装到一半的机器。现在旧 venv 先挪开，失败要搬回来。
  it("换 venv 失败时把旧 venv 原样放回去", async () => {
    const dataDir = tempDir();
    const venv = path.join(dataDir, "runtime", "venv");
    mkdirSync(path.join(venv, "bin"), { recursive: true });
    writeFileSync(path.join(venv, "bin", OLD_MARKER), OLD_MARKER_BODY);
    const io = fakeIO({
      spawn: async (argv) => {
        if (argv.includes("venv")) {
          const target = argv.at(-1) ?? "";
          mkdirSync(path.join(target, "bin"), { recursive: true });
          writeFileSync(path.join(target, "bin", "python3"), "#!/bin/sh\n", { mode: 0o755 });
          return { code: 0, stdout: "", stderr: "" };
        }
        // pip 报成功，却把暂存 venv 弄没了：随后 rename 到最终位置必然失败。
        const staging = path.dirname(path.dirname(argv[0] ?? ""));
        rmSync(staging, { recursive: true, force: true });
        return { code: 0, stdout: "", stderr: "" };
      },
    });
    const error = await installCore({
      pythonPath: MANAGED_PYTHON,
      dataDir,
      repoRoot: requirementsRepoRoot(),
      io,
    }).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_FAILED");
    expect(readFileSync(path.join(venv, "bin", OLD_MARKER), "utf8")).toBe(OLD_MARKER_BODY);
    // 换装没完成就别写 state：否则下次会以为新 venv 已就绪。
    expect(existsSync(path.join(dataDir, "runtime", STATE_FILE))).toBe(false);
  });

  // 还原本身也失败时，旧 venv 仍留在 .tmp/venv-previous-*：那是用户原本可用的环境。
  // 收尾清理若照删不误，就等于把「这次换装失败」升级成「旧环境也没了」。
  it("还原也失败时旧 venv 留在 .tmp 里，不被收尾清理删掉", async () => {
    const dataDir = tempDir();
    const runtimeDir = path.join(dataDir, "runtime");
    const venv = path.join(runtimeDir, "venv");
    mkdirSync(path.join(venv, "bin"), { recursive: true });
    writeFileSync(path.join(venv, "bin", OLD_MARKER), OLD_MARKER_BODY);
    const io = fakeIO({
      spawn: async (argv) => {
        if (argv.includes("venv")) {
          const target = argv.at(-1) ?? "";
          mkdirSync(path.join(target, "bin"), { recursive: true });
          writeFileSync(path.join(target, "bin", "python3"), "#!/bin/sh\n", { mode: 0o755 });
          return { code: 0, stdout: "", stderr: "" };
        }
        // pip 报成功却把暂存 venv 弄没了：rename(staging, venv) 必然失败，
        // 于是走进还原分支；而还原那一步被 renameGate 判失败。
        const staging = path.dirname(path.dirname(argv[0] ?? ""));
        rmSync(staging, { recursive: true, force: true });
        return { code: 0, stdout: "", stderr: "" };
      },
    });
    renameGate.failRestore = true;
    try {
      const error = await installCore({
        pythonPath: MANAGED_PYTHON,
        dataDir,
        repoRoot: requirementsRepoRoot(),
        io,
      }).catch((error_: unknown) => error_);

      expect((error as InstallError).code).toBe("INSTALL_FAILED");

      const tmp = path.join(runtimeDir, ".tmp");
      const previous = readdirSync(tmp).find((name) => name.startsWith("venv-previous-"));

      expect(previous).toBeDefined();
      expect(readFileSync(path.join(tmp, previous ?? "", "bin", OLD_MARKER), "utf8")).toBe(
        OLD_MARKER_BODY,
      );
      // 旧环境没被搬回去（还原确实失败了），但也没有被删掉。
      expect(existsSync(path.join(venv, "bin", OLD_MARKER))).toBe(false);
    } finally {
      renameGate.failRestore = false;
    }
  });

  it("离线安装只读资产目录：不下载，pip 走 --no-index --find-links", async () => {
    const dataDir = tempDir();
    const assets = tempDir();
    const bytes = new TextEncoder().encode("archive");
    const asset = { ...runtimeManifest.darwinArm64, sha256: sha256(bytes) };
    // 浏览器 / curl -O 写到磁盘的是解码后的名字（清单 URL 里 `+` 写成 `%2B`）。
    const archiveName = decodeURIComponent(path.basename(new URL(asset.url).pathname));
    writeFileSync(path.join(assets, archiveName), bytes);
    mkdirSync(path.join(assets, "wheels"), { recursive: true });
    const calls: string[][] = [];
    let downloads = 0;
    const io = fakeIO({
      download: async () => {
        downloads += 1;
        throw new Error("offline: no network expected");
      },
      spawn: async (argv) => {
        calls.push([...argv]);
        if (argv.includes("venv")) {
          const target = argv.at(-1) ?? "";
          mkdirSync(path.join(target, "bin"), { recursive: true });
          writeFileSync(path.join(target, "bin", "python3"), "#!/bin/sh\n", { mode: 0o755 });
        }
        return { code: 0, stdout: "", stderr: "" };
      },
      extract: async (_archive, destination) => {
        await stagePythonBin(destination);
      },
    });
    await installCapabilityPack("core", {
      dataDir,
      repoRoot: requirementsRepoRoot(),
      io,
      asset,
      assets,
    });

    expect(downloads).toBe(0);

    const pip = calls.find((argv) => argv.includes("pip"));

    expect(pip).toContain("--no-index");
    expect(pip).toContain("--find-links");
    expect(pip).toContain(path.join(assets, "wheels"));
    expect(existsSync(path.join(dataDir, "runtime", "venv", "bin", "python3"))).toBe(true);
  });

  it("离线归档没有百分号转义时按原名找；缺归档时报 INSTALL_OFFLINE_ASSETS", async () => {
    const dataDir = tempDir();
    const assets = tempDir();
    const bytes = new TextEncoder().encode("asset-bytes");
    const plain = {
      ...runtimeManifest.darwinArm64,
      url: "https://example.test/python.tar.gz",
      sha256: sha256(bytes),
    };
    writeFileSync(path.join(assets, ARCHIVE_NAME), bytes);
    const io = fakeIO({
      download: async () => {
        throw new Error("offline");
      },
      extract: async (_archive, destination) => {
        await stagePythonBin(destination);
      },
    });
    const installed = await installPython(plain, dataDir, io, assets);

    expect(existsSync(installed.pythonPath)).toBe(true);

    const missing = await installPython(plain, tempDir(), io, tempDir()).catch(
      (error_: unknown) => error_,
    );

    expect((missing as InstallError).code).toBe("INSTALL_OFFLINE_ASSETS");

    // 清单 URL 解析不了 / 归档名里的百分号编码不合法：同样是安装资产的问题，
    // 不能让 URL/decodeURIComponent 的原始异常穿透成 INSTALL_FAILED。
    const badUrl = await installPython({ ...plain, url: "not a url" }, tempDir(), io, assets).catch(
      (error_: unknown) => error_,
    );

    expect((badUrl as InstallError).code).toBe("INSTALL_OFFLINE_ASSETS");

    const badPercent = await installPython(
      { ...plain, url: "https://example.test/%ZZ.tar.gz" },
      tempDir(),
      io,
      assets,
    ).catch((error_: unknown) => error_);

    expect((badPercent as InstallError).code).toBe("INSTALL_OFFLINE_ASSETS");
  });

  it("离线归档哈希不符同样报 INSTALL_HASH_MISMATCH", async () => {
    const assets = tempDir();
    const asset = { ...runtimeManifest.darwinArm64, url: "https://example.test/python.tar.gz" };
    writeFileSync(path.join(assets, "python.tar.gz"), "not the expected bytes");
    const error = await installPython(asset, tempDir(), fakeIO(), assets).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_HASH_MISMATCH");
  });

  it("rewriteShebangs 只改指向暂存目录的 shebang，认不出的一律不动", async () => {
    const venv = tempDir();
    const staging = path.join(venv, "..", "staging-dir");
    const bin = path.join(venv, "bin");
    mkdirSync(bin, { recursive: true });
    writeFileSync(path.join(bin, "moved"), `#!${staging}/bin/python3\nprint(1)\n`);
    writeFileSync(path.join(bin, "keep"), "#!/usr/bin/env python3\nprint(2)\n");
    writeFileSync(path.join(bin, "binfile"), "\u0000\u0001binary");
    await rewriteShebangs(venv, staging, venv);

    expect(readFileSync(path.join(bin, "moved"), "utf8")).toBe(`#!${venv}/bin/python3\nprint(1)\n`);
    expect(readFileSync(path.join(bin, "keep"), "utf8")).toBe("#!/usr/bin/env python3\nprint(2)\n");
    expect(readFileSync(path.join(bin, "binfile"), "utf8")).toBe("\u0000\u0001binary");

    // 没有 bin 目录时安静收工；单行 shebang 没有换行也要改对。
    await expect(rewriteShebangs(tempDir(), staging, tempDir())).resolves.toBeUndefined();

    const single = tempDir();
    mkdirSync(path.join(single, "bin"), { recursive: true });
    writeFileSync(path.join(single, "bin", "only"), `#!${staging}/bin/python3`);
    await rewriteShebangs(single, staging, single);

    expect(readFileSync(path.join(single, "bin", "only"), "utf8")).toBe(`#!${single}/bin/python3`);
  });

  it("读不了的脚本跳过，不拖垮整次安装", async () => {
    const venv = tempDir();
    const staging = path.join(venv, "..", "staging-dir");
    const bin = path.join(venv, "bin");
    mkdirSync(bin, { recursive: true });
    const locked = path.join(bin, "locked");
    const readable = path.join(bin, "ok");
    writeFileSync(locked, `#!${staging}/bin/python3\n`);
    writeFileSync(readable, `#!${staging}/bin/python3\n`);
    // 用注入的读取器造「读不了」：`chmod 000` 只在 POSIX 上拦读，而这条判的是
    // 「一个脚本读失败不该拖垮整次安装」，与内核对权限的反应无关。
    const readScript = async (file: string): Promise<string> => {
      if (file === locked) {
        throw new Error("EACCES");
      }
      return readFile(file, "utf8");
    };
    await rewriteShebangs(venv, staging, venv, readScript);

    expect(readFileSync(locked, "utf8")).toContain(staging);
    expect(readFileSync(readable, "utf8")).toContain(`${venv}/bin/python3`);
  });

  it("离线资产目录缺 wheelhouse 时报 INSTALL_OFFLINE_ASSETS", async () => {
    const assets = tempDir();
    const error = await installCapabilityPack("core", {
      dataDir: tempDir(),
      repoRoot: requirementsRepoRoot(),
      io: fakeIO(),
      assets,
    }).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_OFFLINE_ASSETS");
  });

  it("建 venv 失败时报 INSTALL_FAILED", async () => {
    const error = await installCore({
      pythonPath: MANAGED_PYTHON,
      dataDir: tempDir(),
      repoRoot: requirementsRepoRoot(),
      io: fakeIO({
        spawn: async () => ({ code: 1, stdout: "", stderr: "venv boom" }),
      }),
    }).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_FAILED");
  });

  it("documents requirements 与清单哈希不符时拒绝安装", async () => {
    const repoRoot = requirementsRepoRoot();
    writeFileSync(path.join(repoRoot, "py", DOCUMENTS_REQUIREMENTS_FILE), "pypdf==0.0.0\n");
    const error = await installCore({
      pythonPath: MANAGED_PYTHON,
      dataDir: tempDir(),
      repoRoot,
      io: fakeIO(),
      documents: true,
    }).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_HASH_MISMATCH");
  });

  it("没有 wheel 时映射成 INSTALL_NO_WHEEL", async () => {
    const calls: string[][] = [];
    const error = await installCore({
      pythonPath: MANAGED_PYTHON,
      dataDir: tempDir(),
      repoRoot: requirementsRepoRoot(),
      io: fakeIO({
        spawn: venvSpawner(calls, {
          code: 1,
          stdout: "",
          stderr: "ERROR: No matching distribution found for x==1",
        }),
      }),
    }).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_NO_WHEEL");
  });

  it("pip 连不上索引时映射成 INSTALL_NETWORK", async () => {
    const calls: string[][] = [];
    const error = await installCore({
      pythonPath: MANAGED_PYTHON,
      dataDir: tempDir(),
      repoRoot: requirementsRepoRoot(),
      io: fakeIO({
        spawn: venvSpawner(calls, {
          code: 1,
          stdout: "",
          stderr: "Temporary failure in name resolution",
        }),
      }),
    }).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_NETWORK");
  });

  it("其余 pip 失败映射成 INSTALL_FAILED", async () => {
    const calls: string[][] = [];
    const error = await installCore({
      pythonPath: MANAGED_PYTHON,
      dataDir: tempDir(),
      repoRoot: requirementsRepoRoot(),
      io: fakeIO({
        spawn: venvSpawner(calls, { code: 1, stdout: "", stderr: "boom" }),
      }),
    }).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_FAILED");
  });
});

describe("readRuntimeState", () => {
  it("缺失给空状态（第一次装）", async () => {
    await expect(readRuntimeState(tempDir())).resolves.toStrictEqual({ packs: {} });
  });

  // 缺失与损坏是两件事：缺失是第一次装，损坏是「装过的东西还在，但状态读不出来」。
  // 把后者当空态，下一次写入的合并就会把 browser: ready 抹掉。
  it.each(["{ half", "[]", "null", ""])(
    "state.json 内容 %j 时点名报 INSTALL_STATE_CORRUPT",
    async (broken) => {
      const dataDir = tempDir();
      mkdirSync(path.join(dataDir, "runtime"), { recursive: true });
      const statePath = path.join(dataDir, "runtime", STATE_FILE);
      writeFileSync(statePath, broken);
      const error = await readRuntimeState(dataDir).catch((error_: unknown) => error_);

      expect((error as InstallError).code).toBe("INSTALL_STATE_CORRUPT");
      // 报错必须点名那个文件，否则用户不知道该删谁。
      expect((error as Error).message).toContain(statePath);
    },
  );

  // 读不到 ≠ 没装：路径被目录占住（EISDIR）同样是「已装状态读不出来」，不能当空态。
  it("state.json 被目录占住时报 INSTALL_STATE_CORRUPT", async () => {
    const dataDir = tempDir();
    mkdirSync(path.join(dataDir, "runtime", STATE_FILE), { recursive: true });
    const error = await readRuntimeState(dataDir).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_STATE_CORRUPT");
    expect((error as Error).message).toContain(STATE_FILE);
  });
});

const CORE_PACK = "core";
const BROWSER_PACK = "browser";
const MCP_PACK = "mcp";
const REDIS_PACK = "adaptive-redis";
const DOCUMENTS_PACK = "documents";

function fakeExecutable(file: string): void {
  mkdirSync(path.dirname(file), { recursive: true });
  writeFileSync(file, "#!/bin/sh\n", { mode: 0o755 });
}

function readyCore(dataDir: string): void {
  const bin = path.join(dataDir, "runtime", "venv", "bin");
  mkdirSync(bin, { recursive: true });
  writeFileSync(path.join(bin, "python3"), "#!/bin/sh\n", { mode: 0o755 });
}

function packSpawner(): InstallerIO["spawn"] {
  return async (argv, options): Promise<SpawnResult> => {
    if (argv.includes("venv")) {
      const target = argv.at(-1) ?? "";
      mkdirSync(path.join(target, "bin"), { recursive: true });
      writeFileSync(path.join(target, "bin", "python3"), "#!/bin/sh\n", { mode: 0o755 });
      return { code: 0, stdout: "", stderr: "" };
    }
    if (argv.includes("patchright")) {
      const browsers = options?.env?.["PLAYWRIGHT_BROWSERS_PATH"] ?? "";
      mkdirSync(path.join(browsers, CHROMIUM_DIR, CHROME_MAC), { recursive: true });
      writeFileSync(path.join(browsers, CHROMIUM_DIR, CHROME_MAC, "Chromium"), "");
    }
    markDocumentsInstall(argv);
    return { code: 0, stdout: "", stderr: "" };
  };
}

describe("packStates", () => {
  let restorePlatform: (() => void) | undefined;

  beforeAll(() => {
    restorePlatform = mockPlatform("darwin", "arm64");
  });

  afterAll(() => {
    restorePlatform?.();
  });

  it("非已验平台：七个包全 blocked，安装被拒并点名平台", async () => {
    const restore = mockPlatform("linux", "x64");
    try {
      const states = await packStates(tempDir());

      expect(new Set(Object.values(states))).toStrictEqual(new Set(["blocked"]));

      const error = await installCapabilityPack("core", {
        dataDir: tempDir(),
        repoRoot: requirementsRepoRoot(),
        io: fakeIO(),
      }).catch((error_: unknown) => error_);

      expect((error as InstallError).code).toBe("INSTALL_PACK_BLOCKED");
      expect((error as InstallError).message).toContain("linux/x64");
    } finally {
      restore();
    }
  });

  it("win32/x64 是已验平台：空目录报 missing 而不是 blocked", async () => {
    const restore = mockPlatform("win32", "x64");
    try {
      const states = await packStates(tempDir());

      expect(new Set(Object.values(states))).toStrictEqual(new Set(["missing"]));
    } finally {
      restore();
    }
  });

  it("空目录：七个包同态缺失；没有包再被拦", async () => {
    const states = await packStates(tempDir());

    expect(states).toStrictEqual({
      core: "missing",
      browser: "missing",
      search: "missing",
      media: "missing",
      documents: "missing",
      [REDIS_PACK]: "missing",
      mcp: "missing",
    });
  });

  // packs 是数组/字符串这类坏形状时按「没有包」处理：不能把 [] 当记录往下取键。
  it("state 的 packs 是坏形状时按没有包处理", async () => {
    const dataDir = tempDir();
    writePackState(dataDir, []);
    const states = await packStates(dataDir);

    expect(states.core).toBe("missing");
  });

  it("state 标 ready 但文件不在是 corrupt", async () => {
    const dataDir = tempDir();
    writePackState(dataDir, { core: "ready", browser: "ready" });
    const states = await packStates(dataDir);

    expect(states.core).toBe("corrupt");
    expect(states.browser).toBe("corrupt");
  });

  it("core 的 venv 版本与 runtime-requirements 钉版不一致时判 corrupt，dist-info 齐了才 ready", async () => {
    const dataDir = tempDir();
    readyCore(dataDir);
    writePackState(dataDir, { core: "ready" });
    const repoRoot = tempDir();
    mkdirSync(path.join(repoRoot, "py"), { recursive: true });
    writeFileSync(
      path.join(repoRoot, "py", RUNTIME_REQUIREMENTS),
      "lxml==6.2.1 \\\nscrapling==0.5.4 \\\n",
    );
    const site = path.join(dataDir, "runtime", "venv", DOCUMENTS_SITE);

    const before = await packStates(dataDir, undefined, repoRoot);

    expect(before.core).toBe("corrupt");

    mkdirSync(path.join(site, "scrapling-0.5.4.dist-info"), { recursive: true });
    const partial = await packStates(dataDir, undefined, repoRoot);

    expect(partial.core).toBe("corrupt");

    mkdirSync(path.join(site, "lxml-6.2.1.dist-info"), { recursive: true });
    const after = await packStates(dataDir, undefined, repoRoot);

    expect(after.core).toBe("ready");
  });

  it("core：runtime-requirements 读不到或缺钉版时判 corrupt", async () => {
    const dataDir = tempDir();
    readyCore(dataDir);
    writePackState(dataDir, { core: "ready" });

    const missing = await packStates(dataDir, undefined, tempDir());

    expect(missing.core).toBe("corrupt");

    const repoRoot = tempDir();
    mkdirSync(path.join(repoRoot, "py"), { recursive: true });
    writeFileSync(path.join(repoRoot, "py", RUNTIME_REQUIREMENTS), "lxml==6.2.1 \\\n");
    const incomplete = await packStates(dataDir, undefined, repoRoot);

    expect(incomplete.core).toBe("corrupt");
  });

  it("documents 标 ready 但 pypdf 不在时是 corrupt，dist-info 在场才 ready", async () => {
    const dataDir = tempDir();
    readyCore(dataDir);
    writePackState(dataDir, { core: "ready", documents: "ready" });
    const before = await packStates(dataDir);

    expect(before.documents).toBe("corrupt");

    const marker = path.join(dataDir, "runtime", "venv", DOCUMENTS_SITE, DOCUMENTS_MARKER);
    mkdirSync(marker, { recursive: true });
    const after = await packStates(dataDir);

    expect(after.documents).toBe("ready");
  });

  it("core ready 但 venv 读不到时 documents 判 corrupt", async () => {
    const dataDir = tempDir();
    readyCore(dataDir);
    writePackState(dataDir, { core: "ready", documents: "ready" });
    documentsReaddirGate.fail = true;
    try {
      const states = await packStates(dataDir);

      expect(states.core).toBe("ready");
      expect(states.documents).toBe("corrupt");
    } finally {
      documentsReaddirGate.fail = false;
    }
  });

  it("文件齐了是 ready，安装中的那一包单独标 installing", async () => {
    const dataDir = tempDir();
    readyCore(dataDir);
    mkdirSync(path.join(dataDir, "runtime", "browsers", CHROMIUM_DIR, CHROME_MAC), {
      recursive: true,
    });
    writeFileSync(
      path.join(dataDir, "runtime", "browsers", CHROMIUM_DIR, CHROME_MAC, "Chromium"),
      "",
    );
    writePackState(dataDir, { core: "ready", browser: "ready" });
    const states = await packStates(dataDir, BROWSER_PACK);

    expect(states).toMatchObject({ core: "ready", browser: "installing" });
  });

  it("只认完整 Chromium，不把 headless shell 当浏览器", async () => {
    const dataDir = tempDir();
    writePackState(dataDir, { browser: "ready" });
    const shell = path.join(dataDir, "runtime", "browsers", "chromium_headless_shell-1");
    mkdirSync(shell, { recursive: true });
    writeFileSync(path.join(shell, "chrome-headless-shell"), "");
    const before = await packStates(dataDir);

    expect(before.browser).toBe("corrupt");

    const full = path.join(dataDir, "runtime", "browsers", CHROMIUM_DIR, "chrome-mac");
    mkdirSync(full, { recursive: true });
    writeFileSync(path.join(full, "Google Chrome for Testing"), "");
    const after = await packStates(dataDir);

    expect(after.browser).toBe("ready");
  });

  it("browsers 路径不是目录时按 corrupt 处理", async () => {
    const dataDir = tempDir();
    writePackState(dataDir, { browser: "ready" });
    mkdirSync(path.join(dataDir, "runtime"), { recursive: true });
    writeFileSync(path.join(dataDir, "runtime", "browsers"), "not a directory");
    const states = await packStates(dataDir);

    expect(states.browser).toBe("corrupt");
  });
});

describe("installCapabilityPack", () => {
  let restorePlatform: (() => void) | undefined;

  beforeAll(() => {
    restorePlatform = mockPlatform("darwin", "arm64");
  });

  afterAll(() => {
    restorePlatform?.();
  });

  it("七个包都不再被拦：装 adaptive-redis 走与 core 同一条路", async () => {
    const bytes = new TextEncoder().encode("archive");
    const asset = { ...runtimeManifest.darwinArm64, sha256: sha256(bytes) };
    const calls: string[][] = [];
    await installCapabilityPack(REDIS_PACK, {
      dataDir: tempDir(),
      repoRoot: requirementsRepoRoot(),
      asset,
      io: fakeIO({
        download: downloadTo(bytes),
        spawn: venvSpawner(calls, { code: 0, stdout: "", stderr: "" }),
        extract: async (_archive, destination) => {
          await stagePythonBin(destination);
        },
      }),
    });

    expect(calls.some((argv) => argv.includes("pip"))).toBe(true);
  });

  it("state.packs 是坏形状时按空状态安装", async () => {
    const dataDir = tempDir();
    fakeExecutable(managedPythonPath(dataDir));
    writePackState(dataDir, []);
    await installCapabilityPack(CORE_PACK, {
      dataDir,
      repoRoot: requirementsRepoRoot(),
      io: fakeIO({ spawn: venvSpawner([], { code: 0, stdout: "", stderr: "" }) }),
    });
    const state = await readRuntimeState(dataDir);

    expect(state["packs"]).toStrictEqual({ core: "ready" });
  });

  it("documents 安装钉版 requirements，并可从 corrupt 修复为 ready", async () => {
    const dataDir = tempDir();
    fakeExecutable(managedPythonPath(dataDir));
    writePackState(dataDir, { core: "ready", documents: "ready" });
    const before = await packStates(dataDir);

    expect(before.documents).toBe("corrupt");

    const calls: string[][] = [];
    await repairCapabilityPack(DOCUMENTS_PACK, {
      dataDir,
      repoRoot: requirementsRepoRoot(),
      io: fakeIO({ spawn: venvSpawner(calls, { code: 0, stdout: "", stderr: "" }) }),
    });
    const pip = calls.find((argv) => argv.includes("pip"));

    expect(pip).toContain("--require-hashes");
    expect(pip?.some((item) => item.endsWith(DOCUMENTS_REQUIREMENTS_FILE))).toBe(true);

    const after = await packStates(dataDir);

    expect(after.documents).toBe("ready");
  });

  it("重装 core 保留已装的 documents 依赖与状态", async () => {
    const dataDir = tempDir();
    fakeExecutable(managedPythonPath(dataDir));
    const calls: string[][] = [];
    const io = fakeIO({ spawn: venvSpawner(calls, { code: 0, stdout: "", stderr: "" }) });
    const repoRoot = requirementsRepoRoot();
    await installCapabilityPack(DOCUMENTS_PACK, { dataDir, repoRoot, io });
    await installCapabilityPack(CORE_PACK, { dataDir, repoRoot, io });
    const pipCalls = calls.filter((argv) => argv.includes("pip"));

    expect(pipCalls).toHaveLength(2);
    expect(
      pipCalls.every((argv) => argv.some((item) => item.endsWith(DOCUMENTS_REQUIREMENTS_FILE))),
    ).toBe(true);

    const states = await packStates(dataDir);

    expect(states.documents).toBe("ready");
  });

  it("已有托管解释器时不重新下载", async () => {
    const dataDir = tempDir();
    fakeExecutable(managedPythonPath(dataDir));
    const progress: string[] = [];
    const io = fakeIO({
      download: async () => {
        throw new Error("should not download");
      },
      spawn: packSpawner(),
    });
    await installCapabilityPack("core", {
      dataDir,
      repoRoot: requirementsRepoRoot(),
      io,
      onProgress: (line) => {
        progress.push(line);
      },
    });
    const states = await packStates(dataDir);

    expect(states.core).toBe("ready");
    expect(progress[0]).toBe("installing core");
    expect(progress.at(-1)).toBe("core ready");
  });

  it("没有托管解释器时先下载并校验清单资产", async () => {
    const dataDir = tempDir();
    const bytes = new TextEncoder().encode("python-archive");
    const asset = { ...runtimeManifest.darwinArm64, sha256: sha256(bytes) };
    const io = fakeIO({
      download: downloadTo(bytes),
      extract: async (_archive, destination) => {
        await stagePythonBin(destination);
      },
      spawn: packSpawner(),
    });
    await installCapabilityPack("core", {
      dataDir,
      repoRoot: requirementsRepoRoot(),
      io,
      asset,
    });

    expect(existsSync(managedPythonPath(dataDir))).toBe(true);

    const states = await packStates(dataDir);

    expect(states.core).toBe("ready");
  });

  it("browser 包装完 core 再装 Chromium", async () => {
    const dataDir = tempDir();
    fakeExecutable(managedPythonPath(dataDir));
    await installCapabilityPack(BROWSER_PACK, {
      dataDir,
      repoRoot: requirementsRepoRoot(),
      io: fakeIO({ spawn: packSpawner() }),
    });
    const states = await packStates(dataDir);

    expect(states.core).toBe("ready");
    expect(states.browser).toBe("ready");
  });

  it("取消信号在开工前就生效", async () => {
    const error = await installCapabilityPack("core", {
      dataDir: tempDir(),
      repoRoot: requirementsRepoRoot(),
      io: fakeIO(),
      signal: AbortSignal.abort(),
    }).catch((error_: unknown) => error_);

    expect((error as InstallError).code).toBe("INSTALL_CANCELLED");
  });

  it("repair 与 install 是同一个入口，且能把 corrupt 修成 ready", async () => {
    expect(repairCapabilityPack).toBe(installCapabilityPack);

    const dataDir = tempDir();
    fakeExecutable(managedPythonPath(dataDir));
    writePackState(dataDir, { core: "ready" });
    const before = await packStates(dataDir);

    expect(before.core).toBe("corrupt");

    await repairCapabilityPack(CORE_PACK, {
      dataDir,
      repoRoot: requirementsRepoRoot(),
      io: fakeIO({ spawn: packSpawner() }),
    });
    const after = await packStates(dataDir);

    expect(after.core).toBe("ready");
  });
});

describe("errorCodeOf", () => {
  afterEach(() => {
    drainCreatedDirs();
  });

  it("只从对象上读出字符串 code；其它形态一律 undefined", () => {
    const errno = Object.assign(new Error("x"), { code: "ENOENT" });

    expect(errorCodeOf(errno)).toBe("ENOENT");
    expect(errorCodeOf(new Error("x"))).toBeUndefined();
    expect(errorCodeOf("ENOENT")).toBeUndefined();
    expect(errorCodeOf(null)).toBeUndefined();
    expect(errorCodeOf({ code: 42 })).toBeUndefined();
  });
});

describe("uninstallCapabilityPack", () => {
  const platform = withDarwinFixturePlatform();

  beforeAll(platform.beforeAll);

  afterAll(platform.afterAll);

  it("卸 core 删 venv、只摘 core 状态，保留 browser 标记与 adaptive 数据", async () => {
    const dataDir = tempDir();
    readyCore(dataDir);
    mkdirSync(path.join(dataDir, "runtime"), { recursive: true });
    writeFileSync(
      path.join(dataDir, "runtime", STATE_FILE),
      JSON.stringify({ packs: { core: "ready", browser: "ready" }, browsersPath: "/kept" }),
    );
    writeFileSync(path.join(dataDir, STORAGE_DB), "db");
    mkdirSync(path.join(dataDir, "downloads"), { recursive: true });
    await uninstallCapabilityPack(CORE_PACK, { dataDir, purge: false });

    expect(existsSync(path.join(dataDir, "runtime", "venv"))).toBe(false);

    const state = await readRuntimeState(dataDir);

    // core 的标记摘掉；browser 的 ready 与 browsersPath 必须留着 —— chromium 还在盘上，
    // 整份删状态会让它显示 missing 并重下几百 MB。
    expect(state["packs"]).toStrictEqual({ browser: "ready" });
    expect(state["browsersPath"]).toBe("/kept");
    expect(existsSync(path.join(dataDir, STORAGE_DB))).toBe(true);
    expect(existsSync(path.join(dataDir, "downloads"))).toBe(true);
  });

  it("卸 browser 只删浏览器目录与状态位", async () => {
    const dataDir = tempDir();
    readyCore(dataDir);
    mkdirSync(path.join(dataDir, "runtime", "browsers", CHROMIUM_DIR), { recursive: true });
    writePackState(dataDir, { core: "ready", browser: "ready" });
    await uninstallCapabilityPack(BROWSER_PACK, { dataDir, purge: false });

    expect(existsSync(path.join(dataDir, "runtime", "browsers"))).toBe(false);
    expect(existsSync(path.join(dataDir, "runtime", "venv"))).toBe(true);

    const state = await readRuntimeState(dataDir);

    expect(state["packs"]).toStrictEqual({ core: "ready" });
  });

  it("purge 连指纹库与下载一起删", async () => {
    const dataDir = tempDir();
    readyCore(dataDir);
    mkdirSync(path.join(dataDir, "downloads"), { recursive: true });
    for (const suffix of ["", "-wal", "-shm"]) {
      writeFileSync(path.join(dataDir, `${STORAGE_DB}${suffix}`), "db");
    }
    await uninstallCapabilityPack(BROWSER_PACK, { dataDir, purge: true });

    expect(existsSync(path.join(dataDir, STORAGE_DB))).toBe(false);
    expect(existsSync(path.join(dataDir, `${STORAGE_DB}-wal`))).toBe(false);
    expect(existsSync(path.join(dataDir, `${STORAGE_DB}-shm`))).toBe(false);
    expect(existsSync(path.join(dataDir, "downloads"))).toBe(false);
  });

  it("core 系四个包共用一个 venv：撤任何一个都连带撤掉整份", async () => {
    const dataDir = tempDir();
    readyCore(dataDir);
    await uninstallCapabilityPack(REDIS_PACK, { dataDir, purge: false });

    expect(existsSync(path.join(dataDir, "runtime", "venv"))).toBe(false);

    readyCore(dataDir);
    await uninstallCapabilityPack(MCP_PACK, { dataDir, purge: false });

    expect(existsSync(path.join(dataDir, "runtime", "venv"))).toBe(false);

    writeFileSync(path.join(dataDir, "runtime", STATE_FILE), JSON.stringify({ packs: [] }));
    await uninstallCapabilityPack(BROWSER_PACK, { dataDir, purge: false });
    const state = await readRuntimeState(dataDir);

    expect(state["packs"]).toStrictEqual([]);
  });

  it("持锁时卸载被拒 INSTALL_BUSY，且一个文件都不动", async () => {
    const dataDir = tempDir();
    readyCore(dataDir);
    writePackState(dataDir, { core: "ready" });
    const marker = path.join(dataDir, "runtime", "venv", "bin", OLD_MARKER);
    writeFileSync(marker, OLD_MARKER_BODY);
    const held = await acquireLock(path.join(dataDir, "runtime", INSTALL_LOCK));
    try {
      const error = await uninstallCapabilityPack(CORE_PACK, { dataDir, purge: false }).catch(
        (error_: unknown) => error_,
      );

      expect((error as InstallError).code).toBe("INSTALL_BUSY");
      // 卸载是删文件：拿不到锁时一个字节都不该动，venv 与状态位都还在原处。
      expect(readFileSync(marker, "utf8")).toBe(OLD_MARKER_BODY);
      expect(existsSync(path.join(dataDir, "runtime", STATE_FILE))).toBe(true);
    } finally {
      await held.release();
    }
  });

  it("外层持锁再调卸载不会自撞 BUSY（同一进程内可重入）", async () => {
    const dataDir = tempDir();
    readyCore(dataDir);
    writePackState(dataDir, { core: "ready" });
    const result = await withInstallLock(dataDir, async () => {
      await uninstallCapabilityPack(CORE_PACK, { dataDir, purge: false });
      return "uninstalled";
    });

    expect(result).toBe("uninstalled");
    expect(existsSync(path.join(dataDir, "runtime", "venv"))).toBe(false);
  });
});

describe("installer failure boundaries", () => {
  const platform = withDarwinFixturePlatform();

  beforeAll(platform.beforeAll);

  afterEach(() => {
    fsGate.failRm = "";
    fsGate.failStat = "";
    fsGate.failRead = "";
    fsGate.failWrite = "";
    renameGate.failRestore = false;
    renameGate.failCopy = false;
    renameGate.failPromote = false;
    vi.unstubAllGlobals();
    drainCreatedDirs();
  });

  afterAll(platform.afterAll);

  it("下载文件读不到时报告 INSTALL_FAILED，而不是当成空归档", async () => {
    fsGate.failStat = ARCHIVE_NAME;
    const error = await installPython(installableAsset(), tempDir(), pythonIO()).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_FAILED");
    expect((error as Error).message).toContain("cannot stat");
  });

  it("fetch 响应头先声明超限时直接拒绝，不读 body", async () => {
    const destination = path.join(tempDir(), "asset.bin");
    vi.stubGlobal(
      "fetch",
      async () => new Response(null, { status: 200, headers: { "content-length": "99" } }),
    );
    const error = await createCurlDownloader(missingCurlRun)(ASSET_URL, destination, 10).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_ASSET_TOO_LARGE");
    expect(existsSync(destination)).toBe(false);
  });

  it("fetch 空 body 落成空文件并通过大小复核", async () => {
    const destination = path.join(tempDir(), "asset.bin");
    vi.stubGlobal("fetch", async () => new Response(null, { status: 200 }));
    await createCurlDownloader(missingCurlRun)(ASSET_URL, destination, 10);

    expect(readFileSync(destination).byteLength).toBe(0);
  });

  it("curl 的 63 退出码映射成资产超限", async () => {
    const destination = path.join(tempDir(), "asset.bin");
    const error = await createCurlDownloader(curlTooLargeRun)(ASSET_URL, destination, 10).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_ASSET_TOO_LARGE");
  });

  it("下载失败后的清理失败不覆盖原始网络错误", async () => {
    const destination = path.join(tempDir(), "asset.bin");
    fsGate.failRm = "asset.bin";
    const error = await createCurlDownloader(failedCurlRun)(ASSET_URL, destination, 10).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_NETWORK");
  });

  it("替换日志路径越界时报 INSTALL_STATE_CORRUPT", async () => {
    const dataDir = tempDir();
    const runtimeDir = path.join(dataDir, "runtime");
    writeReplacementJournal(dataDir, {
      target: "../outside",
      backup: path.relative(runtimeDir, path.join(runtimeDir, ".tmp", BACKUP_FIXTURE)),
      staging: path.relative(runtimeDir, path.join(runtimeDir, ".tmp", STAGING_FIXTURE)),
    });
    const error = await installPython(installableAsset(), dataDir, pythonIO()).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_STATE_CORRUPT");
  });

  it("替换日志读不到时报 INSTALL_STATE_CORRUPT", async () => {
    fsGate.failRead = REPLACEMENT_JOURNAL;
    const error = await installPython(installableAsset(), tempDir(), pythonIO()).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_STATE_CORRUPT");
  });

  it.each(["{ half", JSON.stringify({ version: 1 })])(
    "替换日志坏 JSON 或坏形状时报 INSTALL_STATE_CORRUPT：%s",
    async (broken) => {
      const dataDir = tempDir();
      const runtimeDir = path.join(dataDir, "runtime");
      mkdirSync(runtimeDir, { recursive: true });
      writeFileSync(path.join(runtimeDir, REPLACEMENT_JOURNAL), broken);
      const error = await installPython(installableAsset(), dataDir, pythonIO()).catch(
        (error_: unknown) => error_,
      );

      expect((error as InstallError).code).toBe("INSTALL_STATE_CORRUPT");
    },
  );

  it("恢复旧目录时目标清理失败仍保留可恢复错误", async () => {
    const dataDir = tempDir();
    preparedJournal(dataDir, "prepared");
    mkdirSync(path.join(pythonTarget(dataDir), "bin"), { recursive: true });
    writeFileSync(path.join(pythonTarget(dataDir), "bin", "python3"), NEW_PYTHON, {
      mode: 0o755,
    });
    fsGate.failRm = pythonTarget(dataDir);
    const error = await installPython(installableAsset(), dataDir, pythonIO()).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_FAILED");
    expect(existsSync(path.join(dataDir, "runtime", REPLACEMENT_JOURNAL))).toBe(true);
  });

  it("恢复旧目录时暂存清理失败不阻止还原", async () => {
    const dataDir = tempDir();
    preparedJournal(dataDir, "prepared");
    fsGate.failRm = STAGING_FIXTURE;
    const error = await installPython(runtimeManifest.darwinArm64, dataDir, pythonIO()).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_HASH_MISMATCH");
    expect(readFileSync(managedPythonPath(dataDir), "utf8")).toBe(OLD_PYTHON);
  });

  it("已晋升目录的清理失败不撤掉新目录", async () => {
    const dataDir = tempDir();
    preparedJournal(dataDir, "promoted");
    fsGate.failRm = ".tmp";

    await expect(installPython(installableAsset(), dataDir, pythonIO())).resolves.toMatchObject({
      pythonPath: managedPythonPath(dataDir),
    });
    expect(existsSync(path.join(dataDir, "runtime", REPLACEMENT_JOURNAL))).toBe(true);
  });

  it("已晋升且目标在场时，暂存与备份清理失败都只是尽力清理", async () => {
    const dataDir = tempDir();
    preparedJournal(dataDir, "promoted");
    mkdirSync(path.join(pythonTarget(dataDir), "bin"), { recursive: true });
    writeFileSync(path.join(pythonTarget(dataDir), "bin", "python3"), NEW_PYTHON, { mode: 0o755 });
    fsGate.failRm = ".tmp";
    const error = await installPython(runtimeManifest.darwinArm64, dataDir, pythonIO()).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_HASH_MISMATCH");
    expect(readFileSync(managedPythonPath(dataDir), "utf8")).toBe(NEW_PYTHON);
    expect(existsSync(path.join(dataDir, "runtime", REPLACEMENT_JOURNAL))).toBe(false);
  });

  it("晋升前失败且没有旧目录时走无回滚分支", async () => {
    const dataDir = tempDir();
    renameGate.failPromote = true;
    const error = await installPython(installableAsset(), dataDir, pythonIO()).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_FAILED");
  });

  it("已晋升日志没有 backup 时只清暂存与日志", async () => {
    const dataDir = tempDir();
    const runtimeDir = path.join(dataDir, "runtime");
    const staging = path.join(runtimeDir, ".tmp", STAGING_FIXTURE);
    mkdirSync(staging, { recursive: true });
    writeReplacementJournal(
      dataDir,
      {
        target: path.relative(runtimeDir, pythonTarget(dataDir)),
        backup: path.relative(runtimeDir, path.join(runtimeDir, ".tmp", "missing-backup")),
        staging: path.relative(runtimeDir, staging),
      },
      "promoted",
    );
    const error = await installPython(runtimeManifest.darwinArm64, dataDir, pythonIO()).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_HASH_MISMATCH");
  });

  it("替换日志临时文件清理失败不破坏成功安装", async () => {
    const dataDir = tempDir();
    fsGate.failRm = `${REPLACEMENT_JOURNAL}.`;

    await expect(installPython(installableAsset(), dataDir, pythonIO())).resolves.toMatchObject({
      pythonPath: managedPythonPath(dataDir),
    });
  });

  it("回滚后日志清理失败仍保留旧解释器", async () => {
    const dataDir = tempDir();
    const target = pythonTarget(dataDir);
    mkdirSync(path.join(target, "bin"), { recursive: true });
    writeFileSync(path.join(target, "bin", "python3"), OLD_PYTHON, { mode: 0o755 });
    fsGate.failRm = REPLACEMENT_JOURNAL;
    renameGate.failPromote = true;
    const error = await installPython(installableAsset(), dataDir, pythonIO()).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_FAILED");
    expect(readFileSync(managedPythonPath(dataDir), "utf8")).toBe(OLD_PYTHON);
  });

  it("回滚时目标清理失败不妨碍 backup 还原", async () => {
    const dataDir = tempDir();
    const target = pythonTarget(dataDir);
    mkdirSync(path.join(target, "bin"), { recursive: true });
    writeFileSync(path.join(target, "bin", "python3"), OLD_PYTHON, { mode: 0o755 });
    fsGate.failRm = target;
    renameGate.failPromote = true;
    const error = await installPython(installableAsset(), dataDir, pythonIO()).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_FAILED");
    expect(readFileSync(managedPythonPath(dataDir), "utf8")).toBe(OLD_PYTHON);
  });

  it("晋升后校验失败且清理失败时仍报 INSTALL_FAILED", async () => {
    const dataDir = tempDir();
    fsGate.failRm = pythonTarget(dataDir);
    const bytes = new TextEncoder().encode("archive");
    const io = fakeIO({ download: downloadTo(bytes) });
    const error = await installPython(installableAsset(), dataDir, io).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_FAILED");
  });

  it("旧备份清理失败时保留替换日志供下次收尾", async () => {
    const dataDir = tempDir();
    const target = pythonTarget(dataDir);
    mkdirSync(path.join(target, "bin"), { recursive: true });
    writeFileSync(path.join(target, "bin", "python3"), OLD_PYTHON, { mode: 0o755 });
    fsGate.failRm = "previous-";
    await installPython(installableAsset(), dataDir, pythonIO());

    expect(existsSync(path.join(dataDir, "runtime", REPLACEMENT_JOURNAL))).toBe(true);
  });

  it("成功替换后的日志清理失败不把成功改报成失败", async () => {
    const dataDir = tempDir();
    fsGate.failRm = REPLACEMENT_JOURNAL;
    await installPython(installableAsset(), dataDir, pythonIO());

    expect(existsSync(managedPythonPath(dataDir))).toBe(true);
  });

  it("离线归档超过清单上限时报 INSTALL_ASSET_TOO_LARGE", async () => {
    const dataDir = tempDir();
    const assets = tempDir();
    const asset = { ...installableAsset(), sizeBytes: 1 };
    const name = path.basename(new URL(asset.url).pathname);
    writeFileSync(path.join(assets, name), "too large");
    const error = await installPython(asset, dataDir, pythonIO(), assets).catch(
      (error_: unknown) => error_,
    );

    expect((error as InstallError).code).toBe("INSTALL_ASSET_TOO_LARGE");
  });

  it("拷贝失败后的暂存清理失败不覆盖拷贝错误", async () => {
    renameGate.failCopy = true;
    fsGate.failRm = ".new-";
    const error = await installPython(installableAsset(), tempDir(), pythonIO()).catch(
      (error_: unknown) => error_,
    );

    expect((error as Error).message).toContain(COPY_FAILURE);
  });

  it("core 安装的暂存清理失败不把成功改报成失败", async () => {
    fsGate.failRm = "venv-";
    const spawner = venvSpawner([], { code: 0, stdout: "", stderr: "" });
    const io = fakeIO({ spawn: spawner });

    await expect(
      installCore({
        pythonPath: MANAGED_PYTHON,
        dataDir: tempDir(),
        repoRoot: requirementsRepoRoot(),
        io,
      }),
    ).resolves.toBeUndefined();
  });
});
