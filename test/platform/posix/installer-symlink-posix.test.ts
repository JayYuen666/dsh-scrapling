// test/platform/posix/installer-symlink-posix.test.ts —— installPython 复制归档时解开 POSIX 软链。
//
// 平台门控只放在 vitest.config.ts：win32 上整个 test/platform/posix/** 不进入收集面，
// 用例正文不自报跳过。
import { createHash } from "node:crypto";
import { existsSync, mkdtempSync, rmSync } from "node:fs";
import { lstat, mkdir, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { installPython } from "../../../lib/installer.ts";
import type { InstallerIO } from "../../../lib/installer.ts";
import { runtimeManifest } from "../../../lib/runtime.ts";

const PYTHON_VERSION_DIR = "python3.14";
const created: string[] = [];

function tempDir(): string {
  const dir = mkdtempSync(path.join(tmpdir(), "dsh-install-symlink-"));
  created.push(dir);
  return dir;
}

function sha256(bytes: Uint8Array): string {
  return createHash("sha256").update(bytes).digest("hex");
}

function downloadTo(bytes: Uint8Array): InstallerIO["download"] {
  return async (_url, destination) => {
    await writeFile(destination, bytes);
  };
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

describe("installPython 的 POSIX 软链语义", () => {
  afterEach(() => {
    for (const dir of created.splice(0)) {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("复制时解开软链，临时目录删掉后解释器仍可用", async () => {
    const dataDir = tempDir();
    const bytes = new TextEncoder().encode("archive");
    const asset = { ...runtimeManifest.darwinArm64, sha256: sha256(bytes) };
    const io = fakeIO({
      download: downloadTo(bytes),
      extract: async (_archive, destination) => {
        const bin = path.join(destination, "python", "bin");
        await mkdir(bin, { recursive: true });
        await writeFile(path.join(bin, PYTHON_VERSION_DIR), "#!/bin/sh\n", { mode: 0o755 });
        await symlink(PYTHON_VERSION_DIR, path.join(bin, "python3"));
      },
    });
    const result = await installPython(asset, dataDir, io);
    const info = await lstat(result.pythonPath);

    expect(info.isSymbolicLink()).toBe(false);
    expect(existsSync(result.pythonPath)).toBe(true);
    expect(existsSync(path.join(dataDir, "runtime", ".tmp"))).toBe(false);
  });
});
