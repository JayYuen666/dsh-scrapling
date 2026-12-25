// dsh-scrapling/test/answer-slot.test.ts —— runner 侧任务槽登记与无服务回落。

import { Context } from "@deepseek-ai/cordis";
import { AuxiliaryModel } from "@deepseek-ai/dsh-auxiliary-model";
import { LlmRuntime } from "@deepseek-ai/dsh-llm";
import { describe, expect, it, onTestFinished } from "vitest";
import { ANSWER_TASK_ID, bindAnswerModelSlot } from "../lib/answer-slot.ts";
import type { AnswerModelSlot } from "../lib/answer.ts";

const PRIMARY = { provider: "primary-p", model: "primary-m" };

describe("bindAnswerModelSlot", () => {
  it("没有 auxiliaryModel 服务时任务槽仍按主路由返回", async () => {
    const ctx = new Context();
    onTestFinished(() => ctx.fiber.dispose());
    const slot = bindAnswerModelSlot(ctx);

    await expect(slot?.resolve(PRIMARY)).resolves.toMatchObject({ route: PRIMARY });
  });

  it("宿主装配面缺席的测试桩上下文返回 undefined，不假装完成了任务登记", () => {
    // type-escape: 用例验证装配面缺席的分支，空对象与只有 inject 的对象都不是完整 Context
    expect(bindAnswerModelSlot({} as unknown as Context)).toBeUndefined();

    // type-escape: 同上，只补该分支会读取的 inject 成员
    const withInject = {
      inject: (): never => {
        throw new Error("不应调用 inject");
      },
    } as unknown as Context;

    expect(bindAnswerModelSlot(withInject)).toBeUndefined();
  });

  it("服务存在时登记 scrapling-answer 任务及八语种标签", async () => {
    const ctx = new Context();
    onTestFinished(() => ctx.fiber.dispose());
    await ctx.plugin(LlmRuntime);
    await ctx.plugin(AuxiliaryModel);
    let slot: AnswerModelSlot | undefined;
    await ctx.plugin({
      name: "scrapling",
      apply(child: Context): void {
        slot = bindAnswerModelSlot(child);
      },
    });
    await ctx.fiber.await();

    expect(slot).toBeDefined();

    const tasks = ctx.auxiliaryModel.list();
    const task = tasks.find((item) => item.id === ANSWER_TASK_ID);

    expect(task).toMatchObject({
      id: "scrapling-answer",
      settingsNs: "auxiliary-model-scrapling-answer",
      defaultModel: "primary",
      defaultEffort: "inherit",
    });
    expect(task?.label).toMatchObject({
      en: "Page answers",
      zh: "网页问答",
      ja: "ページの回答",
      de: "Seitenantworten",
      es: "Respuestas de páginas",
      fr: "Réponses de page",
      pt: "Respostas de página",
      ru: "Ответы по странице",
    });
  });
});
