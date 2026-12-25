import { SCRAPLING_LOGO_ACCENT_URI, SCRAPLING_LOGO_BODY_URI } from "./scrapling-icon.ts";

/**
 * 结果行自己的样式。跟着宿主的语义色走，明暗两套主题都成立。
 *
 * 品牌绿是 Scrapling 标记的第二层遮罩色，不随宿主主题变化；按本仓的 token 口径在
 * 使用处声明一次（`--dsh-scrapling-brand-accent`），避免把字面量散进普通声明里。
 */
export const ROW_CSS = `
.dsh-scrapling-page{padding:4px 0 8px}
.dsh-scrapling-icon{--dsh-scrapling-brand-accent:#B3FB2A;position:relative;display:inline-block;flex:none}
.dsh-scrapling-iconLayer{position:absolute;inset:0;background-color:currentColor;-webkit-mask-size:100% 100%;mask-size:100% 100%;-webkit-mask-repeat:no-repeat;mask-repeat:no-repeat;-webkit-mask-image:url(${SCRAPLING_LOGO_BODY_URI});mask-image:url(${SCRAPLING_LOGO_BODY_URI})}
.dsh-scrapling-iconAccent{position:absolute;inset:0;background-color:var(--dsh-scrapling-brand-accent);-webkit-mask-size:100% 100%;mask-size:100% 100%;-webkit-mask-repeat:no-repeat;mask-repeat:no-repeat;-webkit-mask-image:url(${SCRAPLING_LOGO_ACCENT_URI});mask-image:url(${SCRAPLING_LOGO_ACCENT_URI})}
.dsh-scrapling-heroNote{font-size:.42em;font-weight:400;letter-spacing:0;opacity:.62;white-space:nowrap;margin-left:.6em}
`;
