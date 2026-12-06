// test/platform/posix/managed-runtime-posix.test.ts —— 「托管落点没有可执行位」时的回落。
//
// 为什么单独成文件：这条判据的前提是「0644 的文件跑不起来」。Windows 没有可执行位（X_OK 等同
// F_OK），那边同一个文件在 `executable()` 眼里是可用的，这条用例要判的回落分支根本不存在 ——
// 对应的 win32 判据由 `test/runtime.test.ts` 的同名用例负责，不在这里两头判。平台门控只放在
// vitest.config.ts：win32（与 0644 居然可执行的怪挂载）上整个 test/platform/posix/** 不进入
// 收集面，用例正文不自报跳过。

import { chmodSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterAll, afterEach, beforeAll, describe, expect, it } from "vitest";
import { mockPlatform } from "../../managed-host.ts";
import { managedPythonPath, resolveRuntime } from "../../../lib/runtime.ts";

const created: string[] = [];

function tempDir(): string {
  const dir = mkdtempSync(path.join(os.tmpdir(), "dsh-runtime-posix-"));
  created.push(dir);
  return dir;
}

function fakeExecutable(file: string): void {
  mkdirSync(path.dirname(file), { recursive: true });
  writeFileSync(file, "#!/bin/sh\nexit 0\n");
  chmodSync(file, 0o755);
}

/** 普通文件、但没有可执行位：安装中断或 tar 解包丢权限时的真实形态。 */
function fakeNonExecutable(file: string): void {
  mkdirSync(path.dirname(file), { recursive: true });
  writeFileSync(file, "#!/bin/sh\nexit 0\n");
  chmodSync(file, 0o644);
}

describe("托管解释器的可执行位", () => {
  let restorePlatform: (() => void) | undefined;

  beforeAll(() => {
    // 清单只有 darwin/arm64 那一格，判据走同一条解析顺序；与 runtime.test.ts 用同一个 mock。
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

  it("托管落点是个没有可执行位的文件时回落到仓内 _env", () => {
    // 安装中断、或 tar 解包丢了权限位时的形态：文件在、跑不起来。跟着它走会得到一个
    // 立刻 ENOENT 的 sidecar，回落才是可用答案。同一条判据在仓内 venv 上由
    // test/platform/posix/python-choice-posix.test.ts 的 0o644 用例判（两者共用 lib/runtime.ts 的 executable）。
    const dataDir = tempDir();
    const repoRoot = tempDir();
    fakeNonExecutable(managedPythonPath(dataDir));
    const python = path.join(repoRoot, "_env", ".venv", "bin", "python");
    fakeExecutable(python);

    expect(resolveRuntime({ pythonBin: "", dataDir, repoRoot })).toStrictEqual({
      pythonPath: python,
      via: "repo",
      version: "unknown",
    });
  });
});
