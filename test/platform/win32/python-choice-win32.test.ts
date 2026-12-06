// test/platform/win32/python-choice-win32.test.ts —— win32 上没有可执行位，venv 文件在就被选中。
//
// 为什么单独成文件：`resolvePythonBin` 在 win32 上只看存在性（`executable()` 里 X_OK 等同 F_OK），
// 于是「0644 不可执行」这条判据在那边不存在；POSIX 版住在
// test/platform/posix/python-choice-posix.test.ts。平台门控只放在 vitest.config.ts：非 win32 上
// 整个 test/platform/win32/** 不进入收集面，用例正文不自报跳过。

import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { resolvePythonBin } from "../../../host.ts";

describe("win32 的 venv 判定", () => {
  it("win32 没有可执行位，venv 文件在就被选中", () => {
    const root = mkdtempSync(path.join(os.tmpdir(), "dsh-python-choice-"));
    try {
      const venvBin = path.join(root, "_env", ".venv", "Scripts");
      const exe = "python.exe";
      mkdirSync(venvBin, { recursive: true });
      writeFileSync(path.join(venvBin, exe), "");

      expect(resolvePythonBin("", root)).toStrictEqual({
        path: path.join(venvBin, exe),
        via: "_env/.venv",
      });
      // PATH 档交回裸名字：与 py-launcher 的 PATH_PYTHON 同为 "python"，.exe 由宿主的
      // PATHEXT 展开落定 —— 两个入口答两个字符串，日志里解释器就对不上。
      expect(resolvePythonBin("", path.join(root, "absent"))).toStrictEqual({
        path: "python",
        via: "PATH",
      });

      const configured = String.raw`C:\py\python.exe`;

      expect(resolvePythonBin(`  ${configured}  `, root)).toStrictEqual({
        path: configured,
        via: "configured",
      });
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });
});
