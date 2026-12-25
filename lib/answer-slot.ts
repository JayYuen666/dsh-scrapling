import type { Context } from "@deepseek-ai/cordis";
import { AuxiliaryModel } from "@deepseek-ai/dsh-auxiliary-model";
import type { AnswerModelSlot } from "./answer.ts";

/** 辅助模型设置里本插件任务的稳定 id；偏好行 id 是 auxiliary-model-<此值>。 */
export const ANSWER_TASK_ID = "scrapling-answer";

/**
 * 把页面问答挂到宿主的辅助模型任务表，并让设置页在 scrapling 插件行下展示偏好选择。
 *
 * 默认跟随主路由、继承共享的推理强度：不改变旧版配置的调用路径。用户把任务改为共享辅助模型
 * 或固定路由后，每次调用现读偏好。宿主没有 auxiliary-model 服务时 bindSlot 仍返回只走主路由
 * 的槽，因此插件保持可装载。
 *
 * 宿主上下文没有任务装配所需的 `inject` / `fiber` 时（测试桩或精简上下文）返回 undefined，
 * 让 createAnswerer 沿用只有主路由的旧路径。
 *
 * @param ctx - 本插件 apply 收到的宿主上下文
 * @returns 可供 createAnswerer 使用的任务槽；无法装配时 undefined
 */
export function bindAnswerModelSlot(ctx: Context): AnswerModelSlot | undefined {
  const host = ctx as Partial<Pick<Context, "inject" | "fiber">>;
  return typeof host.inject === "function" && host.fiber !== undefined
    ? AuxiliaryModel.bindSlot(
        ctx,
        {
          id: ANSWER_TASK_ID,
          label: {
            en: "Page answers",
            zh: "网页问答",
            ja: "ページの回答",
            de: "Seitenantworten",
            es: "Respuestas de páginas",
            fr: "Réponses de page",
            pt: "Respostas de página",
            ru: "Ответы по странице",
          },
          defaultModel: "primary",
          defaultEffort: "inherit",
        },
        "bundle",
      )
    : undefined;
}
