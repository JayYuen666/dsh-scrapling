// 门禁脚本 —— 符号链接调用仍要执行、import 时安静、纯函数按形状判红。
//
// 这些脚本都是 npm 脚本入口（py:which / face:py / deps:py / coverage:floor / gate:eol）。它们
// 共同的失败形态是「静默退 0」：主模块判据写成 process.argv[1] 与 import.meta.filename 字符串
// 比较时，经符号链接调用会让 main 根本不跑，Node 照样 exit 0，门禁以为自己量过了。

import { mkdirSync, writeFileSync } from "node:fs";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { afterAll, describe, expect, it } from "vitest";

import oxfmtConfig from "../oxfmt.config.ts";
import {
  cleanupCreated,
  COVERAGE_FLOOR,
  EOL_GATE,
  FACE_PY,
  MODULES,
  REPO,
  runNode,
  tempDir,
} from "./gate-scripts-harness.ts";
import type { RunResult } from "./gate-scripts-harness.ts";

// 临时目录、子进程启动器与脚本清单住在 `gate-scripts-harness.ts`：那条依赖 POSIX 符号链接语义
// 的用例落在 `test/platform/posix/gate-scripts-symlink.test.ts`，两边必须对「脚本怎么被调用」
// 持同一套说法。

const PY_DIR = path.join(REPO, "py");
const NEWLINE = String.fromCodePoint(10);

/**
 * 在子进程里 import 目标模块再跑一段语句。
 *
 * 走子进程而不是从 .ts 直接 import：这些脚本是 .mjs，而本仓 tsconfig 没开 allowJs，
 * 直接 import 会 TS7016。子进程还顺带证了「被 import 时不跑 main」。
 *
 * @param file - 仓根下的模块文件名
 * @param body - 以 mod 为模块命名空间的一段语句
 * @returns 子进程回执
 */
async function evalModule(file: string, body: string): Promise<RunResult> {
  const url = pathToFileURL(path.join(REPO, file)).href;
  const code = ["const mod = await import(", JSON.stringify(url), ");", NEWLINE, body].join("");
  return runNode(["--input-type=module", "-e", code], tempDir());
}

function jsonBody(expression: string): string {
  return ["console.log(JSON.stringify(", expression, "));"].join("");
}

function outputOf(result: RunResult): string {
  return result.stdout + result.stderr;
}

describe("门禁脚本", () => {
  afterAll(() => {
    cleanupCreated();
  });

  it("import 时不跑 main", async () => {
    const results = await Promise.all(MODULES.map((file) => evalModule(file, "")));
    for (const result of results) {
      expect(result.status).toBe(0);
      expect(outputOf(result)).toBe("");
    }
  });

  it("coverage-floor 只认字面 py/*.py 条目", async () => {
    const body = [
      'const ok = mod.shippedFiles({ files: ["py/adapters.py", "README.md"] });',
      'const notArray = mod.shippedFiles({ files: "py/adapters.py" });',
      'const glob = mod.shippedFiles({ files: ["py/*.py"] });',
      "const noFloor = mod.floorFromScripts({ scripts: {} });",
      'const floor = mod.floorFromScripts({ scripts: { "coverage:floor": "x --fail-under=100 && node coverage-floor.mjs" } });',
      "const totalOk = mod.totalFailureOf({ totals: { percent_covered: 100 } });",
      "const totalBad = mod.totalFailureOf({ totals: { percent_covered: 99.99 } });",
      "const totalMissing = mod.totalFailureOf({ totals: {} });",
      'const perFileOk = mod.failuresOf(["py/a.py"], new Map([["py/a.py", { summary: { percent_covered: 100 } }]]));',
      'const perFileBad = mod.failuresOf(["py/a.py"], new Map([["py/a.py", { summary: { percent_covered: 99.99 } }]]));',
      jsonBody(
        "{ ok, notArray, glob, noFloor, floor, totalOk, totalBad, totalMissing, perFileOk, perFileBad }",
      ),
    ].join(NEWLINE);
    const result = await evalModule(COVERAGE_FLOOR, body);
    const payload = JSON.parse(result.stdout.trim()) as Record<string, unknown>;

    expect(payload["ok"]).toStrictEqual(["py/adapters.py"]);
    expect(payload["notArray"]).toBeNull();
    expect(payload["glob"]).toBeNull();
    expect(payload["noFloor"]).toBeNull();
    expect(payload["floor"]).toBe(100);
    expect(payload["totalOk"]).toBeNull();
    expect(payload["totalBad"]).toContain("99.99% < 100%");
    expect(payload["totalMissing"]).toContain("?% < 100%");
    expect(payload["perFileOk"]).toStrictEqual([]);
    expect(payload["perFileBad"]).toStrictEqual(["py/a.py: 99.99% < 100%"]);
    expect(result.stderr).toContain("不是数组");
    expect(result.stderr).toContain("不是字面文件名");
  });

  it("coverage-floor 能点出磁盘上有、files 里没登记的 py 源文件", async () => {
    const result = await evalModule(COVERAGE_FLOOR, jsonBody("mod.missingFromFiles([])"));
    const missing = JSON.parse(result.stdout.trim()) as string[];

    expect(missing).toContain("py/bridge.py");
    expect(missing.length).toBeGreaterThan(0);
  });

  it("face-py 的存在性判据不把目录与文件搞混", async () => {
    const empty = tempDir();
    const body = [
      "console.log(JSON.stringify({",
      ["dirOk: mod.isDirectory(", JSON.stringify(PY_DIR), "),"].join(""),
      ["fileNo: mod.isDirectory(", JSON.stringify(path.join(PY_DIR, "bridge.py")), "),"].join(""),
      ["missing: mod.isDirectory(", JSON.stringify(path.join(empty, "nope")), "),"].join(""),
      "}));",
    ].join(NEWLINE);
    const result = await evalModule(FACE_PY, body);
    const payload = JSON.parse(result.stdout.trim()) as Record<string, unknown>;

    expect(payload["dirOk"]).toBe(true);
    expect(payload["fileNo"]).toBe(false);
    expect(payload["missing"]).toBe(false);
  });

  it("face-py 递归数夹具目录里的 *.py", async () => {
    const dir = tempDir();
    mkdirSync(path.join(dir, "tests"), { recursive: true });
    writeFileSync(path.join(dir, "a.py"), "");
    writeFileSync(path.join(dir, "b.txt"), "");
    writeFileSync(path.join(dir, "tests", "c.py"), "");
    const expression = ["mod.countPy(", JSON.stringify(dir), ")"].join("");
    const result = await evalModule(FACE_PY, jsonBody(expression));

    expect(JSON.parse(result.stdout.trim())).toBe(2);
  });
});

describe("eol-gate 的判据", () => {
  // 这一组只喂合成回执，不读仓库：仓库那份的实跑由 `pnpm run gate:eol`（在 check 链里）承担。
  // 判据不能拿 `.gitattributes` 解析出来的值当期望，所以这里的期望表是自己抄的字面表。

  const EOL_ROWS = [
    "i/lf    w/lf    attr/text=auto eol=lf\thost.ts",
    "i/crlf    w/crlf    attr/text=auto eol=lf\tlib/runtime.ts",
    "i/mixed    w/lf    attr/-text\tpy/bridge.py",
    "i/none    w/none    attr/-text\ticon.svg",
    "读不出制表符的一行",
  ];

  it("check-attr 回执按行读成路径到行尾的表，读不出的行不算数", async () => {
    const receipt = [
      "host.ts: eol: lf",
      "probe.bat: eol: crlf",
      "probe.ps1: eol: unspecified",
      "",
      "坏行",
    ].join("\n");
    const result = await evalModule(
      EOL_GATE,
      jsonBody(["mod.parseCheckAttr(", JSON.stringify(receipt), ")"].join("")),
    );

    expect(JSON.parse(result.stdout.trim())).toStrictEqual({
      "host.ts": "lf",
      "probe.bat": "crlf",
      "probe.ps1": "unspecified",
    });
  });

  it("索引面只点源码类里非 LF 的那两行，二进制与 i/lf 不算", async () => {
    const result = await evalModule(
      EOL_GATE,
      jsonBody(["mod.indexOffenders(", JSON.stringify(EOL_ROWS), ")"].join("")),
    );

    expect(JSON.parse(result.stdout.trim())).toStrictEqual([
      "i/crlf lib/runtime.ts",
      "i/mixed py/bridge.py",
    ]);
  });

  it("字节判那一支只点带 CRLF 的源码，非源码后缀与纯 LF 不算", async () => {
    const entries = [
      { file: "src/a.ts", text: "x\r\n" },
      { file: "py/b.py", text: "y\r\n" },
      { file: "src/c.ts", text: "z\n" },
      { file: "assets/d.png", text: "w\r\n" },
    ];
    const result = await evalModule(
      EOL_GATE,
      jsonBody(["mod.crlfSources(", JSON.stringify(entries), ")"].join("")),
    );

    expect(JSON.parse(result.stdout.trim())).toStrictEqual(["src/a.ts", "py/b.py"]);
  });

  it("规则字面表缺哪条就点名哪条", async () => {
    const mainRule = "* text=auto eol=lf";
    const intact = ["# 注释", mainRule, "*.bat text eol=crlf", "*.cmd text eol=crlf", ""].join(
      "\n",
    );
    const flipped = intact.replace(mainRule, "* text=auto eol=crlf");
    const intactResult = await evalModule(
      EOL_GATE,
      jsonBody(["mod.missingRules(", JSON.stringify(intact), ")"].join("")),
    );
    const flippedResult = await evalModule(
      EOL_GATE,
      jsonBody(["mod.missingRules(", JSON.stringify(flipped), ")"].join("")),
    );

    expect(JSON.parse(intactResult.stdout.trim())).toStrictEqual([]);
    expect(JSON.parse(flippedResult.stdout.trim())).toStrictEqual([mainRule]);
  });
});

describe("格式化工具的配置表", () => {
  it("oxfmt.config.ts 的每个键都还在 oxfmt 自己的 schema 里", async () => {
    // oxfmt 对认不出的键是静默忽略，而 `satisfies OxfmtConfig` 也拦不住改名（那个类型允许额外
    // 属性：实测把 endOfLine 写成 endofLine 照常过 tsc）。所以键名要拿第三方发布的那份 schema
    // 比一遍——改名与拼错红在这一句，而不是等 `fmt:check` 报一堆看不懂的意外差异。
    const schemaPath = path.join(REPO, "node_modules", "oxfmt", "configuration_schema.json");
    const schema = JSON.parse(await readFile(schemaPath, "utf8")) as {
      properties?: Record<string, unknown>;
    };
    const known = Object.keys(schema.properties ?? {});

    // 空集的 schema 会让「键都在里面」变成真空通过，先要求它确实读到过一张表。
    expect(known.length).toBeGreaterThan(0);

    const config = oxfmtConfig;

    expect(Object.keys(config).toSorted()).toStrictEqual(["endOfLine", "ignorePatterns"]);

    for (const key of Object.keys(config)) {
      expect(known).toContain(key);
    }

    // 两条不变量的内容：键名对而值漂了，也要在这里红，而不是只红在格式检查上。
    expect(config.endOfLine).toBe("lf");
    expect(config.ignorePatterns).toContain("bin/**");
  });
});
