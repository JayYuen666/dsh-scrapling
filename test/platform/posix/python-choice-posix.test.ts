// test/platform/posix/python-choice-posix.test.ts —— 仓内 venv 存在但不可执行时落回 PATH。
//
// 为什么单独成文件：「文件在但跑不起来就不算可用」这条判据的前提是 0644 真的不可执行。
// Windows 没有可执行位（X_OK 等同 F_OK），venv 文件在就被选中 —— 那是另一条判据，住在
// test/platform/win32/python-choice-win32.test.ts。平台门控只放在 vitest.config.ts：win32（与
// 0644 居然可执行的怪挂载）上整个 test/platform/posix/** 不进入收集面，用例正文不自报跳过。

import { chmodSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { resolvePythonBin } from "../../../host.ts";

describe("仓内 venv 的可执行位", () => {
  it("venv 存在但不可执行时落回 PATH；显式配置压过两者", () => {
    const root = mkdtempSync(path.join(os.tmpdir(), "dsh-python-choice-"));
    try {
      const venvBin = path.join(root, "_env", ".venv", "bin");
      mkdirSync(venvBin, { recursive: true });
      writeFileSync(path.join(venvBin, "python"), "#!/bin/sh\nexit 0\n");

      // 可执行位是判据本身：文件在但跑不起来属于坏掉的机器本地态，跟着它走会把整轮测量带崩。
      // `writeFileSync` 写到磁盘是 0644，所以先显式立起可执行位，这一档才是在判「文件在且能跑」。
      chmodSync(path.join(venvBin, "python"), 0o755);

      expect(resolvePythonBin("", root)).toStrictEqual({
        path: path.join(venvBin, "python"),
        via: "_env/.venv",
      });

      chmodSync(path.join(venvBin, "python"), 0o644);

      expect(resolvePythonBin("", root)).toStrictEqual({ path: "python3", via: "PATH" });
      expect(resolvePythonBin("", path.join(root, "absent"))).toStrictEqual({
        path: "python3",
        via: "PATH",
      });
      expect(resolvePythonBin("  /opt/py/bin/python3  ", root)).toStrictEqual({
        path: "/opt/py/bin/python3",
        via: "configured",
      });
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });
});
