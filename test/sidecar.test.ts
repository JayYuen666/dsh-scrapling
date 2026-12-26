// dsh-scrapling/test/sidecar.test.ts —— sidecar 客户端。
//
// 两组用例：纯本地的假 runtime —— 覆盖协议错误、握手失败、超时、取消、销毁这些不该依赖
// 真实进程的路径，且跑得快、失败定位准；以及真进程 —— 用 node:child_process 顶替
// ctx.subprocess，真的把 py/bridge.py 拉起来，验证两端的协议真的对得上。浏览器与
// Scrapling 不在（安装与否由用户决定），所以只断言握手能力与不依赖浏览器的方法。

import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { Readable, Writable } from "node:stream";
import type { Context } from "@deepseek-ai/cordis";
import { afterEach, describe, expect, it } from "vitest";
import {
  createSidecar,
  PROTOCOL_VERSION,
  SidecarClient,
  parseCapabilities,
} from "../lib/sidecar.ts";
import type { SidecarOptions } from "../lib/sidecar.ts";
import { asText, SidecarError } from "../lib/sidecar-error.ts";
import { LOCAL_PYTHON } from "./python-bin.ts";

/**
 * 空的流钩子。Node 的 Readable.read 必须返回 void，写成箭头函数返回 undefined 会被
 * no-useless-undefined 判掉 —— 那条规则在这里是对的，签名确实要 void。
 */
function noop(): void {
  // 故意什么都不做。
}

const REPO = path.resolve(import.meta.dirname, "..");
const BRIDGE = path.join(REPO, "py", "bridge.py");

/** 一个假的子进程句柄，形状对齐 SubprocessHandle 的用到部分。 */
interface FakeHandle {
  stdin: Writable | undefined;
  stdout: Readable | undefined;
  stderr: Readable;
  done: Promise<{ exitCode: number | null; signal: NodeJS.Signals | null }>;
  terminate: () => void;
  waitForExit: () => Promise<boolean>;
}

const readyFrame = (): Record<string, unknown> => ({
  event: "ready",
  protocol: PROTOCOL_VERSION,
  capabilities: { scrapling: true, static: true, extract: true, browser: false, documents: true },
});

/** 假 runtime 的可调项。 */
interface FakeBehaviour {
  /** 握手帧；null 表示不发握手。 */
  ready?: Record<string, unknown> | null;
  /** 启动时一次推送的完整文本；用于让握手帧与后续帧落在同一个 chunk。 */
  startupChunk?: string;
  /** 启动 chunk 推送后立即执行，用来把卸载排进握手 continuation 之前。 */
  afterStartupChunk?: () => void;
  /** 每收到一个 id，回什么帧。 */
  reply?: (id: string, method: string) => Record<string, unknown> | null;
  /** 每收到一个 id，额外往 stdout 推的原始行（用来喂坏帧与无 id 帧）。 */
  rawReply?: (id: string) => string[] | undefined;
  /** 每收到一帧就报一次，用于断言真正发往子进程的载荷。 */
  onFrame?: (frame: { id: string; method: string; params?: Record<string, unknown> }) => void;
  /** spawn 时不给管道，模拟 provider 配错。 */
  noStdio?: boolean;
  /** waitForExit 是否抛错，模拟终止失败。 */
  failExit?: boolean;
  /** 让 done 以 reject 落地，模拟进程异常退出。 */
  crashOnExit?: boolean;
  /** 在 spawn 之前卡住一段时间，用来把 dispose 挤进启动途中那个窗口。 */
  spawnDelayMs?: number;
  /**
   * 这一代的 `done` 等这一位兑现之后才落地。用来把「旧代退出」显式排到测试观察到
   * 新一代已经拉起来之后 —— 那正是旧代事件误拆新进程的时序，靠毫秒猜不稳。
   */
  exitGate?: Promise<unknown>;
  /** `waitForExit` 等这一位兑现才返回，把新一代的 spawn 挤进旧代拆除的窗口里。 */
  reapGate?: Promise<unknown>;
  /** 记录每次 spawn 收到的参数（argv / cwd / env 等），用于断言热改后拉到了新参数。 */
  onSpawn?: (options: unknown) => void;
  /** 收到指定方法的帧时让 stdin.write 抛出，模拟旧代管道已经断掉。 */
  throwOnMethod?: string;
  /** 让 stdin.write 同步抛错（比 _write 回调里的错误更贴近已销毁的管道）。 */
  throwOnWrite?: boolean;
  /** 收到 shutdown 帧后让 stdout 结束（模拟 bridge 应答后自行退出）。 */
  exitOnShutdown?: boolean;
}

/** 每条用例记录「拉起过几代进程、最新那一代是哪枚 handle」的那只袋子。 */
interface SpawnedHandle {
  count: number;
  last?: FakeHandle;
}

const fakeCtx = (behaviour: FakeBehaviour, spawned: SpawnedHandle): unknown => ({
  subprocess: {
    resolveExecutable: async (command: string): Promise<string> => {
      if (behaviour.spawnDelayMs !== undefined) {
        await delay(behaviour.spawnDelayMs);
      }
      return command;
    },
    spawn: (spawnOptions?: unknown): FakeHandle => {
      behaviour.onSpawn?.(spawnOptions);
      spawned.count += 1;
      const stdout = new Readable({ read: noop });
      const stderr = new Readable({ read: noop });
      // 终止后再 push 会抛 ERR_STREAM_PUSH_AFTER_EOF；队列里的微任务可能晚于 terminate
      // 落地，所以这里统一挡一道。
      let closed = false;
      const push = (line: string): void => {
        if (!closed) {
          stdout.push(line);
        }
      };
      // 握手帧在 **spawn 之后立刻**发出，而不是等第一次写 —— 对端也是这么做的，
      // 而且 ensureStarted() 这一路本来就不会写任何东西。
      const ready = behaviour.ready === undefined ? readyFrame() : behaviour.ready;
      if (behaviour.startupChunk !== undefined) {
        queueMicrotask(() => {
          push(behaviour.startupChunk!);
          behaviour.afterStartupChunk?.();
        });
      } else if (ready !== null) {
        queueMicrotask(() => {
          push(`${JSON.stringify(ready)}\n`);
        });
      }
      // type-escape: 只提供 stdin.write/destroyed/on 三枚成员模拟断管道，其余 Writable 面与本用例无关
      const throwingStdin = {
        destroyed: false,
        write: (): boolean => {
          throw new Error("pipe is gone");
        },
        on: (): unknown => throwingStdin,
      } as unknown as Writable;
      const stdin =
        behaviour.throwOnWrite === true
          ? throwingStdin
          : new Writable({
              write: (chunk, _encoding, done) => {
                done();
                try {
                  const frame = JSON.parse(String(chunk).trim()) as {
                    id: string;
                    method: string;
                    params?: Record<string, unknown>;
                  };
                  if (
                    behaviour.throwOnMethod !== undefined &&
                    frame.method === behaviour.throwOnMethod
                  ) {
                    throw new Error("pipe is gone");
                  }
                  if (behaviour.exitOnShutdown === true && frame.method === "shutdown" && !closed) {
                    closed = true;
                    queueMicrotask(() => {
                      stdout.resume();
                      stdout.push(null);
                    });
                  }
                  behaviour.onFrame?.(frame);
                  for (const raw of behaviour.rawReply?.(frame.id) ?? []) {
                    queueMicrotask(() => {
                      push(raw);
                    });
                  }
                  const answer = behaviour.reply?.(frame.id, frame.method);
                  if (answer !== undefined && answer !== null) {
                    queueMicrotask(() => {
                      push(`${JSON.stringify(answer)}\n`);
                    });
                  }
                } catch {
                  // gates-allow: 故意发坏帧的用例不处理。
                }
              },
            });
      const handle: FakeHandle = {
        stdin: behaviour.noStdio === true ? undefined : stdin,
        stdout: behaviour.noStdio === true ? undefined : stdout,
        stderr,
        // once() 是官方的事件转 promise 工具；这里再用 async 包一层是因为这个 promise
        // 存进句柄而不是当场 await，.then 链会被 prefer-await-to-then 判掉。
        done: (async (): Promise<{ exitCode: number; signal: null }> => {
          await once(stdout, "end");
          if (behaviour.exitGate !== undefined) {
            await behaviour.exitGate;
          }
          if (behaviour.crashOnExit === true) {
            throw new Error("sidecar died");
          }
          return { exitCode: 0, signal: null };
        })(),
        terminate: (): void => {
          if (!closed) {
            closed = true;
            stdout.push(null);
          }
        },
        waitForExit: async (): Promise<boolean> => {
          if (behaviour.reapGate !== undefined) {
            await behaviour.reapGate;
          }
          if (behaviour.failExit === true) {
            throw new Error("cannot reap");
          }
          return true;
        },
      };
      spawned.last = handle;
      return handle;
    },
  },
});

const okReply = (id: string): Record<string, unknown> => ({ id, ok: true, result: { pong: true } });

/** 闸门用例里反复出现的两个 URL，提出来免得 sonarjs 当重复字面量报。 */
const PUBLIC_URL = "http://93.184.216.34";
const NORMALIZED_URL = "http://93.184.216.34/normalized";
const PRIVATE_SITEMAP = "http://127.0.0.1/sitemap.xml";
const RAW_SITEMAP = "http://93.184.216.34/sitemap.xml?raw=1";
const NORMALIZED_SITEMAP = "http://93.184.216.34/sitemap.xml";

function options(overrides: Partial<SidecarOptions> = {}): SidecarOptions {
  // 这两个默认值只服务于下面「真实 python 进程」那组用例（其余用例都显式传 80 / 5000
  // 这类小值做超时断言）。真实进程冷启动要 import scrapling 并探浏览器，安静机器上就要
  // 一秒以上；并发或机器一忙还能再涨数倍，贴着基配置的 testTimeout 给就会随缘超时。
  // 放宽这两个值不影响任何超时语义断言：那几条用例传的是自己的小值。
  return {
    pythonBin: "python3",
    bridgePath: BRIDGE,
    cwd: REPO,
    handshakeTimeoutMs: 15_000,
    requestTimeoutMs: 15_000,
    graceMs: 100,
    ...overrides,
  };
}

/** 本文件里活到当前的客户端；用例自己 dispose 之外的兜底靠这张表。 */
const live: SidecarClient[] = [];

/** 收尾那条用例读的帧记录：由「不 dispose」那条上的客户端在 afterEach 里填。 */
const drainedFrames: string[] = [];

/**
 * 建一个客户端并登记进 `live`。
 *
 * 用例结尾那句 `await client.dispose()` 只在自己没抛错时才跑到：断言一红，假 handle、
 * 计时器与（那组真进程用例的）Python 子进程就留给后面的用例和 CI 的进程树。登记之后由
 * 下面的 `afterEach` 接手清理。`dispose()` 自己有 `#stopped` 判重，两处都调没有副作用，
 * 所以用例内那句照旧保留 —— 有几条断言的就是「调完之后再调仍然安静」。
 *
 * @param runtime - 交给客户端的 runtime 上下文（这里是假 ctx 或真 ctx）
 * @param config - 客户端配置
 * @returns 已登记的客户端
 */
function makeClient(runtime: Context, config: SidecarOptions): SidecarClient {
  const client = new SidecarClient(runtime, config);
  live.push(client);
  return client;
}

/** 把上一条用例遗留的客户端收干净：断言抛错时，用例自己那句 dispose 不会跑到。 */
async function drainLive(): Promise<void> {
  await Promise.all(live.splice(0).map((client) => client.dispose()));
}

describe("asText", () => {
  it("非空白字符串原样返回；空白串算取不到，落兜底", () => {
    expect(asText("boom", "fallback")).toBe("boom");
    expect(asText("  spaced  ", "fallback")).toBe("  spaced  ");
    expect(asText("", "fallback")).toBe("fallback");
    expect(asText("   ", "fallback")).toBe("fallback");
  });

  it("原始类型保留原文，对象与缺失落兜底", () => {
    expect(asText(42, "fallback")).toBe("42");
    expect(asText(true, "fallback")).toBe("true");
    expect(asText(1n, "fallback")).toBe("1");
    expect(asText({ message: "m" }, "fallback")).toBe("fallback");
    expect(asText(undefined, "fallback")).toBe("fallback");
  });
});

describe("错误类的参数位（SidecarError）", () => {
  it("只带 details 时不必给 cause 占位，两位也不会互相吞掉", () => {
    // `ErrorOptions` 只有一个可选成员，`Record<string, unknown>` 赋得进去：两位一旦记反，
    // 编译器不报错，details 会被当成 cause 静默吞掉。所以签名把 details 排在前，这里钉住。
    const error = new SidecarError("ACTION_FAILED", "动作失败", { index: 2 });

    expect(error.details).toStrictEqual({ index: 2 });
    expect(error.cause).toBeUndefined();

    const withCause = new SidecarError("ACTION_FAILED", "动作失败", { index: 3 }, { cause: "raw" });

    expect(withCause.details).toStrictEqual({ index: 3 });
    expect(withCause.cause).toBe("raw");
  });

  it("details 是冻结的快照，调用方事后改原对象改不到这条错误", () => {
    // `readonly details` 只保护绑定：不冻结时，错误对象在宿主那里是不可变快照
    // （持久化、日志、模型侧按 code 分流），而这里却跟着调用方手上的对象一起变。
    const source: Record<string, unknown> = { index: 7 };
    const error = new SidecarError("ACTION_FAILED", "动作失败", source);
    source["index"] = 99;

    expect(error.details).toStrictEqual({ index: 7 });
    expect(Object.isFrozen(error.details)).toBe(true);
  });

  it("是宿主的 HarnessError 子类，code 由父类持有（宿主靠 instanceof 认出它）", async () => {
    // 这一格是「错误码到得了模型面前」的唯一判据。宿主的
    // `packages/core/tools/src/pipeline.ts#errorInfo` 判的是
    // `error instanceof HarnessError`，判不中就整块丢掉 `ToolFailure.info`——
    // 本类自带的 code 会静默消失，而界面上只看得到一句 message。
    //
    // 断言用的 `HarnessError` 必须来自**宿主那份模块**：若哪天有人把
    // `@deepseek-ai/dsh-error` 从 peer 挪回 devDependencies，构建会把它内联进
    // host.js，于是本文件 import 到的是产物里那个另一个类，`instanceof` 恒为 false ——
    // 这条用例会立刻红，正是它要守的东西。
    const { HarnessError } = (await import("@deepseek-ai/dsh-error")) as {
      HarnessError: new (
        message: string,
        code: string,
        options?: ErrorOptions,
      ) => Error & { readonly code: string };
    };
    const error = new SidecarError("URL_BLOCKED", "拒了", { url: "https://x" });

    expect(error).toBeInstanceOf(HarnessError);
    expect(error.code).toBe("URL_BLOCKED");
    // name 是本类自己的：宿主记录 `{ name, code }` 时 name 取这个名字，而不是 "HarnessError"。
    expect(error.name).toBe("SidecarError");
    expect(error.message).toBe("拒了");
  });
});

describe("parseCapabilities", () => {
  it("只认真布尔，缺字段与非对象都降级成不可用", () => {
    expect(parseCapabilities({ scrapling: true, static: "yes", browser: 1 })).toStrictEqual({
      scrapling: true,
      static: false,
      extract: false,
      browser: false,
      remote: false,
      documents: false,
      writeMethods: false,
    });
  });

  it("非对象给全不可用而不是抛", () => {
    expect(parseCapabilities("nope").scrapling).toBe(false);
    expect(parseCapabilities(null).scrapling).toBe(false);
  });

  it("documents 只认真布尔，缺报时降级为 false", () => {
    expect(parseCapabilities({ documents: true }).documents).toBe(true);
    expect(parseCapabilities({ documents: "yes" }).documents).toBe(false);
    expect(parseCapabilities({}).documents).toBe(false);
  });

  it("remote 只认真布尔，缺报时降级为 false", () => {
    expect(parseCapabilities({ remote: true }).remote).toBe(true);
    expect(parseCapabilities({ remote: "yes" }).remote).toBe(false);
    expect(parseCapabilities({}).remote).toBe(false);
  });

  it("版本号只在是字符串时带上", () => {
    expect(parseCapabilities({ version: "0.5" }).version).toBe("0.5");
    expect(parseCapabilities({ version: 15 }).version).toBeUndefined();
  });

  it("能力报告的 websocketGuard 只在真布尔时带上，缺字段与非布尔都不带这一位", () => {
    expect(parseCapabilities({ websocketGuard: true }).websocketGuard).toBe(true);
    expect(parseCapabilities({ websocketGuard: false }).websocketGuard).toBe(false);
    expect(parseCapabilities({ websocketGuard: "yes" }).websocketGuard).toBeUndefined();
    expect(parseCapabilities({}).websocketGuard).toBeUndefined();
  });

  it("写方法与出口代理如实上报（代理形状不对就不带这一项）", () => {
    expect(
      parseCapabilities({
        scrapling: true,
        writeMethods: true,
        proxy: { configured: true, source: "settings", server: "http://127.0.0.1:7890" },
      }),
    ).toStrictEqual({
      scrapling: true,
      static: false,
      extract: false,
      browser: false,
      remote: false,
      documents: false,
      writeMethods: true,
      proxy: { configured: true, source: "settings", server: "http://127.0.0.1:7890" },
    });

    const malformed: unknown[] = [
      undefined,
      "nope",
      { configured: "yes", source: "settings", server: "x" },
      { configured: true, source: 7, server: "x" },
      { configured: true, source: "settings" },
    ];
    for (const proxy of malformed) {
      expect(parseCapabilities({ proxy }).proxy).toBeUndefined();
    }
  });
});

describe("sidecar client 与假 runtime", () => {
  afterEach(drainLive);

  it("握手后拿到能力，并把请求结果原样返回", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({ reply: okReply }, spawned) as never, options());
    const caps = await client.ensureStarted();

    expect(caps.scrapling).toBe(true);
    expect(caps.documents).toBe(true);
    expect(client.alive).toBe(true);
    expect(spawned.count).toBe(1);
    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });

    await client.dispose();
  });

  it("闸门交回归一串时，发往子进程的是归一串而不是入参", async () => {
    const sent: (string | undefined)[] = [];
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      fakeCtx(
        {
          reply: okReply,
          onFrame: (frame) => {
            sent.push(frame.params?.["url"] as string | undefined);
          },
        },
        spawned,
      ) as never,
      options({ urlGate: async () => NORMALIZED_URL }),
    );
    await client.ensureStarted();
    const params = { url: PUBLIC_URL, extra: 1 };
    await client.call("fetch", params);

    expect(sent).toStrictEqual([NORMALIZED_URL]);
    // 调用方可能复用同一个 params 对象发多次，就地改会把上一次的归一结果带进下一次。
    expect(params).toStrictEqual({ url: PUBLIC_URL, extra: 1 });

    await client.dispose();
  });

  it("闸门交回与入参相同的串时沿用原串", async () => {
    const sent: (string | undefined)[] = [];
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      fakeCtx(
        {
          reply: okReply,
          onFrame: (frame) => {
            sent.push(frame.params?.["url"] as string | undefined);
          },
        },
        spawned,
      ) as never,
      // 原样交回是自定义闸门最常见的写法：判过就放行，不做归一化。
      options({ urlGate: async (url: string): Promise<string | undefined> => url }),
    );
    await client.ensureStarted();
    await client.call("fetch", { url: PUBLIC_URL });

    expect(sent).toStrictEqual([PUBLIC_URL]);

    await client.dispose();
  });

  it("crawl 的 sitemapUrl 与 feedUrl 同样过闸门，判否就不写管道", async () => {
    const seen: string[] = [];
    const sent: (Record<string, unknown> | undefined)[] = [];
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      fakeCtx(
        {
          reply: okReply,
          onFrame: (frame) => {
            sent.push(frame.params);
          },
        },
        spawned,
      ) as never,
      options({
        urlGate: async (url: string): Promise<string> => {
          seen.push(url);
          if (url === PRIVATE_SITEMAP) {
            throw new SidecarError("URL_BLOCKED", `${url}: refused by the host URL gate`);
          }
          return url;
        },
      }),
    );
    await client.ensureStarted();

    await expect(
      client.call("crawl.run", {
        url: PUBLIC_URL,
        sitemapUrl: PRIVATE_SITEMAP,
        feedUrl: NORMALIZED_SITEMAP,
      }),
    ).rejects.toMatchObject({ code: "URL_BLOCKED" });
    expect(seen).toStrictEqual([PUBLIC_URL, PRIVATE_SITEMAP]);
    expect(sent).toStrictEqual([]);

    await client.dispose();
  });

  it("select/locate/links 的 url 只当基准：不过 DNS/私网判定", async () => {
    // extract 的 html 是调用方自己给的，url 只是解析相对链接的基准；为它做一次主机
    // 解析会把一个纯本地操作变成需要联网、还会被私网拦截的操作。
    const seen: string[] = [];
    const sent: (Record<string, unknown> | undefined)[] = [];
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      fakeCtx(
        {
          reply: okReply,
          onFrame: (frame) => {
            sent.push(frame.params);
          },
        },
        spawned,
      ) as never,
      options({
        urlGate: async (url: string): Promise<string> => {
          seen.push(url);
          if (url.startsWith("http://127.0.0.1")) {
            throw new SidecarError("URL_BLOCKED", `${url}: refused`);
          }
          return url;
        },
      }),
    );
    await client.ensureStarted();
    const params = { html: "<p>x</p>", url: "http://127.0.0.1:3080/local-only" };
    await client.call("select", params);
    await client.call("locate", params);
    await client.call("links", params);

    expect(seen).toStrictEqual([]);
    expect(sent[0]).toStrictEqual(params);
    expect(sent[1]).toStrictEqual(params);
    expect(sent[2]).toStrictEqual(params);
    // 非基准类的调用照旧过闸门：静态抓取真的要去打那个地址。
    await expect(client.call("fetch", { url: PRIVATE_SITEMAP })).rejects.toMatchObject({
      code: "URL_BLOCKED",
    });

    await client.dispose();
  });

  it("select 帧上若另带 sitemapUrl/feedUrl，这两个仍要过闸门", async () => {
    // 只有顶层 url 是「基准」；其它 URL 字段一律是 sidecar 会真去请求的目标。
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      fakeCtx({ reply: okReply }, spawned) as never,
      options({
        urlGate: async (url: string): Promise<string> => {
          if (url === PRIVATE_SITEMAP) {
            throw new SidecarError("URL_BLOCKED", `${url}: refused`);
          }
          return url;
        },
      }),
    );
    await client.ensureStarted();

    await expect(
      client.call("select", { html: "<p>x</p>", url: PUBLIC_URL, sitemapUrl: PRIVATE_SITEMAP }),
    ).rejects.toMatchObject({ code: "URL_BLOCKED" });

    await client.dispose();
  });

  it("闸门归一化嵌套 URL 后，发往子进程的是归一串而不是入参", async () => {
    const sent: (Record<string, unknown> | undefined)[] = [];
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      fakeCtx(
        {
          reply: okReply,
          onFrame: (frame) => {
            sent.push(frame.params);
          },
        },
        spawned,
      ) as never,
      // 归一化按 URL 给：起始页原样，sitemap 换成归一串。判的和连的必须是同一串。
      options({
        urlGate: async (url: string): Promise<string> =>
          url === RAW_SITEMAP ? NORMALIZED_SITEMAP : url,
      }),
    );
    await client.ensureStarted();
    const params = { url: PUBLIC_URL, sitemapUrl: RAW_SITEMAP };
    await client.call("crawl.run", params);

    expect(sent).toStrictEqual([{ url: PUBLIC_URL, sitemapUrl: NORMALIZED_SITEMAP }]);
    expect(params).toStrictEqual({ url: PUBLIC_URL, sitemapUrl: RAW_SITEMAP });

    await client.dispose();
  });

  it("进程惰性拉起：只构造不发请求不会 spawn", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({}, spawned) as never, options());

    expect(spawned.count).toBe(0);
    expect(client.alive).toBe(false);

    await client.dispose();
  });

  it("重复 ensureStarted 只 spawn 一次", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({ reply: okReply }, spawned) as never, options());
    await client.ensureStarted();
    await client.ensureStarted();

    expect(spawned.count).toBe(1);

    await client.dispose();
  });

  it("对端回 ok:false 时把错误码、消息与 details 带出来", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      fakeCtx(
        {
          reply: (id) => ({
            id,
            ok: false,
            error: {
              code: "ACTION_FAILED",
              message: "action 1 failed",
              details: { actionIndex: 1 },
            },
          }),
        },
        spawned,
      ) as never,
      options(),
    );
    // 第一臂故意 throw，让「本该拒绝却兑现」当场判红；`.catch` 会把这处判红吞成通过。
    // oxlint-disable-next-line promise/prefer-catch -- 保留断言失败的可观测性
    const error = await client.call("fetch", {}).then(
      () => null,
      (error_: unknown) => error_,
    );

    expect(error).toMatchObject({
      code: "ACTION_FAILED",
      message: "action 1 failed",
      details: { actionIndex: 1 },
    });

    await client.dispose();
  });

  it("普通超时发送 cancel 并只结算当前请求，sidecar 保持存活", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const sent: { id: string; method: string; params?: Record<string, unknown> }[] = [];
    let first = true;
    const client = makeClient(
      fakeCtx(
        {
          reply: (id, method) => {
            if (method === "ping" && first) {
              first = false;
              return null;
            }
            return okReply(id);
          },
          onFrame: (frame) => {
            sent.push(frame);
          },
        },
        spawned,
      ) as never,
      options({ requestTimeoutMs: 80 }),
    );
    await client.ensureStarted();

    await expect(client.call("ping")).rejects.toMatchObject({ code: "SIDECAR_TIMEOUT" });
    expect(client.alive).toBe(true);
    expect(sent.map((frame) => frame.method)).toStrictEqual(["ping", "cancel"]);
    expect(sent[1]?.params).toStrictEqual({ id: "h1" });
    // 同一代进程仍能服务后续请求；普通超时不是协议崩溃，不应触发重连。
    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });
    expect(sent.map((frame) => frame.method)).toStrictEqual(["ping", "cancel", "ping"]);
    expect(spawned.count).toBe(1);

    await client.dispose();
  });

  it("信号已中止时不发请求", async () => {
    const sent: string[] = [];
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      fakeCtx(
        {
          reply: okReply,
          onFrame: (frame) => {
            if (frame.method !== "capabilities") {
              sent.push(frame.method);
            }
          },
        },
        spawned,
      ) as never,
      options(),
    );
    const controller = new AbortController();
    controller.abort();

    await expect(
      // timeoutMs: null 是「本次不设超时」那条路（爬虫那类量级不定的任务）—— settled
      // 因此拿不到 timer 要清的，#settle 里判 timer 的两个分支都得走到。
      client.call("crawl.run", {}, { signal: controller.signal, timeoutMs: null }),
    ).rejects.toThrow(/aborted/u);
    // 一帧都不能写进管道：中止时进程正在被拆掉，写进去既不报错也不触发 error，只是静默丢弃。
    expect(sent).toStrictEqual([]);
    // 「不在 #pending 里留下一条已结清的条目」在类外没有可读的条目（`#pending` 是私有字段，
    // 对外只有 capabilities 与 alive），所以这里判的是同一次中止之后**这只客户端**还能不能
    // 重新起一代并把请求结清 —— 半拆的簿记（handle 没清、启动卡在中间态）在这里露出来。
    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });
    // 还是那一代在服务：中止发生在写出之前，请求根本没进管道，进程自然不该被换掉。
    // 换代会在这里露出来（半拆的簿记逼着重新拉起），所以这一位与上一句一起判「没留下
    // 中间态」，而不是另起一只客户端去读它自己那张表。
    expect(spawned.count).toBe(1);

    await client.dispose();
  });

  it("握手超时报错而不是永远挂着", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      fakeCtx({ ready: null, reply: okReply }, spawned) as never,
      options({ handshakeTimeoutMs: 80 }),
    );

    await expect(client.ensureStarted()).rejects.toThrow(/no ready frame/u);

    await client.dispose();
  });

  it("协议版本对不上时报错并拆掉进程，下一次请求另起一代", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const behaviour: FakeBehaviour = {
      ready: { event: "ready", protocol: 99, capabilities: {} },
      reply: okReply,
    };
    const client = makeClient(fakeCtx(behaviour, spawned) as never, options());

    await expect(client.ensureStarted()).rejects.toThrow(/protocol/u);
    expect(client.alive).toBe(false);

    behaviour.ready = readyFrame();

    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });
    expect(spawned.count).toBe(2);
    expect(client.alive).toBe(true);

    await client.dispose();
  });

  it("握手帧与坏帧同批到达时启动失败且不安装旧能力，下一次启动使用健康新代", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const behaviour: FakeBehaviour = {
      startupChunk: `${JSON.stringify(readyFrame())}\nnot json at all\n`,
      reply: okReply,
    };
    const client = makeClient(fakeCtx(behaviour, spawned) as never, options());

    await expect(client.ensureStarted()).rejects.toMatchObject({ code: "SIDECAR_CRASHED" });

    const first = spawned.last;

    expect(client.capabilities).toBeUndefined();
    expect(client.alive).toBe(false);
    expect(spawned.count).toBe(1);

    behaviour.startupChunk = `${JSON.stringify(readyFrame())}\n`;

    await expect(client.ensureStarted()).resolves.toMatchObject({ scrapling: true });
    expect(spawned.count).toBe(2);
    expect(spawned.last).not.toBe(first);
    expect(client.alive).toBe(true);

    await client.dispose();
  });

  it("握手帧已兑现后立即卸载时不安装能力", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const clientRef: { current: SidecarClient | undefined } = { current: undefined };
    let disposing: Promise<void> | undefined;
    const behaviour: FakeBehaviour = {
      startupChunk: `${JSON.stringify(readyFrame())}\n`,
      afterStartupChunk: () => {
        if (clientRef.current === undefined) {
          throw new Error("startup chunk 触发时客户端尚未登记");
        }
        disposing = clientRef.current.dispose();
      },
    };
    const client = makeClient(fakeCtx(behaviour, spawned) as never, options());
    clientRef.current = client;

    const starting = client.ensureStarted();

    await expect(starting).rejects.toMatchObject({ code: "SIDECAR_CRASHED" });
    expect(client.capabilities).toBeUndefined();
    expect(spawned.count).toBe(1);

    if (disposing === undefined) {
      throw new Error("startup chunk 没有触发卸载");
    }
    await disposing;
  });

  it.each(["not json at all\n", "[]\n"])(
    "对端送来协议解码失败的帧 %j 时回收进程并作废全部在途请求，下一次请求另起一代",
    async (malformed) => {
      const spawned: SpawnedHandle = { count: 0 };
      const sent = Promise.withResolvers<null>();
      let requests = 0;
      const client = makeClient(
        fakeCtx(
          {
            // 第一代故意不回业务帧；两笔请求都必须在坏帧到达前留在 pending 表里。
            reply: (id) => (spawned.count === 1 ? null : okReply(id)),
            onFrame: (frame) => {
              if (frame.method === "ping") {
                requests += 1;
                if (requests === 2) {
                  sent.resolve(null);
                }
              }
            },
          },
          spawned,
        ) as never,
        options({ requestTimeoutMs: 5000 }),
      );
      await client.ensureStarted();
      const first = spawned.last!;
      const pending = [
        client.call("ping", {}, { timeoutMs: 250 }),
        client.call("ping", {}, { timeoutMs: 250 }),
      ];
      // 同时接住两笔拒绝：旧实现会先后超时，逐条 await 会让另一笔变成未处理拒绝。
      const outcomes = Promise.allSettled(pending);
      await sent.promise;
      first.stdout!.push(malformed);
      const settled = await outcomes;

      expect(settled[0]).toMatchObject({ status: "rejected", reason: { code: "SIDECAR_CRASHED" } });
      expect(settled[1]).toMatchObject({ status: "rejected", reason: { code: "SIDECAR_CRASHED" } });
      expect(client.alive).toBe(false);
      expect(spawned.count).toBe(1);
      await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });
      expect(spawned.count).toBe(2);
      expect(spawned.last).not.toBe(first);
      expect(client.alive).toBe(true);

      await client.dispose();
    },
  );

  it("对端送来没有 id 的帧时被忽略，而不是误配给在途请求", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      fakeCtx(
        {
          rawReply: (id) => (id === "h1" ? ['{"ok":true,"result":null}\n'] : undefined),
          reply: okReply,
        },
        spawned,
      ) as never,
      options(),
    );
    await client.ensureStarted();

    // 无 id 的帧不能被当成 h1 的响应 —— 真正兑现的仍是随后那帧。
    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });

    await client.dispose();
  });

  it("事件回调抛错只记一条日志，不拆掉常驻进程", async () => {
    // 回调是调用方代码。让它的异常沿 pumpFrames 的 onError 走，就会被当成 sidecar 崩溃
    // 而 #teardown —— 一个回调 bug 不该带走同一进程上所有在途请求。
    const spawned: SpawnedHandle = { count: 0 };
    const lines: string[] = [];
    const client = makeClient(
      fakeCtx(
        {
          rawReply: (id) => (id === "h1" ? ['{"event":"progress","done":1}\n'] : undefined),
          reply: okReply,
        },
        spawned,
      ) as never,
      {
        ...options(),
        log: (line) => {
          lines.push(line);
        },
        onEvent: () => {
          throw new Error("caller bug");
        },
      },
    );
    await client.ensureStarted();

    // 同一请求的响应帧排在那条事件帧之后：进程若被拆掉，这一条就等不到结果了。
    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });
    expect(client.alive).toBe(true);
    expect(lines.some((line) => line.includes("onEvent handler threw"))).toBe(true);

    await client.dispose();
  });

  it("销毁一个从未启动的客户端不会抛", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({}, spawned) as never, options());

    await expect(client.dispose()).resolves.toBeUndefined();
    expect(spawned.count).toBe(0);
  });

  it("stderr 内容会被转发到日志回调", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const lines: string[] = [];
    const client = makeClient(fakeCtx({ reply: okReply }, spawned) as never, {
      ...options(),
      log: (line) => {
        lines.push(line);
      },
    });
    await client.ensureStarted();
    // 必须真往 stderr 推一行：原来这条只断言 lines.length > 0，而那一句是 dispose 的
    // teardown 日志撑起来的 —— 把整段转发删掉也照样绿。握手帧并不走日志（#log 只出现在
    // 坏帧、未知 id、回调抛错、teardown 与 stderr 这几处）。
    const before = lines.length;
    spawned.last?.stderr.push("bridge: 一行诊断\n\n");
    await delay(0);

    // 按行拆，空白行丢掉：尾部那个空行不该变成第二条。
    expect(lines.slice(before)).toStrictEqual(["[sidecar] bridge: 一行诊断"]);

    await client.dispose();
  });

  it("对端把 error 写成非对象时也报得出可读信息", async () => {
    const spawned = { count: 0 };
    const client = makeClient(
      fakeCtx(
        { reply: (id) => ({ id, ok: false, error: "plain string failure" }) },
        spawned,
      ) as never,
      options(),
    );

    await expect(client.call("fetch", {})).rejects.toThrow(/unknown sidecar error/u);

    await client.dispose();
  });

  it("capabilities 在握手前是 undefined，握手后是能力对象", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({ reply: okReply }, spawned) as never, options());

    expect(client.capabilities).toBeUndefined();

    await client.ensureStarted();

    expect(client.capabilities?.scrapling).toBe(true);

    await client.dispose();
  });

  it("响应里的未知 id 被忽略，不会误配给在途请求", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      fakeCtx(
        {
          rawReply: (id) =>
            id === "h1" ? ['{"id":"other","ok":true,"result":null}\n'] : undefined,
          reply: okReply,
        },
        spawned,
      ) as never,
      options(),
    );
    await client.ensureStarted();

    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });

    await client.dispose();
  });

  it("并发请求按请求 id 各自兑现，载荷不会派给别的调用方", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    // 请求 id 由客户端自己发号（h1、h2…），调用方事先不知道；所以用出站帧建一张
    // 「id → 这一笔的 index」的表，回帧回显 id，最后按每个调用方拿到的 id 反查 index。
    const indexById = new Map<string, unknown>();
    const client = makeClient(
      fakeCtx(
        {
          reply: (id) => ({ id, ok: true, result: { echo: id } }),
          onFrame: (frame): void => {
            // 只登记这八笔：客户端在握手前后自己写的帧不算在内。
            if (frame.method === "ping") {
              indexById.set(frame.id, frame.params?.["index"]);
            }
          },
        },
        spawned,
      ) as never,
      options(),
    );
    const answers = await Promise.all(
      Array.from({ length: 8 }, async (_unused, index) => client.call("ping", { index })),
    );

    // 只断 `toHaveLength(8)` 时，把响应派给错误的在途请求也照样过；这里要求每个调用方
    // 反查回来的 index 正是自己那一个。id 若重复发号，`indexById.size` 先不够 8。
    expect(indexById.size).toBe(8);
    expect(answers.map((answer) => indexById.get((answer as { echo: string }).echo))).toStrictEqual(
      [0, 1, 2, 3, 4, 5, 6, 7],
    );

    await client.dispose();
  });

  it("调用途中才 abort 也能把请求作废", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({}, spawned) as never, options({ requestTimeoutMs: 5000 }));
    await client.ensureStarted();
    const controller = new AbortController();
    const pending = client.call("ping", {}, { signal: controller.signal });
    // 必须等 call 内部把监听挂上之后再 abort：call 开头先 await ensureStarted，
    // 太早 abort 会走「进入时已中止」那条分支，测不到监听器注册与摘除。
    await delay(20);
    controller.abort();

    await expect(pending).rejects.toThrow(/aborted/u);

    await client.dispose();
  });

  it("不设超时（timeoutMs: null）的请求被取消时，结算不依赖定时器", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      fakeCtx(
        {
          reply: (id: string, method: string) =>
            method === "slow" ? null : { id, ok: true, result: { pong: true } },
        },
        spawned,
      ) as never,
      options({ requestTimeoutMs: 5000 }),
    );
    await client.ensureStarted();
    const controller = new AbortController();
    // 爬虫这类量级不定的任务会传 null（不设超时）；取消路径必须照样把这条请求结清。
    const pending = client.call("slow", {}, { signal: controller.signal, timeoutMs: null });
    await delay(20);
    controller.abort();

    await expect(pending).rejects.toThrow(/aborted/u);

    await client.dispose();
  });

  it("不设超时的请求靠回帧结算：清定时器那一步按判空走完", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({ reply: okReply }, spawned) as never, options());
    await client.ensureStarted();

    // 爬虫那类调用就走这一档（lib/tools.ts 的 timeoutMs: null）：条目没有定时器，
    // #onFrame 里的 clearTimeout 分支是真实路径，不能被当成不可达。
    await expect(client.call("ping", {}, { timeoutMs: null })).resolves.toStrictEqual({
      pong: true,
    });
    expect(client.alive).toBe(true);

    await client.dispose();
  });

  it("日志回调抛错既不掀翻 stderr 监听，也不让进程被拆", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({ reply: okReply }, spawned) as never, {
      ...options(),
      log: (): never => {
        throw new Error("logger bug");
      },
    });
    await client.ensureStarted();
    // stderr 的 data 监听没有再包一层：#log 接不住这一抛就是未捕获异常。
    spawned.last?.stderr.push("bridge: 一行诊断\n");
    await delay(0);

    // 回帧路径里也有 #log（坏帧与未知 id），一句打印的 bug 不该让进程收摊。
    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });
    expect(client.alive).toBe(true);

    await client.dispose();
  });

  it("首个调用方在启动途中取消：不拆共享进程，后来的调用照常", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      // 把 spawn 前的解析拖慢，让取消落在「启动途中」而不是进入时已中止。
      fakeCtx(
        {
          spawnDelayMs: 30,
          reply: (id: string) => ({ id, ok: true, result: { pong: true } }),
        },
        spawned,
      ) as never,
      options({ requestTimeoutMs: 5000 }),
    );
    const controller = new AbortController();
    const first = client.call("ping", {}, { signal: controller.signal });
    const second = client.call("ping");
    await delay(5);
    controller.abort();

    await expect(first).rejects.toThrow(/aborted/u);
    // 共享进程不能跟着首个调用方的取消一起死：否则并发抓取会被一个人的取消全带走。
    await expect(second).resolves.toStrictEqual({ pong: true });
    expect(spawned.count).toBe(1);
    expect(client.alive).toBe(true);

    await client.dispose();
  });

  it("取消发送 cancel 帧，只结算当前请求，迟到回帧不会串到后续请求", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const sent: { id: string; method: string; params?: Record<string, unknown> }[] = [];
    const lines: string[] = [];
    let slowId = "";
    const client = makeClient(
      fakeCtx(
        {
          // slow 先不回，等它被取消；随后补一帧成功回包，模拟 Python 在安全边界才观察到取消。
          reply: (id: string, method: string) =>
            method === "slow" ? null : { id, ok: true, result: { pong: true } },
          onFrame: (frame) => {
            sent.push(frame);
            if (frame.method === "slow") {
              slowId = frame.id;
              setTimeout(() => {
                spawned.last?.stdout?.push(`${JSON.stringify(okReply(slowId))}\n`);
              }, 40);
            }
          },
        },
        spawned,
      ) as never,
      {
        ...options({ requestTimeoutMs: 5000 }),
        log: (line) => {
          lines.push(line);
        },
      },
    );
    await client.ensureStarted();
    const controller = new AbortController();
    const cancelled = client.call("slow", {}, { signal: controller.signal });
    const kept = client.call("ping");
    await delay(20);
    controller.abort();

    await expect(cancelled).rejects.toMatchObject({ code: "SIDECAR_ABORTED" });
    expect(sent.map((frame) => frame.method)).toStrictEqual(["slow", "ping", "cancel"]);
    expect(sent[2]?.params).toStrictEqual({ id: slowId });
    expect(client.alive).toBe(true);
    await expect(kept).resolves.toStrictEqual({ pong: true });
    // pending 已摘除后，迟到回帧只能落成无主帧，不能兑现给别的请求。
    await expect
      .poll(() => lines.includes(`[sidecar] response for unknown id ${slowId}`))
      .toBe(true);
    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });
    expect(spawned.count).toBe(1);

    await client.dispose();
  });

  it("超时的迟到回帧被隔离，后续与并行请求仍由同一进程服务", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const lines: string[] = [];
    let slowId = "";
    const client = makeClient(
      fakeCtx(
        {
          reply: (id: string, method: string) =>
            method === "slow" ? null : { id, ok: true, result: { pong: true } },
          onFrame: (frame) => {
            if (frame.method === "slow") {
              slowId = frame.id;
              setTimeout(() => {
                spawned.last?.stdout?.push(`${JSON.stringify(okReply(slowId))}\n`);
              }, 50);
            }
          },
        },
        spawned,
      ) as never,
      {
        ...options({ requestTimeoutMs: 30 }),
        log: (line) => {
          lines.push(line);
        },
      },
    );
    await client.ensureStarted();
    const timedOut = client.call("slow", {}, { timeoutMs: 30 });
    const kept = client.call("ping", {}, { timeoutMs: 1000 });

    await expect(timedOut).rejects.toMatchObject({ code: "SIDECAR_TIMEOUT" });
    expect(client.alive).toBe(true);
    await expect(kept).resolves.toStrictEqual({ pong: true });
    await expect
      .poll(() => lines.includes(`[sidecar] response for unknown id ${slowId}`))
      .toBe(true);
    await expect(client.call("ping", {}, { timeoutMs: 1000 })).resolves.toStrictEqual({
      pong: true,
    });
    expect(spawned.count).toBe(1);

    await client.dispose();
  });

  it("卸载正好落在启动途中时，刚出生的进程立刻被收掉，不留孤儿", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      // resolveExecutable 上卡 40ms，dispose 就在这 40ms 里跑完 —— 那时 #handle 还是空，
      // #teardown 拆不到任何东西。这条用例守的就是「别让这个进程活下来没人管」。
      fakeCtx({ spawnDelayMs: 40 }, spawned) as never,
      options(),
    );
    const starting = client.ensureStarted();
    await client.dispose();

    await expect(starting).rejects.toThrow(/disposed/u);
    expect(spawned.count).toBe(1);
  });

  it("provider 没给出管道时明确报不可用", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({ noStdio: true }, spawned) as never, options());

    await expect(client.ensureStarted()).rejects.toThrow(/stdio/u);

    await client.dispose();
  });

  it("进程回收失败时只记日志，dispose 仍然正常返回", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const lines: string[] = [];
    const client = makeClient(fakeCtx({ failExit: true }, spawned) as never, {
      ...options(),
      log: (line) => {
        lines.push(line);
      },
    });
    await client.ensureStarted();

    await expect(client.dispose()).resolves.toBeUndefined();
    expect(lines.some((line) => line.includes("terminate failed"))).toBe(true);
  });

  it("握手中途 dispose 会让握手失败而不是永远挂着", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({ ready: null }, spawned) as never, options());
    const starting = client.ensureStarted();
    // 等一拍，确保握手 waiter 已经挂上队列，再拆 —— 否则这条用例有时会退化成
    // 「dispose 先到、spawn 后到」，覆盖不到 waiter 被 reject 的那条路径。
    await delay(20);
    await client.dispose();

    await expect(starting).rejects.toThrow(/disposed|ready frame/u);
  });

  it("进程异常退出时按 crashed 拆掉并作废在途请求，下一次请求另起一代", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    let first = true;
    const client = makeClient(
      fakeCtx(
        {
          crashOnExit: true,
          reply: (id) => {
            if (first) {
              first = false;
              return null;
            }
            return okReply(id);
          },
        },
        spawned,
      ) as never,
      options({ requestTimeoutMs: 5000 }),
    );
    await client.ensureStarted();
    const pending = client.call("ping");
    await delay(20);
    // 直接掐掉进程：结束 stdout 让 done 以 reject 落地，触发客户端的崩溃处理。
    spawned.last?.terminate();

    await expect(pending).rejects.toThrow(SidecarError);
    expect(client.alive).toBe(false);
    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });
    expect(spawned.count).toBe(2);
    expect(client.alive).toBe(true);

    await client.dispose();
  });

  it("stdout 管道报错时按 crashed 拆掉进程，少一个 error 监听就会掀翻宿主", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({}, spawned) as never, options({ requestTimeoutMs: 5000 }));
    await client.ensureStarted();
    const pending = client.call("ping");
    await delay(20);
    // EventEmitter 的 'error' 没有监听者时会变成未捕获异常：这条监听就是防它的。
    spawned.last?.stdout?.emit("error", new Error("stdout pipe broke"));

    await expect(pending).rejects.toThrow(SidecarError);

    await client.dispose();
  });

  it("stderr 管道报错被接住并拆掉进程", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const logs: string[] = [];
    const client = makeClient(
      fakeCtx({}, spawned) as never,
      options({
        log: (line): void => {
          logs.push(line);
        },
      }),
    );
    await client.ensureStarted();
    // 之后再发一次请求是测不到这条路径的：拆除已经把这一代换掉，新请求会另起一代，
    // 它按自己的超时以 SIDECAR_TIMEOUT 落地，红绿都与 stderr 的 error 监听无关。
    // 所以判据问在被拆的那一代身上：状态位与那句拆除日志。
    spawned.last?.stderr.emit("error", new Error("stderr pipe broke"));
    await delay(20);

    expect(client.alive).toBe(false);
    expect(
      logs.some((line) => line.includes("stderr failed")),
      `拆除日志里没有 stderr failed：${logs.join("\n")}`,
    ).toBe(true);

    // 监听少一个的话，上面那句 emit 直接变成未捕获异常（EventEmitter 对无监听 'error' 的
    // 行为），这条用例连红带响。
    await client.dispose();
  });

  it("stdin 写端报错同样被接住", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({}, spawned) as never, options({ requestTimeoutMs: 5000 }));
    await client.ensureStarted();
    const pending = client.call("ping");
    await delay(20);
    spawned.last?.stdin?.emit("error", new Error("stdin pipe broke"));

    await expect(pending).rejects.toThrow(SidecarError);

    await client.dispose();
  });

  it("旧代退出事件晚到时不拆掉新一代进程，也不作废新一代的在途请求", async () => {
    // 时序：管道错误把第 1 代拆掉，而它的 done 停在测试手里的门上；拆除还卡在
    // waitForExit 上时，下一个请求把第 2 代拉起来。旧实现里那枚 done 回调无条件
    // #teardown，于是晚到的「旧代已退出」会把第 2 代连同在途请求一起带走。
    // 两道门都由测试兑现：窗口排在观察到的事件之后，不靠毫秒数猜。
    const spawned: SpawnedHandle = { count: 0 };
    const lines: string[] = [];
    const exit = Promise.withResolvers<boolean>();
    const reap = Promise.withResolvers<boolean>();
    const client = makeClient(
      fakeCtx(
        {
          reply: (id, method) => (method === "slow" ? null : okReply(id)),
          exitGate: exit.promise,
          reapGate: reap.promise,
        },
        spawned,
      ) as never,
      {
        ...options({ requestTimeoutMs: 5000 }),
        log: (line) => {
          lines.push(line);
        },
      },
    );
    await client.ensureStarted();
    const first = spawned.last!;
    const pending = client.call("slow");
    await delay(20);
    first.stderr.emit("error", new Error("old stderr broke"));

    await expect(pending).rejects.toThrow(SidecarError);
    // 新一代就出生在旧代卡在 waitForExit 的那段窗口里。
    await expect(client.call("ping", {}, { timeoutMs: 5000 })).resolves.toStrictEqual({
      pong: true,
    });
    expect(spawned.count).toBe(2);

    const second = spawned.last!;

    expect(second).not.toBe(first);

    // 现在才放第 1 代退出。`first.done` 上客户端的处理器比这里的 await 先挂上，所以
    // await 回来时那句 stale 判定已经写完日志（它同步跑在 #teardown 的入口）。
    exit.resolve(true);
    reap.resolve(true);
    await first.done;

    expect(client.alive).toBe(true);
    expect(
      lines.some((line) => line.includes("ignoring stale teardown")),
      `日志里没有 stale teardown：${lines.join("\n")}`,
    ).toBe(true);
    await expect(client.call("ping", {}, { timeoutMs: 5000 })).resolves.toStrictEqual({
      pong: true,
    });

    await client.dispose();
  });

  it("旧代管道错误晚到时不拆掉新一代进程", async () => {
    // 管道 error 回调同样来自某一个具体进程：旧代已经退出之后，它的 stderr 错误
    // 才落地，不该据此拆掉后来才拉起来的新一代。
    const spawned: SpawnedHandle = { count: 0 };
    const lines: string[] = [];
    const client = makeClient(
      fakeCtx(
        { reply: (id, method) => (method === "slow" ? null : okReply(id)) },
        spawned,
      ) as never,
      {
        ...options({ requestTimeoutMs: 5000 }),
        log: (line) => {
          lines.push(line);
        },
      },
    );
    await client.ensureStarted();
    const first = spawned.last!;
    const pending = client.call("slow");
    await delay(20);
    first.stdout?.emit("error", new Error("old stdout broke"));

    await expect(pending).rejects.toThrow(SidecarError);
    // 协议管道失败在作废请求之后就地清簿记（`#clearState` 跑在它自己任何 await 之前），
    // 所以这里不必等：下一次调用出生的必然是新一代。
    await expect(client.call("ping", {}, { timeoutMs: 5000 })).resolves.toStrictEqual({
      pong: true,
    });
    expect(spawned.count).toBe(2);

    first.stderr.emit("error", new Error("old stderr broke"));

    // 这条也不用等窗口：error 回调里的 #teardown 进门先判 origin，stale 那一句同步写出。
    expect(
      lines.some((line) => line.includes("ignoring stale teardown")),
      `日志里没有 stale teardown：${lines.join("\n")}`,
    ).toBe(true);
    expect(client.alive).toBe(true);
    await expect(client.call("ping", {}, { timeoutMs: 5000 })).resolves.toStrictEqual({
      pong: true,
    });

    await client.dispose();
  });

  it("写管道已销毁时主动拆进程，并结清在途请求", async () => {
    // 已销毁的 Writable 上 write 会同步抛 ERR_STREAM_DESTROYED。这里测的是那之前的一道
    // 判据：先看 destroyed，就地拆进程 —— 在途条目都等不到回帧，只能自己回收。
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({}, spawned) as never, options());
    await client.ensureStarted();
    const gone = new Writable({
      write: (_chunk, _encoding, done) => {
        done();
      },
    });
    gone.destroy();
    Object.assign(spawned.last!, { stdin: gone });

    await expect(client.call("ping")).rejects.toThrow(/stdin is gone/u);
    expect(client.alive).toBe(false);

    await client.dispose();
  });

  it("写管道同步抛错时同样收场，不把错误抛给调用方", async () => {
    // write 在管道刚断的那一瞬间会同步抛 EPIPE。让它冒出去的话，一次抓取的失败会变成
    // 调用栈上的一行原生异常，而 pending 条目没人回收。
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({}, spawned) as never, options());
    await client.ensureStarted();
    Object.assign(spawned.last!, {
      // type-escape: 只把 stdin 换成会抛 EPIPE 的桩，Writable 其余成员与这条写入失败判据无关
      stdin: {
        write: (): never => {
          throw new Error("EPIPE");
        },
      } as unknown as Writable,
    });

    await expect(client.call("ping")).rejects.toThrow(/EPIPE/u);
    expect(client.alive).toBe(false);

    await client.dispose();
  });

  it("销毁进程时在途请求被作废，而不是永远挂着", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({}, spawned) as never, options({ requestTimeoutMs: 5000 }));
    await client.ensureStarted();
    const pending = client.call("ping");
    // 等一拍让 call 真正把请求写出去并挂上 pending 表，再拆进程 ——
    // 不等这一拍的话，dispose 会先于 call 内部的 await 完成，测的就不是这条路径了。
    await delay(20);
    await client.dispose();

    await expect(pending).rejects.toThrow(/disposed/u);
  });

  it("createSidecar 工厂返回可用的客户端", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = createSidecar(fakeCtx({ reply: okReply }, spawned) as never, options());

    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });

    await client.dispose();
  });

  it("销毁后再用会拒绝", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({ reply: okReply }, spawned) as never, options());
    await client.ensureStarted();
    await client.dispose();

    await expect(client.call("ping")).rejects.toThrow(SidecarError);
    await expect(client.dispose()).resolves.toBeUndefined();
  });

  it("宽限期内进程没退就强杀，done 稍后以 reject 落地也不影响收场", async () => {
    // crashOnExit 让 done 在 stdout 结束后走 reject 分支：优雅路径里挂在 done 上的
    // 两个出口（resolve / reject）都必须执行到 —— 少一个就是没验证过的分支。
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({ crashOnExit: true }, spawned) as never, options());
    await client.ensureStarted();

    await expect(client.dispose()).resolves.toBeUndefined();
  });

  it("dispose 时写管道同步抛错（EPIPE）也走完收场", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(fakeCtx({ reply: okReply }, spawned) as never, options());
    await client.ensureStarted();
    // 管道刚断的瞬间写帧会同步抛：dispose 必须吞掉它继续走等待/强杀，而不是把
    // 卸载流程本身炸掉。
    Object.assign(spawned.last!, {
      // type-escape: 同上，卸载路径只关心 stdin 写入失败，其余成员不参与
      stdin: {
        write: (): void => {
          throw new Error("EPIPE");
        },
      } as unknown as Writable,
    });

    await expect(client.dispose()).resolves.toBeUndefined();
  });

  it("用例不 dispose 的客户端由 afterEach 收干净", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const client = makeClient(
      fakeCtx(
        {
          reply: okReply,
          onFrame: (frame): void => {
            drainedFrames.push(frame.method);
          },
        },
        spawned,
      ) as never,
      options(),
    );
    await client.ensureStarted();

    expect(spawned.count).toBe(1);
    // 刻意不调 `client.dispose()` —— 收尾交给 afterEach，下一条用例读那份帧记录。
  });

  it("上一条遗留的客户端在收尾时收到了 shutdown 帧", () => {
    // 这条断言读的是上一条之后的记录：没有 afterEach 那次 dispose，这一位就是空表。
    expect(drainedFrames).toContain("shutdown");
  });
});

/** 用 node:child_process 顶替 ctx.subprocess，真的把 Python 拉起来。 */
const realCtx = {
  subprocess: {
    resolveExecutable: async (command: string): Promise<string> => command,
    spawn: (spec: {
      argv: string[];
      cwd: string;
      stdio: { stdin: string; stdout: string; stderr: string };
      env?: Record<string, string>;
    }): FakeHandle => {
      const child = spawn(spec.argv[0] ?? "", spec.argv.slice(1), {
        cwd: spec.cwd,
        env: { ...process.env, ...spec.env },
        stdio: ["pipe", "pipe", "pipe"],
      });
      let exited = false;
      const done = (async (): Promise<{ exitCode: number | null; signal: null }> => {
        const args = await once(child, "close");
        exited = true;
        return { exitCode: args[0] as number | null, signal: null };
      })();
      return {
        stdin: child.stdin,
        stdout: child.stdout,
        stderr: child.stderr,
        done,
        terminate: (): void => {
          if (!exited) {
            child.kill("SIGTERM");
          }
        },
        waitForExit: async (): Promise<boolean> => {
          await done;
          return true;
        },
      };
    },
  },
};

describe("sidecar client 与真实 python 进程", () => {
  afterEach(drainLive);

  // 这一组是 TS 侧与 py/bridge.py 的帧格式唯一真对接的地方，所以它无条件跑：解释器与
  // bridge 文件缺一不可的前提由 `test/global-setup.ts` 在收集之前 fail-closed 判掉（缺了
  // 直接整套件红、零个用例），不在这里再判一遍——「一条都没跑」与「跑了并跳过」必须分得开。

  it("握手拿到的能力里 scrapling 为真", async () => {
    const client = makeClient(
      realCtx as never,
      options({ pythonBin: LOCAL_PYTHON, requestTimeoutMs: 30_000 }),
    );
    const caps = await client.ensureStarted();

    expect(caps.scrapling).toBe(true);

    await client.dispose();
  });

  it("握手如实上报 WebSocket 握手是否被守卫覆盖", async () => {
    const client = makeClient(
      realCtx as never,
      options({ pythonBin: LOCAL_PYTHON, requestTimeoutMs: 30_000 }),
    );
    const caps = await client.ensureStarted();

    // 这里钉的是「有上报」而不是「报 true」：拦不拦得住由对端那套库有没有 route_web_socket
    // 决定，Python 侧的 run_inprocess_capabilities 拿 Page 类的真实值比它；缺这一位才说明
    // README 承诺的覆盖面报告又丢了。
    expect(
      caps.websocketGuard,
      `能力报告没带 WebSocket 覆盖面：${JSON.stringify(caps)}`,
    ).toBeTypeOf("boolean");

    await client.dispose();
  });

  it("ping 往返", async () => {
    const client = makeClient(realCtx as never, options({ pythonBin: LOCAL_PYTHON }));

    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });

    await client.dispose();
  });

  it("离线正文方法已从协议面下线（清洗只剩 to_payload 那一条口）", async () => {
    const client = makeClient(realCtx as never, options({ pythonBin: LOCAL_PYTHON }));

    await expect(client.call("extract", { html: "<body><h1>你好</h1></body>" })).rejects.toThrow(
      /unknown method/u,
    );

    await client.dispose();
  });

  it("结构化选择往返", async () => {
    const client = makeClient(realCtx as never, options({ pythonBin: LOCAL_PYTHON }));
    const result = (await client.call("select", {
      html: "<ul><li>A</li><li>B</li></ul>",
      selector: "li",
    })) as { count: number; matches: { text: string }[] };

    expect(result.count).toBe(2);
    expect(result.matches.map((item) => item.text)).toStrictEqual(["A", "B"]);

    await client.dispose();
  });

  it("未知方法回错而不是静默", async () => {
    const client = makeClient(realCtx as never, options({ pythonBin: LOCAL_PYTHON }));

    await expect(client.call("nope")).rejects.toThrow(/unknown method/u);

    await client.dispose();
  });

  it("八个并发请求经真实 bridge 都各自兑现", async () => {
    const client = makeClient(realCtx as never, options({ pythonBin: LOCAL_PYTHON }));
    const answers = await Promise.all(
      Array.from({ length: 8 }, async (_unused, index) => client.call("ping", { index })),
    );

    // id 路由本身不在这条上判：bridge 的 ping 忽略入参（py/adapters.py 的方法表就是
    // `{"pong": True}`），八份载荷逐字相同，串不串台在这里读不出来。那条判据在假 runtime
    // 那一组，由回显请求 id 的用例钉住。
    expect(answers).toStrictEqual(Array.from({ length: 8 }, () => ({ pong: true })));

    await client.dispose();
  });

  it("真实 bridge 取消慢请求后，ping 与另一请求继续成功", async () => {
    const directory = await mkdtemp(path.join(os.tmpdir(), "dsh-scrapling-cancel-"));
    const bridgePath = path.join(directory, "cancel_bridge.py");
    const wrapper = [
      "import sys, time",
      `sys.path.insert(0, ${JSON.stringify(path.join(REPO, "py"))})`,
      "import adapters, bridge",
      "def slow(_args):",
      "    print('[test-cancel] started', file=sys.stderr, flush=True)",
      "    time.sleep(0.25)",
      "    try:",
      "        from cancellation import raise_if_cancelled",
      "        raise_if_cancelled()",
      "    except Exception as error:",
      "        print(f'[test-cancel] {type(error).__name__}', file=sys.stderr, flush=True)",
      "        raise",
      "    return {'finished': True}",
      'adapters.METHODS["test.slow"] = slow',
      "raise SystemExit(bridge.main())",
      "",
    ].join("\n");
    let client: SidecarClient | undefined;
    try {
      await writeFile(bridgePath, wrapper, "utf8");
      const lines: string[] = [];
      // 只替换入口文件；dispatch、worker、token 绑定与协议读写仍是真实 bridge。
      client = makeClient(realCtx as never, {
        pythonBin: LOCAL_PYTHON,
        bridgePath,
        cwd: directory,
        handshakeTimeoutMs: 30_000,
        requestTimeoutMs: 5000,
        graceMs: 1000,
        log: (line: string): void => {
          lines.push(line);
        },
      });
      await client.ensureStarted();
      const controller = new AbortController();
      const slow = client.call("test.slow", {}, { signal: controller.signal, timeoutMs: 5000 });

      await expect
        .poll(() => lines.some((line) => line.includes("[test-cancel] started")))
        .toBe(true);

      const kept = client.call("ping", {}, { timeoutMs: 5000 });
      controller.abort();

      await expect(slow).rejects.toMatchObject({ code: "SIDECAR_ABORTED" });
      await expect(kept).resolves.toStrictEqual({ pong: true });
      expect(client.alive).toBe(true);
      await expect
        .poll(() => lines.some((line) => line.includes("[test-cancel] RequestCancelled")))
        .toBe(true);
      // 被取消的 h1 晚到错误帧仍在 Node 侧按无主 id 丢弃。
      await expect.poll(() => lines.includes("[sidecar] response for unknown id h1")).toBe(true);
      await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });
    } finally {
      await client?.dispose();
      await rm(directory, { recursive: true, force: true });
    }
  });

  it("dispose 走优雅关闭：进程自己退干净而不是被杀", async () => {
    // 优雅路径发 shutdown 帧，bridge 应答、清会话、自己退出 —— exit code 0；
    // 强杀路径死于信号，exit code 是 null。断言的是前者。
    const outcomes: Promise<{ exitCode: number | null; signal: null }>[] = [];
    const ctx = {
      subprocess: {
        resolveExecutable: realCtx.subprocess.resolveExecutable,
        spawn: (spec: Parameters<typeof realCtx.subprocess.spawn>[0]): FakeHandle => {
          const handle = realCtx.subprocess.spawn(spec);
          outcomes.push(handle.done as Promise<{ exitCode: number | null; signal: null }>);
          return handle;
        },
      },
    };
    const client = makeClient(
      ctx as never,
      options({ pythonBin: LOCAL_PYTHON, requestTimeoutMs: 30_000, graceMs: 5000 }),
    );
    await client.ensureStarted();
    await client.dispose();
    const settled = await Promise.all(outcomes);

    expect(settled[0]?.exitCode).toBe(0);
  });

  it("dispose 的 shutdown 帧带上本端真正会等的 graceMs", async () => {
    // bridge 按这个数分配 drain / 关爬虫 / 关会话的预算；不带的话对端只能按自己的
    // 旧默认（10s）等，会比这里的 5s 更晚收完。假进程不真收尾，用 30ms 把等待压短。
    const frames: { id: string; method: string; params?: Record<string, unknown> }[] = [];
    const client = makeClient(
      fakeCtx(
        {
          onFrame: (frame) => {
            frames.push(frame);
          },
        },
        { count: 0 },
      ) as never,
      options({ graceMs: 30 }),
    );
    await client.ensureStarted();
    await client.dispose();

    const shutdown = frames.find((frame) => frame.method === "shutdown");

    expect(shutdown?.params).toStrictEqual({ graceMs: 30 });
  });
});

const GUARD_CONFIGURE = "guard.configure";
const FIRST_CWD = "/tmp/scrapling-a";
const SECOND_CWD = "/tmp/scrapling-b";
const PYTHON_A = "python-a";
const PYTHON_B = "python-b";

describe("volatile 设置热更新（sidecar 客户端）", () => {
  afterEach(drainLive);

  it("guardEnv 并入首次拉起环境，改值后只在下一次调用前发 guard.configure，不换代", async () => {
    const frames: { id: string; method: string; params?: Record<string, unknown> }[] = [];
    const spawned: SpawnedHandle = { count: 0 };
    const spawns: unknown[] = [];
    let guardEnv: Record<string, string> = { DSH_SCRAPLING_ALLOWED_HOSTS: "a.test" };
    const client = makeClient(
      fakeCtx(
        {
          onSpawn: (value) => {
            spawns.push(value);
          },
          onFrame: (frame) => {
            frames.push(frame);
          },
          reply: (id, method) =>
            method === GUARD_CONFIGURE ? { id, ok: true, result: { applied: true } } : okReply(id),
        },
        spawned,
      ) as never,
      options({ guardEnv: () => guardEnv }),
    );

    await client.ensureStarted();
    const firstSpawn = spawns[0] as { env?: Record<string, string> };

    expect(firstSpawn.env?.["DSH_SCRAPLING_ALLOWED_HOSTS"]).toBe("a.test");

    await client.call("ping");

    expect(frames.filter((frame) => frame.method === GUARD_CONFIGURE)).toHaveLength(0);

    guardEnv = { DSH_SCRAPLING_ALLOWED_HOSTS: "b.test" };
    const controller = new AbortController();
    await Promise.all([
      client.call("ping", {}, { signal: controller.signal }),
      client.call("ping"),
    ]);
    await client.call("ping");

    const synced = frames.filter((frame) => frame.method === GUARD_CONFIGURE);

    expect(synced).toHaveLength(1);
    expect(synced[0]?.params).toStrictEqual({ env: guardEnv });
    expect(spawned.count).toBe(1);
  });

  it("只有启动期 env 变化时也优雅换代，新进程拿到新环境变量", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const spawns: unknown[] = [];
    let extra = "1";
    const client = makeClient(
      fakeCtx(
        {
          onSpawn: (value) => {
            spawns.push(value);
          },
          reply: okReply,
          exitOnShutdown: true,
        },
        spawned,
      ) as never,
      options({
        env: () => ({ EXTRA: extra }),
        graceMs: () => 10,
      }),
    );

    await client.call("ping");
    extra = "2";
    await client.call("ping");

    expect(spawned.count).toBe(2);

    const firstSpawn = spawns[0] as { env?: Record<string, string> };
    const secondSpawn = spawns[1] as { env?: Record<string, string> };

    expect(firstSpawn.env?.["EXTRA"]).toBe("1");
    expect(secondSpawn.env?.["EXTRA"]).toBe("2");
  });

  it("解释器 / 工作目录 / 启动期 env 变化后优雅回收旧代并按新参数拉起", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const methods: string[] = [];
    const spawns: unknown[] = [];
    const prepared: string[] = [];
    let python = PYTHON_A;
    let cwd = FIRST_CWD;
    let extra = "1";
    let guardEnv: Record<string, string> = { DSH_SCRAPLING_ALLOWED_HOSTS: "a.test" };
    const client = makeClient(
      fakeCtx(
        {
          onSpawn: (value) => {
            spawns.push(value);
          },
          onFrame: (frame) => {
            methods.push(frame.method);
          },
          reply: (id, method) =>
            method === GUARD_CONFIGURE ? { id, ok: true, result: { applied: true } } : okReply(id),
          exitOnShutdown: true,
        },
        spawned,
      ) as never,
      options({
        pythonBin: () => python,
        cwd: () => cwd,
        env: () => ({ EXTRA: extra }),
        guardEnv: () => guardEnv,
        prepareCwd: async (dir) => {
          prepared.push(dir);
        },
        graceMs: () => 10,
      }),
    );

    await client.call("ping");

    python = PYTHON_B;
    cwd = SECOND_CWD;
    extra = "2";
    guardEnv = { DSH_SCRAPLING_ALLOWED_HOSTS: "b.test" };
    const [first, second] = await Promise.all([client.call("ping"), client.call("ping")]);
    await client.call("ping");

    expect(first).toStrictEqual({ pong: true });
    expect(second).toStrictEqual({ pong: true });
    expect(spawned.count).toBe(2);
    expect(prepared).toStrictEqual([FIRST_CWD, SECOND_CWD]);

    const secondSpawn = spawns[1] as {
      argv?: string[];
      cwd?: string;
      env?: Record<string, string>;
    };

    expect(secondSpawn.cwd).toBe(SECOND_CWD);
    expect(secondSpawn.argv?.[0]).toBe(PYTHON_B);
    expect(secondSpawn.env?.["EXTRA"]).toBe("2");
    expect(secondSpawn.env?.["DSH_SCRAPLING_ALLOWED_HOSTS"]).toBe("b.test");
    expect(methods).toContain("shutdown");
    // 新一代进程的 spawn env 已经带着新配置，不需要再热同步一次。
    expect(methods.filter((method) => method === GUARD_CONFIGURE)).toHaveLength(0);
  });

  it("握手完成前启动参数变化时，本次调用改在新一代上执行", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const spawns: unknown[] = [];
    let python = PYTHON_A;
    const ready = JSON.stringify(readyFrame());
    const client = makeClient(
      fakeCtx(
        {
          startupChunk: `${ready}\n`,
          afterStartupChunk: () => {
            python = PYTHON_B;
          },
          onSpawn: (value) => {
            spawns.push(value);
          },
          reply: okReply,
          exitOnShutdown: true,
        },
        spawned,
      ) as never,
      options({ pythonBin: () => python, graceMs: () => 10 }),
    );

    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });
    expect(spawned.count).toBe(2);
    expect((spawns[1] as { argv?: string[] }).argv?.[0]).toBe(PYTHON_B);
  });

  it("启动参数变化时先看取消信号", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    let python = PYTHON_A;
    const client = makeClient(
      fakeCtx({ reply: okReply }, spawned) as never,
      options({ pythonBin: () => python, graceMs: 1 }),
    );

    await client.ensureStarted();
    python = PYTHON_B;
    const controller = new AbortController();
    controller.abort();

    await expect(client.call("ping", {}, { signal: controller.signal })).rejects.toMatchObject({
      code: "SIDECAR_ABORTED",
    });
    expect(spawned.count).toBe(1);
  });

  it("回收旧代时 shutdown 写入失败落到强杀，强杀失败只记日志", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const lines: string[] = [];
    let python = PYTHON_A;
    const client = makeClient(
      fakeCtx({ throwOnWrite: true, failExit: true }, spawned) as never,
      options({
        pythonBin: () => python,
        graceMs: 1,
        log: (line) => {
          lines.push(line);
        },
      }),
    );

    await client.ensureStarted();
    python = PYTHON_B;

    await expect(client.call("ping")).rejects.toMatchObject({ code: "SIDECAR_CRASHED" });
    expect(lines.some((line) => line.includes("retire terminate failed"))).toBe(true);
  });

  it("握手途中的一代不因启动参数变化被硬拆，并发调用共享同一轮握手", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    let python = PYTHON_A;
    const client = makeClient(
      fakeCtx({ ready: null }, spawned) as never,
      options({ pythonBin: () => python, handshakeTimeoutMs: 30 }),
    );

    const first = client.call("ping");

    await expect.poll(() => spawned.count).toBe(1);

    python = PYTHON_B;
    const second = client.call("ping");

    await expect(first).rejects.toMatchObject({ code: "SIDECAR_HANDSHAKE_FAILED" });
    await expect(second).rejects.toMatchObject({ code: "SIDECAR_HANDSHAKE_FAILED" });
    expect(spawned.count).toBe(1);
  });

  it("静态 env 与同步 prepareCwd 也按选项处理", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const spawns: unknown[] = [];
    const prepared: string[] = [];
    const client = makeClient(
      fakeCtx(
        {
          reply: okReply,
          onSpawn: (value) => {
            spawns.push(value);
          },
        },
        spawned,
      ) as never,
      options({
        env: { STATIC_ENV: "yes" },
        prepareCwd: (dir) => {
          prepared.push(dir);
        },
      }),
    );

    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });

    expect(prepared).toStrictEqual([REPO]);

    const spawnedOptions = spawns[0] as { env?: Record<string, string> };

    expect(spawnedOptions.env?.["STATIC_ENV"]).toBe("yes");
  });

  it("requestTimeoutMs 读取器每次调用现取", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    let timeoutMs = 5000;
    const client = makeClient(
      fakeCtx(
        { reply: (id, method) => (method === "slow" ? null : okReply(id)) },
        spawned,
      ) as never,
      options({ requestTimeoutMs: () => timeoutMs }),
    );

    await client.ensureStarted();
    timeoutMs = 20;

    await expect(client.call("slow")).rejects.toMatchObject({ code: "SIDECAR_TIMEOUT" });
  });

  it("旧代 done 以异常落地时换代仍等待它退出", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    let python = PYTHON_A;
    const client = makeClient(
      fakeCtx({ crashOnExit: true, reply: okReply, exitOnShutdown: true }, spawned) as never,
      options({ pythonBin: () => python, graceMs: 100 }),
    );

    await client.ensureStarted();
    python = PYTHON_B;

    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });
    expect(spawned.count).toBe(2);
  });

  it("旧代 stdin 已销毁时不写 shutdown 帧，仍按宽限回收", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    let python = PYTHON_A;
    const client = makeClient(
      fakeCtx({ reply: okReply, exitOnShutdown: true }, spawned) as never,
      options({ pythonBin: () => python, graceMs: 1 }),
    );

    await client.ensureStarted();
    spawned.last?.stdin?.destroy();
    python = PYTHON_B;

    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });

    expect(spawned.count).toBe(2);
  });

  it("旧代没有 stdin 时不写 shutdown 帧，仍按宽限回收", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    let python = PYTHON_A;
    const client = makeClient(
      fakeCtx({ reply: okReply, exitOnShutdown: true }, spawned) as never,
      options({ pythonBin: () => python, graceMs: 1 }),
    );

    await client.ensureStarted();

    if (spawned.last !== undefined) {
      spawned.last.stdin = undefined;
    }
    python = PYTHON_B;

    await expect(client.call("ping")).resolves.toStrictEqual({ pong: true });

    expect(spawned.count).toBe(2);
  });

  it("同步途中配置再次变化时连续下发到最新值", async () => {
    const spawned: SpawnedHandle = { count: 0 };
    const frames: { id: string; method: string; params?: Record<string, unknown> }[] = [];
    let guardEnv: Record<string, string> = { DSH_SCRAPLING_ALLOWED_HOSTS: "a.test" };
    let guardReplies = 0;
    const client = makeClient(
      fakeCtx(
        {
          onFrame: (frame) => {
            frames.push(frame);
          },
          reply: (id, method) => {
            if (method !== GUARD_CONFIGURE) {
              return okReply(id);
            }
            guardReplies += 1;
            if (guardReplies === 1) {
              guardEnv = { DSH_SCRAPLING_ALLOWED_HOSTS: "c.test" };
            }
            return { id, ok: true, result: { applied: true } };
          },
        },
        spawned,
      ) as never,
      options({ guardEnv: () => guardEnv }),
    );

    await client.ensureStarted();
    guardEnv = { DSH_SCRAPLING_ALLOWED_HOSTS: "b.test" };
    await client.call("ping");

    const synced = frames.filter((frame) => frame.method === GUARD_CONFIGURE);

    expect(synced).toHaveLength(2);
    expect(synced[0]?.params).toStrictEqual({ env: { DSH_SCRAPLING_ALLOWED_HOSTS: "b.test" } });
    expect(synced[1]?.params).toStrictEqual({ env: { DSH_SCRAPLING_ALLOWED_HOSTS: "c.test" } });
  });
});
