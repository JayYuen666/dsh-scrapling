// test/platform/posix/env.ts —— 这组用例的前提是「POSIX 的 0644 文件确实不可执行」。
//
// 平台与权限位门控只放在配置层：vitest.config.ts 在 win32、root 用户或 nosuid 之类的
// 怪挂载上整组不收集（那种挂载里 access(X_OK) 对 0644 也成功，用例要判的 EACCES 根本不存在）。
import { accessSync, constants, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";

/**
 * 当前环境能不能跑 test/platform/posix/ 下的权限位用例。
 *
 * @returns 能跑为 true；win32、root 或 0644 居然可执行时 false
 */
export function posixPermissionSuiteAvailable(): boolean {
  if (process.platform === "win32") {
    return false;
  }
  if (typeof process.getuid === "function" && process.getuid() === 0) {
    return false;
  }
  const dir = mkdtempSync(path.join(os.tmpdir(), "dsh-g11-posix-"));
  const probe = path.join(dir, "probe");
  try {
    writeFileSync(probe, "#!/bin/sh\nexit 0\n", { mode: 0o644 });
    accessSync(probe, constants.X_OK);
    return false;
  } catch {
    return true;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
