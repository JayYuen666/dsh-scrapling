// coverage-floor.mjs —— 核对 Python 覆盖率的两级地板。
//
// coverage report --fail-under=100 是**整包平均**的门面判据，但它按显示用的整数比较：
// 真实 99.5% 会显示成 100% 并通过。这个脚本先从 coverage json 读原始总数，要求
// >= TOTAL_FLOOR；再把 package.json.files 里那几份 py 源文件逐个对到分文件读数，
// 要求每一份都 >= PER_FILE_FLOOR。package.json 的 --fail-under 与 TOTAL_DISPLAY_FLOOR
// 不一致时先判红，否则改一处就等于悄悄换了判据。

import { readFileSync, readdirSync, realpathSync } from "node:fs";
import path from "node:path";

const ROOT = import.meta.dirname;
// 门面判据：coverage.py 的 --fail-under 只按显示整数比较。
export const TOTAL_DISPLAY_FLOOR = 100;
// 精确判据：coverage json 里的原始总数。
export const TOTAL_FLOOR = 100;
export const PER_FILE_FLOOR = 100;
// 只认字面文件名：目录或 glob 写进 files 之后，下面按名字比对会静默对空。
const LITERAL_PY = /^py\/[\w.-]+\.py$/u;

function readJson(file) {
  try {
    return JSON.parse(readFileSync(file, "utf8"));
  } catch (error) {
    process.stderr.write(`读不到 ${file}：${String(error)}\n`);
    return null;
  }
}

/**
 * package.json.files 里随包发布的 py 源文件。
 *
 * @param pkg - package.json 内容
 * @returns 条目清单；形状不对时返回 null（并已写 stderr）
 */
export function shippedFiles(pkg) {
  const { files } = pkg;
  if (!Array.isArray(files)) {
    process.stderr.write("package.json.files 不是数组，无法核对随包发布的 py 源文件\n");
    return null;
  }
  const shipped = files.filter(
    (entry) => typeof entry === "string" && entry.startsWith("py/") && entry.endsWith(".py"),
  );
  if (shipped.length === 0) {
    process.stderr.write("package.json.files 里没有 py/*.py\n");
    return null;
  }
  const bad = shipped.filter((entry) => !LITERAL_PY.test(entry));
  if (bad.length > 0) {
    process.stderr.write(
      `package.json.files 里这些 py 条目不是字面文件名（目录/glob 会让分文件比对静默空转）：${bad.join(", ")}\n`,
    );
    return null;
  }
  return shipped;
}

/**
 * 脚本里那条 --fail-under 的取值。
 *
 * @param pkg - package.json 内容
 * @returns 脚本里那条下限；读不到时返回 null（并已写 stderr）
 */
export function floorFromScripts(pkg) {
  const command = pkg.scripts?.["coverage:floor"];
  if (typeof command !== "string") {
    process.stderr.write("package.json.scripts.coverage:floor 读不到，无法核对两处地板是否一致\n");
    return null;
  }
  // coverage.py 支持小数地板（--fail-under=74.5），只截 \d+ 会把 74.5 截成 74，
  // 于是 “两处一致” 这条校验被悄悄绕过；`--fail-under 74`（空格形式）同样要认。
  const match = /--fail-under(?:=|\s+)(?<floor>\d+(?:\.\d+)?)/u.exec(command);
  const floor = match?.groups?.floor;
  if (floor === undefined) {
    process.stderr.write("coverage:floor 里没有 --fail-under，无法核对两处地板是否一致\n");
    return null;
  }
  return Number(floor);
}

/**
 * 磁盘上有、files 里没登记的 py 源文件。
 *
 * @param shipped - files 里登记的条目
 * @returns 漏登记的相对路径；py/ 读不到时返回 null（并已写 stderr）
 */
export function missingFromFiles(shipped) {
  let entries;
  try {
    entries = readdirSync(path.join(ROOT, "py"), { withFileTypes: true });
  } catch (error) {
    // 读不到 py/ 要判红并点名：让裸 Node 栈冒出去时，“目录读不到”与“覆盖率不达标”
    // 在 CI 上长得一样。返回 null 由 validateShipped 折成判红。
    process.stderr.write(`读不到 ${path.join(ROOT, "py")}：${String(error)}\n`);
    return null;
  }
  const onDisk = entries
    .filter((entry) => entry.isFile() && entry.name.endsWith(".py"))
    .map((entry) => `py/${entry.name}`);
  const listed = new Set(shipped);
  return onDisk.filter((name) => !listed.has(name)).toSorted();
}

/**
 * coverage json 的分文件读数，键归一成仓根相对路径。
 *
 * @param coverage - coverage json 内容
 * @returns 路径到读数的映射；形状不对时返回 null
 */
function measuredPercents(coverage) {
  const { files } = coverage;
  if (typeof files !== "object" || files === null || Array.isArray(files)) {
    process.stderr.write("coverage json 的 files 不是对象，分文件读数读不出来\n");
    return null;
  }
  const measured = new Map();
  for (const [file, info] of Object.entries(files)) {
    // 相对路径按 ROOT 解析：path.relative(ROOT, file) 对相对键会按进程 cwd 解析，
    // 从别的目录起这个脚本就会把键算歪。
    const absolute = path.isAbsolute(file) ? file : path.resolve(ROOT, file);
    measured.set(path.relative(ROOT, absolute).split(path.sep).join("/"), info);
  }
  return measured;
}

function validateShipped(pkg) {
  const shipped = shippedFiles(pkg);
  if (shipped === null) {
    return null;
  }
  const scriptFloor = floorFromScripts(pkg);
  if (scriptFloor === null) {
    return null;
  }
  if (scriptFloor !== TOTAL_DISPLAY_FLOOR) {
    process.stderr.write(
      `地板不一致：coverage:floor 的 --fail-under=${String(scriptFloor)}，本文件 TOTAL_DISPLAY_FLOOR=${String(TOTAL_DISPLAY_FLOOR)}\n`,
    );
    return null;
  }
  const missing = missingFromFiles(shipped);
  if (missing === null) {
    return null;
  }
  if (missing.length > 0) {
    process.stderr.write(
      `这些 py 源文件在磁盘上却不在 package.json.files 里，不会被本脚本量到：${missing.join(", ")}\n`,
    );
    return null;
  }
  return shipped;
}

export function failuresOf(shipped, measured) {
  const failures = [];
  for (const entry of shipped) {
    const info = measured.get(entry);
    if (!info) {
      failures.push(`${entry}: 不在 coverage 数据里`);
      continue;
    }
    const pct = info.summary?.percent_covered;
    // `typeof NaN === "number"` 为真，而 `NaN < PER_FILE_FLOOR` 恒假 —— 只判 typeof 会把
    // “读数缺了/坏了” 当成“通过”。必须用 isFinite 把 NaN 与 Infinity 一起排掉。
    if (typeof pct !== "number" || !Number.isFinite(pct) || pct < PER_FILE_FLOOR) {
      failures.push(
        `${entry}: ${typeof pct === "number" && Number.isFinite(pct) ? pct.toFixed(2) : "?"}% < ${String(PER_FILE_FLOOR)}%`,
      );
    }
  }
  return failures;
}

/**
 * 原始总覆盖率是否低于精确地板。
 *
 * @param coverage - coverage json 内容
 * @returns 失败说明；通过时返回 null
 */
export function totalFailureOf(coverage) {
  const total = coverage.totals?.percent_covered;
  if (typeof total !== "number" || !Number.isFinite(total) || total < TOTAL_FLOOR) {
    return `总覆盖率 ${typeof total === "number" && Number.isFinite(total) ? total.toFixed(2) : "?"}% < ${String(TOTAL_FLOOR)}%`;
  }
  return null;
}

function main() {
  const pkg = readJson(path.resolve(ROOT, "package.json"));
  const coverage = readJson(path.resolve(ROOT, "coverage/python-coverage.json"));
  if (pkg === null || coverage === null) {
    return 1;
  }
  const shipped = validateShipped(pkg);
  if (shipped === null) {
    return 1;
  }
  const measured = measuredPercents(coverage);
  if (measured === null) {
    return 1;
  }
  const totalFailure = totalFailureOf(coverage);
  if (totalFailure !== null) {
    process.stderr.write(`${totalFailure}\n`);
    return 1;
  }
  const failures = failuresOf(shipped, measured);
  if (failures.length > 0) {
    process.stderr.write(
      `Python 分文件覆盖率低于 ${String(PER_FILE_FLOOR)}%：\n${failures.join("\n")}\n`,
    );
    return 1;
  }
  process.stdout.write(
    `Python 覆盖率：总 ${coverage.totals.percent_covered.toFixed(2)}% >= ${String(TOTAL_FLOOR)}%，分文件 ${String(shipped.length)} 份均 >= ${String(PER_FILE_FLOOR)}%\n`,
  );
  return 0;
}

/**
 * 这次是真被人当脚本调起，还是只被 import（测试要直接调上面那几个纯函数）。
 *
 * @returns 是否作为主模块运行
 */
export function invokedAsScript() {
  // 被 import 时 argv[1] 不存在：at(1) 的类型是 string | undefined，解构则会推成 string。
  const argvPath = process.argv.at(1);
  if (argvPath === undefined) {
    return false;
  }
  const invoked = realpathSync(path.resolve(argvPath));
  const self = realpathSync(path.resolve(import.meta.filename));
  return process.platform === "win32"
    ? invoked.toLowerCase() === self.toLowerCase()
    : invoked === self;
}

let asScript;
try {
  asScript = invokedAsScript();
} catch (error) {
  // gates-allow: 判不出「是不是被当脚本调起」时按**是**处理：多跑一次检查的代价远小于静默放行。
  process.stderr.write(
    `[coverage-floor] 判不出本次是否被当脚本调起（${String(error)}）；按「是」处理，照常检查。\n`,
  );
  asScript = true;
}

if (asScript) {
  process.exitCode = main();
}
