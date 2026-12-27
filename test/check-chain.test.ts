/**
 * check 链的形状锁。
 *
 * 为什么要有这条测试：`check:pre` 与 `check:post` 的**位置**本身就是判据——pre 段的门只读源码，
 * 摆到 build 之后等于让一棵有类型错误的树先被打成产物；post 段的 coverage 门读的是 test 刚写出
 * 的 `coverage/coverage-summary.json`，摆到 test 之前只会读到上一次的残留，或者什么都没有。
 * 删掉一段、挪错一格、把某条腿换成别的脚本，都不会让任何别的测试变红，所以这里逐段写死期望值。
 * 期望值刻意不从 package.json 现量派生：从实现推出来的期望会跟着实现一起错。
 *
 * 顺带锁三件事：
 * 1. `check:pre` / `check:post` 必须真的调用 `scripts/gates.mjs` 并带 `--pre` / `--post`；
 * 2. 三个单跑入口（`check:gates` / `check:close` / `check:report`）不在链上，但人工要用，不能悄悄消失；
 * 3. `npm run --loglevel=warn` 的旗标不能省——不带它 pnpm 会在运行前自动重装依赖，把工作区的链接态
 *    打回 registry 态（实测：shared 的 `./tool/gates` 子路径当场解析不到）；
 * 4. CI 跑的是 `check:ci`，它等于 `check` 去掉末尾的 `check:post`（那一段要真起宿主，多仓多平台的安装成本高）。
 *    这两条链的差异同样写死，免得「CI 绿」被读成「连装配与覆盖率也验过了」。
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, it } from "vitest";

const PKG_DIR = path.resolve(import.meta.dirname, "..");
const MANIFEST = "package.json";
const RUN_PREFIX = "npm run --loglevel=warn ";
const PRE = "check:pre";
const POST = "check:post";
const TEST = "test";

// check 链的期望分段，逐段写死：改链就要改这里，改这里就得说清为什么。
const EXPECTED_CHECK: readonly string[] = [
  "check:pre",
  "build:client",
  "build",
  "test",
  "gate:eol",
  "check:py",
  "check:post",
];

function scriptOf(name: string): string {
  const raw = readFileSync(path.join(PKG_DIR, MANIFEST), "utf8");
  const parsed = JSON.parse(raw) as {
    readonly scripts?: Readonly<Record<string, string | undefined>>;
  };
  const value = parsed.scripts?.[name];
  if (value === undefined) {
    throw new Error(`${MANIFEST} 里没有 ${name} 脚本：check 链要么少了一段，要么被改名了`);
  }
  return value;
}

function segments(script: string): string[] {
  return script
    .split("&&")
    .map((part) => part.trim())
    .filter((part) => part.length > 0);
}

// 把一段 `npm run --loglevel=warn <名>` 折回脚本身份，裸命令原样返回。
function legName(segment: string): string {
  return segment.startsWith(RUN_PREFIX) ? segment.slice(RUN_PREFIX.length) : segment;
}

describe("check 链的形状", () => {
  it("check 的分段与顺序与设计一致", () => {
    assert.deepEqual(
      segments(scriptOf("check")).map((segment) => legName(segment)),
      [...EXPECTED_CHECK],
    );
  });

  it("check:pre 与 check:post 落到门禁的两段，且顺序是 pre → … → post", () => {
    assert.equal(scriptOf(PRE), "node scripts/gates.mjs run --pre");
    assert.equal(scriptOf(POST), "node scripts/gates.mjs run --post");
    const chain = segments(scriptOf("check")).map((segment) => legName(segment));
    assert.equal(chain.indexOf(PRE), 0, "check:pre 必须是第一段：坏树不该先被打成产物");
    assert.ok(
      chain.indexOf(POST) > chain.indexOf(TEST),
      "check:post 必须排在 test 之后：覆盖率摘要由 test 写出",
    );
  });

  // CI 与本地跑的不是同一条链，这一差异必须有地方钉住：CI 不承担真实宿主的装配取证，
  // 所以不跑 check:post（assembly-smoke 要一次真实启动的记录，coverage 要 test 写出的摘要）。
  // 若哪天有人把 post 塞回 CI 侧，或者让 check:ci 少跑 test，这里会先红。
  it("check:ci 是 check 去掉最后一段 check:post", () => {
    assert.equal(EXPECTED_CHECK.at(-1), POST, "check 的最后一段必须是 check:post");
    assert.deepEqual(
      segments(scriptOf("check:ci")).map((segment) => legName(segment)),
      EXPECTED_CHECK.filter((leg) => leg !== POST),
      "check:ci 与 check 的差别只许是少了 check:post 这一段",
    );
  });

  it("三个单跑入口还在，且都指向同一份门禁脚本", () => {
    assert.equal(scriptOf("check:gates"), "node scripts/gates.mjs run --all");
    assert.equal(scriptOf("check:close"), "node scripts/gates.mjs run --close");
    assert.equal(scriptOf("check:report"), "node scripts/gates.mjs run --report");
  });
});
