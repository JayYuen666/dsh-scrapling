// dsh-scrapling/lib/sidecar.ts —— 常驻 Python sidecar 的宿主侧客户端。
//
// 为什么用 `ctx.subprocess` 而不是 `ctx.shell`：`ShellProcess` 根本没有 stdin 成员，
// 它的 `stdin` 是「写一次即关闭」的批量形态 —— 常驻进程需要的是能持续写的双向通道。
// `ctx.subprocess.spawn()` 同步返回活句柄，`stdin:'pipe'` 时给出 `Writable`。
//
// 用官方 seam 还白拿三样东西，裸 `node:child_process` 都得自己重写：POSIX 上独立的
// 进程组（`kill(-pid)` 能打到后代）、宿主退出时的自动回收、环境变量脱敏。
//
// **一条必须自己接的线**：`dsh-tool-call-timeout-policy` 是**协作式**的，超时只通过
// `exec.signal` 通知，不会杀子进程。调用级的取消只作废那一个请求（见 call() 的 abort 分支）；
// 进程本身的统一处理交给握手超时与协议失败，这两条会主动 `terminate()` + `waitForExit()` ——
// 否则一次启动失败会把 Python 进程漏在后台，直到宿主退出。
//
// **返回值一律是 `unknown`**：sidecar 的载荷是跨语言的 JSON，宿主不该凭信任就断言形状。
// 工具层必须自己校验；多这一次校验换来的是「Python 侧改坏协议不会静默污染模型上下文」。

import type { Writable } from "node:stream";
import type { Context } from "@deepseek-ai/cordis";
import type { SubprocessHandle } from "@deepseek-ai/dsh-subprocess";
import { z } from "zod";
import { isRecord } from "@jayyuen66/dsh-plugin-shared/tool";
import { decodeFrame, encodeFrame, pumpFrames } from "./jsonl.ts";
import { asText, SidecarError } from "./sidecar-error.ts";

import type { SidecarErrorCode } from "./sidecar-error.ts";
/**
 * 占位实现：ReadyWaiter 先用它满足类型，随后立刻被真正的回调改写。
 * 不是死代码 —— 构造对象时那两项必须有值，只是永远不会被调用到。
 */
/* v8 ignore next 4 —— 占位实现本身永远不会被调用：构造对象时需要它满足类型，
   紧接着就被真正的回调改写掉。 */
function noop(): void {
  // 故意什么都不做。
}

/** 协议版本；与 py/bridge.py 的 PROTOCOL_VERSION 对齐。 */
export const PROTOCOL_VERSION = 1;

/** dispose 发出的优雅关闭帧的 id。它不在 pending 表里，bridge 的应答会按「无主帧」落地。 */
const DISPOSE_FRAME_ID = "dispose";

/** Python 侧上报的能力。决定宿主注册哪些工具。 */
export interface SidecarCapabilities {
  /** Scrapling 是否可导入。 */
  readonly scrapling: boolean;
  /** 静态抓取是否可用。 */
  readonly static: boolean;
  /** 离线抽取是否可用。 */
  readonly extract: boolean;
  /** patchright 浏览器是否就绪。0.5 起浏览器抓取只剩这一套，所以只有这一项。 */
  readonly browser: boolean;
  /** Scrapling 是否支持 RemoteSession；旧端点上缺这一位时按 false 处理。 */
  readonly remote?: boolean;
  /** 可选 pypdf 是否可导入；false 时不注册 PDF 阅读工具。 */
  readonly documents: boolean;
  /**
   * WebSocket 握手拦不拦得住（旧 Playwright 没有 `route_web_socket` 时是 `false`）。
   *
   * 缺这一位表示对端没上报，既不读成「拦得住」也不读成「拦不住」。
   */
  readonly websocketGuard?: boolean;
  /** Scrapling 版本号。 */
  readonly version?: string;
  /** 部署是否开放写方法；两侧各判一次的前提是这一份也如实上报。 */
  readonly writeMethods: boolean;
  /**
   * 出口代理摘要（不含凭据）。
   *
   * 抓取「明明配了代理却抓不到东西」时，这一栏就是第一眼的答案：它是从设置卡、环境变量
   * 还是操作系统设置来的。形状不对时不带这个字段，而不是塞一个半截摘要进去。
   */
  readonly proxy?: SidecarProxySummary;
}

/** 出口代理摘要。 */
export interface SidecarProxySummary {
  /** 部署是否真的配上了可用的代理。 */
  readonly configured: boolean;
  /** 代理来自哪一档：settings / environment / system / none。 */
  readonly source: string;
  /** `scheme://host:port`；不含用户名与密码。 */
  readonly server: string;
}

/** 静态值或每次现取的读取器：设置卡改动不重跑 apply，热改项必须传读取器。 */
type LiveValue<Value> = Value | (() => Value);

function readLiveString(value: LiveValue<string>): string {
  return typeof value === "string" ? value : value();
}

function readLiveNumber(value: LiveValue<number>): number {
  return typeof value === "number" ? value : value();
}

function readLiveEnv(
  value: LiveValue<Readonly<Record<string, string>>>,
): Readonly<Record<string, string>> {
  return typeof value === "function" ? value() : value;
}

function envFingerprint(env: Readonly<Record<string, string>>): string {
  return JSON.stringify(
    Object.keys(env)
      .toSorted()
      .map((key) => [key, env[key]]),
  );
}

/** 启动键：解释器、工作目录与启动期环境变量任一变化都意味着需要换代。 */
function launchFingerprint(
  pythonBin: string,
  cwd: string,
  env: Readonly<Record<string, string>>,
): string {
  return JSON.stringify([pythonBin, cwd, envFingerprint(env)]);
}

/** 客户端参数。 */
export interface SidecarOptions {
  /** Python 解释器名或绝对路径；传读取器时每次拉起现取。 */
  readonly pythonBin: LiveValue<string>;
  /** bridge.py 的绝对路径。 */
  readonly bridgePath: string;
  /** 子进程工作目录（放 adaptive 的 SQLite 等数据）；传读取器时每次拉起现取。 */
  readonly cwd: LiveValue<string>;
  /** 握手等待毫秒数；传读取器时每次启动现取。 */
  readonly handshakeTimeoutMs: LiveValue<number>;
  /** 单次调用默认超时毫秒数；传读取器时每次调用现取。 */
  readonly requestTimeoutMs: LiveValue<number>;
  /** 终止宽限毫秒数，透传给 ctx.subprocess 的 graceMs；传读取器时每次回收现取。 */
  readonly graceMs: LiveValue<number>;
  /**
   * 启动期追加给子进程的环境变量；在脱敏之后合并。传读取器时每次拉起现取，改值会触发
   * 换代。只放必须在进程启动时给到的项（例如上游在 import 时求值的状态目录）。
   */
  readonly env?: LiveValue<Readonly<Record<string, string>>>;
  /** 拉起 sidecar 前确保 cwd 存在（dataDir 热改指向新目录时用）。 */
  readonly prepareCwd?: (dir: string) => Promise<void> | void;
  /**
   * 守卫配置（DSH_SCRAPLING_* 环境变量）的读取器。
   *
   * 这些设置标了 volatile：宿主改设置卡不会重跑 apply，也不会重启进程。拉起新进程时会并入
   * 初始环境；之后每次调用前把当前值与进程已同步的值比对，不同就发 `guard.configure` RPC
   * 热更新 Python 侧守卫与代理配置，不因守卫值变化重建进程。
   */
  readonly guardEnv?: () => Readonly<Record<string, string>>;
  /** stderr 与诊断日志的去向；不给就静默丢弃。 */
  readonly log?: (line: string) => void;
  /**
   * sidecar 主动推来的事件帧（没有 id 的那种）。
   *
   * 爬虫这类长任务靠它把进度实时接出来 —— 响应帧要等任务结束才有，而进度要边跑边看。
   */
  readonly onEvent?: (frame: Record<string, unknown>) => void;
  /**
   * 出站 URL 的准入闸门：每个带 `url` 参数的调用都会先过它，判否就地抛错、根本不发子进程。
   *
   * 这是 Host 侧那道防线。Python 侧 guard.py 仍会在真实连接前复判一次；两边的差别是
   * 「有没有 TOCTOU 窗口」——Host 侧判完到子进程真连之间隔着一个进程边界，DNS 记录在这
   * 中间被改掉就能绕过。所以两边都要有，缺一不可。
   *
   * 返回值是**通过判定后实际要用的 URL**。闸门判的是 WHATWG 归一后的 host，真正发出去的
   * 必须是同一个字符串，否则「判的和连的不是同一个地址」会重新变成一条绕过路径。不返回
   * 则沿用原串，仅为兼容不需要归一化的自定义闸门。
   */
  readonly urlGate?: (url: string) => Promise<string | undefined>;
}

/** 单次调用的可选参数。 */
export interface CallOptions {
  /** 取消信号。只作废本次调用，不拆共享进程；启动前的取消由 ensureStarted 早退。 */
  readonly signal?: AbortSignal;
  /**
   * 覆盖本次调用的超时；传 null 表示**不设超时**。
   *
   * 爬虫这种量级不定的任务不能用固定超时 —— 30 秒的预算套到一次几分钟的爬取上，
   * 会让每次成功都在最后一刻被判超时。普通超时只作废当前请求并通知 Python 取消，
   * 不拆除共享进程。
   */
  readonly timeoutMs?: number | null;
}

/** 一笔在途请求。 */
interface Pending {
  readonly resolve: (value: unknown) => void;
  readonly reject: (error: unknown) => void;
  readonly cancel: () => void;
  timer: ReturnType<typeof setTimeout> | undefined;
  detachAbort: (() => void) | undefined;
}

/**
 * 握手帧没有 id，单独走一条等待队列。
 *
 * 两个成员故意不是 readonly：要把超时定时器挂在「被兑现即清掉」的位置，就需要在
 * 构造之后改写这两个函数。
 */
interface ReadyWaiter {
  resolve: (frame: Record<string, unknown>) => void;
  reject: (error: Error) => void;
}

/**
 * 握手帧的 zod 形状：跨语言协议只在这里认一次，坏字段各自降级、不拖掉整帧。
 *
 * - 能力开关（scrapling/static/extract/browser/remote/documents/writeMethods）按 `=== true` 归一
 *   （`"yes"` / `1` 都算缺报）；
 * - `websocketGuard` / `version` 缺报时折成 undefined，保留「没上报」与 false 的区别；
 * - `proxy` 三个字段都齐才收，否则整项当没报。
 */
const PROXY_SUMMARY_SCHEMA = z.object({
  configured: z.boolean(),
  source: z.string(),
  server: z.string(),
});

const CAPABILITIES_SCHEMA = z.object({
  scrapling: z.preprocess((value) => value === true, z.boolean()),
  static: z.preprocess((value) => value === true, z.boolean()),
  extract: z.preprocess((value) => value === true, z.boolean()),
  browser: z.preprocess((value) => value === true, z.boolean()),
  remote: z.preprocess((value) => value === true, z.boolean()),
  documents: z.preprocess((value) => value === true, z.boolean()),
  writeMethods: z.preprocess((value) => value === true, z.boolean()),
  websocketGuard: z.preprocess(
    (value) => (typeof value === "boolean" ? value : undefined),
    z.boolean().optional(),
  ),
  version: z.preprocess(
    (value) => (typeof value === "string" ? value : undefined),
    z.string().optional(),
  ),
  proxy: z.preprocess(
    (value) => (PROXY_SUMMARY_SCHEMA.safeParse(value).success ? value : undefined),
    PROXY_SUMMARY_SCHEMA.optional(),
  ),
});

const EMPTY_CAPABILITIES: SidecarCapabilities = {
  scrapling: false,
  static: false,
  extract: false,
  browser: false,
  remote: false,
  documents: false,
  writeMethods: false,
};

/**
 * 校验并归一 sidecar 上报的能力。
 *
 * 刻意不直接断言成 `SidecarCapabilities`：对端是另一个语言实现的进程，字段缺失或类型
 * 不对都该降级成「不可用」，而不是让一个断言崩在工具调用里。
 *
 * @param value - 握手帧里的 capabilities 原值
 * @returns 归一后的能力
 */
export function parseCapabilities(value: unknown): SidecarCapabilities {
  const parsed = CAPABILITIES_SCHEMA.safeParse(value);
  if (!parsed.success) {
    return EMPTY_CAPABILITIES;
  }
  const {
    scrapling,
    static: staticCapability,
    extract,
    browser,
    remote,
    documents,
    writeMethods,
    websocketGuard,
    version,
    proxy,
  } = parsed.data;
  return {
    scrapling,
    static: staticCapability,
    extract,
    browser,
    remote,
    documents,
    writeMethods,
    ...(websocketGuard === undefined ? {} : { websocketGuard }),
    ...(version === undefined ? {} : { version }),
    ...(proxy === undefined ? {} : { proxy }),
  };
}

/**
 * 这些方法的 `url` 只是解析基准，不是取回目标。
 *
 * `select` / `locate` / `links` 的 HTML 由调用方直接给，`url` 只当相对地址的 base 用 ——
 * 它既不做 DNS 解析也不连网，拿它过 SSRF 闸门等于把一次纯静态解析判地拒掉。
 * 反过来，其余方法的 `url` 都是真取回目标，照旧现场判定。
 */
const BASE_ONLY_METHODS: ReadonlySet<string> = new Set(["select", "locate", "links"]);

/**
 * 把模型交进来的每一个 URL 送去判，归一过的写进一份新的参数对象。
 *
 * crawl 的 payload 里 URL 不止一处：`url` 之外还有 `sitemapUrl`、`feedUrl`。只筛 `params.url`
 * 就等于让宿主这道闸门对后两者不存在，而 Python 那道只按地址判。顺序判、判否即止：一次拒绝
 * 之后不再为后面的 URL 做解析。
 *
 * @param params - 调用参数
 * @param gate - 单 URL 准入函数
 * @param method - sidecar 方法名；决定 `url` 是取回目标还是解析基准
 * @returns 归一后的参数对象
 */
async function gateRequestUrls(
  params: object,
  gate: (url: string) => Promise<string | undefined>,
  method: string,
): Promise<object> {
  const one = async (target: object, key: string): Promise<object> => {
    const value: unknown = Reflect.get(target, key);
    if (typeof value !== "string" || value.length === 0) {
      return target;
    }
    const normalized = await gate(value);
    // 闸门可能把 URL 归一过。判的和连的必须是同一个字符串，否则归一化就成了绕过的路子。
    // 换新的参数对象而不是就地改：params 可能是调用方复用的对象，就地改会把上一次的归一
    // 结果带进下一次调用。
    if (typeof normalized !== "string" || normalized === value) {
      return target;
    }
    return { ...target, [key]: normalized };
  };
  const start = BASE_ONLY_METHODS.has(method) ? params : await one(params, "url");
  const withSitemap = await one(start, "sitemapUrl");
  return one(withSitemap, "feedUrl");
}

/** sidecar 客户端。 */
export class SidecarClient {
  readonly #ctx: Context;
  readonly #options: SidecarOptions;
  readonly #pending = new Map<string, Pending>();
  readonly #readyWaiters: ReadyWaiter[] = [];

  #handle: SubprocessHandle | undefined;
  #stopPump: (() => void) | undefined;
  #capabilities: SidecarCapabilities | undefined;
  #starting: Promise<SidecarCapabilities> | undefined;
  #launchedKey: string | undefined;
  #guardEnvKey: string | undefined;
  #relaunching: Promise<void> | undefined;
  #guardSyncing: Promise<void> | undefined;
  #stopped = false;
  #nextId = 0;

  /**
   * @param ctx - 宿主上下文，必须已注入 subprocess 服务
   * @param options - 客户端参数
   */
  public constructor(ctx: Context, options: SidecarOptions) {
    this.#ctx = ctx;
    this.#options = options;
  }

  /** 握手后拿到的能力；未就绪为 undefined。 */
  public get capabilities(): SidecarCapabilities | undefined {
    return this.#capabilities;
  }

  /** 进程是否就绪。 */
  public get alive(): boolean {
    return this.#handle !== undefined && this.#capabilities !== undefined && !this.#stopped;
  }

  #log(line: string): void {
    try {
      this.#options.log?.(line);
    } catch {
      // gates-allow: 日志回调是调用方的代码，它抛在这里有两个坏处：stderr 的 data 监听没有包一层，抛出
      // 就是未捕获异常、掀翻宿主；而 #onFrame 里抛会被 pumpFrames 当成管道故障转交
      // onError，触发 #teardown 把整个进程拆掉。一句打印的 bug 不该带走所有在途请求。
    }
  }

  /** 写一整帧；管道写失败属于协议故障，仍走统一的进程回收。 */
  #writeFrame(stdin: Writable, frame: string, label: string): void {
    try {
      stdin.write(frame);
    } catch (error) {
      // gates-allow: 管道写失败交给统一的进程回收；#writeFrame 没有调用方等它返回值
      void this.#teardown(`failed to send ${label}: ${String(error)}`, "SIDECAR_CRASHED");
    }
  }

  /** 放弃所有在途请求：进程没了，继续等下去没有意义。 */
  #rejectAll(error: SidecarError): void {
    // 展开写法会被 unicorn/no-useless-spread 判成无用展开；Array.from 又是本条唯一接受的形态。
    // oxlint-disable-next-line unicorn/prefer-spread -- 与 no-useless-spread 互斥
    const entries = Array.from(this.#pending.values());
    for (const entry of entries) {
      SidecarClient.#settle(entry, error);
    }
    this.#pending.clear();
    while (this.#readyWaiters.length > 0) {
      this.#readyWaiters.shift()?.reject(error);
    }
  }

  static #settle(entry: Pending, error: SidecarError): void {
    if (entry.timer !== undefined) {
      clearTimeout(entry.timer);
      entry.timer = undefined;
    }
    entry.detachAbort?.();
    entry.detachAbort = undefined;
    entry.reject(error);
  }

  #routeResponse(frame: Record<string, unknown>): void {
    const rawId = frame["id"];
    if (typeof rawId !== "string") {
      this.#log("[sidecar] response frame without id");
      return;
    }
    const entry = this.#pending.get(rawId);
    if (entry === undefined) {
      this.#log(`[sidecar] response for unknown id ${rawId}`);
      return;
    }
    this.#pending.delete(rawId);
    // timeoutMs 为 null 的请求（爬虫这类量级不定的任务）没有定时器，这条分支真会走到，
    // 判空不可省。
    if (entry.timer !== undefined) {
      clearTimeout(entry.timer);
      entry.timer = undefined;
    }
    entry.detachAbort?.();
    entry.detachAbort = undefined;
    if (frame["ok"] === true) {
      entry.resolve(frame["result"]);
      return;
    }
    const rawError = frame["error"];
    const message = isRecord(rawError) ? rawError["message"] : undefined;
    const code =
      isRecord(rawError) && typeof rawError["code"] === "string"
        ? rawError["code"]
        : "SIDECAR_REQUEST_FAILED";
    const details =
      isRecord(rawError) && isRecord(rawError["details"]) ? rawError["details"] : undefined;
    entry.reject(new SidecarError(code, asText(message, "unknown sidecar error"), details));
  }

  #onFrame(line: string, origin: SubprocessHandle): void {
    let frame: Record<string, unknown>;
    try {
      frame = decodeFrame(line);
    } catch (error) {
      // 普通请求超时不再回收进程，坏帧若只被跳过，同一代后续请求会永远等不到配对响应。
      // 解码失败说明协议流已不可信，必须作废全部在途请求并换代；origin 防止旧代晚到事件
      // 误拆已经拉起的新一代。
      void this.#teardown(
        `sidecar frame decode failed: ${String(error)}`,
        "SIDECAR_CRASHED",
        origin,
      );
      return;
    }
    if (frame["event"] === "ready") {
      this.#readyWaiters.shift()?.resolve(frame);
      return;
    }
    if (typeof frame["event"] === "string") {
      // 非 ready 的事件帧（进度、心跳…）交给调用方，不进 pending 表。
      // 回调是调用方代码，它抛错只该记一条日志：pumpFrames 会把 onFrame 的异常转给
      // onError，而那一路会 `#teardown` 整个常驻进程 —— 一个回调 bug 不该带走所有
      // 在途请求。
      try {
        this.#options.onEvent?.(frame);
      } catch (error) {
        // gates-allow: 回调 bug 只记日志，不能带走常驻进程的在途请求
        this.#log(`[sidecar] onEvent handler threw: ${String(error)}`);
      }
      return;
    }
    this.#routeResponse(frame);
  }

  /**
   * 拆掉当前进程：所有在途请求作废。
   *
   * @param reason - 拆掉的原因，进日志与在途请求的错误消息
   * @param code - 在途请求拿到的错误码
   * @param origin - 触发这次拆除的子进程句柄。管道错误与退出通知都来自**某一个具体
   *   进程**，而这里会先 terminate 再 await waitForExit —— 这段让出执行权的窗口里，
   *   ensureStarted() 可能已经拉起新一代进程。旧代晚到的退出/管道事件若无条件拆除，
   *   就会把新进程连同它的在途请求一起带走。带上 origin，就只许拆自己那一代。
   */
  async #teardown(
    reason: string,
    code: SidecarErrorCode,
    origin?: SubprocessHandle,
  ): Promise<void> {
    if (origin !== undefined && this.#handle !== origin) {
      // #handle 已经被换成新一代（或已被本次拆除置空）—— 旧代的事件到此为止。
      this.#log(`[sidecar] ignoring stale teardown: ${reason}`);
      return;
    }
    this.#log(`[sidecar] teardown: ${reason}`);
    const child = this.#clearState(new SidecarError(code, reason));
    if (child === undefined) {
      return;
    }
    try {
      child.terminate();
      await child.waitForExit();
    } catch (error) {
      // gates-allow: terminate 失败只记日志，拆除流程仍要继续走完
      this.#log(`[sidecar] terminate failed: ${String(error)}`);
    }
  }

  /**
   * 清掉与「当前这一代进程」有关的全部簿记，并作废在途请求。
   *
   * 拆进程的两条路都走这里：`#teardown` 拆完还要 terminate，`dispose` 里进程已自行退出
   * 那一支只清不拆。清理项只住一处，将来加一位共享状态不会只改一侧。
   *
   * @param error - 交给每个在途请求与待握手的调用方的错误
   * @returns 被清掉的那一枚子进程句柄（没有进程时为 undefined）
   */
  #clearState(error: SidecarError): SubprocessHandle | undefined {
    this.#stopPump?.();
    this.#stopPump = undefined;
    const child = this.#handle;
    this.#handle = undefined;
    this.#capabilities = undefined;
    this.#starting = undefined;
    this.#launchedKey = undefined;
    this.#guardEnvKey = undefined;
    this.#rejectAll(error);
    return child;
  }

  /**
   * 等握手帧。
   *
   * @param timeoutMs - 最长等待毫秒数
   * @returns 握手帧
   */
  async #waitForReady(timeoutMs: number): Promise<Record<string, unknown>> {
    // 握手帧只会在未来某刻从流上到达：除先把 resolve/reject 拿到手，没有别的写法。
    // oxlint-disable-next-line promise/avoid-new
    return new Promise((resolve, reject) => {
      const waiter: ReadyWaiter = { resolve: noop, reject: noop };
      const timer = setTimeout(() => {
        const index = this.#readyWaiters.indexOf(waiter);
        // waiter 一定还在队列里（只有被兑现或被 reject 才会移除，而那两条路都会清掉
        // 这个定时器），所以走不到「找不到」那条分支。
        /* v8 ignore next 3 */
        if (index !== -1) {
          this.#readyWaiters.splice(index, 1);
        }
        // 握手超时要**先拆进程再拒**：子进程此刻还活着且没人管它，而 #capabilities 仍是
        // undefined，下一次 ensureStarted 会再 spawn 一个 —— 每次启动失败漏一个 Python
        // 进程。紧跟着的协议不匹配分支就是同一条序：先回收再拒。
        const reason = `no ready frame within ${timeoutMs}ms`;
        // 拆完再拒：调用方拿到的拒绝理由要与已经发生的回收对得上。
        void (async (): Promise<void> => {
          await this.#teardown(reason, "SIDECAR_HANDSHAKE_FAILED");
          reject(new SidecarError("SIDECAR_HANDSHAKE_FAILED", reason));
        })();
      }, timeoutMs);
      waiter.resolve = (frame) => {
        clearTimeout(timer);
        resolve(frame);
      };
      waiter.reject = (error) => {
        clearTimeout(timer);
        reject(error);
      };

      this.#readyWaiters.push(waiter);
    });
  }

  #isLiveGeneration(child: SubprocessHandle): boolean {
    return this.#handle === child && !this.#stopped;
  }

  async #spawnOnce(): Promise<SidecarCapabilities> {
    // 这里不再判 ctx.subprocess 是否存在：插件的 inject 里声明了 subprocess，
    // 没有对应 provider 时 apply 根本不会被调用。真要在单测里跑，就把一个假的
    // runtime 塞进注入的 ctx —— 那本来就是测试该做的事。
    const { subprocess } = this.#ctx;
    const pythonBin = readLiveString(this.#options.pythonBin);
    const cwd = readLiveString(this.#options.cwd);
    const graceMs = readLiveNumber(this.#options.graceMs);
    await this.#options.prepareCwd?.(cwd);
    const python = await subprocess.resolveExecutable(pythonBin);
    const spawnEnv: Readonly<Record<string, string>> =
      this.#options.env === undefined ? {} : readLiveEnv(this.#options.env);
    const guardEnv = this.#options.guardEnv?.();
    const child = subprocess.spawn({
      argv: [python, "-u", "-I", this.#options.bridgePath],
      cwd,
      stdio: { stdin: "pipe", stdout: "pipe", stderr: "pipe" },
      graceMs,
      // PYTHONUNBUFFERED 是冗余的（已传 -u），但多一道不依赖启动参数的保险。
      env: { PYTHONUNBUFFERED: "1", ...spawnEnv, ...guardEnv },
    });
    this.#handle = child;
    this.#launchedKey = launchFingerprint(pythonBin, cwd, spawnEnv);
    this.#guardEnvKey = guardEnv === undefined ? undefined : envFingerprint(guardEnv);

    const { stdin, stdout } = child;
    if (stdin === undefined || stdout === undefined) {
      await this.#teardown("sidecar stdio pipes were not created", "SIDECAR_UNAVAILABLE", child);
      throw new SidecarError("SIDECAR_UNAVAILABLE", "sidecar stdio pipes were not created");
    }
    // dispose() 可能正好落在 resolveExecutable 的 await 上跑完了：那时 #handle 还是空，
    // #teardown 拆不到任何东西，而这个进程刚出生就没人管了。补一道判定并立刻收掉它 ——
    // 否则每次「启动途中卸载」都会漏一个 Python 进程。
    if (this.#stopped) {
      child.terminate();
      await child.waitForExit();
      this.#handle = undefined;
      throw new SidecarError("SIDECAR_UNAVAILABLE", "sidecar client has been disposed");
    }
    // pumpFrames 是同步迭代器，没有可 await 的位置；两个回调位是它的既有契约。
    this.#stopPump = pumpFrames(
      stdout,
      (line) => {
        this.#onFrame(line, child);
      },
      // 管道报错、帧超限或帧处理抛错都归到这里。少一个 error 监听时这些都是未捕获异常，
      // 会直接掀翻宿主进程，所以这里把 sidecar 拆掉，并让在途请求以一个明确的错误收场。
      // oxlint-disable-next-line promise/prefer-await-to-callbacks -- 同步迭代器的回调契约
      (error: unknown) => {
        void this.#teardown(`sidecar stream failed: ${String(error)}`, "SIDECAR_CRASHED", child);
      },
    );
    child.stderr?.setEncoding("utf8");
    child.stderr?.on("data", (chunk: unknown) => {
      for (const line of String(chunk).split("\n")) {
        if (line.trim().length > 0) {
          this.#log(`[sidecar] ${line}`);
        }
      }
    });
    // stderr 与 stdin 同理：它们也是子进程管道，报错同样会变成未捕获异常。
    child.stderr?.on("error", (error: unknown) => {
      void this.#teardown(`sidecar stderr failed: ${String(error)}`, "SIDECAR_CRASHED", child);
    });
    stdin.on("error", (error: unknown) => {
      void this.#teardown(`sidecar stdin failed: ${String(error)}`, "SIDECAR_CRASHED", child);
    });
    // done 对「正常退出」与「被信号杀死」都 resolve（只有 spawn 失败才 reject）。两个
    // 出口都要收尾：只挂 catch 的话，sidecar 自行正常退出时 #handle 仍指着已死的进程、
    // #capabilities 仍是旧的，alive 继续报 true、ensureStarted() 也直接复用陈旧能力，
    // 在途请求只能各自等超时 —— timeoutMs 为 null 的爬虫请求则永远挂着。这里没有可 await
    // 的位置；两臂 then 的第二臂只接 done 自身的拒绝。
    // oxlint-disable-next-line promise/prefer-await-to-then promise/prefer-catch -- done 是故意不 await 的落定链
    void child.done.then(
      () => this.#teardown("sidecar exited", "SIDECAR_CLOSED", child),
      // oxlint-disable-next-line promise/prefer-await-to-callbacks -- done 的拒绝臂是 then 的回调位
      (error: unknown) =>
        this.#teardown(`sidecar exited: ${String(error)}`, "SIDECAR_CRASHED", child),
    );

    const ready = await this.#waitForReady(readLiveNumber(this.#options.handshakeTimeoutMs));
    // ready 的 Promise 兑现不会暂停同一 chunk 的后续帧；坏帧可能已经拆掉这一代，
    // 或 dispose 已经把它标记为停止。只有仍存活且仍是当前句柄的世代可以安装能力。
    if (!this.#isLiveGeneration(child)) {
      throw new SidecarError("SIDECAR_CRASHED", "sidecar handshake generation is no longer live");
    }
    if (ready["protocol"] !== PROTOCOL_VERSION) {
      const seen = asText(ready["protocol"], "unknown");
      await this.#teardown("protocol mismatch", "SIDECAR_PROTOCOL_MISMATCH", child);
      throw new SidecarError(
        "SIDECAR_PROTOCOL_MISMATCH",
        `sidecar speaks protocol ${seen}, host expects ${PROTOCOL_VERSION}`,
      );
    }
    this.#capabilities = parseCapabilities(ready["capabilities"]);
    return this.#capabilities;
  }

  /**
   * 确保进程就绪（必要时拉起）。
   *
   * `signal` 只用于「这次调用在启动前就已取消」的早退，**不传给 spawn**：进程是共享的，
   * 首个调用方的取消不能拆掉同一进程上所有并行请求；启动失败由 handshakeTimeoutMs 统一处理。
   *
   * @param signal - 取消信号
   * @returns 握手后的能力
   */
  public async ensureStarted(signal?: AbortSignal): Promise<SidecarCapabilities> {
    if (this.#stopped) {
      throw new SidecarError("SIDECAR_UNAVAILABLE", "sidecar client has been disposed");
    }
    if (signal?.aborted === true) {
      throw new SidecarError("SIDECAR_ABORTED", "sidecar start was aborted");
    }
    if (this.#capabilities !== undefined) {
      return this.#capabilities;
    }
    let starting = this.#starting;
    if (starting === undefined) {
      starting = this.#spawnOnce();
      this.#starting = starting;
    }
    try {
      return await starting;
    } finally {
      // 只清自己这一代：先前的 #teardown 或并发的 ensureStarted 可能已经把 #starting
      // 换成了新一代的 Promise。无条件置空会把那一代也清掉，第三个调用方于是再 spawn
      // 一个进程，而第二代的握手结果再没人复用。
      if (this.#starting === starting) {
        this.#starting = undefined;
      }
    }
  }

  /** 按当前读取器算启动键：解释器、工作目录与启动期环境变量。 */
  #launchKeyNow(): string {
    const env = this.#options.env === undefined ? {} : readLiveEnv(this.#options.env);
    return launchFingerprint(
      readLiveString(this.#options.pythonBin),
      readLiveString(this.#options.cwd),
      env,
    );
  }

  /**
   * 启动参数（解释器 / 工作目录 / 启动期环境变量）变了就把旧进程优雅收掉，下一拍按新参数拉起。
   *
   * 只在上一代已经完成握手后动手：握手途中的那一代交给 `ensureStarted` 自己收尾，
   * 硬拆会把并发启动方一起打断；握手结束后 `call` 会再比对一次启动键并换代。
   */
  async #ensureLaunchCurrent(): Promise<void> {
    const pending = this.#relaunching;
    if (pending !== undefined) {
      await pending;
      return;
    }
    const child = this.#handle;
    /* v8 ignore next 3 -- call 的 while 在 ensureStarted 返回后同步调用这里，#handle 已装、#starting 已清 */
    if (child === undefined || this.#starting !== undefined) {
      return;
    }
    const relaunching = this.#beginRelaunch(child);
    this.#relaunching = relaunching;
    await relaunching;
  }

  /**
   * 执行一次换代回收，并在落定后放行下一次换代。
   *
   * @param child - 要回收的那一代进程句柄
   */
  async #beginRelaunch(child: SubprocessHandle): Promise<void> {
    try {
      await this.#retireCurrent(child, "sidecar launch options changed");
    } finally {
      this.#relaunching = undefined;
    }
  }

  /**
   * 优雅回收当前进程：先发 shutdown 帧让 bridge 关掉浏览器会话，宽限期内没退再强杀。
   *
   * @param child - 要回收的那一代进程句柄
   * @param reason - 写进在途请求错误消息的原因
   */
  async #retireCurrent(child: SubprocessHandle, reason: string): Promise<void> {
    const graceMs = readLiveNumber(this.#options.graceMs);
    try {
      if (child.stdin !== undefined && !child.stdin.destroyed) {
        child.stdin.write(
          `${encodeFrame({
            id: DISPOSE_FRAME_ID,
            method: "shutdown",
            params: { graceMs },
          })}\n`,
        );
      }
    } catch {
      // gates-allow: 旧进程管道已经断了，直接落到下面的宽限等待与强杀。
    }
    // oxlint-disable-next-line promise/prefer-await-to-then promise/prefer-catch -- 成功与拒绝两臂都只表示进程已经退出，统一收成布尔
    const exited = child.done.then(
      () => true,
      () => true,
    );
    this.#clearState(new SidecarError("SIDECAR_CLOSED", reason));
    let timer: NodeJS.Timeout | undefined;
    // 宽限期等的是 setTimeout：只能先把 resolve 拿到手。
    // oxlint-disable-next-line promise/avoid-new
    const grace = new Promise<boolean>((resolve) => {
      timer = setTimeout(() => {
        resolve(false);
      }, graceMs);
    });
    const finished = await Promise.race([exited, grace]);
    clearTimeout(timer);
    if (finished) {
      return;
    }
    try {
      child.terminate();
      await child.waitForExit();
    } catch (error) {
      // gates-allow: 旧代已经不在服务任何请求，强杀失败只记日志。
      this.#log(`[sidecar] retire terminate failed: ${String(error)}`);
    }
  }

  /**
   * 把当前守卫配置热同步给运行中的 Python 进程。
   *
   * 只有 `guardEnv` 读取器存在时才做；同一拍并发调用共用一次同步，配置在同步途中又变了
   * 就再循环一轮，直到进程内的值与最新设置一致。
   *
   * @param options - 本次调用的取消信号
   */
  async #syncGuardEnv(options: CallOptions): Promise<void> {
    const reader = this.#options.guardEnv;
    if (reader === undefined) {
      return;
    }
    for (;;) {
      const env = reader();
      const wanted = envFingerprint(env);
      if (wanted === this.#guardEnvKey) {
        return;
      }
      let syncing = this.#guardSyncing;
      if (syncing === undefined) {
        syncing = this.#beginGuardSync(options, env, wanted);
        this.#guardSyncing = syncing;
      }
      // 每轮必须等上一次同步落定再按最新设置决定是否重发，不能并发。
      // oxlint-disable-next-line eslint/no-await-in-loop
      await syncing;
    }
  }

  /**
   * 发一次 guard.configure 并记录已同步的配置指纹。
   *
   * @param options - 本次调用的取消信号
   * @param env - 要下发的守卫环境变量
   * @param wanted - 这份环境变量的指纹
   */
  async #beginGuardSync(
    options: CallOptions,
    env: Readonly<Record<string, string>>,
    wanted: string,
  ): Promise<void> {
    try {
      await this.#request(
        "guard.configure",
        { env },
        {
          ...(options.signal === undefined ? {} : { signal: options.signal }),
          timeoutMs: readLiveNumber(this.#options.requestTimeoutMs),
        },
      );
      this.#guardEnvKey = wanted;
    } finally {
      this.#guardSyncing = undefined;
    }
  }

  /**
   * 发一个请求并等响应。
   *
   * @param method - 方法名
   * @param params - 参数对象
   * @param options - 超时与取消
   * @returns 对端的 result 原值（形状未经验证，调用方需自行校验）
   */
  public async call(
    method: string,
    params: object = {},
    options: CallOptions = {},
  ): Promise<unknown> {
    // URL 准入先于一切：判否就不必拉起子进程、更不必写管道。`select`/`locate`/`links`
    // 的 url 只是解析基准，放过它（见 BASE_ONLY_METHODS）。
    const gate = this.#options.urlGate;
    const outgoing = gate === undefined ? params : await gateRequestUrls(params, gate, method);
    await this.ensureStarted(options.signal);
    // 握手途中启动参数可能变化：ensureStarted 交回的可能是旧参代，先换代再发本次请求。
    while (this.#launchKeyNow() !== this.#launchedKey) {
      // 换代必须串行：先回收旧代，再拉起新一代，才能再比对启动键。
      // oxlint-disable-next-line eslint/no-await-in-loop
      await this.#ensureLaunchCurrent();
      // oxlint-disable-next-line eslint/no-await-in-loop
      await this.ensureStarted(options.signal);
    }
    await this.#syncGuardEnv(options);
    return this.#request(method, outgoing, options);
  }

  /**
   * 在当前已就绪的进程上发一帧并等配对响应（不做准入、启动与配置同步）。
   *
   * @param method - 方法名
   * @param params - 参数对象
   * @param options - 超时与取消
   * @returns 响应 result 原值
   */
  async #request(method: string, params: object, options: CallOptions): Promise<unknown> {
    const stdin = this.#handle?.stdin;
    // ensureStarted 成功即意味着 spawn 时拿到了管道（缺管道它自己就抛了），
    // 所以这里只是类型收窄用的兜底，运行期到不了。
    /* v8 ignore next 3 */
    if (stdin === undefined) {
      throw new SidecarError("SIDECAR_UNAVAILABLE", "sidecar is not running");
    }
    this.#nextId += 1;
    const id = `h${this.#nextId}`;
    // `??` 会把 null 也替换掉，于是「本次不设超时」变成用默认值 —— 必须判 undefined。
    const timeoutMs =
      options.timeoutMs === undefined
        ? readLiveNumber(this.#options.requestTimeoutMs)
        : options.timeoutMs;
    // 先编码再落表：encodeFrame 对不可序列化的 params（循环引用、BigInt 之类）会抛
    // FrameError。若先登记了 pending 条目，那个条目就没有任何人会回收 —— 只能等各自
    // 的超时，而 timeoutMs 为 null 的爬虫请求会永久留在 #pending 里。
    const frame = `${encodeFrame({ id, method, params })}\n`;
    const cancelFrame = `${encodeFrame({
      id: `cancel:${id}`,
      method: "cancel",
      params: { id },
    })}\n`;
    let wroteRequest = false;

    // 请求/响应的本质是 deferred：靠 id 把响应接回去，只能事先拿住 resolve/reject。
    // oxlint-disable-next-line promise/avoid-new
    const settled = new Promise<unknown>((resolve, reject) => {
      const entry: Pending = {
        resolve,
        reject,
        cancel: () => {
          this.#writeFrame(stdin, cancelFrame, `cancel for ${method}`);
        },
        timer: undefined,
        detachAbort: undefined,
      };
      // 先落表再挂中止钩子。顺序反了的话，「信号进来时就已中止」这条同步路径会先跑完
      // failRequest() 把表清空，然后这一行又把已经结清的 entry 塞回表里。
      this.#pending.set(id, entry);

      const { signal } = options;

      // 只作废这一个请求：先摘 pending，再通知 Python 取消。被放弃的请求仍可能跑完；
      // 它的回帧按 id 配对，而那个 id 已从表里摘掉，于是不会串到别的请求上。
      const failRequest = (code: SidecarErrorCode, message: string): void => {
        this.#pending.delete(id);
        SidecarClient.#settle(entry, new SidecarError(code, message));
        if (wroteRequest) {
          entry.cancel();
        }
      };

      // null = 本次不设超时（爬虫这类量级不定的任务）。写成 `timeoutMs ?? 0` 会立刻超时。
      if (timeoutMs !== null) {
        entry.timer = setTimeout(() => {
          // 普通超时只结算当前请求并发送 cancel；协议/管道/崩溃才回收共享进程。
          failRequest("SIDECAR_TIMEOUT", `${method} timed out after ${timeoutMs}ms`);
        }, timeoutMs);
      }

      if (signal !== undefined) {
        const onAbort = (): void => {
          failRequest("SIDECAR_ABORTED", `${method} was aborted`);
        };
        if (signal.aborted) {
          onAbort();
        } else {
          signal.addEventListener("abort", onAbort, { once: true });
          entry.detachAbort = () => {
            signal.removeEventListener("abort", onAbort);
          };
        }
      }
    });

    // 已经中止的那一次在上面就已经从表里摘掉了：请求根本没发出去，请求帧与 cancel 帧
    // 都不该写进管道。
    if (!this.#pending.has(id)) {
      return settled;
    }

    // 一次 write 送完整的一行。Node 的 Writable.write 在同一 tick 内不会与别的 write
    // 交错，所以并发调用各自 write 也不会把两帧拼在一起。
    // write 在管道已销毁/已 end 时会同步抛：那时这条以及其它在途条目都等不到回帧，
    // 只能在这里主动回收（#teardown 里的 #rejectAll 会把它们一起结清）。
    if (stdin.destroyed) {
      void this.#teardown(`failed to send ${method}: stdin is gone`, "SIDECAR_CRASHED");
      return settled;
    }
    wroteRequest = true;
    this.#writeFrame(stdin, frame, method);
    return settled;
  }

  /**
   * 停掉 sidecar：先给一次优雅收场的机会，等不到再强杀。
   *
   * 优雅路径向 stdin 写一帧 ``shutdown``：bridge 先应答、再等在途请求收尾、然后显式
   * 关掉全部会话 —— 浏览器是独立进程，不显式关就会活过 sidecar 本身，全靠「进程树随
   * 父进程消亡」兜底是拿不到确定的。宽限期内没退（进程卡死、管道已断）才走 terminate。
   * 帧里带 ``graceMs``：那是本端真正会等的毫秒数，bridge 按它分配 drain / 关爬虫 /
   * 关会话的预算；不带的话对端只能按自己的旧默认（10s）等，会比这里的 5s 更晚收完。
   * 旧版 bridge 忽略这个字段，行为与改动前一致。
   * 崩溃路径的 #teardown 不走这套：出错时进程多半已经没救，快速击杀优先。
   */
  public async dispose(): Promise<void> {
    if (this.#stopped) {
      return;
    }
    this.#stopped = true;
    const graceMs = readLiveNumber(this.#options.graceMs);
    const child = this.#handle;
    if (child?.stdin !== undefined) {
      try {
        child.stdin.write(
          `${encodeFrame({
            id: DISPOSE_FRAME_ID,
            method: "shutdown",
            params: { graceMs },
          })}\n`,
        );
      } catch {
        // gates-allow: 管道已断（进程刚死）：写不进去就算了，下面的等待会立刻见分晓。
      }
      // done 对「正常退出」与「被信号杀死」都 resolve，reject 只留给 spawn 失败 ——
      // 两边都按「进程没了」处理，退出形态由调用方（测试）另行断言。这里同样没有可 await
      // 的位置，两臂 then 的第二臂只接 done 自身的拒绝。
      // oxlint-disable-next-line promise/prefer-await-to-then promise/prefer-catch -- done 是故意不 await 的落定链
      const exited = child.done.then(
        () => true,
        () => true,
      );
      let timer: NodeJS.Timeout | undefined;
      // 宽限期等的是 setTimeout：同样只能先把 resolve 拿到手。
      // oxlint-disable-next-line promise/avoid-new
      const grace = new Promise<boolean>((resolve) => {
        timer = setTimeout(() => {
          resolve(false);
        }, graceMs);
      });
      const finished = await Promise.race([exited, grace]);
      clearTimeout(timer);
      if (finished) {
        // 进程自己退了：补齐与 #teardown 相同的簿记（同一个 #clearState），但不再对已死的进程 terminate。
        this.#clearState(new SidecarError("SIDECAR_CLOSED", "client disposed"));
        return;
      }
    }
    await this.#teardown("client disposed", "SIDECAR_CLOSED");
  }
}

/**
 * 建立一个 sidecar 客户端。
 *
 * 进程**惰性**拉起：第一次 `ensureStarted` 才 spawn，所以插件仅仅被加载不会凭空多出
 * 一个 Python 进程。
 *
 * @param ctx - 宿主上下文，必须已注入 subprocess 服务
 * @param options - 客户端参数
 * @returns 客户端
 */
export function createSidecar(ctx: Context, options: SidecarOptions): SidecarClient {
  return new SidecarClient(ctx, options);
}

/**
 * 造一个文案已带 `CODE: ` 前缀的 sidecar 错误（幂等）。
 *
 * 模型可见的失败文本必须是 `CODE: message`：`SidecarError.code` 只存在于对象上，不进
 * 文案就等于模型永远看不见它，而按码分支（`BAD_ARGS` 改参数、`URL_BLOCKED` 换目标、
 * `NO_SUCH_SESSION` 重开会话）正是它该做的事。已经拼过前缀的不再拼 —— 重复前缀会让
 * 作业结算行出现 `BAD_ARGS: BAD_ARGS:` 这种噪音。
 *
 * @param code - 机器可读错误码
 * @param message - 人读信息（可已带 `CODE: ` 前缀）
 * @param options - 承载 `cause` 的选项包
 * @param details - 可选的机器可读细节
 * @returns 文案以 `CODE: ` 开头的错误
 */
export function sidecarErrorWithCode(
  code: SidecarErrorCode,
  message: string,
  details: Record<string, unknown> = {},
  options?: ErrorOptions,
): SidecarError {
  const prefixed = message.startsWith(`${code}: `);
  return new SidecarError(code, prefixed ? message : `${code}: ${message}`, details, options);
}

/**
 * 调 sidecar 的唯一一层：把对端（或测试替身）的错误归一成 `CODE: message` 后上抛。
 *
 * 没有 code 的错误原样上抛，不编一个假码。工具层与浏览器工具一律经这里调
 * `client.call` —— 各写一份归一逻辑，迟早有一处忘了加前缀。
 *
 * @param client - sidecar 客户端
 * @param method - sidecar 方法名
 * @param params - 参数对象
 * @param options - 超时与取消
 * @returns 对端的 result 原值（形状未经验证，调用方需自行校验）
 */
export async function callSidecar(
  client: SidecarClient,
  method: string,
  params: object = {},
  options: CallOptions = {},
): Promise<unknown> {
  try {
    return await client.call(method, params, options);
  } catch (error) {
    if (error instanceof SidecarError) {
      throw sidecarErrorWithCode(error.code, error.message, error.details, { cause: error });
    }
    throw error;
  }
}

export { SidecarError } from "./sidecar-error.ts";
export type { SidecarErrorCode } from "./sidecar-error.ts";
