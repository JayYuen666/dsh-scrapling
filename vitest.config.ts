import { existsSync } from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { definePackageConfig } from "@jayyuen66/dsh-plugin-shared/config/vitest.base";
import { posixPermissionSuiteAvailable } from "./test/platform/posix/env.ts";

// 平台与外部能力门控只留在配置层：用例体内不再自报跳过，前置不满足时整批文件直接
// 不进入收集面，「没跑」与「跑了并跳过」因此是两种读数。
const excludedTestFiles: string[] = [];
if (!posixPermissionSuiteAvailable()) {
  excludedTestFiles.push("test/platform/posix/**");
}
if (process.platform !== "win32") {
  excludedTestFiles.push("test/platform/win32/**");
}
for (const [dirName, artifact] of [
  ["host", "host.js"],
  ["client", "client.js"],
  ["bin", path.join("bin", "dsh-scrapling.mjs")],
] as const) {
  if (!existsSync(path.join(import.meta.dirname, artifact))) {
    excludedTestFiles.push(`test/artifacts/${dirName}-artifact.test.ts`);
  }
}

// 公共配置（test.include / environment / testTimeout / provider / exclude / reporter /
// reportsDirectory）在 shared/config/vitest.base.ts 唯一来源；四项 100% 由 gates 的 coverage 门判。这里只留本包差异。
const sharedConfig: unknown = createRequire(import.meta.url)(
  "@jayyuen66/dsh-plugin-shared/config/vitest.base",
);
const rawExcludes: unknown =
  typeof sharedConfig === "object" && sharedConfig !== null
    ? Reflect.get(sharedConfig, "COVERAGE_EXCLUDES")
    : undefined;
const COVERAGE_EXCLUDES: readonly string[] | undefined =
  Array.isArray(rawExcludes) &&
  rawExcludes.every((item): item is string => typeof item === "string")
    ? rawExcludes
    : undefined;

export default definePackageConfig({
  coverageInclude: [
    "host.ts",
    "lib/**/*.ts",
    "src/runtime-reader.ts",
    "src/settings-fields.ts",
    "src/scrapling-icon.ts",
  ],
  ...(COVERAGE_EXCLUDES === undefined
    ? {}
    : { coverage: { exclude: [...COVERAGE_EXCLUDES, "_env/**"] } }),
  test: {
    ...(excludedTestFiles.length === 0 ? {} : { exclude: excludedTestFiles }),
    testTimeout: 60_000,
    hookTimeout: 60_000,
    fileParallelism: true,
    maxWorkers: "50%",
    globalSetup: ["test/global-setup.ts"],
    server: { deps: { inline: [/@jayyuen66\/dsh-plugin-shared/u] } },
  },
});
