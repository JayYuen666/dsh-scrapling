import { definePackageOxfmtConfig } from "@jayyuen66/dsh-plugin-shared/config/oxfmt";

// 默认忽略 Markdown 与 jsonc；bin/ 是 build-cli.mjs 的压缩单文件产物，不参与源码格式检查。
export default definePackageOxfmtConfig({
  ignorePatterns: ["**/*.md", "**/*.jsonc", "bin/**"],
});
