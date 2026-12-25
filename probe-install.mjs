// install-probe / install-matrix 探针的安装编排，被各仓 ci.yml 的 npm 侧探针步骤调用。
//
// 真源：伞根 scripts/probe-install/probe-install.mjs。各仓根的 probe-install.mjs 由
// `node scripts/sync-probe-install.mjs` 逐字节投影；改各仓副本不会生效，改真源再投影。
//
// 为什么住在脚本里而不写进 run 块（隐藏约束）：scorecard 的 PinnedDependencies 对 run 块里
// 任何 npm install 命令判「未按哈希锁定」（唯一放行形态是 npm ci，git URL 带 40 位哈希的
// 除外），而探针的版本范围刻意读自发布 manifest——单一真源，不在 workflow 里抄版本——这类
// 动态范围无法在 run 块内按哈希书写。折中：范围写进 package.json，先 npm install
// --package-lock-only 解析出锁（不把包内容装进 node_modules），再 npm ci 按锁里的 integrity
// 校验包内容后安装。
//
// 这道门证明什么（写清楚，避免日志比证据强）：
//   - 锁覆盖：lock.packages 里每一条 node_modules/ 条目都要有非空 integrity；inBundle
//     条目由父包摘要覆盖；link 条目一律拒绝（它意味着探针测到的是目录，不是打包产物）。
//   - 直接声明：每个声明的依赖都要有对应锁条目；npm ci 成功后逐条回读 node_modules/<name>/
//     package.json，名字与版本必须和锁一致——「锁里有条目」不再被当成「磁盘上装了」。
//   - 它不判断「解析出的版本是否在人工批准列表里」：动态兼容性探针刻意跟随 manifest 的
//     范围。git / ssh / http 这类 npm 不做哈希校验的来源在锁检查处拒绝，而不是在日志里
//     含糊过去。
//
// 目录边界：本脚本会改写 package.json 并让 npm ci 清空 node_modules。只允许在 CI 的一次性
// 探针目录里运行：目录里必须有 `.probe-install-ok`（CI 在 mkdir 之后 touch），且当前目录与
// 祖先都不能是工作区根（package.json 的 workspaces 或 pnpm-workspace.yaml）。没有 marker、
// 或落在工作区树里，一律拒绝——不是靠调用方自觉。
//
// npm 会执行项目与依赖的安装脚本：探针模拟的就是消费者的真实安装形状；各仓 install-probe /
// install-matrix 与 zvec gate 都是 contents: read 的只读作业（ci.yml / workflow 有明文）；
// 临时目录只防误写，不是权限沙箱。
//
// 版本范围：Node ^24.22.3 || >=26.13.1（与 package.json 的 engines.node 同值：24.x 线为
// 24.22.3 及以上，或 26.13.1 及以上）、npm >= 9（npm ci 支持 --include=dev、锁含 packages 段、
// file: tarball integrity；CI 的 Node 26.15.1 自带 npm 11）。
// 跑在各仓 install-probe / install-matrix（ubuntu）与 zvec gate 的三平台矩阵；POSIX 走 PATH
// 上的 npm。Windows 上 npm 是 .cmd：优先用继承的 npm_execpath，其次用 process.execPath 跑
// 随 Node 发布的 npm-cli.js，都找不到才回落到 npm.cmd。
//
// 说明符契约：`name` / `name@range` / `@scope/name@range`（按包名后的第一枚 @ 拆，裸包名视为
// `*`），以及 tarball 阶段的 `name@file:<路径>`。范围必须是发布后可解析的 registry 版本、semver
// 范围或 dist-tag；file: 必须指向一个已存在的普通文件（通常是 .tgz）。工作区协议（catalog: /
// workspace: / link:）、git / http(s) / ssh、npm alias、空 file: 一律当场点名拒绝，别让它
// 伪装成 registry 故障。包名按 npm 发布名文法（小写、无前导 . 或 _、非保留名）校验。
// RANGE_RE / TAG_RE 只做形状预检，不是完整 semver 解析器；最终解析权在 npm，无法解析的
// 说明符会以 npm 的非零退出码报出，而不是在这里被误判成合法。

import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { once } from "node:events";
import { lstat, readFile, realpath, rename, stat, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const PROBE_MARKER = ".probe-install-ok";
const PACKAGE_JSON = "package.json";
const PACKAGE_LOCK_JSON = "package-lock.json";
const NODE_RANGE = "^24.22.3 || >=26.13.1";
const NODE_24_FLOOR = "24.22.3";
const NODE_26_FLOOR = "26.13.1";
const MIN_NPM_MAJOR = 9;
const RESERVED_NAMES = new Set([
  "__proto__",
  "constructor",
  "prototype",
  "node_modules",
  "favicon.ico",
]);
const NAME_RE = /^(?:@[a-z0-9][a-z0-9._~-]*\/)?[a-z0-9][a-z0-9._~-]*$/u;
const RANGE_RE = /^(?:[~^<>=]=?)?\s*[vV]?[0-9xX*][0-9A-Za-z.+\-~^<>=|\s]*$/u;
const TAG_RE = /^[A-Za-z][\w.-]*$/u;
const FORBIDDEN_PROTOCOL_RE =
  /^(?:workspace|catalog|link|portal|patch|exec|npm|git\+[a-z]+|git|https?|ssh|github|gitlab|bitbucket):/iu;
const UNSAFE_SOURCE_RE = /^(?:git\+[a-z]+|git|ssh|github|gitlab|bitbucket):/iu;

/**
 * @typedef {object} ResolvedIo
 * @property {string} cwd
 * @property {typeof readFile} readFile
 * @property {typeof stat} stat
 * @property {typeof lstat} lstat
 * @property {typeof writeFile} writeFile
 * @property {typeof rename} rename
 * @property {typeof spawn} spawn
 */

/**
 * 只取这里用到的三个判定方法；不让 JSDoc 依赖 node:fs 的 Stats 在 oxlint 类型引擎里的解析。
 *
 * @typedef {object} FileStat
 * @property {() => boolean} isFile
 * @property {() => boolean} isSymbolicLink
 * @property {() => boolean} isDirectory
 */

class ProbeError extends Error {
  /** @type {number} */
  exitCode = 2;

  /**
   * @param {string} message
   * @param {number} [exitCode]
   * @param {{ cause?: unknown }} [options]
   */
  constructor(message, exitCode = 2, options = {}) {
    super(message, options);
    this.name = "ProbeError";
    this.exitCode = exitCode;
  }
}

/**
 * 把 unknown 折成一行；这里只做消息整形，不承担日志职责。
 *
 * @param {unknown} error
 * @returns {string}
 */
function describeError(error) {
  const message = error instanceof Error ? error.message : String(error);
  return message.replaceAll(/\s*\n\s*/gu, " ").trim();
}

/**
 * @param {unknown} error
 * @returns {boolean}
 */
function isEnoent(error) {
  return error !== null && typeof error === "object" && "code" in error && error.code === "ENOENT";
}

/**
 * @param {unknown} value
 * @returns {value is Record<string, unknown>}
 */
function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/**
 * @param {readonly string[]} argv
 * @returns {{ prod: boolean, specs: string[] }}
 */
function parseArgs(argv) {
  /** @type {string[]} */
  const specs = [];
  let prod = false;
  for (const arg of argv) {
    if (arg === "--prod") {
      prod = true;
      continue;
    }
    if (arg.startsWith("-")) {
      throw new ProbeError(`未知选项 ${arg}——仅支持 --prod 与依赖说明符`, 2);
    }
    if (arg.length === 0) {
      throw new ProbeError("空的依赖说明符", 2);
    }
    specs.push(arg);
  }
  if (specs.length === 0) {
    throw new ProbeError("没有依赖说明符，这道门等于没跑", 2);
  }
  return { prod, specs };
}

/**
 * 按包名后的第一枚 @ 拆分。scoped 包从 scope 之后找，file: 路径里的 @ 不会被当成版本分隔符。
 *
 * @param {string} spec
 * @returns {{ name: string, range: string }}
 */
function splitSpec(spec) {
  if (spec.includes("@npm:")) {
    throw new ProbeError(`${spec} 是 npm alias——探针只接受 registry 版本/范围或 file: tarball`, 2);
  }
  const separator = spec.startsWith("@")
    ? spec.indexOf("@", spec.indexOf("/") + 1)
    : spec.indexOf("@");
  if (separator > 0) {
    const name = spec.slice(0, separator);
    const range = spec.slice(separator + 1);
    if (range.length === 0) {
      throw new ProbeError(`说明符拆不出范围：${spec}`, 2);
    }
    return { name, range };
  }
  return { name: spec, range: "*" };
}

/**
 * @param {string} name
 * @returns {void}
 */
function assertName(name) {
  // 保留名先判：__proto__ 连包名文法都过不了，但测试与日志需要的是更具体的那条原因。
  if (RESERVED_NAMES.has(name)) {
    throw new ProbeError(`包名 ${name} 是 npm 保留名，不能当依赖声明`, 2);
  }
  if (name.length > 214) {
    throw new ProbeError(`包名超过 npm 的 214 字符上限：${name}`, 2);
  }
  if (/[\r\n]/u.test(name) || !NAME_RE.test(name)) {
    throw new ProbeError(`包名不符合 npm 发布名文法（小写、无前导 . 或 _）：${name}`, 2);
  }
}

/**
 * @param {string} name
 * @param {string} range
 * @param {ResolvedIo} io
 * @returns {Promise<void>}
 */
async function assertRange(name, range, io) {
  if (range !== range.trim() || /[\r\n]/u.test(range)) {
    throw new ProbeError(`${name} 的范围带首尾空白或换行：${JSON.stringify(range)}`, 2);
  }
  if (range.startsWith("file:")) {
    const target = range.slice("file:".length);
    if (target.length === 0) {
      throw new ProbeError(
        `${name} 的 file: 没给路径——空 file: 会让 npm 把探针目录自链接成依赖`,
        2,
      );
    }
    if (target.startsWith("//")) {
      throw new ProbeError(`${name} 的 file:// 不支持，请写 file:<路径>`, 2);
    }
    const resolved = path.resolve(io.cwd, target);
    let info;
    try {
      info = await io.stat(resolved);
    } catch (error) {
      throw new ProbeError(
        `${name} 的 file: 指向 ${resolved}，读不到：${describeError(error)}`,
        2,
        { cause: error },
      );
    }
    if (!info.isFile()) {
      throw new ProbeError(
        `${name} 的 file: 指向 ${resolved}，不是普通文件（目录依赖会产生 link，不会按 tarball 校验）`,
        2,
      );
    }
    return;
  }
  if (FORBIDDEN_PROTOCOL_RE.test(range)) {
    throw new ProbeError(
      `${name} 的范围用了 ${range}——工作区协议、git / http / alias 来源一律拒绝；只接受 registry 版本/范围或 file: tarball`,
      2,
    );
  }
  if (!RANGE_RE.test(range) && !TAG_RE.test(range)) {
    throw new ProbeError(`${name} 的范围 ${range} 不是可解析的 semver 范围或 dist-tag`, 2);
  }
}

/**
 * @param {string} spec
 * @param {ResolvedIo} io
 * @returns {Promise<{ name: string, range: string }>}
 */
async function validateSpec(spec, io) {
  const { name, range } = splitSpec(spec);
  assertName(name);
  await assertRange(name, range, io);
  return { name, range };
}

/**
 * @param {Record<string, unknown>} manifest
 * @param {"dependencies" | "devDependencies"} key
 * @returns {void}
 */
function assertDepTable(manifest, key) {
  const table = manifest[key];
  if (table === undefined) {
    return;
  }
  if (!isPlainObject(table)) {
    throw new ProbeError(`package.json 的 ${key} 不是对象，拒绝改写`, 2);
  }
  for (const [name, range] of Object.entries(table)) {
    if (typeof range !== "string" || range.length === 0) {
      throw new ProbeError(`package.json 的 ${key}.${name} 不是非空字符串，拒绝改写`, 2);
    }
  }
}

/**
 * 已有的两张表也按同一说明符合同校验；否则第二次运行会把上次留下的
 * workspace: / file: 目录依赖原样交给 npm，错误只在安装阶段才出现。
 *
 * @param {Record<string, unknown>} manifest
 * @param {ResolvedIo} io
 * @returns {Promise<void>}
 */
async function assertExistingRanges(manifest, io) {
  /** @type {Record<string, unknown>[]} */
  const tables = [];
  for (const key of ["dependencies", "devDependencies"]) {
    const table = manifest[key];
    if (isPlainObject(table)) {
      tables.push(table);
    }
  }
  await Promise.all(
    tables.flatMap((table) =>
      Object.entries(table).map(async ([name, range]) => {
        if (typeof range !== "string") {
          throw new ProbeError(`${name} 的范围不是非空字符串`, 2);
        }
        assertName(name);
        await assertRange(name, range, io);
      }),
    ),
  );
}

/**
 * 纯函数：失败时抛错，成功时返回克隆；调用方拿到的旧 manifest 不会被半途改脏。
 *
 * @param {Record<string, unknown>} manifest
 * @param {"dependencies" | "devDependencies"} depKey
 * @param {readonly { name: string, range: string }[]} specs
 * @returns {Record<string, unknown>}
 */
function applySpecs(manifest, depKey, specs) {
  const otherKey = depKey === "dependencies" ? "devDependencies" : "dependencies";
  const targetValue = manifest[depKey];
  const otherValue = manifest[otherKey];
  const target = isPlainObject(targetValue) ? targetValue : {};
  const other = isPlainObject(otherValue) ? otherValue : {};
  /** @type {Map<string, string>} */
  const seen = new Map();
  /** @type {Map<string, string>} */
  const entries = new Map();
  for (const { name, range } of specs) {
    const prior = seen.get(name);
    if (prior !== undefined && prior !== range) {
      throw new ProbeError(`同一个包传了两次且范围不同：${name}（${prior} / ${range}）`, 2);
    }
    seen.set(name, range);
    if (Object.hasOwn(other, name)) {
      throw new ProbeError(
        `${name} 已在 ${otherKey} 里声明（${String(other[name])}）——跨表同名会让 npm 装到另一份，探针拒绝`,
        2,
      );
    }
    entries.set(name, range);
  }
  const nextTarget = { ...target };
  for (const [name, range] of entries) {
    Object.defineProperty(nextTarget, name, {
      value: range,
      enumerable: true,
      writable: true,
      configurable: true,
    });
  }
  const next = { ...manifest, [depKey]: nextTarget };
  if (manifest[otherKey] !== undefined) {
    next[otherKey] = { ...other };
  }
  return next;
}

/**
 * @param {string} filePath
 * @param {string} label
 * @param {number} exitCode
 * @param {ResolvedIo} io
 * @returns {Promise<string>}
 */
async function readText(filePath, label, exitCode, io) {
  try {
    return await io.readFile(filePath, "utf8");
  } catch (error) {
    throw new ProbeError(`${label} 读不出：${describeError(error)}`, exitCode, { cause: error });
  }
}

/**
 * @param {string} filePath
 * @param {string} label
 * @param {number} exitCode
 * @param {ResolvedIo} io
 * @returns {Promise<string | null>}
 */
async function readTextIfExists(filePath, label, exitCode, io) {
  try {
    return await io.readFile(filePath, "utf8");
  } catch (error) {
    if (isEnoent(error)) {
      return null;
    }
    throw new ProbeError(`${label} 读不出：${describeError(error)}`, exitCode, { cause: error });
  }
}

/**
 * @param {string} filePath
 * @param {number} exitCode
 * @param {ResolvedIo} io
 * @returns {Promise<FileStat | null>}
 */
async function lstatIfExists(filePath, exitCode, io) {
  try {
    return await io.lstat(filePath);
  } catch (error) {
    if (isEnoent(error)) {
      return null;
    }
    throw new ProbeError(`读不出 ${filePath}：${describeError(error)}`, exitCode, { cause: error });
  }
}

/**
 * @param {string} text
 * @param {string} label
 * @param {number} exitCode
 * @returns {unknown}
 */
function parseJson(text, label, exitCode) {
  try {
    return JSON.parse(text);
  } catch (error) {
    throw new ProbeError(`${label} 不是合法 JSON：${describeError(error)}`, exitCode, {
      cause: error,
    });
  }
}

/**
 * @param {ResolvedIo} io
 * @returns {Promise<void>}
 */
async function assertMarker(io) {
  const markerPath = path.join(io.cwd, PROBE_MARKER);
  const info = await lstatIfExists(markerPath, 2, io);
  if (info === null) {
    throw new ProbeError(
      `当前目录没有 ${PROBE_MARKER}：这个脚本会改写 package.json 并清空 node_modules，只允许在 CI 的一次性探针目录里运行（先 touch ${PROBE_MARKER}）`,
      2,
    );
  }
  if (!info.isFile()) {
    throw new ProbeError(
      `${markerPath} 不是普通文件——探针目录的 marker 必须是 CI touch 出来的文件`,
      2,
    );
  }
}

/**
 * @param {string} dir
 * @param {ResolvedIo} io
 * @returns {Promise<string | null>}
 */
async function workspaceAt(dir, io) {
  const packagePath = path.join(dir, PACKAGE_JSON);
  const text = await readTextIfExists(packagePath, `祖先目录的 ${packagePath}`, 2, io);
  if (text !== null) {
    const manifest = parseJson(text, `祖先目录的 ${packagePath}`, 2);
    if (isPlainObject(manifest)) {
      const { workspaces } = manifest;
      if (workspaces !== undefined) {
        return packagePath;
      }
    }
  }
  const pnpmPath = path.join(dir, "pnpm-workspace.yaml");
  const info = await lstatIfExists(pnpmPath, 2, io);
  return info === null ? null : pnpmPath;
}

/**
 * 从近到远逐层找，命中即返；近处有工作区根时不会因为远处读不出而拒绝。
 *
 * @param {string} dir
 * @param {ResolvedIo} io
 * @returns {Promise<string | null>}
 */
async function ancestorWorkspaceOf(dir, io) {
  const found = await workspaceAt(dir, io);
  if (found !== null) {
    return found;
  }
  const parent = path.dirname(dir);
  return parent === dir ? null : ancestorWorkspaceOf(parent, io);
}

/**
 * @param {ResolvedIo} io
 * @returns {Promise<void>}
 */
async function assertNotWorkspace(io) {
  const pnpmPath = path.join(io.cwd, "pnpm-workspace.yaml");
  const info = await lstatIfExists(pnpmPath, 2, io);
  if (info !== null) {
    throw new ProbeError(`当前目录有 ${pnpmPath}——探针只接受独立目录`, 2);
  }
  const found = await ancestorWorkspaceOf(path.dirname(io.cwd), io);
  if (found !== null) {
    throw new ProbeError(
      `祖先 ${found} 是工作区根（package.json 的 workspaces 或 pnpm-workspace.yaml）——探针只接受独立目录`,
      2,
    );
  }
}

/**
 * @param {string} manifestPath
 * @param {Record<string, unknown>} manifest
 * @param {ResolvedIo} io
 * @returns {Promise<void>}
 */
async function writeManifestAtomic(manifestPath, manifest, io) {
  const text = `${JSON.stringify(manifest, null, 2)}\n`;
  const temporaryPath = `${manifestPath}.probe-tmp`;
  try {
    await io.writeFile(temporaryPath, text);
    await io.rename(temporaryPath, manifestPath);
  } catch (error) {
    throw new ProbeError(`package.json 写入失败：${describeError(error)}`, 2, { cause: error });
  }
}

/**
 * POSIX 按契约走 PATH 上的 npm：CI 直接 `node` 调用、测试注入假 npm 都靠 PATH 决定，
 * 不能被调用方恰好带着的 `npm_execpath` 偷换成另一个 npm。
 *
 * Windows 的 npm 是 .cmd，不能直接 spawn：优先 `npm_execpath`（经 npm 脚本启动时存在），
 * 再试随 Node 发布的 npm-cli.js，最后回落到 npm.cmd。
 *
 * @returns {{ command: string, args: string[] }}
 */
function resolveNpmInvocation() {
  if (process.platform !== "win32") {
    return { command: "npm", args: [] };
  }
  const { npm_execpath: execPath } = process.env;
  if (typeof execPath === "string" && execPath.endsWith(".js") && existsSync(execPath)) {
    return { command: process.execPath, args: [execPath] };
  }
  const bundled = path.join(
    path.dirname(process.execPath),
    "node_modules",
    "npm",
    "bin",
    "npm-cli.js",
  );
  if (existsSync(bundled)) {
    return { command: process.execPath, args: [bundled] };
  }
  return { command: "npm.cmd", args: [] };
}

/**
 * @param {readonly string[]} args
 * @param {{ capture?: boolean, exitCode?: number, io: ResolvedIo }} options
 * @returns {Promise<{ code: number | null, signal: string | null, stdout: string }>}
 */
async function runNpm(args, { capture = false, exitCode = 1, io }) {
  try {
    /** @type {import("node:child_process").StdioOptions} */
    const stdio = capture ? ["ignore", "pipe", "inherit"] : "inherit";
    const npm = resolveNpmInvocation();
    const child = io.spawn(npm.command, [...npm.args, ...args], { stdio });
    const closedPromise = once(child, "close");
    const stream = child.stdout;
    const stdoutPromise =
      capture && stream !== null
        ? (async () => {
            stream.setEncoding("utf8");
            let text = "";
            for await (const chunk of stream) {
              text += typeof chunk === "string" ? chunk : String(chunk);
            }
            return text;
          })()
        : Promise.resolve("");
    const [closed, stdout] = await Promise.all([closedPromise, stdoutPromise]);
    const [code, signal] = closed;
    return {
      code: typeof code === "number" ? code : null,
      signal: typeof signal === "string" ? signal : null,
      stdout,
    };
  } catch (error) {
    throw new ProbeError(`npm 无法启动：${describeError(error)}`, exitCode, { cause: error });
  }
}

/**
 * @param {ResolvedIo} io
 * @returns {Promise<void>}
 */
async function assertNpmFloor(io) {
  const result = await runNpm(["--version"], { capture: true, exitCode: 2, io });
  if (result.signal !== null) {
    throw new ProbeError(`npm --version 被信号终止（${result.signal}）`, 2);
  }
  if (result.code !== 0) {
    throw new ProbeError(`npm --version 未成功（退出码 ${result.code ?? "null"}）`, 2);
  }
  const version = result.stdout.trim();
  const majorText = version.split(".")[0] ?? "";
  const major = Math.trunc(Number(majorText));
  if (!Number.isInteger(major) || major < MIN_NPM_MAJOR) {
    throw new ProbeError(`npm ${version || "(读不到版本)"} 低于最低要求 ${MIN_NPM_MAJOR}.0.0`, 2);
  }
}

/**
 * @param {string} left
 * @param {string} right
 * @returns {number}
 */
function compareVersions(left, right) {
  const leftParts = left.split(".");
  const rightParts = right.split(".");
  for (let index = 0; index < 3; index += 1) {
    const x = Math.trunc(Number(leftParts[index] ?? "0"));
    const y = Math.trunc(Number(rightParts[index] ?? "0"));
    if (x !== y) {
      return x < y ? -1 : 1;
    }
  }
  return 0;
}

/**
 * @param {string} version
 * @returns {boolean}
 */
function isSupportedNode(version) {
  const major = Math.trunc(Number(version.split(".")[0] ?? "0"));
  if (major === 24) {
    return compareVersions(version, NODE_24_FLOOR) >= 0;
  }
  return major >= 26 && compareVersions(version, NODE_26_FLOOR) >= 0;
}

/**
 * @param {string} version
 * @returns {void}
 */
function assertNodeSupported(version) {
  if (!isSupportedNode(version)) {
    throw new ProbeError(
      `Node ${version} 不在支持范围 ${NODE_RANGE}（本脚本的 NODE_RANGE，与 package.json 的 engines.node 同值）`,
      2,
    );
  }
}

/**
 * @typedef {{ kind: "link" | "inBundle" | "integrity" | "bad", detail?: string }} LockEntryClass
 */

/**
 * inBundle 条目自身没有摘要，必须由最近的、带 integrity 的父包覆盖；顶层 inBundle
 * （父为根工程）没有可覆盖的 tarball，判为坏条目。父包本身也可能是 inBundle，继续向上找。
 *
 * @param {string} key
 * @param {Record<string, unknown>} packages
 * @returns {boolean}
 */
function hasIntegrityCover(key, packages) {
  const marker = key.lastIndexOf("/node_modules/");
  if (marker === -1) {
    return false;
  }
  const parentKey = key.slice(0, marker);
  if (parentKey === "") {
    return false;
  }
  const parent = packages[parentKey];
  if (!isPlainObject(parent)) {
    return false;
  }
  const { link, integrity: digest } = parent;
  if (link === true) {
    return false;
  }
  if (typeof digest === "string" && digest.trim().length > 0) {
    return true;
  }
  return hasIntegrityCover(parentKey, packages);
}

/**
 * @param {string} key
 * @param {unknown} entry
 * @param {Record<string, unknown>} packages
 * @returns {LockEntryClass}
 */
function classifyLockEntry(key, entry, packages) {
  if (!key.startsWith("node_modules/")) {
    return { kind: "bad", detail: `${key}: 不是 node_modules/ 条目` };
  }
  if (!isPlainObject(entry)) {
    return { kind: "bad", detail: `${key}: 条目不是对象` };
  }
  const { link, inBundle, resolved: resolvedValue, integrity: digest } = entry;
  if (link === true) {
    return { kind: "link", detail: key };
  }
  const resolved = typeof resolvedValue === "string" ? resolvedValue : "";
  if (UNSAFE_SOURCE_RE.test(resolved)) {
    return { kind: "bad", detail: `${key}: 来源是 ${resolved}，npm ci 不做哈希校验` };
  }
  if (inBundle === true) {
    return hasIntegrityCover(key, packages)
      ? { kind: "inBundle" }
      : { kind: "bad", detail: `${key}: 标记 inBundle 但没有带摘要的父包` };
  }
  if (typeof digest !== "string" || digest.trim().length === 0) {
    return { kind: "bad", detail: `${key}: 没有非空 integrity` };
  }
  return { kind: "integrity" };
}

/**
 * @param {Record<string, unknown>} lock
 * @param {readonly string[]} declaredNames
 * @returns {{ total: number, integrity: number, inBundle: number }}
 */
function checkLockCoverage(lock, declaredNames) {
  const { packages } = lock;
  if (!isPlainObject(packages)) {
    throw new ProbeError("package-lock.json 缺 packages 段（lockfileVersion 2+ 才有）", 1);
  }
  /** @type {string[]} */
  const links = [];
  /** @type {string[]} */
  const missing = [];
  /** @type {string[]} */
  const bad = [];
  let total = 0;
  let integrity = 0;
  let inBundle = 0;
  for (const [key, entry] of Object.entries(packages)) {
    if (key === "") {
      continue;
    }
    total += 1;
    const classified = classifyLockEntry(key, entry, packages);
    if (classified.kind === "link") {
      links.push(classified.detail ?? key);
    } else if (classified.kind === "bad") {
      bad.push(classified.detail ?? key);
    } else if (classified.kind === "inBundle") {
      inBundle += 1;
    } else {
      integrity += 1;
    }
  }
  for (const name of declaredNames) {
    if (!Object.hasOwn(packages, `node_modules/${name}`)) {
      missing.push(name);
    }
  }
  if (links.length > 0) {
    throw new ProbeError(
      `锁里有 link 条目（${links.join(", ")}）——探针会测到目录而不是打包产物，拒绝`,
      1,
    );
  }
  if (missing.length > 0) {
    throw new ProbeError(
      `这些声明的依赖在 lockfile 里没有 node_modules/<name> 条目：${missing.join(" ")}`,
      1,
    );
  }
  if (bad.length > 0) {
    throw new ProbeError(`这些锁条目没有可校验的摘要：\n${bad.join("\n")}`, 1);
  }
  return { total, integrity, inBundle };
}

/**
 * @param {string} cwd
 * @param {readonly string[]} declaredNames
 * @param {Record<string, unknown>} lock
 * @param {ResolvedIo} io
 * @returns {Promise<void>}
 */
async function checkInstalled(cwd, declaredNames, lock, io) {
  const { packages } = lock;
  const settled = await Promise.allSettled(
    declaredNames.map(async (name) => {
      const directory = path.join(cwd, "node_modules", name);
      let info;
      try {
        info = await io.lstat(directory);
      } catch (error) {
        throw new Error(`${name}: 没有安装目录（${describeError(error)}）`, { cause: error });
      }
      if (info.isSymbolicLink()) {
        throw new Error(`${name}: 是符号链接（link）`);
      }
      if (!info.isDirectory()) {
        throw new Error(`${name}: 不是目录`);
      }
      let text;
      try {
        text = await io.readFile(path.join(directory, PACKAGE_JSON), "utf8");
      } catch (error) {
        throw new Error(`${name}: 读不出 package.json（${describeError(error)}）`, {
          cause: error,
        });
      }
      const pkg = parseJson(text, `${name} 的 package.json`, 1);
      if (!isPlainObject(pkg)) {
        throw new Error(`${name}: package.json 顶层不是对象`);
      }
      const { name: packageName, version: packageVersion } = pkg;
      if (packageName !== name) {
        throw new Error(`${name}: 安装目录里的 name 是 ${String(packageName)}`);
      }
      const locked = isPlainObject(packages) ? packages[`node_modules/${name}`] : undefined;
      if (isPlainObject(locked)) {
        const { version: lockedVersion } = locked;
        if (typeof lockedVersion === "string" && packageVersion !== lockedVersion) {
          throw new Error(
            `${name}: 安装版本 ${String(packageVersion)} 与锁 ${lockedVersion} 不一致`,
          );
        }
      }
    }),
  );
  const problems = settled
    .filter((result) => result.status === "rejected")
    .map((result) => describeError(result.reason));
  if (problems.length > 0) {
    throw new ProbeError(`npm ci 之后逐条核对失败：\n${problems.join("\n")}`, 1);
  }
}

/**
 * @param {readonly string[]} argv
 * @param {Partial<ResolvedIo>} [options]
 * @returns {Promise<void>}
 */
async function main(argv, options = {}) {
  const io = {
    cwd: options.cwd ?? process.cwd(),
    readFile: options.readFile ?? readFile,
    stat: options.stat ?? stat,
    lstat: options.lstat ?? lstat,
    writeFile: options.writeFile ?? writeFile,
    rename: options.rename ?? rename,
    spawn: options.spawn ?? spawn,
  };
  const { prod, specs } = parseArgs(argv);
  await assertMarker(io);
  assertNodeSupported(process.versions.node);
  const manifestPath = path.join(io.cwd, PACKAGE_JSON);
  const manifestText = await readTextIfExists(manifestPath, "探针目录的 package.json", 2, io);
  if (manifestText === null) {
    throw new ProbeError("探针目录没有 package.json（先 npm init -y）", 2);
  }
  const manifest = parseJson(manifestText, "探针目录的 package.json", 2);
  if (!isPlainObject(manifest)) {
    throw new ProbeError("package.json 的顶层不是 JSON 对象，拒绝改写", 2);
  }
  const { workspaces } = manifest;
  if (workspaces !== undefined) {
    throw new ProbeError(
      "package.json 带 workspaces——探针目录必须是独立工程，拒绝在 workspace 里改写",
      2,
    );
  }
  assertDepTable(manifest, "dependencies");
  assertDepTable(manifest, "devDependencies");
  await assertNotWorkspace(io);
  await assertExistingRanges(manifest, io);
  // --prod 只决定写进哪张表；两条 npm 命令都带 --include=dev，dev 表也参与解析和安装。
  // 跨表同名直接拒绝（applySpecs），避免 npm 合并两张表时悄悄装到另一份。
  const depKey = prod ? "dependencies" : "devDependencies";
  const parsedSpecs = await Promise.all(specs.map((spec) => validateSpec(spec, io)));
  const next = applySpecs(manifest, depKey, parsedSpecs);
  // 输入全部校验通过后才碰 npm：说明符写错不能留下被改写的 package.json，也不该起子进程。
  await assertNpmFloor(io);
  await writeManifestAtomic(manifestPath, next, io);
  await runNpm(["install", "--package-lock-only", "--include=dev", "--no-audit", "--no-fund"], {
    io,
  });
  const lockText = await readText(path.join(io.cwd, PACKAGE_LOCK_JSON), PACKAGE_LOCK_JSON, 1, io);
  const lock = parseJson(lockText, PACKAGE_LOCK_JSON, 1);
  if (!isPlainObject(lock)) {
    throw new ProbeError("package-lock.json 的顶层不是 JSON 对象", 1);
  }
  const { dependencies: nextDependencies, devDependencies: nextDevDependencies } = next;
  const dependencyKeys = isPlainObject(nextDependencies) ? Object.keys(nextDependencies) : [];
  const devDependencyKeys = isPlainObject(nextDevDependencies)
    ? Object.keys(nextDevDependencies)
    : [];
  const declaredNames = [...new Set([...dependencyKeys, ...devDependencyKeys])];
  const coverage = checkLockCoverage(lock, declaredNames);
  console.info(
    `probe-install: 锁覆盖 ${coverage.total} 个条目（${coverage.integrity} 个 integrity、${coverage.inBundle} 个 inBundle、0 个 link）；直接声明 ${declaredNames.length} 条`,
  );
  await runNpm(["ci", "--include=dev", "--no-audit", "--no-fund"], { io });
  await checkInstalled(io.cwd, declaredNames, lock, io);
  console.info(
    `probe-install: npm ci 之后逐条核对 ${declaredNames.length} 条，安装目录与版本都与锁一致`,
  );
}

/**
 * 入口判定沿用伞根 scripts/lib/main.mjs 的 realpath 口径；这里自带一份，避免各仓副本 import 伞根文件。
 *
 * @param {string} callerUrl
 * @returns {Promise<boolean>}
 */
async function isMainModule(callerUrl) {
  const entry = process.argv.at(1);
  if (entry === undefined) {
    return false;
  }
  try {
    const [entryReal, callerReal] = await Promise.all([
      realpath(entry),
      realpath(fileURLToPath(callerUrl)),
    ]);
    return entryReal === callerReal;
  } catch {
    return false;
  }
}

export {
  ProbeError,
  ancestorWorkspaceOf,
  applySpecs,
  assertDepTable,
  assertExistingRanges,
  assertMarker,
  assertName,
  assertNotWorkspace,
  assertNodeSupported,
  assertRange,
  checkInstalled,
  checkLockCoverage,
  compareVersions,
  isSupportedNode,
  main,
  parseArgs,
  splitSpec,
  validateSpec,
  workspaceAt,
};

if (await isMainModule(import.meta.url)) {
  try {
    await main(process.argv.slice(2));
  } catch (error) {
    // gates-allow: CLI 顶层边界把错误折成一行并设置退出码，异常已经上报，不再上抛
    if (error instanceof ProbeError) {
      console.error(`probe-install: ${error.message}`);
      process.exitCode = error.exitCode;
    } else {
      console.error(`probe-install: 未预期的错误：${describeError(error)}`);
      process.exitCode = 1;
    }
  }
}
