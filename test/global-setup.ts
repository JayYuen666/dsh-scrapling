// test/global-setup.ts —— 整套件开跑之前，把三件「门禁量到的必须就是插件真拉起的那一支」的前置
// 变成一次显式的失败：探针解释器、`py/bridge.py`、浏览器可执行文件。
//
// 为什么不让它安静跳过：前置缺失时那些真用例会在用例体内自报跳过，而覆盖率会跟着掉 ——门禁
// 确实会红，但报错只说「覆盖率不达标」，真正的原因不出现在任何一行日志里。这里提前把门禁
// 顶红，并把该跑的命令写到 stderr（见 refuse()：只抛不写，那句话在 vitest 5.0.5 上会丢）。
//
// 判据放在 setup() 里而不是模块加载期：本文件唯一的使用者是 vitest.config.ts 的 globalSetup，
// 挂在加载期会让任何 import 它的人都拿到一次抛错，而实测两种位置换来同样的结果 —— 退出码 1、
// 零个用例（"No test files found, exiting with code 1"）、stderr 那几行照打。
//
// 本仓的覆盖率门禁是四项 100%，少跑一条用例等于悄悄把阈值降低。因此「全部 passed」是唯一被
// 接受的结果——环境不具备时应该失败，不应该少跑几条。测试文件里没有任何自报跳过的分支；配置
// 层只按平台排除（vitest.config.ts 的 excludedTestFiles），被排除的整份文件在本平台根本不参与
// 「本平台该跑多少条」这件事，于是报告里的 skipped 恒为 0。
//
// 判据的边界：解释器那一条与生产侧两处解析（lib/runtime.ts 的 executable、py-launcher.mjs 的
// usable）读的是同一组判据——文件在 / 是普通文件 / POSIX 上有可执行位，多一条或少一条都会让
// 「门禁量到的解释器」与「插件真拉起的那支」不是同一个东西。解释器存在却起不来（架构不符、
// 缺共享库、shebang 失效）不在这里预演：插件侧的答案来自 sidecar 的 ready 帧与能力表，测试侧
// 则是各文件自己报进程启动失败，那已经是带着真原因的失败。
//
// 浏览器那一条走的是**同一支解释器的一次真跑**，而不是 existsSync 一个猜出来的路径：patchright
// 的 executable_path 可能指向一个根本不在的缓存目录（shim / 软链在、目标缺），也可能被
// SCRAPLING_EXECUTABLE_PATH 覆盖——生产侧的 `_probe_browser`（py/adapters.py）认的正是这个环境
// 变量。所以探针与生产同源：先 import patchright 取路径，再 stat 那个路径本身。

import { spawn } from "node:child_process";
import { accessSync, constants, statSync, writeSync } from "node:fs";
import type { Stats } from "node:fs";
import path from "node:path";
import { LOCAL_PYTHON } from "./python-bin.ts";

/** sidecar 的 Python 入口；test/tools.test.ts 与 test/sidecar.test.ts 的 `BRIDGE` 同源。 */
const BRIDGE = path.join(import.meta.dirname, "..", "py", "bridge.py");

/** 生产侧 `_probe_browser` 认的覆盖变量（`py/adapters.py` 的 `EXECUTABLE_ENV`）。 */
const EXECUTABLE_ENV = "SCRAPLING_EXECUTABLE_PATH";

/** 装浏览器二进制的命令；README 的「Development」/「开发」一节写的是同一条。 */
const CHROMIUM_FIX = "node py-launcher.mjs -m patchright install chromium";

/** 浏览器探针的预算：配置阶段的那一次真跑（实测 0.4s 量级）之外只留给冷启动与驱动初始化。 */
const PROBE_TIMEOUT_MS = 120_000;

/** 三类失败共用的收尾：修复入口 + 为什么不改用例体内跳过。单点维护，免得改一处留一处误导。 */
const FIX_UP = [
  "在伞根跑 pnpm py:setup 建好或重建仓内 venv（细节见 README 的「Development」/「开发」一节），",
  `再装浏览器二进制：${CHROMIUM_FIX}。`,
  "这里刻意不把用例跳过——跳过会拉低覆盖率，而覆盖率门禁的报错不会指向真正的原因。",
].join("\n");

/**
 * 让整套件失败，并保证原因真的落到人眼前。
 *
 * 实测 vitest 5.0.5 + vite 8.3.5：从 globalSetup 抛出的 Error 到不了终端 —— vite 的 module-runner
 * 格式化这个栈时自己抛 `TypeError: code.charCodeAt is not a function`，日志里只剩那句
 * 「No test files found」。所以先写 stderr 再抛：抛出保住「一个用例都不跑」的 fail-closed
 * （退出码 1），写出去的那几行保证读得到原因。
 *
 * **写 stderr 必须用 `writeSync(2, …)`，不能用 `process.stderr.write`**：POSIX 上 stderr 接管道
 * 或套接字时（CI 里绝大多数情况）那个写入是异步的，紧接着的 `throw` 会立刻把进程推上退出路径，
 * 排队的那块 buffer 可能来不及刷出 —— 恰好在最需要那句话的场景里丢掉它。`writeSync` 是同步
 * 系统调用，与 throw 的时序无关。
 *
 * @param reason - 缺的是哪一段，第一句点名缺件
 * @returns 不返回，一律抛出
 */
function refuse(reason: string): never {
  const text = `${reason}\n${FIX_UP}`;
  writeSync(2, `[dsh-scrapling] ${text}\n`);
  throw new Error(text);
}

/** 从任意抛错值上取 errno 名（拿不到就是 `undefined`）。 */
function errorCodeOf(error: unknown): string | undefined {
  const code: unknown =
    typeof error === "object" && error !== null ? Reflect.get(error, "code") : undefined;
  return typeof code === "string" ? code : undefined;
}

/**
 * 判 POSIX 上的可执行位。
 *
 * 只有 X_OK 一条判据：目录也常带可执行位，所以「是不是普通文件」必须先由调用方判掉。
 * Windows 没有可执行位（X_OK 在那边等同 F_OK），那条路不调这里。
 *
 * @param target - 被判的路径
 * @param subject - 文案里指代的东西（解释器 / 浏览器可执行文件）
 * @returns 拒绝的理由；可执行时返回 `undefined`
 */
function executableRefusal(target: string, subject: string): string | undefined {
  try {
    accessSync(target, constants.X_OK);
  } catch {
    return `${subject}不可执行：${target} 没有可执行位（这是坏掉的机器本地态）。`;
  }
  return undefined as string | undefined;
}

/**
 * 判一次 statSync + accessSync 的结果要不要拒，以及拒的理由。
 *
 * 抽成纯函数是为了能被钉住：本文件在 `test/` 下，shared 的覆盖率目标集排除整个 `test/**`，
 * 所以它不在分母里，而它的几条拒绝分支是整套件唯一的 fail-closed 机制 —— 只靠
 * 现场跑一遍「前置在」的那条路，改错分支条件或误删 `writeSync` 都不会红。
 *
 * 一次 statSync 同时回答「在不在」和「是不是普通文件」：existsSync 对目录照样返回真，而 POSIX
 * 上目录常带可执行位，只判 X_OK 会把「venv 坏成一个同名目录」当成可用解释器放行下去。
 *
 * statSync 抛错时不能一律报「不存在」：EACCES（父目录权限）、ELOOP（符号链接成环）、
 * ENAMETOOLONG 都会走到这条 catch，而把它们的成因说成「文件不在」会把人支去重建 venv。
 * 所以只有 ENOENT（或拿不到 errno）归「不存在」，其余把 errno 一起点名。
 *
 * @param stats - statSync 的结果；抛错时是 `undefined`
 * @param statError - statSync 抛出的那个值（成功时忽略）
 * @param platform - 判可执行位时要用的平台（win32 不判）
 * @param target - 被判的解释器路径，只用于文案
 * @returns 拒绝的理由；可用时返回 `undefined`
 */
export function interpreterRefusal(
  stats: Pick<Stats, "isFile"> | undefined,
  statError: unknown,
  platform: NodeJS.Platform,
  target: string,
): string | undefined {
  let refusal: string | undefined;
  if (stats === undefined) {
    const code = errorCodeOf(statError);
    refusal =
      code === "ENOENT" || code === undefined
        ? `缺少探针解释器：${target} 不存在。`
        : `探针解释器读不到：${target}（${code}）。这不是「文件不在」——按那个成因去找最多重建一次 venv。`;
  } else if (!stats.isFile()) {
    refusal = `探针解释器不是一个普通文件：${target}（目录与指向目录的符号链接都不算）。`;
  } else if (platform !== "win32") {
    refusal = executableRefusal(target, "探针解释器");
  }
  return refusal;
}

/**
 * 判 sidecar 入口（`py/bridge.py`）在不在、是不是普通文件。
 *
 * 这一份由解释器读，所以不判可执行位；判据与 `interpreterRefusal` 的「在不在 / 是不是普通
 * 文件」两段同形，只是文案换成 sidecar 入口，好让人一眼看出缺的是哪一个。
 *
 * @param stats - statSync 的结果；抛错时是 `undefined`
 * @param statError - statSync 抛出的那个值（成功时忽略）
 * @param target - 被判的路径，只用于文案
 * @returns 拒绝的理由；可用时返回 `undefined`
 */
export function bridgeRefusal(
  stats: Pick<Stats, "isFile"> | undefined,
  statError: unknown,
  target: string,
): string | undefined {
  if (stats === undefined) {
    const code = errorCodeOf(statError);
    return code === "ENOENT" || code === undefined
      ? `缺少 sidecar 入口：${target} 不存在。`
      : `sidecar 入口读不到：${target}（${code}）。这不是「文件不在」——按那个成因去找。`;
  }
  if (!stats.isFile()) {
    return `sidecar 入口不是一个普通文件：${target}（目录与指向目录的符号链接都不算）。`;
  }
  return undefined as string | undefined;
}

/**
 * 从探针的标准输出里取可执行文件路径。
 *
 * 取最后一个非空行而不是整段：patchright / Python 在某些平台上会先往 stdout 打一行告警，
 * 而 `print` 出来的那一行才是答案。整段读会让告警也被当成路径的一部分，stat 出来的 ENOENT
 * 指向一个根本不成立的字符串。
 *
 * @param stdout - 探针的标准输出
 * @returns 路径；没有任何非空行时是空串
 */
export function browserPathOf(stdout: string): string {
  const lines = stdout
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line !== "");
  return lines.at(-1) ?? "";
}

/**
 * 判浏览器探针那一次真跑的结果。
 *
 * 两种失败分开说：退出码非 0 是「解释器这一侧先坏了」（patchright 没装、驱动起不来），
 * 标准输出为空是「跑通了却没给出路径」。两者的出路不同，合成一句「浏览器不可用」等于让读的人
 * 自己猜该装什么。
 *
 * @param result - 探针子进程的退出码与输出
 * @returns 拒绝的理由；探针给出路径时返回 `undefined`
 */
export function browserProbeRefusal(result: {
  status: number;
  stdout: string;
  stderr: string;
}): string | undefined {
  if (result.status !== 0) {
    const tail = result.stderr.trim().split("\n").slice(-6).join("\n");
    return `浏览器探针跑不起来：${LOCAL_PYTHON} 退出码 ${String(result.status)}。${tail}`;
  }
  if (browserPathOf(result.stdout) === "") {
    return `浏览器探针没有报出可执行文件：${LOCAL_PYTHON} 退出码 0、标准输出为空。`;
  }
  return undefined as string | undefined;
}

/**
 * 判探针报出来的那个浏览器路径本身。
 *
 * 只判路径的存在性不够：patchright 报的路径可能是一个还在、但它指向的目标已经不在的软链 / shim
 * （删过缓存目录、换过 chrome 版本都长这样）。statSync 跟着解引用，正好把这一层假绿排掉。
 *
 * @param reported - 探针报出来的路径（原始文本）
 * @param stats - statSync 的结果；抛错时是 `undefined`
 * @param statError - statSync 抛出的那个值（成功时忽略）
 * @param platform - 判可执行位时要用的平台（win32 不判）
 * @returns 拒绝的理由；可执行时返回 `undefined`
 */
export function browserRefusal(
  reported: string,
  stats: Pick<Stats, "isFile"> | undefined,
  statError: unknown,
  platform: NodeJS.Platform,
): string | undefined {
  const target = reported.trim();
  if (target === "") {
    return "浏览器探针报了一个空路径：patchright 的 chromium.executable_path 没有内容。";
  }
  if (stats === undefined) {
    const code = errorCodeOf(statError);
    return code === "ENOENT" || code === undefined
      ? `浏览器可执行文件不存在：${target}（patchright 报的就是这个路径）。`
      : `浏览器可执行文件读不到：${target}（${code}）。`;
  }
  if (!stats.isFile()) {
    return `浏览器可执行文件不是一个普通文件：${target}（指向目录的软链会让浏览器永远起不来）。`;
  }
  if (platform !== "win32") {
    return executableRefusal(target, "浏览器可执行文件");
  }
  return undefined as string | undefined;
}

/**
 * stat 一个路径，把「抛错」与「结果」一起交回给纯判据。
 *
 * @param target - 要判的路径
 * @returns statSync 的结果与它抛出的那个值（成功时后者是 `undefined`）
 */
function statOf(target: string): { stats: Stats | undefined; error: unknown } {
  try {
    return { stats: statSync(target), error: undefined };
  } catch (error) {
    return { stats: undefined, error };
  }
}

/**
 * 判探测脚本用的解释器可用；不可用就把整套件顶红。
 *
 * @returns 无；不可用时抛出
 */
function requireProbeInterpreter(): void {
  const { stats, error } = statOf(LOCAL_PYTHON);
  const refusal = interpreterRefusal(stats, error, process.platform, LOCAL_PYTHON);
  if (refusal !== undefined) {
    refuse(refusal);
  }
}

/**
 * 判 sidecar 入口可用；不可用就把整套件顶红。
 *
 * 这一条与解释器那一条是同一类前置：解释器在、bridge.py 不在时，那些真进程用例一样跑不起来。
 * 判据收到这里之后，缺件在整套件开跑前就点名，而不是让一批用例各自判一次「能不能跑」。
 *
 * @returns 无；不可用时抛出
 */
function requireBridge(): void {
  const { stats, error } = statOf(BRIDGE);
  const refusal = bridgeRefusal(stats, error, BRIDGE);
  if (refusal !== undefined) {
    refuse(refusal);
  }
}

/**
 * 用同一支解释器真跑一次，问出浏览器可执行文件的路径，再判那个路径本身。
 *
 * 为什么不用 existsSync 猜缓存目录：patchright 的缓存布局带版本号（chromium-1248 vs -1255），
 * 猜一个必然在干净机器上失效；而生产侧的 `_probe_browser` 也是问 patchright 要路径。探针读出
 * 来的那一行经过 `browserPathOf` 之后交给 `browserRefusal` 判，与生产读的是同一个字符串。
 *
 * @returns 无；探针跑不起来或路径不可用时抛出
 */
async function requireBrowser(): Promise<void> {
  const probe = [
    "import os",
    "from patchright.sync_api import sync_playwright",
    "with sync_playwright() as driver:",
    `    print(os.environ.get("${EXECUTABLE_ENV}") or driver.chromium.executable_path)`,
  ].join("\n");
  const child = spawn(LOCAL_PYTHON, ["-c", probe], { stdio: ["ignore", "pipe", "pipe"] });
  let stdout = "";
  let stderr = "";
  child.stdout.setEncoding("utf8");
  child.stderr.setEncoding("utf8");
  child.stdout.on("data", (chunk: string) => {
    stdout += chunk;
  });
  child.stderr.on("data", (chunk: string) => {
    stderr += chunk;
  });
  // 探针只在配置阶段跑一次（实测 0.4s 量级），但驱动起不来时不能把整套件挂死在这里：
  // 超时按「跑不起来」处理，理由与别的失败一样点名那一支解释器。
  //
  // 子进程只有事件式 API，没有现成 Promise 能 await（与 lib/installer.ts 的 runOnce 同一形态）。
  // oxlint-disable-next-line promise/avoid-new -- 子进程的 close 事件只能这样收成一次可 await 的落定
  const status = await new Promise<number>((resolve) => {
    const timer = setTimeout(() => {
      child.kill("SIGKILL");
      resolve(-1);
    }, PROBE_TIMEOUT_MS);
    child.on("close", (code) => {
      clearTimeout(timer);
      resolve(code ?? 1);
    });
  });
  if (status === -1) {
    refuse(`浏览器探针超时：${LOCAL_PYTHON} ${String(PROBE_TIMEOUT_MS / 1000)} 秒内没有给出结果。`);
  }
  const probeRefusal = browserProbeRefusal({ status, stdout, stderr });
  if (probeRefusal !== undefined) {
    refuse(probeRefusal);
  }
  const reported = browserPathOf(stdout);
  const { stats, error } = statOf(reported);
  const refusal = browserRefusal(reported, stats, error, process.platform);
  if (refusal !== undefined) {
    refuse(refusal);
  }
}

/**
 * globalSetup 的入口：整套件开跑之前把三类前置各判一次。
 *
 * 判过之后，测试文件里的真进程用例一律是普通用例、没有体内自报跳过的分支；平台与权限语义
 * 由 vitest.config.ts 的 excludedTestFiles 整文件把关。这里少判一类，就是给那类前置重新开出
 * 一条「条件不成立就静默少跑」的路。
 *
 * @returns 无；任一前置不可用时抛出，整套件不跑
 */
export default async function setup(): Promise<void> {
  requireProbeInterpreter();
  requireBridge();
  await requireBrowser();
}
