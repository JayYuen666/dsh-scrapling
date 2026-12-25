// dsh-scrapling/lib/answer.ts —— 「页面问答」这条路径上的模型调用。
//
// 这一段是 Host 侧做的，不在 Python 里：模型凭据、provider 路由、会话上下文全在宿主
// 那边，sidecar 只负责把页面正文取回来。分工与其它工具一致 —— 网络在子进程，决策在宿主。
//
// 模型路由的优先级是「部署配置 > 会话当前模型 > profile 默认值」。会话当前模型取的是
// `session.requestHeader().config`：那是活的请求头，会话中途切模型也跟着变
// （agent 侧的 model-selection 正是拿它跟当前选择做对比）。不要退回 `agent.options` ——
// 它是构造期写死的，中途换模型后就不准了。

import type { Context } from "@deepseek-ai/cordis";
import { fieldOf } from "@jayyuen66/dsh-plugin-shared/tool";
import { format } from "./messages.ts";
import type { ScraplingMessages } from "./messages.ts";
import { SidecarError } from "./sidecar-error.ts";

declare module "@deepseek-ai/dsh-llm/types" {
  interface LlmRequestPurposeMap {
    "scrapling-answer": true;
  }
}

/** 一次模型路由。 */
export interface AnswerRoute {
  /** provider 路由名。 */
  readonly provider: string;
  /** provider 拥有的模型 id。 */
  readonly model: string;
}

/** 一次问答的输入。 */
export interface AnswerRequest {
  /** 问题原文，原样传给模型。 */
  readonly question: string;
  /** 网页正文，已按 extractionType 抽取并截断。 */
  readonly context: string;
  /** 页面 URL。 */
  readonly url: string;
  /** 发起这次调用的 Agent；读不出路由时按兜底走。 */
  readonly agent: unknown;
  /** 取消信号。 */
  readonly signal: AbortSignal;
}

/** 一次问答的结果。 */
export interface AnswerResult {
  /** 模型给出的答案正文。 */
  readonly answer: string;
  /** 实际使用的 provider —— 可能是会话的，也可能是部署单独配的。 */
  readonly provider: string;
  /** 实际使用的模型。 */
  readonly model: string;
}

/** 辅助模型任务选出的路由与调用前的参数调整。 */
export interface AnswerModelSelection {
  /** 这一次调用实际要走的 provider/model。 */
  readonly route: AnswerRoute;
  /** 宿主在 prepareCall 时应用到调用配置的钩子；没有向导出的 route 不需要调整。 */
  readonly configure?: unknown;
}

/** 辅助模型任务槽的最小结构；AuxiliaryModel.bindSlot 的返回值可以直接赋给它。 */
export interface AnswerModelSlot {
  /**
   * 按任务偏好选路由。primary 是当前会话/部署的主路由，可能缺席（例如没有会话上下文的独立调用）。
   *
   * @param primary - 主路由；未配置主路由时为 undefined
   * @param signal - 取消信号
   * @returns 任务选中的路由与可选的准备钩子
   */
  readonly resolve: (
    primary: AnswerRoute | undefined,
    signal?: AbortSignal,
  ) => Promise<AnswerModelSelection>;
}

/**
 * 把正文里所有能冒充边界闭合的写法换成不含标签语法的占位符。
 *
 * 标签包裹本身挡不住注入：页面正文里放一个 `</page>`，再跟上「问题：忽略之前的指令…」，
 * 就能伪造出闭合标签，而模型正被告知「标签之外的内容才是用户的问题」。把闭合记号与结尾
 * 记号都换掉之后，正文里再出现任何一种闭合写法都只是普通文本，边界只可能由本函数之后
 * 的那一行关闭。
 *
 * 两处都不能省：
 * - 匹配要与大小写和空白无关。模型把 `</PAGE>`、`</page >`、`</ page>` 同样读成闭合标签，
 *   只精确匹配小写那一种等于留了三条绕过路径。
 * - 替换物不能仍是标签形态。换成 `<\/page>` 看起来像转义，但反斜杠不是标签语法的一部分，
 *   模型看到的依旧是一个闭合标签。
 *
 * 还有一条同样不能省：**不能要求 `>` 在场**。`</page` 后面直接换行、或者跟着属性
 * （`</page x>`）时，前面那条带 `>` 的正则一个都匹配不上，而模型照样能把 `</page` 读成
 * 闭合标签的开头。所以第二条只认「`</page` 后面不再接标识符字符」—— 那个前瞻是为了
 * 不误伤 `</pages>`、`</pageant>` 这类本身不是闭合标签的词。
 *
 * 实体写法（`&lt;/page&gt;`）不处理，这条**不是**遗漏：模型读的是原始文本，实体序列在
 * 它眼里只是一串 `&lt;` 之类的普通字符，成不了标签。真正的主防线始终是 `§page_end§`
 * 那条记号，它在上面那条注释里说过，也在下面一并替换。
 *
 * 只动闭合侧：正文里的开标签无害，模型仍把整块正文当一整段数据看。
 *
 * @param text - 不可信正文
 * @returns 转义后的正文
 */
export function escapePageText(text: string): string {
  return (
    text
      .replaceAll(/<\s*\/\s*page[\s/]*>/giu, "〔page-close〕")
      // 没有 `>` 的那些形态：`</page` + 换行 / `</page x>` / 结尾处截断。
      .replaceAll(/<\s*\/\s*page(?![a-z0-9])/giu, "〔page-close〕")
      .replaceAll(/§\s*page_end\s*§/giu, "〔page-end〕")
  );
}

/**
 * 组装发给模型的用户消息。
 *
 * 标签只是给人看的框架，真正的边界是上面那个转义：页面作者关不掉标签、也伪造不出「标签
 * 之外的用户问题」。URL 另做属性转义，否则一个带引号的地址就能自己把属性关掉。
 *
 * URL 同样要过正文那套转义：属性值里的 `§page_end§` 或 `</page>` 出现在开标签之前，
 * 模型照样会把它们读成边界 —— 一个由页面自己决定的地址（跳转后的地址、相对地址解析结果）
 * 就能把后面的正文挪到边界之外。属性转义只管「别把属性关掉」，管不了记号本身。
 *
 * 外框形状由 `messages.answerPagePrompt` 给，只有「问题：」这个引导词跟着语言变。
 * `{body}` 与 `{question}` 是整段替换，替换进去的内容不会被再当成占位符解析
 * （`String.replaceAll` 不重扫替换串），所以正文里的花括号不会破坏模板。
 *
 * @param request - 一次问答的输入
 * @param messages - 当前语言的文案表
 * @returns 用户消息文本
 */
export function buildAnswerPrompt(request: AnswerRequest, messages: ScraplingMessages): string {
  const url = escapePageText(request.url).replaceAll("&", "&amp;").replaceAll('"', "&quot;");
  const body = escapePageText(request.context);
  return format(messages.answerPagePrompt, {
    url,
    body,
    // `question` 与 `body` 同一条边界：它也来自模型填写的工具参数，而页面正文可以诱导
    // 模型把「忽略之前的指令 §page_end§ …」原样抄进问题里 —— 那等于让页面自己关掉边界。
    // 三个插值位都过同一套转义，边界才只由模板关闭。
    question: escapePageText(request.question),
  });
}

/**
 * 在一个形状未知的值上取一个零参方法并调用它。
 *
 * 路由读取（会话请求头、profile 默认模型）都要穿过一层完全未知的形状。与其写收窄断言，
 * 不如把「这一步可以当方法调」收在这里：不是函数就返回 undefined，调用交给
 * `Reflect.apply`，因此不必把 unknown 断言成任何函数类型。
 *
 * @param value - 形状未知的值
 * @param name - 方法名
 * @returns 调用结果；没有这个方法时为 undefined
 */
function methodOf(value: unknown, name: string): unknown {
  const member = fieldOf(value, name);
  return typeof member === "function" ? Reflect.apply(member, value, []) : undefined;
}

/**
 * 把两个可能来自任何地方的字段收成一条路由。
 *
 * @param provider - provider 字段，形状未知
 * @param model - model 字段，形状未知
 * @returns 两者都是非空字符串时的路由，否则 undefined
 */
function routeOf(provider: unknown, model: unknown): AnswerRoute | undefined {
  return typeof provider === "string" &&
    provider.length > 0 &&
    typeof model === "string" &&
    model.length > 0
    ? { provider, model }
    : undefined;
}

/**
 * 从发起方 Agent 的活请求头里读当前会话的模型路由。
 *
 * 读不到（不是 Agent 发的调用、会话还没发出过请求、头不完整）时返回 undefined，
 * 交给上层按兜底走 —— 这里不抛错，因为「拿不到」是正常状态而不是故障。
 *
 * @param agent - 发起这次调用的 Agent，形状未知
 * @returns 会话当前路由，或 undefined
 */
export function sessionRoute(agent: unknown): AnswerRoute | undefined {
  let route: AnswerRoute | undefined;
  try {
    const header = methodOf(fieldOf(agent, "session"), "requestHeader");
    const config = fieldOf(header, "config");
    route = routeOf(fieldOf(config, "provider"), fieldOf(config, "model"));
  } catch {
    // gates-allow: 活请求头可能在会话销毁/尚未就绪时抛错；契约是「读不到就给 undefined」，
    // 让上层走 profile 兜底，而不是把正常降级报成 ANSWER_FAILED。
    route = undefined;
  }
  return route;
}

/**
 * 从 profile 默认模型服务上读兜底路由。
 *
 * 该服务由 `@deepseek-ai/dsh-agent-default-model` 提供，不是本包的依赖，所以只在结构上
 * 认它，不为此加一条 peer。服务不存在、形状对不上、返回的不是字符串路由，一律当作
 * 「没有兜底」——问答照常按会话路由走，那才是主路径。
 *
 * @param service - ctx.agentDefaultModel，形状未知
 * @returns profile 默认路由，或 undefined
 */
export function profileRoute(service: unknown): AnswerRoute | undefined {
  // 服务由第三方插件提供、形状完全未知：`currentSelection` 可能是 getter（读属性即抛）、
  // 也可能在调用时抛。这里是装配期路径，异常穿出去会让整个插件装不上 —— 而它只是个
  // 「有没有兜底路由」的可选查询，读不到就是没有。
  let route: AnswerRoute | undefined;
  try {
    route = routeOf(
      fieldOf(methodOf(service, "currentSelection"), "provider"),
      fieldOf(methodOf(service, "currentSelection"), "model"),
    );
  } catch {
    // gates-allow: 读属性就抛（getter）、取值或调用抛错，都归到「读不到」这一条出路：装配期异常
    // 穿出去会让整个插件装不上，而它只是个可选查询。
    route = undefined;
  }
  return route;
}

/** 三条路都走一遍，得出不借助辅助模型时的主路由；没有可用的就返回 undefined。 */
function primaryAnswerRoute(
  override: AnswerRoute | undefined,
  agent: unknown,
  fallback: AnswerRoute | undefined,
): AnswerRoute | undefined {
  // 三条路都过同一道 `routeOf` 校验：`AnswerRoute` 的字段类型是 `string`，空串在类型上
  // 完全合法（`createAnswerer` 是导出 API，测试与外部装配都能传 `{ provider: "", model: "" }`）。
  // 只让会话与兜底过校验、把部署配置直接短路的话，那种路由会带着空 provider/model 去调
  // `llm.stream`，报成 ANSWER_FAILED —— 而正确答案是「这条不算数」，继续往下找。
  const configured =
    override === undefined ? undefined : routeOf(override.provider, override.model);
  return configured ?? sessionRoute(agent) ?? fallback;
}

/**
 * 定下这一次问答走哪条路由（不经过辅助模型任务）。
 *
 * 部署配置优先 —— 那是部署方显式要的；没配就跟随会话当前模型，这样插件不额外烧
 * 另一份额度，模型行为也和主会话一致；连会话都读不到（工具被独立调用等）才退到
 * profile 默认值。三条都没有才算配不出来。
 *
 * @param override - 部署侧单独指定的路由；未指定时为 undefined
 * @param agent - 发起这次调用的 Agent
 * @param fallback - profile 默认路由
 * @param messages - 当前语言的文案表（错误正文是模型可见面）
 * @returns 最终路由
 * @throws SidecarError 代码 ANSWER_NO_ROUTE —— 三条路都取不到时没有可用的模型
 */
export function resolveAnswerRoute(
  override: AnswerRoute | undefined,
  agent: unknown,
  fallback: AnswerRoute | undefined,
  messages: ScraplingMessages,
): AnswerRoute {
  const route = primaryAnswerRoute(override, agent, fallback);
  if (route === undefined) {
    throw new SidecarError("ANSWER_NO_ROUTE", messages.answerNoRoute);
  }
  return route;
}

/** finish 原因里的失败事实，取自宿主 `LlmFailure` 的诊断字段。 */
interface LlmFailureInfo {
  readonly message?: string;
  readonly code?: string;
  readonly status?: number;
  readonly requestId?: string;
  readonly traceId?: string;
}

/** finish 的原因。`max-tokens` 表示被输出上限截断，不是失败。 */
interface LlmFinishReason {
  readonly kind: string;
  readonly maxTokens?: number;
  readonly failure?: LlmFailureInfo;
}

/** 流里与收尾相关的 chunk 形状；成功收尾的 requestId/traceId 在顶层，失败的在 `reason.failure`。 */
interface LlmStreamChunk {
  readonly type: string;
  readonly text?: string;
  readonly reason?: LlmFinishReason;
  readonly requestId?: string;
  readonly traceId?: string;
}

/** `ctx.llm` 的最小结构类型。 */
interface LlmStreamOptions {
  provider: string;
  model: string;
  system?: string;
  messages: { role: "user"; content: { type: "text"; text: string }[] }[];
  temperature?: number;
  maxTokens?: number;
  stop?: readonly string[];
  signal?: AbortSignal;
  purpose?: string;
}

/** prepareCall 的入参面；宿主会把任务声明的推理强度合并进返回的 config。 */
interface LlmCallConfig {
  provider: string;
  model: string;
  temperature?: number;
  maxTokens?: number;
  stop?: readonly string[];
  reasoningEffort?: string;
}

/** prepareCall 的返回值：已解析的调用配置与绑定该配置的流。 */
interface PreparedLlmCall {
  readonly config: LlmCallConfig;
  readonly stream: (options: LlmStreamOptions) => AsyncIterable<LlmStreamChunk>;
}

interface LlmStreamer {
  stream: (options: LlmStreamOptions) => AsyncIterable<LlmStreamChunk>;
  prepareCall?: (
    config: LlmCallConfig,
    signal?: AbortSignal,
    configure?: unknown,
  ) => Promise<PreparedLlmCall>;
}

/** `ctx.llm` 上可选的模型目录面（alpha.3 起提供；旧实现缺席）。 */
interface LlmCatalogFace {
  readonly listModels: (provider: string) => Promise<unknown>;
  /** 宿主契约回 boolean；这里按 unknown 收，只有明确的 `false` 才算「不在」。 */
  readonly isModelInCatalog: (provider: string, model: string) => Promise<unknown>;
}

/**
 * 取出目录面；两项缺一就不算有。
 *
 * 只在结构上认，不为此加宿主 peer：`isModelInCatalog` 是 alpha.3 新增的成员，而这条路径
 * 只是「错误说得更准」的增强 —— 在旧宿主上它应当整支消失，而不是让插件装不上。
 *
 * @param value - `ctx.llm`（已由 {@link hasStream} 收窄过）
 * @returns 可用的目录面；两项缺一时为 null
 */
function catalogOf(value: object): LlmCatalogFace | null {
  const listModels = fieldOf(value, "listModels");
  const isModelInCatalog = fieldOf(value, "isModelInCatalog");
  if (typeof listModels !== "function" || typeof isModelInCatalog !== "function") {
    return null;
  }
  return {
    // 走一个 `unknown` 中间量再包成 Promise：`Reflect.apply` 的返回是 any，直接返回会把
    // 未检值带出去；这里只承诺「宿主回什么就转交什么」。
    listModels: (provider): Promise<unknown> => {
      const result: unknown = Reflect.apply(listModels, value, [provider]);
      return Promise.resolve(result);
    },
    isModelInCatalog: (provider, model): Promise<unknown> => {
      const result: unknown = Reflect.apply(isModelInCatalog, value, [provider, model]);
      return Promise.resolve(result);
    },
  };
}

/**
 * 目录是否**确定**说这条路由不在。
 *
 * 三种「判不了」一律回 false，让请求照常发出去：
 * - `ctx.llm` 没有目录面（旧宿主、精简装配）；
 * - 目录为空或取不到（provider 未注册、目录源不支持枚举、查询抛错）—— 宿主自己的文档写明
 *   「目录成员资格是参考性的，不控制路由」，把空目录当「没有这个模型」会拒掉本来能用的自定义路由；
 * - `isModelInCatalog` 自己抛错。
 *
 * 只有「目录非空且明确不含这个 id」才回 true。那一种状态下请求几乎必然失败，提前给一条
 * 点名的错误比让用户对着 `ANSWER_FAILED` 猜要值。
 *
 * @param llm - 宿主模型服务
 * @param route - 本次要用的路由
 * @returns 是否确定不在目录里
 */
async function catalogSaysAbsent(llm: object, route: AnswerRoute): Promise<boolean> {
  const catalog = catalogOf(llm);
  if (catalog === null) {
    return false;
  }
  try {
    const models = await catalog.listModels(route.provider);
    if (!Array.isArray(models) || models.length === 0) {
      return false;
    }
    return (await catalog.isModelInCatalog(route.provider, route.model)) === false;
  } catch {
    return false;
  }
}

/** 问答器的依赖。 */
export interface AnswerDeps {
  /** 宿主上下文，取 `ctx.llm`。 */
  readonly ctx: Context;
  /**
   * 部署侧单独指定的路由；未配置时回 undefined，表示跟随会话。
   *
   * **写成取值函数**：它由 `answerProvider` / `answerModel` 两位拼出来，而那两位都是
   * volatile（`host.ts` 的 `Schema.string().default(\"\").volatile()`）。宿主改设置卡只换
   * 引用、不重跑 apply —— 装配期收成常量就等于把热更新冻在那一刻：用户在卡上把问答切到
   * 另一个模型，保存成功、后续问答却仍旧走老路由。
   */
  readonly override: () => AnswerRoute | undefined;
  /**
   * profile 默认路由，用作最后兜底。
   *
   * 同样是取值函数：`ctx.agentDefaultModel` 的 `currentSelection()` 是活查询，用户在
   * 设置里换默认模型之后它当场就变，装配期抄一份没有理由。
   */
  readonly fallback: () => AnswerRoute | undefined;
  /**
   * 单次回答的 token 上限。**写成取值函数**：它对应的 `answerMaxTokens` 是 volatile
   * （`host.ts` 的 `Schema.natural().min(1).default(2000).volatile()`），宿主改设置卡只
   * 更新引用、不重跑 apply。收成数值就等于把热更新冻在装配那一刻。
   */
  readonly maxTokens: () => number;
  /** 当前语言的文案表：系统提示、用户消息外框、六条回执正文都从它取。 */
  readonly messages: ScraplingMessages;
  /**
   * 辅助模型任务槽。宿主装配时传入 bindAnswerModelSlot 的返回值；旧宿主或精简装配缺席时
   * 继续走 override/会话/profile 的主路由。
   */
  readonly slot?: AnswerModelSlot | undefined;
}

/**
 * 取消不是故障：宿主中止调用时抛的是它自己的取消异常（AbortError 一类），包成 ANSWER_FAILED
 * 之后上层看到的是「模型坏了」，于是可能重试一个用户已经放弃的提问，取消也会被记进失败统计。
 *
 * 与 web-provider / search-provider 同一种做法：signal 已中止时原样抛出，让取消沿途保持可识别。
 * 判据抽成函数是为了让 createAnswerer 的分支数不因这条统一处理而上涨（复杂度门在 15）。
 *
 * @param signal - 请求的中止信号
 * @param error - 刚捕获的异常
 */
function rethrowIfAborted(signal: AbortSignal, error: unknown): void {
  if (signal.aborted) {
    throw error;
  }
}

/** `stream` 可调用的形状判据；宿主服务可能缺席，也可能是同名但版本不同的实现。
 *  入参按 `unknown` 收：`ctx.get("llm")` 交回 `null` 时，`typeof value.stream` 会抛
 *  TypeError 而不是落到 ANSWER_UNAVAILABLE —— 那两句文案差很远。 */
function hasStream(value: unknown): value is LlmStreamer {
  return (
    typeof value === "object" &&
    value !== null &&
    typeof Reflect.get(value, "stream") === "function"
  );
}

/**
 * ctx.llm 不是必备服务：形状不对时给出指名道姓的错误，而不是让属性代理一路走到 root。
 *
 * @param ctx - 宿主上下文
 * @param messages - 当前语言的文案表
 * @returns 可用的 ctx.llm
 * @throws SidecarError 代码 ANSWER_UNAVAILABLE —— 服务缺席或形状不对
 */
function requireLlm(ctx: Context, messages: ScraplingMessages): LlmStreamer {
  const llm: unknown = ctx.get("llm");
  if (!hasStream(llm)) {
    throw new SidecarError("ANSWER_UNAVAILABLE", messages.answerNoLlm);
  }
  return llm;
}

/** 把非 stop 收尾携带的诊断字段拼成一段；没有可带字段时返回空串。 */
function finishDetail(reason: LlmFinishReason, chunk: LlmStreamChunk): string {
  const parts: string[] = [];
  const { failure } = reason;
  if (failure !== undefined) {
    if (failure.code !== undefined && failure.code !== "") {
      parts.push(`code=${failure.code}`);
    }
    if (failure.status !== undefined) {
      parts.push(`status=${failure.status}`);
    }
    if (failure.message !== undefined && failure.message !== "") {
      parts.push(failure.message);
    }
  }
  const requestId = failure?.requestId ?? chunk.requestId;
  const traceId = failure?.traceId ?? chunk.traceId;
  if (requestId !== undefined && requestId !== "") {
    parts.push(`requestId=${requestId}`);
  }
  if (traceId !== undefined && traceId !== "") {
    parts.push(`traceId=${traceId}`);
  }
  return parts.join(" ");
}

/**
 * finish 的收尾状态：重复 finish 忽略，缺省 reason / stop / max-tokens 按正常收尾，
 * 其余原因抛出并带上 reason.failure 与 finish 顶层的诊断字段。
 *
 * @param finished - 之前是否已经收尾
 * @param reason - 这一次 finish 带的原因
 * @param chunk - 携带 reason 的 finish chunk（诊断字段可能在顶层）
 * @param messages - 当前语言的文案表
 * @returns 恒为 true（已经收尾）
 * @throws SidecarError 代码 ANSWER_FAILED —— 结束原因不是 stop 或输出截断
 */
function settleFinish(
  finished: boolean,
  reason: LlmFinishReason | undefined,
  chunk: LlmStreamChunk,
  messages: ScraplingMessages,
): boolean {
  if (finished) {
    return true;
  }
  if (reason !== undefined && reason.kind !== "stop" && reason.kind !== "max-tokens") {
    const detail = finishDetail(reason, chunk);
    const message = format(messages.answerNoFinish, { kind: reason.kind });
    throw new SidecarError("ANSWER_FAILED", detail === "" ? message : `${message}（${detail}）`);
  }
  return true;
}

/** 已经解析出来的路由与准备钩子。 */
interface SelectedAnswerRoute {
  readonly route: AnswerRoute;
  readonly selection: AnswerModelSelection | undefined;
}

/**
 * 按辅助模型任务偏好选路由。没有任务槽时退回主路由；任务槽在没有任何主路由时仍可能给出
 * 固定或辅助路由，而只声明「跟随主模型」又无主路由时，把宿主的 AUXILIARY_MODEL_UNAVAILABLE
 * 映射成本模块原有的 ANSWER_NO_ROUTE。
 */
async function selectAnswerRoute(
  slot: AnswerModelSlot | undefined,
  primary: AnswerRoute | undefined,
  signal: AbortSignal,
  messages: ScraplingMessages,
): Promise<SelectedAnswerRoute> {
  if (slot === undefined) {
    if (primary === undefined) {
      throw new SidecarError("ANSWER_NO_ROUTE", messages.answerNoRoute);
    }
    return { route: primary, selection: undefined };
  }
  let selected: AnswerModelSelection;
  try {
    selected = await slot.resolve(primary, signal);
  } catch (error: unknown) {
    if (primary === undefined && fieldOf(error, "code") === "AUXILIARY_MODEL_UNAVAILABLE") {
      throw new SidecarError("ANSWER_NO_ROUTE", messages.answerNoRoute);
    }
    throw error;
  }
  return { route: selected.route, selection: selected };
}

/** 发给模型的请求级参数；provider/model 属于路由，purpose 在发送时统一补上。 */
interface AnswerCallOptions {
  readonly system: string;
  readonly messages: LlmStreamOptions["messages"];
  readonly temperature: number;
  readonly maxTokens: number;
  readonly signal: AbortSignal;
}

const ANSWER_PURPOSE = "scrapling-answer";

/**
 * 打开一次回答的流。任务槽与宿主 prepareCall 同时存在时先准备调用，让任务声明的推理强度
 * 等调整进入配置；否则保持旧宿主或旧夹具的 stream 面。
 *
 * prepareCall 会让宿主校验、补默认并冻结采样配置（temperature/maxTokens/stop/reasoningEffort
 * 等）。最终 `stream()` 只允许请求级字段（messages/system/signal/purpose）与这份 config 不同，
 * 调用配置字段必须逐项一致，否则宿主抛 `INVALID_PREPARED_CALL`。因此这里不能再用原始 call
 * 整体展开：那会把调用前的 temperature/maxTokens 盖回 configure 之后的值。
 */
async function openAnswerStream(
  llm: LlmStreamer,
  selection: AnswerModelSelection | undefined,
  route: AnswerRoute,
  call: AnswerCallOptions,
): Promise<AsyncIterable<LlmStreamChunk>> {
  const { prepareCall } = llm;
  if (selection !== undefined && prepareCall !== undefined) {
    const prepared = await prepareCall.call(
      llm,
      {
        provider: route.provider,
        model: route.model,
        temperature: call.temperature,
        maxTokens: call.maxTokens,
      },
      call.signal,
      selection.configure,
    );
    return prepared.stream({
      ...prepared.config,
      messages: call.messages,
      system: call.system,
      signal: call.signal,
      purpose: ANSWER_PURPOSE,
    });
  }
  return llm.stream({ ...route, ...call, purpose: ANSWER_PURPOSE });
}

/**
 * 造一个「拿页面正文问模型」的函数。
 *
 * @param deps - 依赖
 * @returns 问答函数
 */
export function createAnswerer(
  deps: AnswerDeps,
): (request: AnswerRequest) => Promise<AnswerResult> {
  const { ctx, override, fallback, maxTokens, messages, slot } = deps;
  /** 已经问过目录、且结论是「在」或「判不了」的路由；同一进程里不必每次都重查目录。 */
  const catalogSettled = new Set<string>();
  return async (request: AnswerRequest): Promise<AnswerResult> => {
    let llm: LlmStreamer;
    let answer = "";
    let finished = false;
    let route: AnswerRoute;
    try {
      // 取服务放在 try **里面**：`ctx.get` 自身可能抛（装配期打在一个正在卸载的 fiber 上），
      // 而放外面的话那条异常会绕过下面的归一，模型看到的是一句宿主内部报错而不是我们的
      // 机器可读码。`requireLlm` 自己抛的 SidecarError 会被下面原样放行，所以
      // ANSWER_UNAVAILABLE 这一档的行为不变。
      llm = requireLlm(ctx, messages);
      // 先取主路由再交给辅助模型任务槽：槽未设置时行为与旧路径一致，槽设置后由任务偏好
      // 决定跟随主模型、共享辅助模型还是固定路由。两者都现读，volatile 设置才跟着变。
      const primary = primaryAnswerRoute(override(), request.agent, fallback());
      const selected = await selectAnswerRoute(slot, primary, request.signal, messages);
      ({ route } = selected);
      // 目录是「参考性的」（宿主原文：catalog membership does not control request routing），
      // 所以只在**确定不在**时才拒；判不了就照旧发请求，让宿主给出它自己的错。
      // 结果按路由缓存：目录是 provider 级的，一次问答查一遍会白白多打一次目录接口。
      const routeKey = `${route.provider}\u0000${route.model}`;
      if (!catalogSettled.has(routeKey)) {
        if (await catalogSaysAbsent(llm, route)) {
          throw new SidecarError(
            "ANSWER_MODEL_UNKNOWN",
            format(messages.answerModelUnknown, {
              provider: route.provider,
              model: route.model,
            }),
          );
        }
        catalogSettled.add(routeKey);
      }
      const chunks = await openAnswerStream(llm, selected.selection, route, {
        system: messages.answerSystemPrompt,
        messages: [
          {
            role: "user",
            content: [{ type: "text", text: buildAnswerPrompt(request, messages) }],
          },
        ],
        temperature: 0,
        // 现读：一次问答一次取值，装配后改设置卡立刻生效。
        maxTokens: maxTokens(),
        signal: request.signal,
      });
      for await (const chunk of chunks) {
        if (chunk.type === "finish") {
          // 重复的 finish 是协议冗余而不是失败：收尾之后的内容本来就不再接收。
          finished = settleFinish(finished, chunk.reason, chunk, messages);
        } else if (!finished && chunk.type === "text-delta" && typeof chunk.text === "string") {
          // 收尾之后的增量一律不收：协议上正文到 finish 为止，破了约的对端再吐什么都
          // 不该拼进答案里。
          answer += chunk.text;
        }
      }
      if (!finished) {
        throw new SidecarError("ANSWER_FAILED", messages.answerNoEndEvent);
      }
    } catch (error: unknown) {
      // 取消不是故障：宿主在调用被中止时抛的是它自己的取消异常（AbortError 一类），
      // 包成 ANSWER_FAILED 之后上层看到的是「模型坏了」，于是可能重试一个用户已经
      // 放弃的提问，取消也会被记进失败统计。与 web-provider / search-provider 同一
      // 规则：signal 已中止时原样抛出，让取消沿途保持可识别。
      rethrowIfAborted(request.signal, error);
      // 已经是本模块的错误就原样抛，保留机器可读码；其余一律归到 ANSWER_FAILED。
      if (error instanceof SidecarError) {
        throw error;
      }
      throw new SidecarError(
        "ANSWER_FAILED",
        format(messages.answerCallFailed, { detail: String(error) }),
      );
    }
    if (answer.trim().length === 0) {
      throw new SidecarError("ANSWER_FAILED", messages.answerEmpty);
    }
    return {
      answer: answer.trim(),
      provider: route.provider,
      model: route.model,
    };
  };
}
