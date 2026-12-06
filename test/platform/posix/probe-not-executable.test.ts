// test/platform/posix/probe-not-executable.test.ts —— 「解释器存在但不可执行」的启动失败分支。
//
// POSIX 权限位的前提由 vitest.config.ts 的 test.exclude 把关；本文件不在 win32 收集。
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { runProbe } from "../../probe.ts";

async function withTempDir<TResult>(
  prefix: string,
  body: (dir: string) => Promise<TResult>,
): Promise<TResult> {
  const dir = mkdtempSync(path.join(tmpdir(), prefix));
  try {
    return await body(dir);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

function messageOf(value: unknown): string {
  return value instanceof Error ? value.message : String(value);
}

function causeFields(error: unknown): { code?: unknown; path?: unknown } {
  if (!(error instanceof Error)) {
    return {};
  }
  const cause: unknown = error.cause;
  if (typeof cause !== "object" || cause === null) {
    return {};
  }
  const record = cause as Record<string, unknown>;
  return { code: record["code"], path: record["path"] };
}

describe("runProbe 的启动失败分支", () => {
  it("解释器在但不可执行时，报一句点名整条路径的话，并把 spawn 那个错误挂在 cause 上", async () => {
    await withTempDir("dsh-probe-", async (dir) => {
      const interpreter = path.join(dir, "python-not-executable");
      writeFileSync(interpreter, "#!/bin/sh\nexit 0\n", { mode: 0o644 });
      const failure: unknown = await runProbe({ pythonPath: interpreter }).catch(
        (error: unknown) => error,
      );

      expect(failure).toBeInstanceOf(Error);
      expect(messageOf(failure)).toContain(`探针起不来：${interpreter}`);

      const cause = causeFields(failure);

      expect(cause.code).toBe("EACCES");
      expect(cause.path).toBe(interpreter);
    });
  });
});
