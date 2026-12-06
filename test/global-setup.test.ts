// test/global-setup.ts 的理由层单测 —— 整套件唯一的 fail-closed 机制在这里被钉住。
//
// 这个文件在 `test/` 下，shared 的覆盖率目标集排除整个 `test/**`，所以它不在分母里，而它管的是「解释器 / sidecar 入口 / 浏览器可执行文件任一不可用就把门禁顶红」。
// 只靠现场跑一遍「前置都在」的那条路，改错分支条件、把 errno 全说成「不存在」、把两种浏览器
// 失败合成一句、或误删同步写 stderr 都不会红。

import { describe, expect, it } from "vitest";
import {
  bridgeRefusal,
  browserPathOf,
  browserProbeRefusal,
  browserRefusal,
  interpreterRefusal,
} from "./global-setup.ts";

const TARGET = "/tmp/dsh-scrapling-test/_env/.venv/bin/python";
const BRIDGE_TARGET = "/tmp/dsh-scrapling-test/py/bridge.py";
const CHROME = "/tmp/dsh-scrapling-test/ms-playwright/chromium-1248/Chrome";

/** 一份「是普通文件 / 不是普通文件」的最小 Stats 替身：本文件只读 isFile 这一位。 */
function statsOf(isFile: boolean): { isFile: () => boolean } {
  return { isFile: () => isFile };
}

/** 造一个带 errno 的抛错值（Node 的 fs 错误就是这样带 code 的）。 */
function errnoOf(code: string): Error & { code: string } {
  return Object.assign(new Error(`${code}: mocked`), { code });
}

describe("interpreterRefusal", () => {
  it("statSync 抛 ENOENT 时说「不存在」", () => {
    const refusal = interpreterRefusal(undefined, errnoOf("ENOENT"), "darwin", TARGET);

    expect(refusal).toBe(`缺少探针解释器：${TARGET} 不存在。`);
  });

  it("statSync 抛的不是 ENOENT 时点名 errno，而不是教人去重建 venv", () => {
    const refusal = interpreterRefusal(undefined, errnoOf("EACCES"), "darwin", TARGET);

    expect(refusal).toContain("EACCES");
    expect(refusal).toContain("读不到");
    expect(refusal).not.toContain("不存在");
  });

  it("拿不到 errno 时按「不存在」处理：那时没有更多可说的", () => {
    expect(interpreterRefusal(undefined, "boom", "darwin", TARGET)).toBe(
      `缺少探针解释器：${TARGET} 不存在。`,
    );
    expect(interpreterRefusal(undefined, null, "darwin", TARGET)).toBe(
      `缺少探针解释器：${TARGET} 不存在。`,
    );
  });

  it("同名目录不算解释器（POSIX 上目录常带可执行位）", () => {
    const refusal = interpreterRefusal(statsOf(false), undefined, "darwin", TARGET);

    expect(refusal).toBe(
      `探针解释器不是一个普通文件：${TARGET}（目录与指向目录的符号链接都不算）。`,
    );
  });

  it("是普通文件、路径其实不存在（accessSync 抛 ENOENT）时点名不可执行", () => {
    const refusal = interpreterRefusal(statsOf(true), undefined, "darwin", TARGET);

    expect(refusal).toBe(`探针解释器不可执行：${TARGET} 没有可执行位（这是坏掉的机器本地态）。`);
  });

  it("win32 不判可执行位：那边 X_OK 等同 F_OK", () => {
    expect(interpreterRefusal(statsOf(true), undefined, "win32", TARGET)).toBeUndefined();
  });
});

describe("bridgeRefusal", () => {
  it("statSync 抛 ENOENT 时点名缺的是 sidecar 入口", () => {
    const refusal = bridgeRefusal(undefined, errnoOf("ENOENT"), BRIDGE_TARGET);

    expect(refusal).toBe(`缺少 sidecar 入口：${BRIDGE_TARGET} 不存在。`);
    // 文案必须让人分得清缺的是哪一件：解释器与 bridge.py 的修复命令并不相同。
    expect(refusal).not.toContain("探针解释器");
  });

  it("statSync 抛的不是 ENOENT 时点名 errno", () => {
    const refusal = bridgeRefusal(undefined, errnoOf("ELOOP"), BRIDGE_TARGET);

    expect(refusal).toContain("ELOOP");
    expect(refusal).toContain("读不到");
    expect(refusal).not.toContain("不存在");
  });

  it("目录不算 sidecar 入口", () => {
    expect(bridgeRefusal(statsOf(false), undefined, BRIDGE_TARGET)).toBe(
      `sidecar 入口不是一个普通文件：${BRIDGE_TARGET}（目录与指向目录的符号链接都不算）。`,
    );
  });

  it("普通文件放行：这一份由解释器读，不判可执行位", () => {
    expect(bridgeRefusal(statsOf(true), undefined, BRIDGE_TARGET)).toBeUndefined();
  });
});

describe("browserPathOf", () => {
  it("取最后一个非空行：探针前面若有告警行，不能被拼进路径", () => {
    expect(browserPathOf(`warning: something\n${CHROME}\n\n`)).toBe(CHROME);
  });

  it("整段空白时是空串，不是 undefined", () => {
    expect(browserPathOf("\n  \n")).toBe("");
  });
});

describe("browserProbeRefusal", () => {
  it("退出码非 0 时带出 stderr 尾巴：那才是驱动起不来的真原因", () => {
    const refusal = browserProbeRefusal({
      status: 1,
      stdout: "",
      stderr: "ModuleNotFoundError: No module named 'patchright'\n",
    });

    expect(refusal).toContain("退出码 1");
    expect(refusal).toContain("No module named 'patchright'");
    // 与「跑通了却没给路径」是两种不同的失败，出路也不同。
    expect(refusal).not.toContain("标准输出为空");
  });

  it("退出码 0 但标准输出为空时单独说清（不是把空串当路径去 stat）", () => {
    const refusal = browserProbeRefusal({ status: 0, stdout: "\n", stderr: "" });

    expect(refusal).toContain("标准输出为空");
  });

  it("退出码 0 且有路径时放行", () => {
    expect(browserProbeRefusal({ status: 0, stdout: `${CHROME}\n`, stderr: "" })).toBeUndefined();
  });
});

describe("browserRefusal", () => {
  it("空路径单独点名：patchright 的 executable_path 没内容", () => {
    const refusal = browserRefusal("  ", undefined, undefined, "darwin");

    expect(refusal).toContain("空路径");
  });

  it("报出来的路径不存在时点名它：shim / 软链在、目标缺的这一层假绿要被排掉", () => {
    const refusal = browserRefusal(CHROME, undefined, errnoOf("ENOENT"), "darwin");

    expect(refusal).toBe(`浏览器可执行文件不存在：${CHROME}（patchright 报的就是这个路径）。`);
  });

  it("读不到时点名 errno", () => {
    const refusal = browserRefusal(CHROME, undefined, errnoOf("EACCES"), "darwin");

    expect(refusal).toContain("EACCES");
    expect(refusal).not.toContain("不存在");
  });

  it("指向目录的软链不算可执行文件", () => {
    expect(browserRefusal(CHROME, statsOf(false), undefined, "darwin")).toContain(
      "不是一个普通文件",
    );
  });

  it("普通文件、POSIX 上无执行位时点名不可执行", () => {
    expect(browserRefusal(CHROME, statsOf(true), undefined, "darwin")).toBe(
      `浏览器可执行文件不可执行：${CHROME} 没有可执行位（这是坏掉的机器本地态）。`,
    );
  });

  it("win32 不判可执行位", () => {
    expect(browserRefusal(CHROME, statsOf(true), undefined, "win32")).toBeUndefined();
  });
});
