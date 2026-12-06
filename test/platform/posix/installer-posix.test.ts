// test/platform/posix/installer-posix.test.ts —— 安装器的 POSIX 语义（fd 计数、目录权限位、inode 替换）。
//
// 这四条的前提都是 POSIX（/dev/fd、chmod 的权限位、rename 换 inode）。平台门控只放在
// vitest.config.ts：win32 上整个 test/platform/posix/** 不进入收集面，用例正文不自报跳过。
import { mkdirSync, mkdtempSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { chmod, mkdir } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  acquireLock,
  installBrowser,
  readRuntimeState,
  withInstallLock,
} from "../../../lib/installer.ts";
import type { InstallerIO, NativeLock, SpawnResult } from "../../../lib/installer.ts";

const MANAGED_PYTHON = "/managed/python3";
const STATE_FILE = "state.json";
const CHROMIUM_DIR = "chromium-1";
const CHROME_MAC = "chrome-mac";
const INSTALL_LOCK = "install.lock";

const created: string[] = [];

function tempDir(): string {
  const dir = mkdtempSync(path.join(tmpdir(), "dsh-install-posix-"));
  created.push(dir);
  return dir;
}

function writePackState(dataDir: string, packs: unknown): void {
  mkdirSync(path.join(dataDir, "runtime"), { recursive: true });
  writeFileSync(path.join(dataDir, "runtime", STATE_FILE), JSON.stringify({ packs }));
}

function fakeIO(overrides: Partial<InstallerIO> = {}): InstallerIO {
  return {
    download: async () => {
      await Promise.resolve();
    },
    extract: async () => {
      await Promise.resolve();
    },
    spawn: async () => ({ code: 0, stdout: "", stderr: "" }),
    ...overrides,
  };
}

function browserSpawner(): InstallerIO["spawn"] {
  return async (_argv, options): Promise<SpawnResult> => {
    const browsers = options?.env?.["PLAYWRIGHT_BROWSERS_PATH"] ?? "";
    mkdirSync(path.join(browsers, CHROMIUM_DIR, CHROME_MAC), { recursive: true });
    writeFileSync(path.join(browsers, CHROMIUM_DIR, CHROME_MAC, "Chromium"), "");
    return { code: 0, stdout: "", stderr: "" };
  };
}

describe("安装锁的 POSIX 语义", () => {
  afterEach(() => {
    for (const dir of created.splice(0)) {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("加锁失败不漏 fd（反复重试也不会耗尽）", async () => {
    const dataDir = tempDir();
    await mkdir(path.join(dataDir, "runtime"), { recursive: true });
    const lockPath = path.join(dataDir, "runtime", INSTALL_LOCK);
    const broken: NativeLock = {
      tryLock: () => {
        throw new Error("native module exploded");
      },
      unlock: (_fd) => {
        /* 夹具只需形状：这条路径永远走不到释放。 */
      },
    };
    const before = readdirSync("/dev/fd").length;
    await Promise.all(
      Array.from({ length: 20 }, () => acquireLock(lockPath, broken).catch(() => null)),
    );

    expect(readdirSync("/dev/fd").length - before).toBeLessThanOrEqual(1);
  });

  it("runtime 目录建出来就是 0700", async () => {
    const dataDir = tempDir();
    await withInstallLock(dataDir, async () => "locked");

    expect(statSync(path.join(dataDir, "runtime")).mode % 0o1000).toBe(0o700);
  });

  it("已存在的宽权限 runtime 目录会被重收紧", async () => {
    const dataDir = tempDir();
    const runtimeDir = path.join(dataDir, "runtime");
    await mkdir(runtimeDir, { recursive: true });
    await chmod(runtimeDir, 0o755);
    await withInstallLock(dataDir, async () => "locked");

    expect(statSync(runtimeDir).mode % 0o1000).toBe(0o700);
  });
});

describe("installBrowser 的 POSIX 语义", () => {
  it("state.json 用改名替换，不留半截文件", async () => {
    const dataDir = tempDir();
    const runtimeDir = path.join(dataDir, "runtime");
    const statePath = path.join(runtimeDir, STATE_FILE);
    writePackState(dataDir, { core: "ready" });
    const before = statSync(statePath).ino;
    await installBrowser({
      pythonPath: MANAGED_PYTHON,
      dataDir,
      io: fakeIO({ spawn: browserSpawner() }),
    });

    expect(statSync(statePath).ino).not.toBe(before);

    const state = await readRuntimeState(dataDir);

    expect(state["packs"]).toStrictEqual({ core: "ready", browser: "ready" });
    expect(readdirSync(runtimeDir).filter((name) => name.startsWith(STATE_FILE))).toStrictEqual([
      STATE_FILE,
    ]);
  });
});
