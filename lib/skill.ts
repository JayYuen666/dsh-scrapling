// lib/skill.ts —— 把工具指引注册成一枚虚拟 skill（`ctx.skills.register()`）。
//
// 指引全文（`guidanceFor` 的产物）原本常驻 systemPrompt；静态优先、渲染成本、整站抓取等通用
// 判断适合保留在摘要里，各工具的选用细则只在调用相关能力时加载。因此拆成两份：
//   · systemPrompt 只留摘要（`messages.guidanceSummary`），逐条对应「不做就会走错路」；
//   · 全文注册成 skill，模型按名加载（`skill({ name: "scrapling" })`）。
//
// **注册动作本身已经收进 shared**：`@jayyuen66/dsh-plugin-shared/tool` 的
// `registerSkill(ctx, spec)` 承担「取可选服务 → 判形状 → 空正文不注册 → register → 回布尔」。
// 本文件只剩两样本仓自己的东西：skill 名，与把正文收成 spec 的那一层。
//
// 指引全文依赖运行环境：未安装 Chromium 或关闭对应工具时，相关指引不应出现
// （README 承诺关闭工具后其指引段一并消失）。正文由调用点计算后传入，
// 本模块只负责注册，不自己去拼。
//
// 正文为空时不注册（**这条判据现在由 shared 承担**）：一句指引都没有时（全关，或 sidecar
// 没起来的降级装配）注册一枚空 skill 只会往模型目录里塞一条点开什么都没有的条目。
//
// 服务是**可选**的：`@deepseek-ai/dsh-skill` 未装载（精简 profile）时注册只是回 false ——
// systemPrompt 那段摘要照旧生效，工具照旧可用。shared 那边因此只收 `get`、不要求 skills 进
// inject 依赖表：进了就把「有 skill 服务」变成插件的硬性前提。
//
// 但上下文类型不能只收 `get`：shared 的 `registerSkill` 还会用可选的 `effect` 接管注册的
// 撤销权（宿主的 `skills.register()` 交回一枚 disposer，不交给 fiber 的话插件卸载后 skill
// 仍留在模型目录里，下一次装配再注册同名条目只会被 first-wins 忽略）。本文件的入参因此
// 直接用 shared 的 `SkillRegistryContext`——写成 `{ get }` 会让**类型**看不见 `effect`，
// 运行期那把 `ctx` 明明带着它，撤销权却被静默丢掉。
//
// 名字用 kebab-case（`isSkillName` 的语法），与工具名区分开：工具是 scrapling_fetch /
// scrapling_render 这些下划线名，skill 是 scrapling。
import { registerSkill, type SkillRegistryContext } from "@jayyuen66/dsh-plugin-shared/tool";

/** skill 名：kebab-case，也是模型用 skill 工具加载时的入参。 */
export const SKILL_NAME = "scrapling";

/**
 * 注册（或重新注册）本包的指引 skill。
 *
 * 正文随调用点传入而不是在这里取，两件事都要求这样：语言由 apply 时的官方 locale 偏好决定
 * （与工具描述、参数说明同源，三处各取一次就会出现「工具描述是中文、skill 正文是英文」的
 * 错位），可见性由装配时的注册状态决定（没装浏览器的机器不该读到 render 那几句）。
 *
 * @param ctx - 提供可选技能服务的读取入口；支持 effect 时，注册撤销权由插件 fiber 管理。
 * @param content - 指引全文（装配时 `guidanceFor` 的产物）
 * @param description - skill 目录里那行说明（模型据此决定要不要加载）
 * @returns 注册成功与否；未装载 skill 服务、或正文为空时为 false（不抛，摘要段照旧生效）
 */
export function registerGuidanceSkill(
  ctx: SkillRegistryContext,
  content: string,
  description: string,
): boolean {
  // registerSkill 负责捕获可选服务读取和注册异常，并按契约返回 false；调用方无需再包 try/catch。
  return registerSkill(ctx, { name: SKILL_NAME, description, content });
}
