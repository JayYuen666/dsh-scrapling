// dsh-scrapling/test/tool-registration.test.ts —— 原生工具注册前的同名预检分类。

import type { ToolDefinition } from "@deepseek-ai/dsh-tools";
import { describe, expect, it } from "vitest";
import { registerNativeTool } from "../host.ts";

/** 最小工具定义；registerNativeTool 只看 name/description 后转交宿主 register。 */
// type-escape: 最小工具定义只填被测装配取用的字段，其余成员由宿主提供
const DEFINITION = {
  name: "scrapling_fetch",
  description: "拿回页面正文。",
  parameters: { type: "object", properties: {} },
  execute: async (): Promise<unknown> => ({}),
} as unknown as ToolDefinition;

/** 另一份同名定义：模拟其他插件或本插件重建后的包装对象。 */
// type-escape: 继承合法夹具后只改描述，构造外部同名冲突
const FOREIGN_DEFINITION = {
  ...DEFINITION,
  description: "Another plugin owns the same tool name.",
} as unknown as ToolDefinition;

const LONG_DESCRIPTION = "描".repeat(100);

function hostStub(options: {
  readonly existing?: ToolDefinition;
  readonly lookupError?: Error;
  readonly registerError?: Error;
}): {
  readonly host: {
    readonly tools: {
      readonly getRegistration: (name: string) => ToolDefinition | undefined;
      readonly register: (tool: ToolDefinition) => () => void;
    };
    readonly logger: {
      readonly info: (line: string) => void;
      readonly error: (line: string, ...args: unknown[]) => void;
    };
  };
  readonly infos: string[];
  readonly errors: { line: string; args: unknown[] }[];
  readonly registered: ToolDefinition[];
  readonly lookedUp: string[];
} {
  const infos: string[] = [];
  const errors: { line: string; args: unknown[] }[] = [];
  const registered: ToolDefinition[] = [];
  const lookedUp: string[] = [];
  return {
    infos,
    errors,
    registered,
    lookedUp,
    host: {
      tools: {
        getRegistration: (name: string): ToolDefinition | undefined => {
          lookedUp.push(name);
          if (options.lookupError !== undefined) {
            throw options.lookupError;
          }
          return name === DEFINITION.name ? options.existing : undefined;
        },
        register: (tool: ToolDefinition): (() => void) => {
          if (options.registerError !== undefined) {
            throw options.registerError;
          }
          registered.push(tool);
          return (): void => undefined;
        },
      },
      logger: {
        info: (line: string): void => {
          infos.push(line);
        },
        error: (line: string, ...args: unknown[]): void => {
          errors.push({ line, args });
        },
      },
    },
  };
}

describe("registerNativeTool 的同名预检", () => {
  it("命中同一个注册对象时按幂等重入处理，只记 info 且不调用 register", () => {
    const { host, infos, errors, registered, lookedUp } = hostStub({ existing: DEFINITION });

    const result = registerNativeTool(host, DEFINITION);

    expect(result).toStrictEqual({
      registered: false,
      status: "idempotent-duplicate",
      name: DEFINITION.name,
    });
    expect(lookedUp).toStrictEqual([DEFINITION.name]);
    expect(registered).toHaveLength(0);
    expect(errors).toHaveLength(0);
    expect(infos).toHaveLength(1);
    expect(infos[0]).toContain(DEFINITION.name);
    expect(infos[0]).toContain("TOOL_REGISTER_IDEMPOTENT");
  });

  it("命中另一份同名定义时按外部冲突记 error 级结构化诊断，不调用 register", () => {
    const { host, infos, errors, registered } = hostStub({ existing: FOREIGN_DEFINITION });

    const result = registerNativeTool(host, DEFINITION);

    expect(result.status).toBe("name-conflict");
    expect(result.registered).toBe(false);
    expect(registered).toHaveLength(0);
    expect(infos).toHaveLength(0);
    expect(errors).toHaveLength(1);
    expect(errors[0]?.line).toContain(DEFINITION.name);
    expect(errors[0]?.line).toContain("TOOL_NAME_CONFLICT");
    expect(errors[0]?.line).toContain("Another plugin owns the same tool name.");
  });

  it.each([
    ["超长描述按宿主口径截断到 80 字符", LONG_DESCRIPTION, `${"描".repeat(79)}…`],
    ["空描述给占位，不输出空白摘要", "", "<no description>"],
  ])("%s", (_label, description, expectedSummary) => {
    // type-escape: 仅替换描述来构造不同摘要的同名定义，其余字段沿用合法夹具
    const existing = {
      ...FOREIGN_DEFINITION,
      description,
    } as unknown as ToolDefinition;
    const { host, errors } = hostStub({ existing });

    registerNativeTool(host, DEFINITION);

    expect(errors[0]?.line).toContain(expectedSummary);
  });

  it("多行描述只取首行，后续行不进入诊断", () => {
    // type-escape: 仅替换描述来构造多行摘要的同名定义，其余字段沿用合法夹具
    const existing = {
      ...FOREIGN_DEFINITION,
      description: "首行摘要\n后续不应出现",
    } as unknown as ToolDefinition;
    const { host, errors } = hostStub({ existing });

    registerNativeTool(host, DEFINITION);

    expect(errors[0]?.line).toContain("首行摘要");
    expect(errors[0]?.line).not.toContain("后续不应出现");
  });

  it("同名查询抛错（含多定义歧义）时按 lookup-failed 记 error，并保留原始错误", () => {
    const lookupError = new Error("tool has several definitions");
    const { host, errors, registered } = hostStub({ lookupError });

    const result = registerNativeTool(host, DEFINITION);

    expect(result).toMatchObject({
      registered: false,
      status: "lookup-failed",
      name: DEFINITION.name,
    });
    expect(registered).toHaveLength(0);
    expect(errors).toHaveLength(1);
    expect(errors[0]?.line).toContain(DEFINITION.name);
    expect(errors[0]?.line).toContain("TOOL_LOOKUP_FAILED");
    expect(errors[0]?.args).toStrictEqual([lookupError]);
  });

  it("没有同名定义时把原定义交给 register，返回 registered", () => {
    const { host, infos, errors, registered, lookedUp } = hostStub({});

    const result = registerNativeTool(host, DEFINITION);

    expect(result).toStrictEqual({
      registered: true,
      status: "registered",
      name: DEFINITION.name,
    });
    expect(lookedUp).toStrictEqual([DEFINITION.name]);
    expect(registered).toStrictEqual([DEFINITION]);
    expect(infos).toHaveLength(0);
    expect(errors).toHaveLength(0);
  });

  it("真正的 register 失败不被吞掉", () => {
    const { host } = hostStub({ registerError: new Error("invalid tool definition") });

    expect(() => registerNativeTool(host, DEFINITION)).toThrow("invalid tool definition");
  });
});
