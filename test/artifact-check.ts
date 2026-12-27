// test/artifact-check.ts —— 产物与内存构建的比对判据；三个产物各一个测试文件共用这一份。

/**
 * 两边一致时交回 null，不一致时交回一句点名的诊断。
 *
 * @param generated - 内存构建的全文
 * @param committed - 磁盘上那一份的全文
 * @param file - 产物路径（只进诊断文本）
 * @returns 诊断字符串，或 null
 */
export function artifactDrift(generated: string, committed: string, file: string): string | null {
  if (generated === committed) {
    return null;
  }
  const generatedLines = generated.split("\n");
  const differing = committed
    .split("\n")
    .findIndex((text, index) => text !== generatedLines[index]);
  return `${file} 从第 ${String(differing + 1)} 行起与当前源码的构建结果不同：跑 \`pnpm run build\` 重建后再验`;
}
