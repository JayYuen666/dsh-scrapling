// build-cli.mjs 的类型声明（给 test/*.ts 这类带类型的导入）。
export function buildCli(): Promise<string>;
export { singleEntryChunk } from "@jayyuen66/dsh-plugin-shared/lib/build-artifacts";
