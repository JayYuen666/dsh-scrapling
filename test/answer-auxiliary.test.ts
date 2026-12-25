// dsh-scrapling/test/answer-auxiliary.test.ts —— 页面问答接入 AuxiliaryModel 任务槽。
//
// 覆盖任务槽生效时的路由、prepareCall 的 configure 与 prepared.config 透传，以及任务槽缺席、
// 宿主缺少 prepareCall、目录预检与错误归一这些边界。

import type { Context } from "@deepseek-ai/cordis";
import { describe, expect, it } from "vitest";
import { createAnswerer } from "../lib/answer.ts";
import type {
  AnswerModelSelection,
  AnswerModelSlot,
  AnswerRequest,
  AnswerResult,
  AnswerRoute,
} from "../lib/answer.ts";
import { MESSAGES } from "../lib/messages.ts";

const ZH = MESSAGES.zh;
const SIGNAL = new AbortController().signal;
const PRIMARY: AnswerRoute = { provider: "primary-p", model: "primary-m" };
const AUX: AnswerRoute = { provider: "aux-p", model: "aux-m" };
const QUESTION = "这个页面讲了什么？";
const ANSWER_TEXT = "辅助模型给出的答案";
const MAX_TOKENS = 321;
const ANSWER_PURPOSE = "scrapling-answer";
const NO_ROUTE: AnswerRoute | undefined = undefined;
const ANSWER_CHUNKS: unknown[] = [
  { type: "text-delta", text: ANSWER_TEXT },
  { type: "finish", reason: { kind: "stop" } },
];
/** 任务槽未改写采样字段时的 configure：恒等返回宿主传入的 controls。 */
const CONFIGURE = <TControls extends Record<string, unknown>>(controls: TControls): TControls =>
  controls;

/** 改写采样字段的 configure：验证最终流不会被原始调用参数盖回。 */
function samplingConfigure(controls: { temperature?: number; maxTokens?: number }): {
  temperature: number;
  maxTokens: number;
  stop: string[];
} {
  return {
    ...controls,
    temperature: 0.8,
    maxTokens: 999,
    stop: ["\nSTOP"],
  };
}

function request(overrides: Partial<AnswerRequest> = {}): AnswerRequest {
  return {
    question: QUESTION,
    context: "页面正文。",
    url: "http://example.test/aux",
    agent: undefined,
    signal: SIGNAL,
    ...overrides,
  };
}

function chunksOf(chunks: unknown[]): AsyncIterable<unknown> {
  return {
    async *[Symbol.asyncIterator](): AsyncIterator<unknown> {
      for (const chunk of chunks) {
        yield chunk;
      }
    },
  };
}

function codedError(code: string, message: string): Error {
  const error = new Error(message);
  Object.defineProperty(error, "code", { value: code });
  return error;
}

interface PreparedConfig {
  provider: string;
  model: string;
  temperature?: number;
  maxTokens?: number;
  stop?: readonly string[];
  reasoningEffort?: string;
}

/** 宿主 callConfigEquals 逐位比较的调用配置键；messages/system/signal/purpose 不在其中。 */
const CALL_CONFIG_KEYS = [
  "provider",
  "model",
  "reasoningEffort",
  "temperature",
  "maxTokens",
  "stop",
] as const;

/** 模拟 dsh-llm 在 prepared.stream 里的 INVALID_PREPARED_CALL 校验。 */
function assertCallConfigMatches(options: unknown, config: PreparedConfig): void {
  const actual = options as Record<string, unknown>;
  for (const key of CALL_CONFIG_KEYS) {
    const expected = config[key];
    const got = actual[key];
    const equal =
      Array.isArray(expected) && Array.isArray(got)
        ? expected.length === got.length && expected.every((item, index) => item === got[index])
        : expected === got;
    if (!equal) {
      const error = new Error(`prepared LLM call config changed before adapter dispatch: ${key}`);
      Object.defineProperty(error, "code", { value: "INVALID_PREPARED_CALL" });
      throw error;
    }
  }
}

interface PreparedCallRecord {
  readonly config: PreparedConfig;
  readonly signal: AbortSignal | undefined;
  readonly configure: unknown;
  readonly streamedOptions: unknown[];
}

interface StreamedOptions {
  readonly purpose?: string;
  readonly signal?: AbortSignal;
  readonly system?: string;
  readonly messages?: readonly { readonly content: readonly { readonly text: string }[] }[];
  readonly reasoningEffort?: string;
  readonly provider?: string;
  readonly model?: string;
  readonly temperature?: number;
  readonly maxTokens?: number;
  readonly stop?: readonly string[];
}

interface PrepareCtx {
  readonly ctx: Context;
  readonly prepared: PreparedCallRecord[];
  readonly legacy: unknown[];
}

/** 造带 prepareCall 与 stream 的假 ctx.llm；可选的 catalog 用于验证目录预检的路由。 */
function ctxWithPrepare(chunks: unknown[], catalog?: readonly string[]): PrepareCtx {
  const prepared: PreparedCallRecord[] = [];
  const legacy: unknown[] = [];
  const catalogPart =
    catalog === undefined
      ? {}
      : {
          listModels: async (): Promise<readonly { id: string }[]> => catalog.map((id) => ({ id })),
          isModelInCatalog: async (_provider: string, model: string): Promise<boolean> =>
            catalog.includes(model),
        };
  const llm = {
    ...catalogPart,
    stream: (options: unknown): AsyncIterable<unknown> => {
      legacy.push(options);
      return chunksOf(chunks);
    },
    prepareCall: async (
      input: unknown,
      signal?: AbortSignal,
      configure?: unknown,
    ): Promise<unknown> => {
      // type-escape: prepareCall 的入参形状由 lib/answer.ts 的调用契约决定，夹具只读取配置字段
      const full = input as PreparedConfig;
      const { provider: _provider, model: _model, ...controls } = full;
      let proposed: PreparedConfig = full;
      if (typeof configure === "function") {
        const configured = (configure as (value: typeof controls) => unknown)(controls);
        if (configured !== null && typeof configured === "object") {
          proposed = { ...full, ...(configured as Partial<PreparedConfig>) };
        }
      }
      // 宿主在 configure 之后解析模型默认；夹具用固定的 reasoningEffort 模拟这一步。
      const resolved: PreparedConfig = { ...proposed, reasoningEffort: "low" };
      const record: PreparedCallRecord = {
        config: resolved,
        signal,
        configure,
        streamedOptions: [],
      };
      prepared.push(record);
      return {
        config: record.config,
        stream: (options: unknown): AsyncIterable<unknown> => {
          assertCallConfigMatches(options, resolved);
          record.streamedOptions.push(options);
          return chunksOf(chunks);
        },
      };
    },
  };
  // type-escape: 假 ctx 只实现被测代码取用的 get 面，Context 其余成员由宿主提供
  const ctx = {
    get: (name: string): unknown => (name === "llm" ? llm : undefined),
  } as unknown as Context;
  return { ctx, prepared, legacy };
}

interface SlotCall {
  readonly primary: AnswerRoute | undefined;
  readonly signal: AbortSignal | undefined;
}

function slotOf(
  resolve: (
    primary: AnswerRoute | undefined,
    signal?: AbortSignal,
  ) => Promise<AnswerModelSelection>,
): { slot: AnswerModelSlot; calls: SlotCall[] } {
  const calls: SlotCall[] = [];
  const slot: AnswerModelSlot = {
    resolve: (primary, signal): Promise<AnswerModelSelection> => {
      calls.push({ primary, signal });
      return resolve(primary, signal);
    },
  };
  return { slot, calls };
}

function answererOf(
  ctx: Context,
  slot?: AnswerModelSlot,
  primary: AnswerRoute | null = PRIMARY,
): (request: AnswerRequest) => Promise<AnswerResult> {
  const route = primary ?? NO_ROUTE;
  return createAnswerer({
    ctx,
    override: () => route,
    fallback: () => route,
    maxTokens: () => MAX_TOKENS,
    messages: ZH,
    ...(slot === undefined ? {} : { slot }),
  });
}

describe("createAnswerer 的辅助模型任务槽", () => {
  it("任务选出的路由与 configure 进入 prepareCall，流配置沿用 prepared.config", async () => {
    const { slot, calls } = slotOf(async () => ({ route: AUX, configure: CONFIGURE }));
    const { ctx, prepared, legacy } = ctxWithPrepare(ANSWER_CHUNKS);

    const result = await answererOf(ctx, slot)(request());

    expect(result).toStrictEqual({
      answer: ANSWER_TEXT,
      provider: AUX.provider,
      model: AUX.model,
    });
    expect(calls).toHaveLength(1);
    expect(calls[0]?.primary).toStrictEqual(PRIMARY);
    expect(calls[0]?.signal).toBe(SIGNAL);
    expect(prepared).toHaveLength(1);
    expect(prepared[0]?.config).toStrictEqual({
      provider: AUX.provider,
      model: AUX.model,
      temperature: 0,
      maxTokens: MAX_TOKENS,
      reasoningEffort: "low",
    });
    expect(prepared[0]?.signal).toBe(SIGNAL);
    expect(prepared[0]?.configure).toBe(CONFIGURE);
    expect(legacy).toHaveLength(0);

    const streamed = prepared[0]?.streamedOptions[0] as StreamedOptions | undefined;

    expect(streamed).toMatchObject({
      provider: AUX.provider,
      model: AUX.model,
      purpose: ANSWER_PURPOSE,
      reasoningEffort: "low",
      temperature: 0,
      maxTokens: MAX_TOKENS,
      system: ZH.answerSystemPrompt,
      signal: SIGNAL,
    });
    expect(streamed?.messages?.[0]?.content[0]?.text).toContain(QUESTION);
  });

  it("configure 改写采样字段后，最终流沿用改写值，不被调用初值覆盖", async () => {
    // 宿主 prepareCall 会冻结 configure 的结果；旧实现把原始 call 整体展开在 prepared.config
    // 之后，temperature/maxTokens 会盖回 configure 的值，触发 INVALID_PREPARED_CALL 或覆盖宿主默认。
    const { slot } = slotOf(async () => ({
      route: AUX,
      configure: samplingConfigure,
    }));
    const { ctx, prepared } = ctxWithPrepare(ANSWER_CHUNKS);

    await expect(answererOf(ctx, slot)(request())).resolves.toMatchObject({
      provider: AUX.provider,
      model: AUX.model,
    });

    const streamed = prepared[0]?.streamedOptions[0] as StreamedOptions | undefined;

    expect(prepared[0]?.config).toMatchObject({
      temperature: 0.8,
      maxTokens: 999,
      stop: ["\nSTOP"],
    });
    expect(streamed).toMatchObject({
      provider: AUX.provider,
      model: AUX.model,
      temperature: 0.8,
      maxTokens: 999,
      stop: ["\nSTOP"],
      purpose: ANSWER_PURPOSE,
      system: ZH.answerSystemPrompt,
      signal: SIGNAL,
    });
    expect(streamed?.messages?.[0]?.content[0]?.text).toContain(QUESTION);
  });

  it("configure 缺省或恒等时，调用初值经 prepared.config 原样到达最终流", async () => {
    const { slot } = slotOf(async () => ({ route: AUX }));
    const { ctx, prepared } = ctxWithPrepare(ANSWER_CHUNKS);

    await answererOf(ctx, slot)(request());

    const streamed = prepared[0]?.streamedOptions[0] as StreamedOptions | undefined;

    expect(prepared[0]?.config).toMatchObject({
      temperature: 0,
      maxTokens: MAX_TOKENS,
    });
    expect(streamed).toMatchObject({
      temperature: 0,
      maxTokens: MAX_TOKENS,
      purpose: ANSWER_PURPOSE,
    });
  });

  it("主路由缺席时任务槽仍能给出固定或辅助路由，并把 undefined 传给槽", async () => {
    const { slot, calls } = slotOf(async () => ({ route: AUX }));
    const { ctx, prepared } = ctxWithPrepare(ANSWER_CHUNKS);

    const result = await answererOf(ctx, slot, null)(request());

    expect(result).toStrictEqual({
      answer: ANSWER_TEXT,
      provider: AUX.provider,
      model: AUX.model,
    });
    expect(calls[0]?.primary).toBeUndefined();
    expect(prepared[0]?.config).toStrictEqual({
      provider: AUX.provider,
      model: AUX.model,
      temperature: 0,
      maxTokens: MAX_TOKENS,
      reasoningEffort: "low",
    });
  });

  it("无主路由且任务只跟随主模型时报 ANSWER_NO_ROUTE，不调用 prepareCall", async () => {
    const missing = codedError(
      "AUXILIARY_MODEL_UNAVAILABLE",
      "Select a primary model or set an auxiliary model.",
    );
    const { slot, calls } = slotOf(async () => {
      throw missing;
    });
    const { ctx, prepared } = ctxWithPrepare(ANSWER_CHUNKS);

    await expect(answererOf(ctx, slot, null)(request())).rejects.toMatchObject({
      code: "ANSWER_NO_ROUTE",
    });
    expect(calls[0]?.primary).toBeUndefined();
    expect(prepared).toHaveLength(0);
  });

  it.each([
    [
      "有主路由时任务槽的 AUXILIARY_MODEL_UNAVAILABLE 不映射",
      PRIMARY,
      "AUXILIARY_MODEL_UNAVAILABLE",
    ],
    ["无主路由时任务槽的其他错误不映射", null, "AUXILIARY_TASK_DISCOVERY_FAILED"],
  ] as const)("%s", async (_label, primary, code) => {
    const failure = codedError(code, "task lookup failed");
    const { slot } = slotOf(async () => {
      throw failure;
    });
    const { ctx, prepared } = ctxWithPrepare(ANSWER_CHUNKS);

    await expect(answererOf(ctx, slot, primary)(request())).rejects.toMatchObject({
      code: "ANSWER_FAILED",
    });
    await expect(answererOf(ctx, slot, primary)(request())).rejects.toThrow(/task lookup failed/u);
    expect(prepared).toHaveLength(0);
  });

  it("任务槽存在但宿主没有 prepareCall 时退回 stream，仍使用任务选出的路由", async () => {
    const { slot } = slotOf(async () => ({ route: AUX }));
    const legacy: unknown[] = [];
    // type-escape: 测试桩只给 answer 读取的 llm 服务，Context 其余面与此用例无关
    const ctx = {
      get: (name: string): unknown =>
        name === "llm"
          ? {
              stream: (options: unknown): AsyncIterable<unknown> => {
                legacy.push(options);
                return chunksOf(ANSWER_CHUNKS);
              },
            }
          : undefined,
    } as unknown as Context;

    const result = await answererOf(ctx, slot)(request());

    expect(result.provider).toBe(AUX.provider);
    expect(legacy).toHaveLength(1);
    expect(legacy[0]).toMatchObject({
      provider: AUX.provider,
      model: AUX.model,
      temperature: 0,
      maxTokens: MAX_TOKENS,
      signal: SIGNAL,
      purpose: ANSWER_PURPOSE,
    });
  });

  it("没有任务槽时即使宿主提供 prepareCall 也继续走 stream", async () => {
    const { ctx, prepared, legacy } = ctxWithPrepare(ANSWER_CHUNKS);

    const result = await answererOf(ctx)(request());

    expect(result.provider).toBe(PRIMARY.provider);
    expect(prepared).toHaveLength(0);
    expect(legacy).toHaveLength(1);
    expect(legacy[0]).toMatchObject({
      provider: PRIMARY.provider,
      model: PRIMARY.model,
      temperature: 0,
      maxTokens: MAX_TOKENS,
      signal: SIGNAL,
    });
  });

  it("目录预检按任务选出的路由判断", async () => {
    const { slot } = slotOf(async () => ({ route: AUX }));
    const { ctx, prepared } = ctxWithPrepare(ANSWER_CHUNKS, [PRIMARY.model]);

    await expect(answererOf(ctx, slot)(request())).rejects.toMatchObject({
      code: "ANSWER_MODEL_UNKNOWN",
    });
    expect(prepared).toHaveLength(0);
  });

  it("prepareCall 抛错归一为 ANSWER_FAILED", async () => {
    const { slot } = slotOf(async () => ({ route: AUX }));
    // type-escape: 测试桩只给 answer 读取的 llm 服务，Context 其余面与此用例无关
    const ctx = {
      get: (name: string): unknown =>
        name === "llm"
          ? {
              stream: (): never => {
                throw new Error("legacy stream must not run");
              },
              prepareCall: async (): Promise<never> => {
                throw new Error("prepare failed");
              },
            }
          : undefined,
    } as unknown as Context;

    await expect(answererOf(ctx, slot)(request())).rejects.toMatchObject({
      code: "ANSWER_FAILED",
    });
    await expect(answererOf(ctx, slot)(request())).rejects.toThrow(/prepare failed/u);
  });
});
