// test/platform/posix/py-launcher-posix.test.ts —— py-launcher 里依赖 POSIX 语义的那三条。
//
// 为什么它们单独成文件：这三条判的是「信号」与「可执行位」——Windows 上没有 SIGTERM 的进程组
// 语义（TerminateProcess 没有可转发的信号），也没有可执行位（X_OK 等同 F_OK）。平台门控只放在
// vitest.config.ts：win32（与 0644 居然可执行的怪挂载）上整个 test/platform/posix/** 不进入收集面，
// 用例正文不自报跳过。夹具与布局常量来自 `../../py-launcher-harness.ts`：跨平台那批用例与这里
// 必须对「启动器怎么被调用」持同一套说法。

import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdirSync, writeFileSync } from "node:fs";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { afterAll, describe, expect, it } from "vitest";
import {
  cleanupCreated,
  LAUNCHER,
  PATH_PYTHON,
  run,
  tempDir,
  VENV_DIR,
  VENV_EXE,
} from "../../py-launcher-harness.ts";

describe("py-launcher 的 POSIX 语义", () => {
  afterAll(() => {
    cleanupCreated();
  });

  it("子进程被信号结束时按 128+信号号退", async () => {
    const result = await run([
      `--root=${tempDir()}`,
      "-c",
      "import os,signal;os.kill(os.getpid(),signal.SIGTERM)",
    ]);

    expect(result.status).toBe(143);
  });

  it("没有可执行位的 venv 解释器不算可用", async () => {
    const root = tempDir();
    const bin = path.join(root, "_env", ".venv", VENV_DIR);
    mkdirSync(bin, { recursive: true });
    // 空文件、不 chmod：POSIX 上那就是 0644，`usable` 的 X_OK 判据必须把它判成不可用。
    writeFileSync(path.join(bin, VENV_EXE), "");
    const result = await run(["--path", `--root=${root}`]);

    expect(result.stdout.trim()).toBe(PATH_PYTHON);
  });

  it("收到终止信号时转发给子进程，并按 128+n 退出", async () => {
    // 不带转发时启动器会被信号直接带走（`close` 里 signal 非空、退出码无从映射），
    // 而交互式终端靠进程组不会暴露这件事 —— 只有脚本化场景（CI 的 kill、timeout 命令）
    // 只打启动器这一个 pid 时才看得出来。
    const child = spawn(
      process.execPath,
      [LAUNCHER, `--root=${tempDir()}`, "-c", "import time; time.sleep(30)"],
      { stdio: ["ignore", "pipe", "pipe"] },
    );
    await delay(500);
    child.kill("SIGTERM");
    const [code, signal] = (await once(child, "close")) as [number | null, NodeJS.Signals | null];

    expect(signal).toBeNull();
    expect(code).toBe(143);
  });

  it("--timeout 强杀时连同子进程组一起收掉", async () => {
    // 主进程只睡自己的；它再拉一个 30s 的孙进程。超时必须把整组收掉，
    // 否则孙进程会被 init 收养，继续占着端口/句柄。
    const script = [
      "import subprocess, sys, time",
      "child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(30)'])",
      "print(child.pid, flush=True)",
      "time.sleep(30)",
    ].join("\n");
    const result = await run([`--root=${tempDir()}`, "--timeout=1", "-c", script]);

    expect(result.status).toBe(124);

    const grandchild = Number(result.stdout.trim());

    expect(Number.isInteger(grandchild)).toBe(true);

    await expect
      .poll(
        () => {
          try {
            process.kill(grandchild, 0);
            return true;
          } catch {
            return false;
          }
        },
        { timeout: 5000, interval: 100 },
      )
      .toBe(false);
  });
});
