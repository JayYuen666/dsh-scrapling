import { SCRAPLING_LOGO_ACCENT_URI, SCRAPLING_LOGO_BODY_URI } from "./scrapling-icon.ts";

/** 结果行自己的样式。跟着宿主的语义色走，明暗两套主题都成立。 */
export const ROW_CSS = `
.dsh-scrapling-page{padding:4px 0 8px}
.dsh-scrapling-icon{position:relative;display:inline-block;flex:none}
.dsh-scrapling-iconLayer{position:absolute;inset:0;background-color:currentColor;-webkit-mask-size:100% 100%;mask-size:100% 100%;-webkit-mask-repeat:no-repeat;mask-repeat:no-repeat;-webkit-mask-image:url(${SCRAPLING_LOGO_BODY_URI});mask-image:url(${SCRAPLING_LOGO_BODY_URI})}
.dsh-scrapling-iconAccent{position:absolute;inset:0;background-color:#B3FB2A;-webkit-mask-size:100% 100%;mask-size:100% 100%;-webkit-mask-repeat:no-repeat;mask-repeat:no-repeat;-webkit-mask-image:url(${SCRAPLING_LOGO_ACCENT_URI});mask-image:url(${SCRAPLING_LOGO_ACCENT_URI})}
`;
