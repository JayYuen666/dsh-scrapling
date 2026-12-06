// test/py-launcher-harness.ts —— py-launcher 用例共用的夹具（跨平台面与 POSIX 面各取所需）。
//
// 抽出来的理由：`py-launcher.mjs` 的 POSIX 专属语义（信号转发、无执行位的解释器不算可用）落户在
// `test/platform/posix/` 下，而那些用例要用的临时目录、venv 布局常量与子进程启动器与跨平台那批
// 完全一样。复制一份等于让两条腿对「启动器怎么被调用」各持一套说法，改一处忘一处不会让任何门变红。

import { spawn } from "node:child_process";
import { once } from "node:events";
import { chmodSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";

export const LAUNCHER = path.resolve(import.meta.dirname, "..", "py-launcher.mjs");
export const REPO = path.resolve(import.meta.dirname, "..");
export const WINDOWS = process.platform === "win32";
export const VENV_DIR = WINDOWS ? "Scripts" : "bin";
export const VENV_EXE = WINDOWS ? "python.exe" : "python";
export const PATH_PYTHON = WINDOWS ? "python" : "python3";
/** `--which` 那一行的前缀，启动器在 `whichLine` 里拼的是同一段话。 */
export const WHICH_PREFIX = "[py] 解释器：";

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
  const dir = mkdtempSync(path.join(os.tmpdir(), "dsh-py-launcher-"));
  created.push(dir);
  return dir;
}

/**
 * 造一棵「仓内 venv」：`_env/.venv/<VENV_DIR>/<VENV_EXE>`。
 *
 * @returns 假仓根
 */
export function venvRoot(): string {
  const root = tempDir();
  const bin = path.join(root, "_env", ".venv", VENV_DIR);
  mkdirSync(bin, { recursive: true });
  const exe = path.join(bin, VENV_EXE);
  writeFileSync(exe, "");
  if (!WINDOWS) {
    chmodSync(exe, 0o755);
  }
  return root;
}

/**
 * 跑一次启动器。
 *
 * @param args - 交给 `py-launcher.mjs` 的参数
 * @returns 退出码与两路输出
 */
export async function run(args: string[]): Promise<RunResult> {
  const child = spawn(process.execPath, [LAUNCHER, ...args], {
    stdio: ["ignore", "pipe", "pipe"],
  });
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
  const [code, signal] = (await once(child, "close")) as [number | null, NodeJS.Signals | null];
  if (signal !== null) {
    // 归并成 `status = 1` 会把「启动器自己被杀」与「它按预期退了 1」画成同一个读数，
    // 而红话只能说出 1。这里直接抛，并把 stderr 带出来定位。注意这与「子进程被信号结束时
    // 按 128+信号号退」那条用例无关：那一条里收到信号的是 Python 子进程，启动器自己带着
    // 映射后的 143 正常退出。
    throw new Error(`py-launcher 被信号 ${signal} 终止：\n${stderr.slice(-2000)}`);
  }
  return { status: code ?? 1, stdout, stderr };
}

/** 清掉本文件与各用例登记过的临时目录（在 describe 的 afterAll 里调）。 */
export function cleanupCreated(): void {
  for (const dir of created.splice(0)) {
    rmSync(dir, { recursive: true, force: true });
  }
}
