#!/usr/bin/env node
// @ts-check
/// <reference types="node" />
// 构建 bin/dsh-scrapling.mjs：把 cli-main.ts 与它依赖的 lib/*.ts（含 shared 的 `/tool`
// 工具面）打成可直接执行的单文件 ESM。
//
// 为什么单独打包：发布包只有 .js，Node 在 node_modules 里不会对 .ts 做类型擦除；CLI 也不能
// import host.js（那会把宿主 peer 依赖一起拉进来）。
//
// 编排复用 shared 的 buildHostEntries：本产物要的是**全部内联**，所以把依赖段的每个包名都
// 放进 `inline`（裸包名表示整包交给打包器），外部化集合因此为空、任何裸说明符都必须解析得到，
// 否则构建当场失败。`node:` 内置由 rolldown 的 `platform: "node"` 保留。
//
// 结构化断言「宿主包一个都没打进来」：inlinedModules 逐个看，出现
// `node_modules/@deepseek-ai/` 即判红。CLI 是独立可执行件，把宿主服务实例打进来不只是包变大
// ——那份副本与宿主的 Symbol 身份不同源，命令会在运行期静默走错分支。
import { chmod } from "node:fs/promises";
import path from "node:path";
import { rolldown } from "rolldown";
import { buildHostEntries } from "@jayyuen66/dsh-plugin-shared/lib/build-host";
import {
  asRecord,
  invokedDirectly,
  readManifest,
  writeArtifact,
} from "@jayyuen66/dsh-plugin-shared/lib/build-artifacts";

export { singleEntryChunk } from "@jayyuen66/dsh-plugin-shared/lib/build-artifacts";

const root = import.meta.dirname;
/** CLI 产物（相对包根）。它同时是 `bin` 字段的入口，必须可执行。 */
const OUTPUT_FILE = "bin/dsh-scrapling.mjs";

/**
 * 依赖段全部包名：它们都是「本仓自己声明过」的，所以全部内联。
 * @returns 包名清单
 */
async function declaredPackageNames() {
  const manifest = asRecord(await readManifest(root));
  const names = [];
  for (const segment of [
    "dependencies",
    "peerDependencies",
    "devDependencies",
    "optionalDependencies",
  ]) {
    names.push(...Object.keys(asRecord(manifest[segment] ?? {})));
  }
  return names;
}

/**
 * 生成 bin/dsh-scrapling.mjs 的完整文本。
 *
 * 导出是为了 `test/artifact-freshness.test.ts` 能拿内存构建与磁盘文件逐字节比。
 * @returns 产物文本
 */
export async function buildCli() {
  const artifacts = await buildHostEntries({
    root,
    rolldown,
    // 裸包名 = 整包（含全部子路径）交给打包器：CLI 不许在运行期解析任何外部包。
    // `externalizeDevDependencies` 是 `inline` 的前置：inline 只接受依赖段里出现过的说明符，
    // 而 devDependencies 默认不进入外部化集合。开启后这里仍把它们全部内联，净效果不变。
    inline: await declaredPackageNames(),
    externalizeDevDependencies: true,
    minify: true,
    entries: [
      {
        source: "cli-main.ts",
        output: OUTPUT_FILE,
        header: "#!/usr/bin/env node\n",
      },
    ],
  });
  const artifact = artifacts.find((item) => item.output === OUTPUT_FILE);
  if (artifact === undefined) {
    throw new Error(`buildHostEntries 交回的产物清单里没有 ${OUTPUT_FILE}`);
  }
  const inlinedHost = artifact.inlinedModules.filter((id) =>
    id.includes("node_modules/@deepseek-ai/"),
  );
  if (inlinedHost.length > 0) {
    throw new Error(
      `${OUTPUT_FILE} 内联了宿主包，CLI 必须是自包含件：${inlinedHost.slice(0, 5).join(", ")}`,
    );
  }
  return artifact.code;
}

async function main() {
  const code = await buildCli();
  const target = path.join(root, OUTPUT_FILE);
  // 这是会随包发布的产物：直接覆盖时，进程被杀 / CI 取消 / 磁盘写满都会在目标位置留下半截
  // JS，而 npm pack 照样把它发出去。writeArtifact 走同目录 `.tmp/` + rename，原子落地。
  await writeArtifact(target, code);
  await chmod(target, 0o755);
  console.info(`${OUTPUT_FILE} written:`, Buffer.byteLength(code, "utf8"), "bytes");
}

if (invokedDirectly(import.meta.filename)) {
  try {
    await main();
  } catch (error) {
    // gates-allow: 构建脚本的失败出口就是 exitCode=1；再抛会多一份栈、退出码反而不可控
    console.error(error);
    process.exitCode = 1;
  }
}
