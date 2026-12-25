import { definePluginConfig } from "@jayyuen66/dsh-plugin-shared/config/oxlint";
import type {
  OffJustification,
  PluginLintOptions,
} from "@jayyuen66/dsh-plugin-shared/config/oxlint";

/**
 * 包级 off 已清零：
 * - `typescript/dot-notation` 用 `allowIndexSignaturePropertyAccess` 打开
 *   （索引签名上的方括号访问是 TS4111 的要求）；
 * - `node/no-top-level-await`、两条 `promise/prefer-await-to-*`、`promise/prefer-catch`、
 *   `unicorn/prefer-spread` 改为命中处的行内 `oxlint-disable-next-line`，规则在其余位置仍生效。
 *
 * 保留空表，让 `test/lint-deviations.test.ts` 继续有稳定的导入面。
 */
export const OFF_REASONS = {} satisfies Record<string, OffJustification>;

/**
 * node/no-sync 的例外，按文件登记（基线的只读组统一放行：existsSync / readFileSync /
 * readdirSync / readSync / realpathSync / statSync —— 组的内容以 shared 的
 * `READONLY_SYNC_ALLOWLIST` 为准，这里不重抄，也不重复登记）。
 *
 * 收窄到文件级是有意的：早先那一张包级扁平名单把 writeFileSync / rmSync 登记进去之后，
 * lib/ 与 host.ts 里的同步写一并免疫，这条规则在本仓就再也拦不住新增的同步调用。
 *
 * 名单里**只列本仓真在用的**：登记一枚不存在的 api 看起来无害，代价是它把「这枚同步调用
 * 出现在哪」这个信息抹掉了 —— 后来真用上时没人会因为多了一行而注意到，而这条 scope 的
 * 作用恰恰是让每一枚都有个可核对的理由。
 *
 * 构建脚本已无同步 IO：原子写（暂存文件 + rename）与造目录统一下沉到 shared 的
 * `writeArtifact`（async），补可执行位走 `node:fs/promises` 的 `chmod`。所以本仓不再为
 * `build-*.mjs` 开同步 IO 例外——开了就等于让这条规则在构建脚本上永久失效。
 * - `test/**`：夹具造现场要写到磁盘；同步写在这里没有并发问题，但也不许外溢到 lib/ 与 host.ts。
 * - `lib/runtime.ts`：用 accessSync 判「venv 解释器还能不能跑」——插件装载期的一次性探测，
 *   不在热路径上，而基线的只读组不含这一枚。
 * - 包根三个门禁脚本：py-launcher.mjs 用 accessSync 探解释器可执行位；deps-check.mjs 用
 *   spawnSync 跑解释器探测；eol-gate.mjs 用 execFileSync 调 git check-attr/ls-files。
 */
export const SYNC_IO_SCOPES = [
  { files: ["py-launcher.mjs"], apis: ["accessSync"] },
  { files: ["deps-check.mjs"], apis: ["spawnSync"] },
  { files: ["eol-gate.mjs"], apis: ["execFileSync"] },
  {
    files: ["test/**"],
    // globSync 是给「override 点名的文件还在不在」那条自检用的存在性扫描：它要递归读目录，
    // 而基线的只读组不含这一枚。utimesSync 只出现在「构造一个 mtime 很旧的临时件」这条用例里 ——
    // 判 `writeArtifact` 回收残留的年龄阈值必须能把 mtime 摆到过去，否则那条判据测不出来。
    // writeSync 只出现在 `test/global-setup.ts` 的 refuse()：那里必须在 throw 之前**同步**把原因
    // 写到 fd 2，`process.stderr.write` 在 POSIX 上接管道时是异步的，紧接着的 throw 会把排队的
    // 那块 buffer 一起带走 —— 恰好在最需要那句话的 CI 场景里丢掉它。
    apis: [
      "writeFileSync",
      "mkdirSync",
      "mkdtempSync",
      "rmSync",
      "chmodSync",
      "accessSync",
      "globSync",
      "utimesSync",
      "writeSync",
    ],
  },
  { files: ["lib/runtime.ts"], apis: ["accessSync"] },
] satisfies NonNullable<PluginLintOptions["syncIoScopes"]>;

/**
 * 本仓自己追加的 override 块。
 *
 * shared 的 SCRIPTS_OVERRIDES 只按 `scripts/**`、`*.mjs`、`*.mts` 收窄文体；类型信息类规则
 * 只在 UNTYPED_SCRIPT_OVERRIDES 的 `.mjs` 上关。本仓的构建脚本在包根、是 `.mjs`，两个 scope 都命中：
 * 文体按脚本收窄，类型信息类规则随 `.mjs` 整族豁免（没有 program 时那类判定无从计算）。源码侧的
 * `.ts` 不在这两个 scope 里，仍按生产规则判——`cli-main.ts` 就是个例子。
 *
 * 这里只剩 `dot-notation` 的 TS 兼容选项；其余包级 off 已改为行内 disable。
 * 选项作用于全包 TypeScript：`tsconfig.base.json` 打开了 `noPropertyAccessFromIndexSignature`，
 * 任何 `Record<string, unknown>` 上的属性访问都必须用方括号（TS4111），不能逐文件豁免。
 */
export const EXTRA_OVERRIDES = [
  {
    files: ["**/*.ts"],
    rules: {
      // Record<string, unknown> 上的属性访问：TS 的 noPropertyAccessFromIndexSignature
      // 要求方括号（TS4111），本规则默认要求点号。打开 allowIndexSignaturePropertyAccess
      // 让索引签名上的方括号访问合法，规则继续管其余属性访问。
      "typescript/dot-notation": ["error", { allowIndexSignaturePropertyAccess: true }],
    },
  },
] satisfies NonNullable<PluginLintOptions["extraOverrides"]>;

export default definePluginConfig({
  // bin/ 是构建产物（压缩后的单文件 CLI），与 host.js/client.js 同类，不参与源码 lint。
  extraIgnorePatterns: ["bin/**"],
  syncIoScopes: SYNC_IO_SCOPES,
  titlePrefixes: [
    "ADR",
    "CIDR",
    "HTML",
    "HTTP",
    "JSON",
    "NAT64",
    "SSRF",
    "URL",
    "XHR",
    "ScraplingCard",
  ],
  extraOverrides: EXTRA_OVERRIDES,
  offReasons: OFF_REASONS,
});
