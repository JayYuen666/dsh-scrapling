// build-client.mjs 的类型声明（给 test/*.ts 这类带类型的导入）。
export function buildClient(): Promise<string>;
/** 外置说明符清单：react 家族 + zod + shared 的精确 `/client` 子路径。 */
export declare const CLIENT_EXTERNALS: readonly string[];
/** 跟随 shared 的构建配置一起外置的 React 运行时模块名单（本包 build-client.mjs 原样转导出）。 */
export { REACT_RUNTIME_MODULES } from "@jayyuen66/dsh-plugin-shared/lib/build-client";
export { singleEntryChunk } from "@jayyuen66/dsh-plugin-shared/lib/build-artifacts";
