// test/artifact-freshness.test.ts —— 三张产物**不入库**；磁盘上若存在，必须等于当前源码的内存构建。
//
// host.js / client.js / bin/dsh-scrapling.mjs 都由构建链生成（`build:client` 出 client.js，
// `build` 出 host.js 与 bin；`prepack` 跑的就是这两条），且都在 .gitignore 里。判据因此是条件式的：
// 文件不存在是干净检出的正常态（构建链会先把它建出来），存在就必须是这一次源码的构建结果 ——
// 「改了源码忘了重建、然后本地验证跑的是上一版字节」是这条门唯一要拦的形态。
//
// 比整份文本而不是长度：region 路径折叠回退时字节会变，长度未必变。
import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { runInNewContext } from "node:vm";
import { describe, expect, it } from "vitest";
import { buildClient, CLIENT_EXTERNALS } from "../build-client.mjs";
import { buildCli } from "../build-cli.mjs";
import { buildHost } from "../build-host.mjs";

const root = path.resolve(import.meta.dirname, "..");

/**
 * 两边一致时交回 null，不一致时交回一句点名的诊断。
 *
 * 判据本身是整份文本相等；诊断里带第一处不同的行号，是为了失败信息可读 —— 直接比两份
 * 十几万字符的字符串会灌一屏 diff。
 *
 * @param generated - 内存构建的全文
 * @param committed - 磁盘上那一份的全文
 * @param file - 产物路径（只进诊断文本）
 * @returns 诊断字符串，或 null
 */
function artifactDrift(generated: string, committed: string, file: string): string | null {
  if (generated === committed) {
    return null;
  }
  const generatedLines = generated.split("\n");
  const differing = committed
    .split("\n")
    .findIndex((text, index) => text !== generatedLines[index]);
  return `${file} 从第 ${String(differing + 1)} 行起与当前源码的构建结果不同：跑 \`npm run build\` 重建后再验`;
}

const ARTIFACTS: readonly { file: string; build: () => Promise<string> }[] = [
  { file: "host.js", build: buildHost },
  { file: "client.js", build: buildClient },
  { file: path.join("bin", "dsh-scrapling.mjs"), build: buildCli },
];

describe.each(ARTIFACTS)("$file 与当前源码同步", ({ file, build }) => {
  const target = path.join(root, file);
  // 不入库的产物在干净检出里本来就不存在。用 skipIf 显式落成 skipped，而不是让一条空断言
  // 通过：「没验」与「验过且干净」必须是两种不同的读数。

  it.skipIf(!existsSync(target))("存在时与内存构建逐字节一致", async () => {
    const generated = await build();

    expect(artifactDrift(generated, readFileSync(target, "utf8"), file)).toBeNull();
  });
});

interface LoadedModule {
  readonly id: string;
  readonly factory: (require: (spec: string) => unknown) => Record<string, unknown>;
  readonly meta?: () => {
    readonly stylesheets?: Readonly<Record<string, { readonly text: () => string }>>;
  };
}

/** Proxy 的目标必须可调用才容得下 apply 陷阱；这条函数本身永远不会被跑到。 */
function stubTarget(): void {
  throw new TypeError("client 替身的目标函数不该被直接调用");
}

/**
 * 宿主在客户端侧提供的模块替身：属性访问与调用都回到替身本身。
 *
 * 每次递归都新建一份，避免「proxy 在自己的初始化式里引用自己」这种 TS 推不出类型的写法。
 * 本用例只看 外壳 能不能跑出一份带 apply/inject 的 exports，不看卡片行为——卡片的渲染在
 * happy-dom 那一层（见 vitest.config.ts 里 coverageInclude 的注释）。
 */
function stubModule(): () => void {
  return new Proxy(stubTarget, {
    get: (object: typeof stubTarget, key: string | symbol): unknown =>
      typeof key === "symbol" || key in object ? Reflect.get(object, key) : stubModule(),
    apply: () => stubModule(),
  });
}

/**
 * 在只给了 window 的新上下文里跑一次产物文本，取 外壳 注册进来的那一个模块。
 *
 * 被测对象本身就是「交给宿主 ModuleLoader 求值的一段脚本」（build-client.mjs 文件头写了这条
 * 契约），除了求值没有别的读法；上下文里除了 fakeWindow 没有任何全局，也不给它 require 的
 * 能力。文本来自本进程的 buildClient()，不是外部输入。
 *
 * @param code - client 产物全文
 * @returns 外壳 注册的那一个模块
 */
function loadClientModule(code: string): LoadedModule {
  const loaded: LoadedModule[] = [];
  const fakeWindow = { __ModuleLoader__: { load: (mod: LoadedModule) => loaded.push(mod) } };
  runInNewContext(code, { window: fakeWindow });
  const [first, ...extra] = loaded;
  if (first === undefined || extra.length > 0) {
    throw new Error(`外壳 应当只 load 一个模块，实际 ${String(loaded.length)} 个`);
  }
  return first;
}

describe("client.js 的 ModuleLoader 外壳", () => {
  it("外壳 只 load 一个模块，id 与 package.json 的 name 逐字相同", async () => {
    const code = await buildClient();
    const { name } = JSON.parse(readFileSync(path.join(root, "package.json"), "utf8")) as {
      name: string;
    };

    expect(loadClientModule(code).id).toBe(name);
  });

  it("结果行样式通过 meta.stylesheets 注册，入口不再手动插入 style", async () => {
    const registration = loadClientModule(await buildClient());
    const sheets = registration.meta?.().stylesheets;

    expect(Object.keys(sheets ?? {})).toStrictEqual(["client.css"]);
    expect(sheets?.["client.css"]?.text()).toContain(".dsh-scrapling-page");

    const entry = readFileSync(path.join(root, "src", "client-entry.ts"), "utf8");

    expect(entry).not.toMatch(/createElement\(["']style["']\)/u);
    expect(entry).not.toContain("installStyle");
  });

  it("factory 体的第一条语句是严格模式指令（被包进 外壳 后放回原位）", async () => {
    const code = await buildClient();

    expect(code).toMatch(/factory: \(require\) => \{\n\s*['"]use strict['"];/u);
  });

  it("产物运行期只解析平台模块与 shared 供应行（其余依赖一律内联）", async () => {
    const code = await buildClient();
    const specs = Array.from(
      code.matchAll(/require\((?<quote>["'`])(?<spec>.*?)\k<quote>\)/gu),
      (match) => match.groups?.["spec"] ?? "",
    );

    // shared 的客户端行由 patch 的固定 id 供应行提供（唯一外置的 shared 子路径）；
    // 0.3.0 前读取器从 shared/lib/typert-client 取用时该子路径会被内联（宿主模块表只
    // 物化供应行声明的 /client，外置它会让 require 落空、整卡不激活）；旧子路径删除后
    // 读取器统一走 /client，其余依赖仍内联。
    expect([...new Set(specs)].toSorted()).toStrictEqual([
      "@jayyuen66/dsh-plugin-shared/client",
      "react",
      "zod",
    ]);
  });

  it("外部化清单按包名段覆盖整个 react 家族，且 shared 只写精确的 /client", async () => {
    // 字符串项按包名段匹配：只写 "react" 时 react/jsx-runtime 会被内联，宿主与产物各持一份
    // React 实例（hook 报 Invalid hook call）而构建照样成功退出。清单本身不可能被产物反证
    // ——产物此刻只 require react 与 zod —— 所以这条断言直接钉清单。
    expect(CLIENT_EXTERNALS).toContain("react/jsx-runtime");
    expect(CLIENT_EXTERNALS).toContain("react-dom/client");
    expect(CLIENT_EXTERNALS).toContain("zod");
    // shared 刻意**不**写成裸包名：包名段匹配会把 /tool 一起放成运行时 require，而宿主只
    // 物化 /client。带子路径的登记项在 shared 的 clientExternalPatterns 里是精确匹配。
    expect(CLIENT_EXTERNALS).not.toContain("@jayyuen66/dsh-plugin-shared");
    expect(CLIENT_EXTERNALS).toContain("@jayyuen66/dsh-plugin-shared/client");
  });

  it("用假 require 执行 factory 后，exports 上是可运行的 apply 与宿主装配清单 inject", async () => {
    const code = await buildClient();
    const exports = loadClientModule(code).factory(() => stubModule());

    // 导出名清单按 src/client-entry.ts 当场实测独立写死：产物少导出一位，宿主按名字取就拿到 undefined。
    expect(Object.keys(exports).toSorted()).toStrictEqual([
      "ROW_TOOLS",
      "apply",
      "buildRow",
      "inject",
      "readArgs",
      "resultMetaOf",
      "toolRowTone",
    ]);
    expect(exports["apply"]).toBeTypeOf("function");

    // inject 是宿主用来装配注入的清单（src/client-entry.ts 里的字面量），不是函数。
    // 先按可迭代对象取出来再比：factory 在 node:vm 的新上下文里跑，产出的数组不是本上下文的
    // Array 实例，直接 toStrictEqual 会因为「不是同一个类」判不等，而值本身逐位相同。
    const inject = exports["inject"] as Iterable<unknown>;

    expect([...inject]).toStrictEqual(["slots", "configForms", "locale"]);
  });
});
