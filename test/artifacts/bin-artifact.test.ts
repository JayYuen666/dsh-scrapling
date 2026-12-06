// test/artifacts/bin-artifact.test.ts —— bin/dsh-scrapling.mjs 与当前源码的内存构建逐字节比对。
// 产物不入库；它缺席时本文件由 vitest.config.ts 的 test.exclude 整份不收集，
// 用例正文因此不必自报跳过（「没验」与「验过且干净」是两种不同的读数）。
import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { buildCli } from "../../build-cli.mjs";
import { artifactDrift } from "../artifact-check.ts";

const root = path.resolve(import.meta.dirname, "../..");
const ARTIFACT = path.join("bin", "dsh-scrapling.mjs");

describe("bin/dsh-scrapling.mjs 与当前源码同步", () => {
  it("存在时与内存构建逐字节一致", async () => {
    const generated = await buildCli();
    const target = path.join(root, ARTIFACT);

    expect(artifactDrift(generated, readFileSync(target, "utf8"), ARTIFACT)).toBeNull();
  });
});
