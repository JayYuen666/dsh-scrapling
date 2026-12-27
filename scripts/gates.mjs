import path from "node:path";

import { parseAst } from "rolldown/parseAst";
import {
  gatesCli,
  markdownlintConfigPath,
  presetMarkdownlint,
  presetMypy,
  presetOxfmt,
  presetOxlint,
  presetRuffCheck,
  presetRuffFormat,
  presetSvglint,
  presetToml,
  presetTsc,
} from "@jayyuen66/dsh-plugin-shared/tool/gates";

/** shared 0.3.4 的 Python 预设没有为 Windows 盘符与 cmd 引号留出口，这里只补这两处。 */
/** @typedef {import("@jayyuen66/dsh-plugin-shared/tool/gates").CheckSpec} CheckSpec */

const repoRoot = path.resolve(import.meta.dirname, "..");
/** Python 检查器与 py 脚本共用同一个启动器：它负责解析 _env/.venv 或 PATH 上的解释器。 */
const PY_LAUNCHER = "py-launcher.mjs";

/** ruff 的 `path:line:col: CODE`；路径段用贪婪 `.*`，否则 Windows 的 `C:` 会把整行截断。 */
const RUFF_DIAG = String.raw`^(?<file>.*):(?<line>\d+):\d+: [A-Z]+\d+`;
/** ruff format 的 ` --> path:line:col`。 */
const RUFF_FORMAT_DIAG = String.raw`^--> (?<file>.*):(?<line>\d+):\d+`;
/** mypy 的 `path:line: error:`。 */
const MYPY_DIAG = String.raw`^(?<file>.*):(?<line>\d+): (?:error|note):`;
/** tomllib 适配脚本的 `path:line: TOMLDecodeError:`。 */
const TOML_DIAG = String.raw`^(?<file>.*):(?<line>\d+): TOMLDecodeError:`;

/**
 * 给 Python 检查器补上 Windows 需要的两项：显式关 shell（`-c` 多行脚本在 cmd 下会被拆坏），
 * 以及允许盘符冒号的诊断正则。其余声明原样沿用 shared 的预设。
 * @param {CheckSpec} spec - shared 预设
 * @param {string} errorPattern - 盘符安全的诊断正则
 * @returns {CheckSpec} 可跨平台运行的检查器声明
 */
function pythonPreset(spec, errorPattern) {
  return { ...spec, shell: false, errorPattern };
}

process.exitCode = await gatesCli({
  repoRoot,
  parseAst,
  // 构建入口：build-client.mjs 直接 import src/client-styles.ts 与 src/scrapling-icon.ts；
  // lib/cli.ts 是 bin/dsh-scrapling.mjs 的构建入口，不是宿主装配面。
  entries: ["host.ts", "src/client-entry.ts", "build-client.mjs", "lib/cli.ts"],
  assemblyFiles: ["host.ts", "cordis.patch.yml"],
  orphanRoots: ["lib", "src"],
  docsInclude: ["README.md", "README.zh-CN.md", "docs"],
  colorFixtures: ["test"],
  notApplicable: [],
  typecheckChecks: [
    presetTsc("tsconfig.json"),
    presetTsc("tsconfig.client.json"),
    presetTsc("tsconfig.build-scripts.json"),
    pythonPreset(presetMypy(PY_LAUNCHER, { exclude: ["_env/"] }), MYPY_DIAG),
  ],
  lintChecks: [
    presetOxlint(),
    presetMarkdownlint(markdownlintConfigPath()),
    presetSvglint(),
    pythonPreset(presetRuffCheck(PY_LAUNCHER), RUFF_DIAG),
    pythonPreset(presetToml(PY_LAUNCHER), TOML_DIAG),
  ],
  formatChecks: [presetOxfmt(), pythonPreset(presetRuffFormat(PY_LAUNCHER), RUFF_FORMAT_DIAG)],
  unchecked: [
    {
      pattern: ".gitattributes",
      checkedBy: "本引擎的摘要锁（.gates/baseline.json 的 unchecked 表）",
      reason: "各消费仓共用的 eol 属性声明，没有活跃第三方检查器能判语法；字节变化由摘要锁判红",
    },
    {
      pattern: ".gitignore",
      checkedBy: "本引擎的摘要锁（.gates/baseline.json 的 unchecked 表）",
      reason:
        "git 的忽略语法没有严格校验器（git check-ignore 对非法行静默退 0、ignore 包静默接受）；字节一变摘要锁即红",
    },
    {
      pattern: ".npmrc",
      checkedBy: "根 pnpm run sync --check（逐仓核对 .npmrc 与真源逐字节一致）",
      reason: "根模板投影的生成物，不许手改；偏离真源由 sync --check 判红",
    },
    {
      pattern: "LICENSE",
      checkedBy: "package.json 的 license 字段（MIT）加本引擎的摘要锁",
      reason: "许可证正文是法律文本，没有检查器能判它对不对；只锁字节，防止被无声替换",
    },
    {
      pattern: "pnpm-lock.yaml",
      checkedBy: "lockfile 门（重跑 pnpm install --lockfile-only 并比对摘要）",
      reason: "oxfmt 内置忽略它，格式由 pnpm 自己决定；内容漂移由锁文件门判红",
    },
    {
      pattern: "py/requirements-dev.in",
      checkedBy: "uv pip compile 的输入主钉源",
      reason:
        "pip 的 requirements 语法没有活跃第三方解析器（pip-requirements-js 装不上、venv 里没有 pip）",
    },
    {
      pattern: "py/requirements-dev.txt",
      checkedBy: "uv pip compile 生成的哈希钉版产物",
      reason: "同上；这份是编译产物，改动只能由 uv 重生成",
    },
    {
      pattern: "py/runtime-requirements.in",
      checkedBy: "uv pip compile 的输入主钉源",
      reason: "运行时依赖的主钉源；requirements 语法同样没有活跃解析器可挂，只能锁字节",
    },
    {
      pattern: "py/runtime-requirements.txt",
      checkedBy: "uv pip compile 生成的哈希钉版产物",
      reason: "随包发布的运行时钉版；内容只能由 uv pip compile 重生成，手改即偏离上游",
    },
    {
      pattern: "py/documents-requirements.txt",
      checkedBy: "随包发布的文档能力固定依赖清单",
      reason: "文档能力包的钉版清单，同样由 uv 生成；没有活跃解析器能校验它的语法",
    },
  ],
});
