// build-host.mjs 的类型声明（给 test/*.ts 这类带类型的导入）。
export function buildHost(): Promise<string>;
/**
 * 单文件产物只接受唯一一个带正文的 entry chunk；签名从 shared 的实现处转导出，不自己抄一份。
 * @throws {Error} 输出项不是恰好一项、那一项不是 entry chunk、或者它的正文为空时抛出
 */
export { singleEntryChunk } from "@jayyuen66/dsh-plugin-shared/lib/build-artifacts";
