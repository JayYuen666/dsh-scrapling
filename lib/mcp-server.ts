// lib/mcp-server.ts —— 把本插件的工具表原样端成一套 MCP server。
//
// 参数表与执行上下文都取自 native 那一份 `ToolDefinition`：这里不重写任何 schema 或映射，
// 否则两套定义必然漂移。SDK 只在 `mcp` 模式真的
// 起服务时才动态载入，native 模式下这些依赖一行都不执行。

import { timingSafeEqual } from "node:crypto";
import { createServer } from "node:http";
import { networkInterfaces } from "node:os";
import { fieldOf, isRecord, asText } from "@jayyuen66/dsh-plugin-shared/tool";
import {
  MCP_LISTEN_HOST,
  MCP_PATH,
  MCP_SERVER_NAME,
  MCP_TOKEN_ENV,
  mcpUrl,
} from "./mcp-contract.ts";
import type { AddressInfo } from "node:net";
import type { IncomingMessage, Server as HttpServer, ServerResponse } from "node:http";
import { jsonOf } from "./browser-tools.ts";
import type { ScraplingMessages } from "./messages.ts";
import { defineTool } from "@deepseek-ai/dsh-tools";
import type { ToolDefinition, ToolRunContext } from "@deepseek-ai/dsh-tools";

/** MCP 侧看到的一枚工具：短名 + native 那份定义。 */
export interface McpToolEntry {
  readonly name: string;
  readonly definition: ToolDefinition;
}

/** 交出去的内容块：文本，或截图那一路的图片字节。 */
export type McpContent =
  | { type: "text"; text: string }
  | { type: "image"; data: string; mimeType: string };

/** 截图字节的中转：宿主 attachment 服务在 MCP 模式下不参与。 */
export interface McpImageSink {
  readonly saveImage: (input: {
    data: Uint8Array;
    mediaType: string;
    name?: string | undefined;
  }) => Promise<{ id: string }>;
  readonly take: (id: string) => { data: string; mimeType: string } | undefined;
}

/** 搜索发现层在 MCP 侧要的那两处；宿主给的是 `createWebSearchProvider` 的产物。 */
export interface McpSearchSurface {
  readonly available: () => boolean;
  readonly search: (
    request: { query: string; maxResults?: number; offset?: number },
    signal?: AbortSignal,
  ) => Promise<unknown>;
}

export interface McpServerOptions {
  /** 0 = 让内核挑端口。 */
  readonly port: number;
  readonly host?: string | undefined;
  readonly token?: string | undefined;
  readonly entries: readonly McpToolEntry[];
  readonly imageSink?: McpImageSink | undefined;
  /**
   * 装配缝：每条请求的协议会话由谁建。默认用 SDK 那一份；单测注入假的会话，
   * 才能把「会话装配或 handleRequest 抛了」这一支跑到真判据，而不是标成不覆盖。
   */
  readonly sessionFactory?: McpSessionFactory | undefined;
}

/**
 * 一条请求的 MCP 会话：协议对象与它的传输，加上「处理这一条请求」。
 *
 * 生产侧由 SDK 装配；这一类存在的理由是让失败注入点落在模块自己写的那一段，
 * 而不是落在第三方 SDK 的内部行为上。
 */
export interface McpSession {
  /** 把协议对象接到 transport 上。 */
  readonly connect: () => Promise<void>;
  /** 交出去的两端：关不上时自己收掉失败，不让它成为未处理的拒绝。 */
  readonly close: () => Promise<void>;
  /** 处理这一条 HTTP 请求。 */
  readonly handle: (request: IncomingMessage, response: ServerResponse) => Promise<void>;
}

/** 装配一请求会话的那一步；参数是按实际端口展开后的 DNS 防护。 */
export type McpSessionFactory = (guard: McpAllowedEndpoints) => McpSession;

export interface McpServerHandle {
  readonly port: number;
  readonly url: string;
  readonly close: () => Promise<void>;
}

/** MCP server 自述的版本；由 test/publish-manifest.test.ts 钉成 package.json 同值。 */
export const MCP_SERVER_VERSION = "0.3.3";

const RAW_PREFIX = "scrapling_";

/**
 * MCP 不端出去的工具。
 *
 * `scrapling_answer` 让模型对页面正文再跑一次回答，而它读的是宿主会话的模型路由；
 * 外部 MCP 客户端没有那层路由，所以把它排除在 server 面之外。
 */
const HIDDEN_TOOLS = new Set(["scrapling_answer"]);

/** 单次请求的正文上限：这一条路径不在宿主 `/api` 网关后面，上限得自己给。 */
const MAX_BODY_BYTES = 1_048_576;

/** 带错误码的服务端失败；调用方按 `code` 分流，不靠文案匹配。 */
export class McpServerError extends Error {
  public readonly code: string;

  public constructor(code: string, message: string) {
    super(message);
    this.name = "McpServerError";
    this.code = code;
  }
}

/**
 * native 工具名换成 MCP 原始名。
 *
 * dsh 那侧再把它拼成 `mcp__scrapling__<原始名>`，所以这里只去掉本插件自己的前缀。
 */
export function mcpRawName(name: string): string {
  return name.startsWith(RAW_PREFIX) ? name.slice(RAW_PREFIX.length) : name;
}

/**
 * 端点清单：与 native 同一份工具表，减去不端出去的，加上 MCP 独有的 `search`。
 *
 * @param tools - native 那侧已经造好的定义，按注册顺序
 * @param search - MCP 独有的搜索工具；没有可用后端时不给
 * @returns MCP 侧的工具表
 */
export function mcpToolEntries(
  tools: readonly { name: string; definition: ToolDefinition }[],
  search?: ToolDefinition,
): McpToolEntry[] {
  const entries = tools
    .filter((tool) => !HIDDEN_TOOLS.has(tool.name))
    .map((tool) => ({ name: mcpRawName(tool.name), definition: tool.definition }));
  if (search !== undefined) {
    entries.push({ name: "search", definition: search });
  }
  return entries;
}

/** 截图字节最多留几份：正常路径 take 即删，上限防的是 take 之前抛错导致的泄漏。 */
const MAX_STORED_IMAGES = 16;
/** 未被取走的截图最多留这么久。 */
const IMAGE_TTL_MS = 60_000;

/**
 * 一个把图片字节留在内存里的 attachment 替身。
 *
 * 截图工具的产物形状要求它调 attachment 服务；MCP 客户端要的是 base64 image content，
 * 所以这里存字节、只回一个 id，投内容那一步按 id 取回并即时删除。
 */
export function createMcpImageSink(): McpImageSink {
  const stored = new Map<string, { data: string; mimeType: string; savedAt: number }>();
  let seq = 0;

  /** 过期条目按插入顺序清理；Map 的插入顺序就是截图先后。 */
  const prune = (now: number): void => {
    for (const [id, entry] of stored) {
      if (now - entry.savedAt <= IMAGE_TTL_MS) {
        break;
      }
      stored.delete(id);
    }
  };

  return {
    saveImage: (input) => {
      const now = Date.now();
      prune(now);
      // execute 抛错时 take 不会被调到，字节会留在表里；到上限整表清空，
      // 既不让重复触发吃满内存，也不保留本该即时取走的旧截图。
      if (stored.size >= MAX_STORED_IMAGES) {
        stored.clear();
      }
      seq += 1;
      const id = `mcp-${String(seq)}`;
      stored.set(id, {
        data: Buffer.from(input.data).toString("base64"),
        mimeType: input.mediaType,
        savedAt: now,
      });
      return Promise.resolve({ id });
    },
    take: (id) => {
      prune(Date.now());
      const found = stored.get(id);
      stored.delete(id);
      return found === undefined ? undefined : { data: found.data, mimeType: found.mimeType };
    },
  };
}

/** 把 native 的 render 结果投成 MCP content；投不出去的原样带 JSON，不静默丢。 */
export function projectBlocks(blocks: readonly unknown[], sink?: McpImageSink): McpContent[] {
  return blocks.map((block) => {
    const kind = fieldOf(block, "type");
    const text = fieldOf(block, "text");
    if (kind === "text" && typeof text === "string") {
      return { type: "text", text };
    }
    const id = fieldOf(fieldOf(block, "attachment"), "id");
    if (kind === "image" && sink !== undefined && typeof id === "string") {
      const stored = sink.take(id);
      if (stored !== undefined) {
        return { type: "image", data: stored.data, mimeType: stored.mimeType };
      }
    }
    return { type: "text", text: JSON.stringify(block) };
  });
}

/**
 * MCP search 的参数表。
 *
 * 与 native 侧同样做成工厂：文案跟着语言走。写成「箭头函数 + `as const`」而不是标返回
 * 类型的普通函数 —— 标宽返回类型（`ParameterSchemaSpec`）会让 `defineTool` 推不出每一格
 * 的 `type` 字面量，标窄类型又得把七种节点类型手抄一遍；箭头函数配 `as const` 两件事都
 * 不用做，`allowDirectConstAssertionInArrowFunctions` 也正是为这种写法开的。
 *
 * @param messages - 当前语言的文案表
 * @returns 参数表
 */
const searchParameters = (messages: ScraplingMessages) =>
  ({
    query: { type: "string", required: true, description: messages.mcpSearchQueryDescription },
    maxResults: {
      type: "integer",
      description: messages.mcpSearchMaxResultsDescription,
    },
    offset: {
      type: "integer",
      description: messages.mcpSearchOffsetDescription,
    },
  }) as const;

const SEARCH_OUTPUT_SCHEMA = {
  type: "object",
  additionalProperties: false,
  properties: {
    query: { type: "string", required: true },
    count: { type: "integer", required: true },
    truncated: { type: "boolean", required: true },
    sources: {
      type: "array",
      required: true,
      items: {
        type: "object",
        additionalProperties: false,
        properties: {
          url: { type: "string", required: true },
          title: { type: "string", required: true },
          snippet: { type: "string", required: true },
          summary: { type: "string" },
          publishedAt: { type: "string" },
        },
      },
    },
    content: { type: "string", required: true },
  },
} as const;

/** `search` 工具的规范输出。 */
interface SearchValue {
  readonly query: string;
  readonly count: number;
  readonly truncated: boolean;
  readonly sources: {
    url: string;
    title: string;
    snippet: string;
    summary?: string;
    publishedAt?: string;
  }[];
  readonly content: string;
}

/** 把 provider 返回的结果收成 MCP 工具的稳定形状；缺字段一律落成空值而不是抛。 */
function normalizeSearch(query: string, raw: unknown): SearchValue {
  const sources = isRecord(raw) && Array.isArray(raw["sources"]) ? raw["sources"] : [];
  return {
    query,
    count: sources.length,
    truncated: isRecord(raw) ? raw["truncated"] === true : false,
    sources: sources.map((item) => {
      const summary = asText(fieldOf(item, "summary"));
      const publishedAt = asText(fieldOf(item, "publishedAt"));
      const source: {
        url: string;
        title: string;
        snippet: string;
        summary?: string;
        publishedAt?: string;
      } = {
        url: asText(fieldOf(item, "url")),
        title: asText(fieldOf(item, "title")),
        snippet: asText(fieldOf(item, "snippet")),
      };
      if (summary.length > 0) {
        source.summary = summary;
      }
      if (publishedAt.length > 0) {
        source.publishedAt = publishedAt;
      }
      return source;
    }),
    content: isRecord(raw) ? asText(raw["content"]) : "",
  };
}

function renderSearch(value: SearchValue, messages: ScraplingMessages): string {
  const lines: string[] = [`scrapling search: ${value.query}`];
  if (value.sources.length === 0) {
    lines.push("(no sources passed the URL gate)");
  }
  for (const [index, item] of value.sources.entries()) {
    const label = item.title.length > 0 ? `[${item.title}](${item.url})` : item.url;
    lines.push(`${String(index + 1)}. ${label}`);
    if (item.snippet.length > 0) {
      lines.push(`   ${item.snippet}`);
    }
  }
  if (value.content.length > 0) {
    lines.push("", value.content);
  }
  if (value.truncated) {
    lines.push(messages.mcpSearchTruncatedNote);
  }
  return lines.join("\n");
}

/**
 * MCP 独有的 `search` 工具。
 *
 * native 那侧搜索是 ctx.web 的 provider，不占工具位；MCP 客户端没有那层接入，所以把
 * 同一个发现层端成一枚工具。来源已经过同一道 URL 闸门，被拦下的不会成为
 * 可引用的来源。
 */
export function mcpSearchTool(
  provider: McpSearchSurface,
  messages: ScraplingMessages,
): ToolDefinition {
  return defineTool({
    name: "search",
    description: messages.mcpSearchToolDescription,
    parameters: searchParameters(messages),
    output: {
      schema: SEARCH_OUTPUT_SCHEMA,
      render: (_args: unknown, value: SearchValue) => [
        { type: "text", text: renderSearch(value, messages) },
      ],
    },
    async execute(
      args: { query: string; maxResults?: number; offset?: number },
      exec: ToolRunContext,
    ) {
      const { maxResults, offset, query } = args;
      const raw = await provider.search(
        {
          query,
          ...(maxResults === undefined ? {} : { maxResults }),
          ...(offset === undefined ? {} : { offset }),
        },
        exec.signal,
      );
      return normalizeSearch(query, raw);
    },
  });
}

/** 调一枚工具：成功交回渲染结果，失败交回 `isError`，不把异常抛进客户端连接。 */
async function runEntry(
  entry: McpToolEntry,
  args: unknown,
  signal: AbortSignal,
  sink?: McpImageSink,
): Promise<{
  content: McpContent[];
  structuredContent?: Record<string, unknown>;
  isError?: boolean;
}> {
  const params = args ?? {};
  try {
    // 每个工具只读 exec 上的 signal（native 的单测同样只给这一位），MCP 请求的取消信号
    // 就落在这一位上。ToolRunContext 的其余成员是宿主的调用身份，MCP 这边没有对应事实可填。
    // oxlint-disable-next-line typescript/no-unsafe-type-assertion
    const exec = { signal } as ToolRunContext;
    const value = jsonOf(await entry.definition.execute(params, exec));
    const blocks = entry.definition.output.render(params, value) as readonly unknown[];
    return {
      content: projectBlocks(blocks, sink),
      ...(isRecord(value) ? { structuredContent: value } : {}),
    };
  } catch (error) {
    // 错误码按结构读，不按类身份判：MCP 边界只负责把 `code` 端到客户端，宿主流水线
    // 的 `instanceof HarnessError` 判据不在这里重复。跨模块实例（测试图、打包副本）
    // 会让类身份为假，但 `{ code, message }` 仍在；按结构读才不会静默丢掉错误码。
    const code = isRecord(error) ? error["code"] : undefined;
    const message = isRecord(error) ? error["message"] : undefined;
    const text =
      typeof code === "string" && code.length > 0 && typeof message === "string"
        ? `[${code}] ${message}`
        : String(error);
    return { isError: true, content: [{ type: "text", text }] };
  }
}

/**
 * 请求行里的路径，查询串不参与比较。
 *
 * 读不到请求行时按「不是本路径」处理：这一条端口只服务 `MCP_PATH`，把它当空串比出去
 * 就是 404，而不是放行。
 *
 * @param target - node 给的 `request.url`（类型上是 optional，服务侧总有值）
 * @returns 去掉查询串的路径
 */
export function pathOf(target = ""): string {
  const query = target.indexOf("?");
  return query === -1 ? target : target.slice(0, query);
}

type BodyRejection = "length-required" | "none" | "too-large";

/**
 * POST 的正文长度有没有问题。
 *
 * 这条端口不在宿主网关之后，正文上限只能自己判。两种情况要分开：声明了超限长度
 * 是 413；**没声明**长度是 411，不能当「不大」放行 —— 没长度时 node 走 chunked，
 * 真正的字节数在读到之前不可知，放行等于没有上限。
 */
function bodyRejection(req: IncomingMessage): BodyRejection {
  if (req.method !== "POST") {
    // GET 开的是 SSE 通知流，DELETE 结束会话：两者都没有正文，也就没有 content-length。
    // 拿「缺头即拒」一刀切会把 SDK 的正常路径打掉。
    return "none";
  }
  const length = req.headers["content-length"];
  if (length === undefined) {
    return "length-required";
  }
  // 非十进制取值（"abc"、"-5"、"1e3"）在 node 的 HTTP 解析器里就被 400 了，到不了这一层；
  // 这里只需判上界。
  return Number(length) > MAX_BODY_BYTES ? "too-large" : "none";
}

function authorized(req: IncomingMessage, token: string | undefined): boolean {
  if (token === undefined) {
    return true;
  }
  const header = req.headers.authorization;
  if (typeof header !== "string") {
    return false;
  }
  const expected = Buffer.from(`Bearer ${token}`, "utf8");
  const actual = Buffer.from(header, "utf8");
  // 长度不同时 timingSafeEqual 会抛；先比长度，再恒时比较内容，避免逐字符短路泄露前缀。
  return actual.length === expected.length && timingSafeEqual(actual, expected);
}

/**
 * 这条响应还能不能写状态行。
 *
 * 两侧各挡一类：`headersSent` 是头已经出去，实测 node 只在这种状态上再 `writeHead` 会同步抛
 * `ERR_HTTP_HEADERS_SENT`；`writableEnded` 是 `end()` 已经调过。本机 node 量到的每种写序里，
 * `end()` 之后 `headersSent` 一定为真，所以后者眼下不额外挡什么 —— 留着是因为换一版 node
 * 的写序不保证同形，而漏判的抛出发生在 catch 里，会变成未处理拒绝终止宿主进程。
 *
 * @param response - 待写的响应
 * @returns 还没有任何状态行出去时为真
 */
export function headerWritable(response: {
  headersSent: boolean;
  writableEnded: boolean;
}): boolean {
  return !response.headersSent && !response.writableEnded;
}

function refused(res: ServerResponse, status: number, challenge: boolean): void {
  if (!headerWritable(res)) {
    return;
  }
  res.writeHead(status, challenge ? { "www-authenticate": "Bearer" } : undefined);
  res.end();
}

function listenFailure(error: NodeJS.ErrnoException, port: number, host: string): McpServerError {
  return error.code === "EADDRINUSE"
    ? new McpServerError(
        "MCP_PORT_IN_USE",
        `MCP server cannot listen on ${host}:${String(port)} — that port is taken; move it with the mcpPort setting`,
      )
    : new McpServerError(
        "MCP_SERVER_FAILED",
        `MCP server cannot listen on ${host}:${String(port)} — ${error.message}`,
      );
}

/**
 * 从 listen 之后的地址里取端口。
 *
 * 类型上 `address()` 还能给出管道名与 null 两种形态；这一条路只走 TCP，所以那两种是
 * 一个点名的失败，而不是静默给个 0。
 */
export function boundPort(address: AddressInfo | string | null): number {
  if (address === null || typeof address === "string") {
    throw new McpServerError("MCP_SERVER_FAILED", "MCP server did not report a TCP bound address");
  }
  return address.port;
}

/** DNS 重绑定防白名单：只列这条 server 真实可达的 host:port 字面量。 */
export interface McpAllowedEndpoints {
  readonly allowedHosts: readonly string[];
  readonly allowedOrigins: readonly string[];
}

function isWildcardHost(host: string): boolean {
  return host === "" || host === "0.0.0.0" || host === "::" || host === "[::]";
}

function isLoopbackHost(host: string): boolean {
  return host === "localhost" || host === "::1" || host === "[::1]" || host.startsWith("127.");
}

/** 通配绑定时本机真正可达的名字：回环三枚 + 每张网卡的非 internal 地址。 */
function wildcardNames(): string[] {
  const names = new Set(["127.0.0.1", "localhost", "[::1]"]);
  for (const addresses of Object.values(networkInterfaces())) {
    for (const address of addresses ?? []) {
      if (!address.internal) {
        // IPv6 在 Host 头里必须带方括号，否则 `:port` 会和地址里的冒号混在一起。
        names.add(address.address.includes(":") ? `[${address.address}]` : address.address);
      }
    }
  }
  return [...names];
}

function endpointNames(host: string): string[] {
  if (isWildcardHost(host)) {
    return wildcardNames();
  }
  if (isLoopbackHost(host)) {
    return [host === "::1" ? "[::1]" : host, "localhost"];
  }
  return [host];
}

/**
 * 把绑定地址展开成允许的 Host / Origin 字面量。
 *
 * DNS 重绑定的攻击面是「浏览器把攻击者域名解析到 127.0.0.1，再用那个域名发请求」—— 请求里的
 * Host 头是攻击者的域名。SDK 对 Host / Origin 做逐字比较，所以这里只能列真实可达的字面量：
 * 写通配（或干脆留空）等于把这道防护关掉。
 *
 * @param host - 实际绑定地址
 * @param port - 实际绑定端口
 * @returns 允许的 Host 与 Origin 列表
 */
export function allowedEndpoints(host: string, port: number): McpAllowedEndpoints {
  const allowedHosts = Array.from(
    new Set(endpointNames(host)),
    (name) => `${name}:${String(port)}`,
  );
  return { allowedHosts, allowedOrigins: allowedHosts.map((entry) => `http://${entry}`) };
}

/**
 * 请求头判据：Host 必须逐字命中白名单，Origin 缺席（非浏览器客户端）或在白名单内。
 *
 * SDK 已把内置 DNS 重绑定选项标成 deprecated 并建议外部中间件；这层判据就是本插件的
 * 外部中间件，在创建协议会话、读取正文之前执行。
 */
export function requestAllowed(
  headers: { readonly host?: string | undefined; readonly origin?: string | undefined },
  endpoints: McpAllowedEndpoints,
): boolean {
  const { host, origin } = headers;
  if (host === undefined || !endpoints.allowedHosts.includes(host)) {
    return false;
  }
  return origin === undefined || endpoints.allowedOrigins.includes(origin);
}

async function listenOn(http: HttpServer, port: number, host: string): Promise<number> {
  // node 的 http server 只有回调：listen 的成功/失败是两个事件，没有可 await 的位置。
  // oxlint-disable-next-line promise/avoid-new
  return new Promise<number>((resolve, reject) => {
    http.once("error", (error: NodeJS.ErrnoException) => {
      reject(listenFailure(error, port, host));
    });
    http.listen(port, host, () => {
      resolve(boundPort(http.address()));
    });
  });
}

async function settled(http: HttpServer): Promise<void> {
  // close 是回调式收尾，同样只能先拿住 resolve。
  // oxlint-disable-next-line promise/avoid-new
  return new Promise<void>((resolve) => {
    http.close(() => {
      resolve();
    });
    // 与 close 同批排队：不留着活动的 keep-alive 连接，端口才真的空了。
    http.closeAllConnections();
  });
}

/**
 * 起 MCP server。
 *
 * 无会话（stateless）形态：每条请求建一份协议对象与传输，响应结束即回收，所以端口后面
 * 不留下跨请求的状态。默认只绑回环；给了 `token` 就必须带 `Authorization: Bearer <token>`。
 *
 * @param options - 端口、可选绑定地址、可选 token、工具表与截图中转
 * @returns 实际端口、URL 与关闭函数
 */
export async function startMcpServer(options: McpServerOptions): Promise<McpServerHandle> {
  const host = options.host ?? MCP_LISTEN_HOST;
  if (options.token === undefined && !isLoopbackHost(host)) {
    throw new McpServerError(
      "MCP_AUTH_REQUIRED",
      `MCP server refuses to listen on ${host} without ${MCP_TOKEN_ENV}: a non-loopback bind must require a bearer token`,
    );
  }
  // 绑定端口要等 listen 回来才知道，而防护判据要的是 host:port 字面量 —— 所以先留空，
  // 由 accept 之前的第一次请求把它按「实际端口」展开并缓存。handle 只会在 listen 之后被调到。
  let bound = 0;
  let guard: McpAllowedEndpoints | undefined;
  const { McpServer } = await import("@modelcontextprotocol/sdk/server/mcp.js");
  const types = await import("@modelcontextprotocol/sdk/types.js");
  const { StreamableHTTPServerTransport } =
    await import("@modelcontextprotocol/sdk/server/streamableHttp.js");

  /** SDK 那一份装配：一请求一套协议对象与 transport，响应结束即回收。 */
  function sdkSession(_endpoints: McpAllowedEndpoints): McpSession {
    // 高层 McpServer 只收 Zod 形状，而这里要端出去的正是 native 那份 JSON Schema，
    // 所以走它公开的底层协议对象注册原始请求处理器；能力声明也在这里一次登记。
    const mcp = new McpServer({ name: MCP_SERVER_NAME, version: MCP_SERVER_VERSION });
    const protocol = mcp.server;
    protocol.registerCapabilities({ tools: {} });
    protocol.setRequestHandler(types.ListToolsRequestSchema, () => ({
      tools: options.entries.map((entry) => {
        const { schema } = entry.definition.output;
        return {
          name: entry.name,
          description: entry.definition.description,
          inputSchema: entry.definition.parameters,
          // MCP 的结构化输出只收对象根；其它根类型没有对应字段，直接省略。
          ...(schema.type === "object" ? { outputSchema: schema } : {}),
        };
      }),
    }));
    protocol.setRequestHandler(types.CallToolRequestSchema, async (call, extra) => {
      const entry = options.entries.find((item) => item.name === call.params.name);
      if (entry === undefined) {
        return {
          isError: true,
          content: [{ type: "text" as const, text: `unknown tool: ${call.params.name}` }],
        };
      }
      return runEntry(entry, call.params.arguments, extra.signal, options.imageSink);
    });
    const transport = new StreamableHTTPServerTransport();
    return {
      connect: () => mcp.connect(transport),
      handle: (request, response) => transport.handleRequest(request, response),
      // 关不上也没有可做的事：allSettled 把两侧的失败都收进结果，不让它们成为未处理的拒绝
      // （Node 默认会因此终止进程）。
      close: async () => {
        await Promise.allSettled([transport.close(), mcp.close()]);
      },
    };
  }

  const sessionFactory = options.sessionFactory ?? sdkSession;

  async function handle(
    request: IncomingMessage,
    response: ServerResponse,
    endpoints: McpAllowedEndpoints,
  ): Promise<void> {
    try {
      const session = sessionFactory(endpoints);
      response.on("close", () => {
        void session.close();
      });
      await session.connect();
      await session.handle(request, response);
    } catch {
      // gates-allow: 回包之前就失败时没有可读的 JSON-RPC 载体，只能给状态码。
      refused(response, 500, false);
    }
  }

  function accept(request: IncomingMessage, response: ServerResponse): void {
    if (!authorized(request, options.token)) {
      refused(response, 401, true);
      return;
    }
    if (pathOf(request.url) !== MCP_PATH) {
      refused(response, 404, false);
      return;
    }
    const endpoints = guard ?? allowedEndpoints(host, bound);
    guard = endpoints;
    if (!requestAllowed(request.headers, endpoints)) {
      refused(response, 403, false);
      return;
    }
    const rejection = bodyRejection(request);
    if (rejection !== "none") {
      refused(response, rejection === "too-large" ? 413 : 411, false);
      return;
    }
    // handle 的 try/catch 是总的：它的 catch 只调 refused()，而 refused() 在响应已经写过时
    // 直接返回（见 headerWritable），不会再往一个已写完的响应上抛第二次状态行。所以这里
    // 不需要再包一层防护。
    void handle(request, response, endpoints);
  }

  const http = createServer((request, response) => {
    accept(request, response);
  });
  const port = await listenOn(http, options.port, host);
  bound = port;
  if (options.token === undefined) {
    // 不阻断启动：默认只绑回环，这也是文档里的用法。但「本机任何进程都能调这些工具」这件事
    // 必须让人看见 —— 否则用户会以为它默认是锁着的。怎么上锁就写在警告里。
    process.stderr.write(
      `[dsh-scrapling] MCP server is listening on ${host}:${String(port)} WITHOUT authentication: any local process can call these tools. Set ${MCP_TOKEN_ENV} in the host's environment and restart the host to require a bearer token.\n`,
    );
  }
  return {
    port,
    url: mcpUrl(port, host),
    close: async () => {
      await settled(http);
    },
  };
}
