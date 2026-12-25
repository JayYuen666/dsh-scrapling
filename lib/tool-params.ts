import { ToolArgsError } from "@deepseek-ai/dsh-tools";

import type { ScraplingMessages } from "./messages.ts";
import { format } from "./messages.ts";
import type { SidecarCapabilities } from "./sidecar.ts";

/**
 * 本次调用的数值参数：调用值优先，缺省用部署值；给了 cap 就只压上限。
 *
 * 只压上限、不动非法值（0 / 负数原样透下去，由 Python 侧报 BAD_ARGS）：静默夹成合法值
 * 等于把一次明确的参数错误换成一次静默跑起来的调用。
 *
 * @param value - 模型给的调用值
 * @param fallback - 部署级取值，也是没给时的结果
 * @param cap - 上限；不传表示本参数不设上限
 * @returns 要发给 sidecar 的数值
 */
export function callNumber(
  value: unknown,
  fallback: number,
  cap = Number.POSITIVE_INFINITY,
): number {
  return typeof value === "number" ? Math.min(value, cap) : fallback;
}

export function sessionTypesOf(
  capabilities: SidecarCapabilities | undefined,
  cdpUrl: string,
): string[] {
  const remote = capabilities?.remote === true && cdpUrl.trim().length > 0;
  if (capabilities?.browser === true) {
    return remote ? ["static", "stealth", "remote"] : ["static", "stealth"];
  }
  return remote ? ["static", "remote"] : ["static"];
}

export function sessionTypeDescriptionOf(
  capabilities: SidecarCapabilities | undefined,
  sessionTypes: string[],
  messages: ScraplingMessages,
): string {
  if (capabilities?.browser === true) {
    return messages.sessionTypeDescription;
  }
  return sessionTypes.includes("remote")
    ? messages.sessionTypeRemoteDescription
    : messages.sessionTypeStaticOnlyDescription;
}

/**
 * 读网络历史的两个方法名；`networkReadParams` 与各调用点共用，写散了一次就查不出来。
 */
export const METHOD_CAPTURE = "capture";
export const METHOD_SESSION_NETWORK = "session.network";

/** 网络历史条目的条目 schema。 */
export const NETWORK_ITEM = {
  type: "object" as const,
  additionalProperties: false as const,
  properties: {
    id: { type: "integer" as const },
    url: { type: "string" as const, required: true as const },
    status: { type: "integer" as const, required: true as const },
    bytes: { type: "integer" as const, required: true as const },
    method: { type: "string" as const, required: true as const },
    resourceType: { type: "string" as const, required: true as const },
    headers: { type: "json" as const },
    bodyNote: { type: "string" as const },
    body: { type: "string" as const },
    bodyTruncated: { type: "boolean" as const },
  },
};

/** 会话网络历史的截断标记与分页锚点 schema；一次性 capture 不返回可复用锚点。 */
export const NETWORK_BOUNDARY_FIELDS = {
  truncated: { type: "boolean" as const, required: true as const },
  nextAfterId: { type: "integer" as const },
} as const;

/**
 * 读网络历史的那几个参数，按方法分档。
 *
 * 只有 capture 与 session.network 读它们；发给 render 或会话抓取等于递过去另一侧的名字根本
 * 不读的键。
 *
 * @param method - sidecar 方法名
 * @param args - 工具入参
 * @returns 要并进载荷的键
 */
export function networkReadParams(
  method: string,
  args: Record<string, unknown>,
): Record<string, unknown> {
  if (method !== METHOD_CAPTURE && method !== METHOD_SESSION_NETWORK) {
    return {};
  }
  return {
    urlPattern: args["urlPattern"] ?? null,
    includeBody: args["includeBody"] === true,
    networkLimit: args["networkLimit"] ?? null,
    maxBodyChars: args["maxBodyChars"] ?? null,
    method: args["method"] ?? null,
    status: args["status"] ?? null,
    resourceType: args["resourceType"] ?? null,
    includeStatic: args["includeStatic"] === true,
    afterId: args["afterId"] ?? 0,
    includeHeaders: args["includeHeaders"] === true,
    requestId: args["requestId"] ?? null,
  };
}

/**
 * capture 与 session.network 共用的网络历史读取参数。
 *
 * @param messages - 当前语言的文案
 * @returns 参数表
 */
export const networkReadParamTable = (messages: ScraplingMessages) =>
  ({
    urlPattern: { type: "string", description: messages.networkUrlPatternDescription },
    includeBody: { type: "boolean", description: messages.networkIncludeBodyDescription },
    networkLimit: { type: "integer", description: messages.networkNetworkLimitDescription },
    maxBodyChars: { type: "integer", description: messages.networkMaxBodyCharsDescription },
    method: { type: "string", description: messages.networkMethodDescription },
    status: { type: "integer", description: messages.networkStatusDescription },
    resourceType: { type: "string", description: messages.networkResourceTypeDescription },
    includeStatic: { type: "boolean", description: messages.networkIncludeStaticDescription },
    afterId: { type: "integer", description: messages.networkAfterIdDescription },
    includeHeaders: { type: "boolean", description: messages.networkIncludeHeadersDescription },
    requestId: { type: "integer", description: messages.networkRequestIdDescription },
  }) as const;

/**
 * 数组参数的一枚展开件：没给就不出现在载荷里，给了但不是数组就报参数错误。
 *
 * `cookies` / `blockedDomains` 声明的是 `json`，任何 JSON 值都过得了宿主那道形状校验。
 * 按 `Array.isArray` 判「给了才带」时，`{name, value}` 或字符串走的是「没给」那支，于是
 * 会话按无 cookie 开场且没有任何回执；Python 侧的 `_cookie_list` 本来会报
 * `cookies must be an array or null`，但值在这里就被丢了，那条错永远到不了模型眼前。
 *
 * 空数组照旧原样发下去：发与不发在 Python 侧不是一回事，这里不做超出报错之外的取舍。
 *
 * @param args - 工具入参
 * @param key - 要读的那一枚数组参数
 * @returns 要并进载荷的键（没给时是空对象）
 * @throws ToolArgsError - 给了但不是数组
 */
export function arrayParam(args: Record<string, unknown>, key: string): Record<string, unknown> {
  const value: unknown = args[key];
  if (value === undefined) {
    return {};
  }
  if (!Array.isArray(value)) {
    throw new ToolArgsError([`${key} must be an array`]);
  }
  return { [key]: value };
}

/**
 * static 会话（curl_cffi 的 `FetcherSession`）在开场时一个都不读的那几枚键：只有
 * `impersonate` 与超时进得去。见 `py/adapters.py` 的 `_make_session` static 分支。
 */
export const STATIC_UNUSED_OPEN_KEYS = [
  "headless",
  "solveCloudflare",
  "hideCanvas",
  "blockWebrtc",
  "allowWebgl",
  "recordNetwork",
  "useragent",
  "locale",
  "timezoneId",
  "cookies",
  "disableResources",
  "loadDom",
  "blockedDomains",
  "googleSearch",
  "retries",
  "retryDelay",
  "maxPages",
] as const;

/**
 * static 会话开场只读 `impersonate` 与超时，递过来的浏览器档旋钮在这里报参数错误，
 * 而不是静默丢掉后让调用方以为开关生效了。
 *
 * 判据是「调用方真的给了」（`undefined` 以外都算给过），不是「载荷里有这一位」——
 * `scrapling_session_open` 每次开场都把 `headless` / `solveCloudflare` 连同部署默认值
 * 写进载荷，按后者判会让每一次 static 开场都失败。
 *
 * 同一类「键归另一种会话」的抱怨已经在 `session.fetch` 那一帧存在（`py/adapters.py`
 * 的 `only applies to static sessions` 那一段），这条只是把开场那一帧补齐。
 *
 * @param args - 工具入参
 * @param messages - 当前语言的文案
 * @throws ToolArgsError - 开了 static 却给了只有浏览器档才生效的键
 */
export function assertOpenArgsFitSession(
  args: Record<string, unknown>,
  messages: ScraplingMessages,
): void {
  if (args["sessionType"] !== "static") {
    return;
  }
  const unused = STATIC_UNUSED_OPEN_KEYS.filter((key) => args[key] !== undefined);
  if (unused.length > 0) {
    throw new ToolArgsError([format(messages.staticSessionIgnores, { keys: unused.join(", ") })]);
  }
}

/**
 * 组装会话构造期的扩展参数。
 *
 * @param args - 工具入参
 * @returns 给了才出现的键
 * @throws ToolArgsError - `cookies` / `blockedDomains` 给了但不是数组
 */
export function sessionOpenExtras(args: Record<string, unknown>): Record<string, unknown> {
  return {
    ...(typeof args["sessionId"] === "string" && args["sessionId"].length > 0
      ? { sessionId: args["sessionId"] }
      : {}),
    ...arrayParam(args, "cookies"),
    ...(typeof args["disableResources"] === "boolean"
      ? { disableResources: args["disableResources"] }
      : {}),
    ...(typeof args["loadDom"] === "boolean" ? { loadDom: args["loadDom"] } : {}),
    ...arrayParam(args, "blockedDomains"),
    ...(typeof args["googleSearch"] === "boolean" ? { googleSearch: args["googleSearch"] } : {}),
    ...(typeof args["retries"] === "number" ? { retries: args["retries"] } : {}),
    ...(typeof args["retryDelay"] === "number" ? { retryDelay: args["retryDelay"] } : {}),
    ...(typeof args["maxPages"] === "number" ? { maxPages: args["maxPages"] } : {}),
  };
}

/**
 * 静态抓取的请求件、编码与元数据参数。
 *
 * @param messages - 当前语言的文案
 * @returns 参数表
 */
export const staticRequestParamTable = (messages: ScraplingMessages) =>
  ({
    params: { type: "json", description: messages.staticRequestParamsDescription },
    defaultEncoding: {
      type: "string",
      description: messages.staticRequestDefaultEncodingDescription,
    },
    retryDelay: { type: "integer", description: messages.staticRequestRetryDelayDescription },
    stealthyHeaders: {
      type: "boolean",
      description: messages.staticRequestStealthyHeadersDescription,
    },
    includeMetadata: {
      type: "boolean",
      description: messages.staticRequestIncludeMetadataDescription,
    },
  }) as const;

/**
 * 一次性静态抓取的「请求体」两枚：`form` / `json`。
 *
 * 与 `method`/`body` 同档 —— 它们表达的是**写意图**（没给 method 时隐含 POST），
 * 所以部署没开放写方法时不出现在 `scrapling_fetch` 的参数表上。static 会话的
 * `session_fetch` 仍逐键取用（会话侧的写语义由它自己声明）。
 *
 * @param messages - 当前语言的文案
 * @returns 参数表
 */
export const writeBodyParamTable = (messages: ScraplingMessages) =>
  ({
    form: { type: "json", description: messages.writeBodyFormDescription },
    json: { type: "json", description: messages.writeBodyJsonDescription },
  }) as const;

/**
 * 浏览器抓取的请求参数。
 *
 * cookies / retries / retryDelay 只在会话构造期生效；render 与 capture 自己构造一次性会话，
 * 所以它们在这两个工具上是有效入参，在 session.fetch 那一帧上则由 session_open 负责。
 *
 * @param messages - 当前语言的文案
 * @returns 参数表
 */
export const browserRequestParamTable = (messages: ScraplingMessages) =>
  ({
    cookies: { type: "json", description: messages.browserRequestCookiesDescription },
    disableResources: {
      type: "boolean",
      description: messages.browserRequestDisableResourcesDescription,
    },
    loadDom: { type: "boolean", description: messages.browserRequestLoadDomDescription },
    waitSelectorState: {
      type: "string",
      description: messages.browserRequestWaitSelectorStateDescription,
    },
    blockedDomains: {
      type: "json",
      description: messages.browserRequestBlockedDomainsDescription,
    },
    googleSearch: {
      type: "boolean",
      description: messages.browserRequestGoogleSearchDescription,
    },
    retries: { type: "integer", description: messages.browserRequestRetriesDescription },
    retryDelay: { type: "integer", description: messages.retryDelayDescription },
    includeMetadata: { type: "boolean", description: messages.includeMetadataDescription },
  }) as const;

/**
 * `scrapling_crawl` 的 sitemap/feed 模式参数；放这里让工具函数本体保持在行数门内。
 *
 * @param messages - 当前语言的文案
 * @returns 参数表
 */
export const crawlModeParamTable = (messages: ScraplingMessages) =>
  ({
    mode: {
      type: "string",
      enum: ["content", "sitemap", "feed", "shopify"],
      description: messages.crawlModeModeDescription,
    },
    sitemapUrl: { type: "string", description: messages.crawlModeSitemapUrlDescription },
    sitemapFollow: { type: "string", description: messages.crawlModeSitemapFollowDescription },
    sitemapAlternateLinks: {
      type: "boolean",
      description: messages.crawlModeSitemapAlternateLinksDescription,
    },
    feedUrl: { type: "string", description: messages.crawlModeFeedUrlDescription },
    feedType: {
      type: "string",
      enum: ["xml", "csv"],
      description: messages.crawlModeFeedTypeDescription,
    },
    itertag: { type: "string", description: messages.crawlModeItertagDescription },
    fields: { type: "json", description: messages.crawlModeFieldsDescription },
    feedNamespaces: {
      type: "json",
      description: messages.crawlModeFeedNamespacesDescription,
    },
  }) as const;
