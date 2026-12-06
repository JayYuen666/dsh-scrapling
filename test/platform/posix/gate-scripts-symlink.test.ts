// test/platform/posix/gate-scripts-symlink.test.ts —— 经符号链接调用时，每个门禁脚本仍然执行。
//
// 为什么单独成文件：这条判的是 POSIX 符号链接语义。Windows 上 `symlink` 需要管理员权限或
// 开发者模式，普通 CI 用户跑不起来；而那五个脚本共同的失败形态（主模块判据写成
// `process.argv[1]` 与 `import.meta.filename` 字符串比较，经链接调用让 main 根本不跑、Node
// 照样 exit 0）正是判据本体，不能因为建不出链接就少跑一条。平台门控只放在 vitest.config.ts：
// win32 上整个 `test/platform/posix/**` 不进入收集面，用例正文不自报跳过。

import { symlink } from "node:fs/promises";
import path from "node:path";
import { afterAll, describe, expect, it } from "vitest";
import {
  cleanupCreated,
  COVERAGE_FLOOR,
  DEPS_CHECK,
  EOL_GATE,
  FACE_PY,
  PY_LAUNCHER,
  REPO,
  runNode,
  tempDir,
} from "../../gate-scripts-harness.ts";

describe("门禁脚本的符号链接调用", () => {
  afterAll(() => {
    cleanupCreated();
  });

  it("经符号链接调用时每个门禁脚本仍然执行", async () => {
    const dir = tempDir();
    const cases = [
      { script: PY_LAUNCHER, args: ["--which"], marker: "[py]" },
      { script: FACE_PY, args: [], marker: "[face:py]" },
      { script: DEPS_CHECK, args: [], marker: "依赖检查解释器" },
      { script: COVERAGE_FLOOR, args: [], marker: "" },
      { script: EOL_GATE, args: [], marker: "[eol-gate]" },
    ];
    const entries = await Promise.all(
      cases.map(async (item) => {
        const link = path.join(dir, item.script);
        await symlink(path.join(REPO, item.script), link);
        return { item, result: await runNode([link, ...item.args], dir) };
      }),
    );
    for (const entry of entries) {
      const output = entry.result.stdout + entry.result.stderr;

      // 空输出 = 脚本被 import 却没跑 main（或当场崩了）；判据是「真的执行了」。
      expect(output).not.toBe("");
      expect(output).toContain(entry.item.marker);
    }
  });
});
