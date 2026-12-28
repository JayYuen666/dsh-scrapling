// test/readme-parity.test.ts —— 中英文两份 README 的对等门禁。
//
// 为什么值得一条测试：两份文档是手工维护的，改一侧忘另一侧**不会让任何东西变红**——
// 构建照过、单测照过、覆盖率照满，而读者只会读到其中一份，中文读者就此少知道一件事。
// 漂移的形态就那几种：某个部署级旋钮只在一侧出现、某段语义只在一侧解释、乃至一侧把事实写错
// （写错的那份没人看得出来，因为它是唯一有那段话的地方）。
//
// 官方包用逐节的哈希记录（`README.i18n.yaml`）配 `verify-translation-pairing` 把这件事交给
// CI；本包不在那个 monorepo 里，那套脚本用不上，于是把不变式直接写成断言。
//
// 配置说明的唯一落点是**设置卡本身**（`src/settings-fields.ts` 的双语 hint，改了立即生效），
// README 不再复述每一枚旋钮。这条分工各有一道门：卡片那半由本文件的 hint 覆盖判据
// （每枚 volatile 键在字段表里必须有非空双语 hint）加 `test/settings-card.test.ts` 的键集
// 对账兜住；README 这半只钉**部署级**旋钮（卡上没有它们，README 是唯一说明处）与跨语言
// 语义句（策略三档、MCP 装载档位、边界行为）。详情文档（docs/DETAIL*）里引用的每张图
// 也在这里判存在——宿主对缺失邻图是静默空框，发布前必须在这里红。

import { existsSync, readFileSync } from "node:fs";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { CLIENT_EXTERNALS } from "../build-client.mjs";
import { TOOL_SPECS } from "../host.ts";
import { SEARCH_BACKENDS } from "../lib/search-backends.ts";
import { SETTINGS_FIELDS } from "../src/settings-fields.ts";

const pkgDir = path.join(import.meta.dirname, "..");
const EN = "README.md";
const ZH = "README.zh-CN.md";
const DETAIL_EN = "docs/DETAIL.md";
const DETAIL_ZH = "docs/DETAIL.zh.md";
const NOTICES = "THIRD_PARTY_NOTICES.md";
const MANIFEST = "package.json";
const HOST = "host.ts";

/**
 * 读一对文档。
 *
 * @returns 英文与中文正文
 */
async function readPair(): Promise<{ en: string; zh: string }> {
  // 两份文件互不依赖，所以并行读。`Promise.all` 对数组字面量给出的就是定长元组
  // `[string, string]`（实测：去掉 `as const` 也照样过 `tsc`），`noUncheckedIndexedAccess`
  // 不参与——被索引的是元组常量位，不是 `string[]`。读不到就是抛错，不用 `??` 给一份空文档。
  const [en, zh] = await Promise.all([
    readFile(path.join(pkgDir, EN), "utf8"),
    readFile(path.join(pkgDir, ZH), "utf8"),
  ]);
  return { en, zh };
}

/**
 * 从 `Config` 接口里取配置键，标出哪些会投影到设置卡。
 *
 * 接口本身在运行期不存在（schemastery 的 `Config` 是同名的另一个值，键不可枚举），所以这里
 * 读源码。取「声明成 `Volatile<…>`」这一档，是因为它正是用户能在设置卡上改的那批——用户
 * 看得见，就期望文档里找得到。
 *
 * @param source - host.ts 全文
 * @returns 全部配置键，以及其中的设置卡可见键
 */
function configKeys(source: string): { all: readonly string[]; volatile: readonly string[] } {
  const body = /export interface Config \{(?<body>[\s\S]*?)\n\}/u.exec(source)?.groups?.["body"];
  if (body === undefined) {
    throw new Error(`${HOST} 里找不到 Config 接口`);
  }
  const entries = Array.from(
    body.matchAll(/^ {2}(?:readonly\s+)?(?<key>[A-Za-z][A-Za-z0-9]*)\??:\s*(?<decl>.*)$/gmu),
    (found) => [found.groups?.["key"] ?? "", found.groups?.["decl"] ?? ""] as const,
  );
  // 自检：按行数一遍「看着像字段」的行，与解析到的条数比。正则一旦跟不上排版
  // （就地换行的联合类型、更多缩进、新加的修饰符），字段会被静默丢掉 —— volatile 面
  // 失真后，下游每一条卡片断言都跟着错，却一句提示都没有。
  const declared = body
    .split("\n")
    .filter((line) => /^[ \t]+(?:readonly\s+)?[A-Za-z][A-Za-z0-9]*\??:/u.test(line)).length;
  if (declared !== entries.length) {
    throw new Error(
      `${HOST} 的 Config 排版变了：按行数有 ${String(declared)} 个字段，这份解析只认到 ${String(entries.length)} 个`,
    );
  }
  return {
    all: entries.map(([key]) => key),
    volatile: entries.filter(([, decl]) => decl.includes("Volatile<")).map(([key]) => key),
  };
}

/**
 * 判断一枚配置键能否在这份文档里被读者找到。
 *
 * 文档用 `*MaxOutputChars` 这样的通写法覆盖一族旋钮，逐个键逐个字面去匹配会把这条写法的
 * 文档判成「缺五项」。因此字面出现算找到；否则看有没有一条 `*` 前缀的族写法正好以该键收尾
 * ——`fetchMaxOutputChars` 由 `*MaxOutputChars` 覆盖，正是这一条要认的。
 *
 * @param key - 配置键
 * @param text - 文档正文
 * @returns 读者能否定位到这一项
 */
function discoverable(key: string, text: string): boolean {
  if (text.includes(key)) {
    return true;
  }
  const families = Array.from(
    text.matchAll(/`\*(?<suffix>[A-Za-z][A-Za-z0-9]*)`/gu),
    (found) => found.groups?.["suffix"] ?? "",
  );
  return families.some((suffix) => suffix !== "" && key.endsWith(suffix));
}

/** 文档里的二级章节数。译名不同但结构必须一致，所以只数不比对文本。 */
function sectionCount(text: string): number {
  return text.split("\n").filter((line) => line.startsWith("## ")).length;
}

/** 部署表的起点：这句标记之后只该出现部署级键。 */
const DEPLOY_TABLE_START = {
  en: "**Deployment-only knobs**",
  zh: "**部署级旋钮**",
} as const;

/**
 * 切出一份 README 里「部署表」段落的表格行。
 *
 * 只按 `| \`` 开头的行取行，是为了不让标题与说明句混进来。设置卡旋钮表已从 README 移除
 * （配置说明的唯一落点是卡片 hint），部署表因此是正文里唯一按键列表的段落；起点用部署节
 * 自己的标记句定位，而不是从文件头往后数。
 *
 * @param text - 一份 README 正文
 * @param deployStart - 部署表的定位句
 * @returns 表格行（不含表头与分隔行）
 */
function deployTableRows(text: string, deployStart: string): readonly string[] {
  const begin = text.indexOf(deployStart);
  if (begin === -1) {
    throw new Error("README 结构变了：找不到部署表的起始标记");
  }
  const heading = text.indexOf("\n## ", begin);
  return text
    .slice(begin, heading === -1 ? undefined : heading)
    .split("\n")
    .filter((line) => line.startsWith("| `"));
}

/** 取表格行首列里的反引号 token —— 一行常写成 `a` / `b` 多枚键。 */
function rowTokens(rows: readonly string[]): readonly string[] {
  return rows.flatMap((row) => {
    const first = row.split("|")[1] ?? "";
    return Array.from(
      first.matchAll(/`(?<token>[^`]+)`/gu),
      (found) => found.groups?.["token"] ?? "",
    );
  });
}

/**
 * 把 `*MaxOutputChars` 这类族写法展开成实际配置键。
 *
 * @param tokens - 行首列里的 token
 * @param all - `Config` 接口里的全部配置键
 * @returns 展开后的键；未知 token 原样保留，好让断言把它当多出来的项报出来
 */
function expandFamilies(tokens: readonly string[], all: readonly string[]): readonly string[] {
  return tokens.flatMap((token) => {
    if (!token.startsWith("*")) {
      return [token];
    }
    const expanded = all.filter((key) => key.endsWith(token.slice(1)));
    // 一枚没匹配到任何键的族写法（多半是拼错的后缀）原样留着：展开成空表就会被这一族
    // 静默吞掉，断言只剩一句笼统的「与 volatile 面不一致」。
    return expanded.length > 0 ? expanded : [token];
  });
}

/** 「空 baseUrl 时不猜绝对地址」那半句在两份里的写法。 */
const EMPTY_BASE_URL = { en: "empty `baseUrl`", zh: "`baseUrl` 为空" } as const;
/** 「adaptive 重定位只是线索」那半句在两份里的写法。 */
const BEST_EFFORT = { en: "relocation is best-effort", zh: "重定位是尽力而为" } as const;

describe("判据本身：读 Config 排版与族写法", () => {
  it("readonly 与可选位同样算一个字段", () => {
    const source =
      "export interface Config {\n  readonly alpha?: Volatile<string>;\n  beta: number;\n}\n";

    expect(configKeys(source)).toStrictEqual({ all: ["alpha", "beta"], volatile: ["alpha"] });
  });

  it("排版换了缩进时抛错，而不是静默少一个字段", () => {
    // 主判据只认两格缩进；自检按任意缩进数一遍字段。两者对不上就是排版越过了这份解析的
    // 形状 —— 让它在装配期点名，而不是把 volatile 面少一个键这件事交给下游断言去误报。
    const source = "export interface Config {\n    alpha: Volatile<string>;\n}\n";

    expect(() => {
      configKeys(source);
    }).toThrow(/排版变了/u);
  });

  it("族写法命中键时展开，没命中时原样留下", () => {
    const all = ["fetchMaxOutputChars", "searchMaxOutputChars"];

    expect(expandFamilies(["*MaxOutputChars"], all)).toStrictEqual(all);
    // 拼错的后缀展开成空表就会被吞掉，留下一句看不出真正的原因的「不一致」。
    expect(expandFamilies(["*MaxOutputChar"], all)).toStrictEqual(["*MaxOutputChar"]);
    expect(expandFamilies(["timeoutMs"], all)).toStrictEqual(["timeoutMs"]);
  });
});

describe("中英文文档对等", () => {
  it("两份 README 互相链接", async () => {
    const { en, zh } = await readPair();

    expect(en, `英文侧没有指向 ${ZH} 的入口`).toContain(ZH);
    expect(zh, `中文侧没有指向 ${EN} 的入口`).toContain(EN);
  });

  it("每个工具名在两份里都出现", async () => {
    const { en, zh } = await readPair();
    const names = TOOL_SPECS.map((spec) => spec.name);

    expect(names.length, "工具登记表不该是空的").toBeGreaterThan(0);

    for (const name of names) {
      expect(en, `${EN} 没有提到工具 ${name}`).toContain(name);
      expect(zh, `${ZH} 没有提到工具 ${name}`).toContain(name);
    }
  });

  it("部署级旋钮在两份里对称出现", async () => {
    const { en, zh } = await readPair();
    const { all, volatile } = configKeys(await readFile(path.join(pkgDir, HOST), "utf8"));
    // 设置卡旋钮的说明归卡片 hint（下面那条判据），README 只对卡上没有的部署级键负责。
    const deployable = all.filter((key) => !volatile.includes(key));

    expect(deployable.length, "部署级键不该是空的").toBeGreaterThan(0);
    // 判据与族写法同一种做法：`*MaxOutputChars` 这类族写法算「找得到」。用裸 includes 时，
    // 一侧写族写法、另一侧逐字列名就会被判成落后，而落后的方向还是反的。
    // 只在英文侧定位得到的：中文读者按文档找不到这一项。
    expect(
      deployable.filter((key) => discoverable(key, en) && !discoverable(key, zh)),
      `${ZH} 落后于 ${EN}`,
    ).toStrictEqual([]);
    // 只在中文侧定位得到的：反过来，英文读者缺一份。
    expect(
      deployable.filter((key) => discoverable(key, zh) && !discoverable(key, en)),
      `${EN} 落后于 ${ZH}`,
    ).toStrictEqual([]);
  });

  it("设置卡上的每一枚旋钮在卡片字段表里都有非空双语 hint", () => {
    // 配置说明的唯一落点是设置卡本身：卡片语言跟着宿主走，hint 只写一种语言等于让
    // 另一半用户看不懂。键集与 schema 的全等由 test/settings-card.test.ts 对账，
    // 这里只补「每条 hint 都真的写了字」这一半。
    const source = readFileSync(path.join(pkgDir, HOST), "utf8");
    const { volatile } = configKeys(source);

    expect(volatile.length, "设置卡旋钮不该是空的").toBeGreaterThan(0);

    for (const key of volatile) {
      const field = SETTINGS_FIELDS.find((item) => item.key === key);

      expect(field, `${key} 不在设置卡字段表里；卡片是它说明的唯一落点`).toBeDefined();

      if (field === undefined) {
        throw new Error(`${key} 不在设置卡字段表里；卡片是它说明的唯一落点`);
      }
      for (const lang of ["zh", "en"] as const) {
        expect(
          field.hint[lang].trim().length,
          `${key} 的 ${lang} hint 是空的：卡片是这条旋钮说明的唯一落点`,
        ).toBeGreaterThan(0);
      }
    }
  });

  it("抓取策略在 README 与 DETAIL 的两种语言里都写清三档、阈值与无浏览器行为", async () => {
    const { en, zh } = await readPair();
    const [detailEn, detailZh] = await Promise.all([
      readFile(path.join(pkgDir, DETAIL_EN), "utf8"),
      readFile(path.join(pkgDir, DETAIL_ZH), "utf8"),
    ]);
    for (const text of [en, zh, detailEn, detailZh]) {
      expect(text).toContain("`webFetchStrategy`");
      expect(text).toContain("`static`");
      expect(text).toContain("`auto`");
      expect(text).toContain("`browser`");
      expect(text).toContain("200");
    }

    expect(en).toContain("under 200 characters");
    expect(zh).toContain("少于 200 字符");
    expect(detailEn).toContain("under 200 characters");
    expect(detailZh).toContain("少于 200 字符");
    expect(en).toContain("Without a browser");
    expect(zh).toContain("没有浏览器时");
    expect(detailEn).toContain("Without a browser");
    expect(detailZh).toContain("没有浏览器时");
  });

  it("mcp 按需加载在 README 与 DETAIL 的两种语言里写清默认值、loader 与重启语义", async () => {
    const { en, zh } = await readPair();
    const [detailEn, detailZh] = await Promise.all([
      readFile(path.join(pkgDir, DETAIL_EN), "utf8"),
      readFile(path.join(pkgDir, DETAIL_ZH), "utf8"),
    ]);
    for (const text of [en, zh, detailEn, detailZh]) {
      expect(text).toContain("`mcpToolLoading`");
      expect(text).toContain("`eager`");
      expect(text).toContain("`on-demand`");
      expect(text).toContain("`toolLoading`");
      expect(text).toContain("mcp__scrapling__load_tools");
    }

    expect(en).toContain("restart");
    expect(zh).toContain("重启");
    expect(detailEn).toContain("restart");
    expect(detailZh).toContain("重启");
    expect(detailEn).toContain("Deployment values stay off the card");
    expect(detailZh).toContain("部署值留在卡外");
  });

  it("新工具的边界在两份里都写清楚", async () => {
    const { en, zh } = await readPair();

    // 判的是「那一层语义在不在」，不是标识符出现没出现：只 `toContain("baseUrl")` 时，
    // 参数表里随便提一句 `baseUrl` 就能过，而「为空时返回什么」这句解释丢了没人知道。
    expect(en, `${EN} 没写清 baseUrl 为空时的行为`).toContain(EMPTY_BASE_URL.en);
    expect(zh, `${ZH} 没写清 baseUrl 为空时的行为`).toContain(EMPTY_BASE_URL.zh);
    expect(en, `${EN} 没写清 adaptive 重定位只是线索`).toContain(BEST_EFFORT.en);
    expect(zh, `${ZH} 没写清 adaptive 重定位只是线索`).toContain(BEST_EFFORT.zh);
  });

  it("发布范围写明 macOS arm64、Windows x64、安装器与 blocked 项", async () => {
    const { en, zh } = await readPair();
    for (const [label, text] of [
      [EN, en],
      [ZH, zh],
    ] as const) {
      expect(text, `${label} 没写 macOS arm64`).toContain("macOS arm64");
      expect(text, `${label} 没写 Windows x64`).toContain("Windows x64");
      expect(text, `${label} 没写 blocked 项`).toContain("blocked");
      expect(text, `${label} 没写 integrationMode`).toContain("integrationMode");
      expect(text, `${label} 没写 CLI 安装器`).toContain("dsh-scrapling setup");
      expect(text, `${label} 不该声称四平台可用`).not.toMatch(/four platforms|四平台可用/u);
      expect(text, `${label} 不该声称三家 API 全通`).not.toMatch(/three APIs|三家 API 全通/u);
    }
  });

  it("二级章节数一致", async () => {
    const { en, zh } = await readPair();

    expect(sectionCount(zh), `${ZH} 的章节数与 ${EN} 不一致`).toBe(sectionCount(en));
  });
});

describe("部署表与 schema 的部署级面对齐", () => {
  it("部署表只装部署级键，且每枚部署级键在两份里都找得到", async () => {
    const { en, zh } = await readPair();
    const { all, volatile } = configKeys(await readFile(path.join(pkgDir, HOST), "utf8"));
    const nonVolatile = all.filter((key) => !volatile.includes(key));
    for (const [label, text, deployStart] of [
      [EN, en, DEPLOY_TABLE_START.en],
      [ZH, zh, DEPLOY_TABLE_START.zh],
    ] as const) {
      const rows = deployTableRows(text, deployStart);

      expect(rows.length, `${label} 里找不到部署表`).toBeGreaterThan(0);

      const deployKeys = [...new Set(expandFamilies(rowTokens(rows), all))].toSorted();

      // 部署表可以只写一部分（MCP 三枚键在 MCP 章节里讲），但混进设置卡字段就是放错表。
      expect(
        deployKeys.filter((key) => volatile.includes(key)),
        `${label} 的部署表里混进了设置卡字段`,
      ).toStrictEqual([]);
    }

    // 部署级键的完整性不在表上判而在正文上判：integrationMode / mcpPort /
    // officialMcpEnabled 三枚在 MCP 章节里单独文档化，逐表点名会把它们误判成缺。
    expect(
      nonVolatile.filter((key) => !discoverable(key, en)),
      `${EN} 里找不到这些部署级旋钮`,
    ).toStrictEqual([]);
    expect(
      nonVolatile.filter((key) => !discoverable(key, zh)),
      `${ZH} 里找不到这些部署级旋钮`,
    ).toStrictEqual([]);
  });
});

/**
 * 工具数量到计数文案的映射：数量写死在这里，而不是从登记表算出来。
 *
 * 登记表换了数量而这张表没有那一档时，红话直接说出「缺的是文案表的一档」；有那一档但
 * 文档没写，红话点名是哪份文档。两处分开才不用回头猜「哪几处该一起改」。
 */
const COUNT_PHRASES: Record<number, { en: string; zh: string }> = {
  20: { en: "Twenty tools", zh: "二十个工具" },
};

/**
 * 取该数量对应的计数文案；表里没这一档时点名说出缺的是哪一档。
 *
 * @param count - 登记表长度
 * @returns 两份 README 各自该写的计数文案
 */
function phrasesFor(count: number): { en: string; zh: string } {
  const phrases = COUNT_PHRASES[count];
  if (phrases === undefined) {
    throw new Error(`登记表有 ${String(count)} 个工具，计数文案表里没有这一档`);
  }
  return phrases;
}

describe("文档里的工具计数跟着工具表走", () => {
  it("两份 README 与随包补丁注释都写当场实测", async () => {
    const { en, zh } = await readPair();
    const phrases = phrasesFor(TOOL_SPECS.length);

    expect(en, `${EN} 缺少 ${phrases.en}`).toContain(phrases.en);
    expect(zh, `${ZH} 缺少 ${phrases.zh}`).toContain(phrases.zh);

    const patch = await readFile(path.join(pkgDir, "cordis.patch.yml"), "utf8");

    expect(patch, "cordis.patch.yml 的工具计数没跟着登记表走").toContain(
      `# ${String(TOOL_SPECS.length)} 个工具`,
    );
  });
});

describe("第三方声明随包发出", () => {
  it("声明文件被两份 README 引用，并进了 files", async () => {
    const { en, zh } = await readPair();
    // type-escape: package.json 是外部 JSON，本用例只读 files 一项，形状就地声明
    const manifest = JSON.parse(await readFile(path.join(pkgDir, MANIFEST), "utf8")) as unknown as {
      files?: readonly string[];
    };

    // npm 只无条件附带 README* 与 LICENSE*，声明文件不在其列——不写进 files 就会在发布时
    // 悄悄消失，而门禁跑在没发布的仓库上，看不出任何异常。
    expect(en, `${EN} 没有引用 ${NOTICES}`).toContain(NOTICES);
    expect(zh, `${ZH} 没有引用 ${NOTICES}`).toContain(NOTICES);
    expect(manifest.files ?? [], `files 里缺 ${NOTICES}`).toContain(NOTICES);
  });

  it("package.json 的每一条运行期依赖都进声明表的表格行", async () => {
    // type-escape: 同上，只读 dependencies 一项，JSON.parse 的返回值没有静态来源
    const manifest = JSON.parse(await readFile(path.join(pkgDir, MANIFEST), "utf8")) as unknown as {
      dependencies?: Record<string, string>;
    };
    const notices = await readFile(path.join(pkgDir, NOTICES), "utf8");
    // 只认表格行首的那一格：正文里提一次包名不能顶替一行条目，否则漏记的那一格会被
    // 附近的一句解释盖过去。
    const rows = new Set(
      Array.from(
        notices.matchAll(/^\| `(?<name>[^`]+)` \|/gmu),
        (found) => found.groups?.["name"] ?? "",
      ),
    );
    const declared = Object.keys(manifest.dependencies ?? {});

    expect(declared.length, "本包没有解析到任何运行期依赖，这条判据没跑到东西").toBeGreaterThan(0);
    expect(
      declared.filter((name) => !rows.has(name)),
      `${NOTICES} 的运行期依赖表少了这些包`,
    ).toStrictEqual([]);
  });

  it("精确钉版的运行期依赖与声明表版本逐字一致", async () => {
    // type-escape: 同上，只读 dependencies 的版本串，外部 JSON 无静态来源
    const manifest = JSON.parse(await readFile(path.join(pkgDir, MANIFEST), "utf8")) as unknown as {
      dependencies?: Record<string, string>;
    };
    const notices = await readFile(path.join(pkgDir, NOTICES), "utf8");
    const versions = new Map(
      Array.from(
        notices.matchAll(/^\| `(?<name>[^`]+)` \| (?<version>[^|]+?) \|/gmu),
        (found) => [found.groups?.["name"] ?? "", found.groups?.["version"]?.trim() ?? ""] as const,
      ),
    );
    for (const [name, dependencySpec] of Object.entries(manifest.dependencies ?? {}).filter(
      ([, candidate]) => !candidate.startsWith("catalog:"),
    )) {
      expect(versions.get(name), `${NOTICES} 里 ${name} 的版本应与 package.json 一致`).toBe(
        dependencySpec,
      );
    }
  });

  it("宿主 peer 清单与 package.json 的 peerDependencies 完全一致", async () => {
    // type-escape: 同上，只读 peerDependencies 一项，外部 JSON 无静态来源
    const manifest = JSON.parse(await readFile(path.join(pkgDir, MANIFEST), "utf8")) as unknown as {
      peerDependencies?: Record<string, string>;
    };
    const notices = await readFile(path.join(pkgDir, NOTICES), "utf8");
    const heading = "## Peer dependencies supplied by the host";
    const section = notices.split(heading)[1]?.split("\n## ")[0] ?? "";
    const rows = new Map(
      Array.from(
        section.matchAll(/^\| `(?<name>[^`]+)` \| (?<version>[^|]+?) \|/gmu),
        (found) => [found.groups?.["name"] ?? "", found.groups?.["version"]?.trim() ?? ""] as const,
      ),
    );

    expect(
      [...rows.keys()].toSorted(),
      `${NOTICES} 的 peer 清单与 package.json 不一致`,
    ).toStrictEqual(Object.keys(manifest.peerDependencies ?? {}).toSorted());

    for (const [name, range] of Object.entries(manifest.peerDependencies ?? {})) {
      expect(rows.get(name), `${NOTICES} 里 ${name} 的范围应与 package.json 一致`).toBe(range);
    }
  });

  it("客户端外置清单与 build-client.mjs 的 CLIENT_EXTERNALS 完全一致", async () => {
    const notices = await readFile(path.join(pkgDir, NOTICES), "utf8");
    const heading = "## Client externals";
    const section = notices.split(heading)[1]?.split("\n## ")[0] ?? "";
    const declared = Array.from(
      section.matchAll(/^\| `(?<name>[^`]+)` \|/gmu),
      (found) => found.groups?.["name"] ?? "",
    ).toSorted();

    expect(declared, `${NOTICES} 的 client externals 与构建清单不一致`).toStrictEqual(
      [...CLIENT_EXTERNALS].toSorted(),
    );
  });
});

/**
 * 每个搜索后端在隐私表里的写法。
 *
 * 键与 `searchBackend` 的取值同源，值取自 README 的措辞：表里写的是产品名而不是 id，
 * 这张对照表按「新增后端要同时登记」的意图独立写死，不由 README 正文派生。
 */
const PRIVACY_NAMES: Readonly<Record<string, string>> = {
  tavily: "Tavily",
  bing: "Bing",
  brave: "Brave",
  serper: "Serper",
  duckduckgo: "DuckDuckGo",
  searxng: "SearXNG",
  deepseek: "DeepSeek",
};

/** 两份 README 隐私表里「网络」那一行的行首标记。 */
const NETWORK_ROW = { en: "| Network |", zh: "| 网络 |" } as const;

describe("隐私表逐条点名搜索后端", () => {
  it("searchBackend 的每个非 auto 取值都出现在两份 README 的网络行里", async () => {
    const { en, zh } = await readPair();
    // 名单从唯一来源取，不再从 host.ts 里正则解析一遍字面量：`host.ts` 的 schema 现在也
    // 直接读这份数组（`Schema.union(SEARCH_BACKENDS)`），所以「数组加了一项、忘改 schema」
    // 这条分叉在结构上已经不存在，判据也没必要再维护第二套解析。
    const backends = SEARCH_BACKENDS.filter((id) => id !== "auto");

    expect(backends.length, "searchBackend 的取值一条也没有，这条判据没跑到东西").toBeGreaterThan(
      0,
    );
    expect(
      Object.keys(PRIVACY_NAMES).toSorted(),
      "隐私表登记的名字与 SEARCH_BACKENDS 不是同一组：新增后端要同时登记",
    ).toStrictEqual(backends.toSorted());

    const named = backends.map((id) => {
      const name = PRIVACY_NAMES[id];
      if (name === undefined) {
        throw new Error(`新增搜索后端 ${id} 没在 PRIVACY_NAMES 登记隐私表写法`);
      }
      return [id, name] as const;
    });
    for (const [label, text, marker] of [
      [EN, en, NETWORK_ROW.en],
      [ZH, zh, NETWORK_ROW.zh],
    ] as const) {
      const row = text.split("\n").find((line) => line.startsWith(marker));
      if (row === undefined) {
        throw new Error(`${label} 里找不到隐私表的网络行（行首 ${marker}）`);
      }

      expect(
        named.filter(([, name]) => !row.includes(name)).map(([id]) => id),
        `${label} 的网络行没点名这些搜索后端`,
      ).toStrictEqual([]);
    }
  });
});

/**
 * 从 Markdown 正文里取图片引用目标（`![…](…)` 的第二段，去掉标题尾巴）。
 *
 * @param text - 一份文档正文
 * @returns 引用目标，按出现顺序
 */
function imageTargets(text: string): readonly string[] {
  return Array.from(
    text.matchAll(/!\[[^\]]*\]\((?<target>[^)\s]+)(?:\s+"[^"]*")?\)/gu),
    (found) => found.groups?.["target"] ?? "",
  );
}

describe("详情文档引用的图片随包发布", () => {
  it("详情文档：两种语言引用的每张图都存在、是宿主支持的格式、且不逃出 docs/", async () => {
    // 宿主对详情文档旁的图片按相对路径取件（plugin-detail 的 detailImage：相对文档目录
    // 解析、拒绝 `..` 与绝对路径、按扩展名给 mediaType），缺图是静默空框——所以发布前
    // 必须在这里红，而不是等插件页空白。
    const docsDir = path.join(pkgDir, "docs");
    await Promise.all(
      [DETAIL_EN, DETAIL_ZH].map(async (file) => {
        const text = await readFile(path.join(pkgDir, file), "utf8");
        const targets = imageTargets(text);

        expect(targets.length, `${file} 一张图都没引用，这条判据没跑到东西`).toBeGreaterThan(0);

        for (const target of targets) {
          expect(
            /^[/\\]|^[A-Za-z][A-Za-z\d+.-]*:/u.test(target),
            `${file} 的图片引用必须是相对路径：${target}`,
          ).toBe(false);
          expect(
            /\.(?:png|jpe?g|gif|webp|avif|svg)$/u.test(target),
            `${file} 引用了宿主不支持的图片类型：${target}`,
          ).toBe(true);

          const resolved = path.join(docsDir, decodeURIComponent(target.split("?")[0] ?? target));

          expect(existsSync(resolved), `${file} 引用的图不存在：${target}`).toBe(true);
        }
      }),
    );
  });
});
