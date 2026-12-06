// cli-main.ts 的进程级契约由 cli-main.test.ts 通过 spawn 验；那一路 coverage 看不到子进程，
// 这里用同进程 import 覆盖 try / catch 两条装配路径，两边合起来才是完整判据。
import { afterEach, describe, expect, it, vi } from "vitest";

const runCli = vi.hoisted(() => vi.fn<() => Promise<number>>());

vi.mock("../lib/cli.ts", () => ({ runCli }));

const originalExitCode = process.exitCode;

describe("cli-main 入口（同进程装配）", () => {
  afterEach(() => {
    process.exitCode = originalExitCode;
    runCli.mockReset();
    vi.resetModules();
  });

  it("runCli 返回的退出码落到 process.exitCode", async () => {
    runCli.mockResolvedValue(3);
    await import("../cli-main.ts");

    expect(process.exitCode).toBe(3);
  });

  it("装配期抛错被收成一行 command failed 并退 1", async () => {
    const error = new Error("homedir unavailable");
    runCli.mockRejectedValue(error);
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {
      // 吞掉入口预期的报错输出
    });
    await import("../cli-main.ts");

    expect(process.exitCode).toBe(1);
    expect(consoleError).toHaveBeenCalledWith("command failed: Error: homedir unavailable");

    consoleError.mockRestore();
  });
});
