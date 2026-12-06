// test/gate-scripts-harness.ts —— 门禁脚本用例共用的夹具（跨平台面与 POSIX 面各取所需）。
//
// 为什么抽出来：`经符号链接调用时每个门禁脚本仍然执行` 那条判的是 POSIX 符号链接语义（Windows
// 上 symlink 需要管理员权限或开发者模式），它随 `test/platform/posix/` 一起受配置层排除，而它用的
// 临时目录、子进程启动方式与脚本清单跟跨平台那批完全相同。复制一份等于让两条腿各持一套说法。

import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";

export const REPO = path.resolve(import.meta.dirname, "..");
export const PY_LAUNCHER = "py-launcher.mjs";
export const FACE_PY = "face-py.mjs";
export const DEPS_CHECK = "deps-check.mjs";
export const COVERAGE_FLOOR = "coverage-floor.mjs";
export const EOL_GATE = "eol-gate.mjs";
export const MODULES = [PY_LAUNCHER, FACE_PY, DEPS_CHECK, COVERAGE_FLOOR, EOL_GATE];

const created: string[] = [];

export interface RunResult {
  status: number;
  stdout: string;
  stderr: string;
}

/**
 * 造一个登记待清理的临时目录。
 *
 * @returns 目录绝对路径
 */
export function tempDir(): string {
  const dir = mkdtempSync(path.join(os.tmpdir(), "dsh-gate-scripts-"));
  created.push(dir);
  return dir;
}

/**
 * 用当前 Node 跑一个脚本。
 *
 * @param args - 交给 node 的完整参数表（首个元素是被执行的脚本路径）
 * @param cwd - 子进程工作目录
 * @returns 退出码与两路输出
 */
export async function runNode(args: string[], cwd: string): Promise<RunResult> {
  const child = spawn(process.execPath, args, { cwd, stdio: ["ignore", "pipe", "pipe"] });
  let stdout = "";
  let stderr = "";
  child.stdout.setEncoding("utf8");
  child.stderr.setEncoding("utf8");
  child.stdout.on("data", (chunk: string) => {
    stdout += chunk;
  });
  child.stderr.on("data", (chunk: string) => {
    stderr += chunk;
  });
  const [code] = (await once(child, "close")) as [number | null];
  return { status: code ?? 1, stdout, stderr };
}

/** 清掉本文件与各用例登记过的临时目录（在 describe 的 afterAll 里调）。 */
export function cleanupCreated(): void {
  for (const dir of created.splice(0)) {
    rmSync(dir, { recursive: true, force: true });
  }
}
