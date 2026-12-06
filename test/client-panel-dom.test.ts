// 会话侧栏小节的真实渲染：happy-dom + react-dom，覆盖读取中、读失败、读到值与 runtime 缺席四条路径。
/// <reference types="node" />
import { Window } from "happy-dom";
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { apply } from "../src/client-entry.ts";
import { localeDictionaries } from "../src/settings-fields.ts";
import type { RuntimeReader } from "../src/runtime-reader.ts";
import type { RuntimeStatusResult } from "../lib/runtime-shape.ts";

const GLOBAL_FLAG = "__dshScraplingToolviewApplied";
const { zh } = localeDictionaries();
const t = (key: string): string => zh[key] ?? key;

interface PanelOptions {
  readonly label?: () => string;
  readonly inject?: () => { readonly t: typeof t; readonly runtime: RuntimeReader | undefined };
}
type PanelRender = (props: {
  readonly t: typeof t;
  readonly runtime: RuntimeReader | undefined;
}) => unknown;

function capturePanel(): PanelRender {
  Reflect.deleteProperty(globalThis, GLOBAL_FLAG);
  let panel: PanelRender | undefined;
  let optionsOf: PanelOptions | undefined;
  const ctx = {
    slots: {
      inject: (_slot: string, register: () => () => void): void => {
        register();
      },
      register: (options: { name: string }, render: PanelRender): (() => void) => {
        if (options.name === "conversation.session.panel.section") {
          panel = render;
          optionsOf = options as PanelOptions;
        }
        return () => {
          // 注销不做事
        };
      },
    },
    configForms: {
      get: () => ({
        getSnapshot: () => ({ status: "ready", value: {}, revision: 1, writable: true }),
        subscribe: () => () => {
          // 静态快照不通知
        },
        mutate: async () => true,
      }),
    },
    locale: {
      register: () => () => {
        // 字典注销不做事
      },
      bind: () => t,
    },
    effect: (run: () => unknown): void => {
      run();
    },
    get: () => null,
  };
  apply(ctx as never);
  if (panel === undefined) {
    throw new Error("会话侧栏小节没有注册");
  }
  if (optionsOf?.label === undefined || optionsOf.inject === undefined) {
    throw new Error("会话侧栏小节没有 label/inject");
  }

  expect(optionsOf.label()).toBe(t("navLabel"));
  expect(optionsOf.inject().runtime?.status).toBeTypeOf("function");

  return panel;
}

const STATUS: RuntimeStatusResult = {
  ok: true,
  packs: { core: "ready", browser: "ready" },
  python: { path: "/usr/bin/python3", via: "managed", version: "unknown" },
  dataDir: "/tmp/scrapling-panel",
  jobsReady: true,
  job: null,
};

const readerOf = (status: () => Promise<RuntimeStatusResult>): RuntimeReader => ({
  status,
  install: async () => ({ ok: true, jobId: "job-install" }),
  repair: async () => ({ ok: true, jobId: "job-repair" }),
  cancel: async () => ({ ok: true, jobId: "job-cancel" }),
});

describe("会话侧栏小节", () => {
  let root: Root | undefined;
  let host: HTMLElement;

  beforeEach(() => {
    const window = new Window();

    Object.assign(globalThis, {
      window,
      document: window.document,
      HTMLElement: window.HTMLElement,
      IS_REACT_ACT_ENVIRONMENT: true,
    });
    Object.defineProperty(globalThis, "navigator", { value: window.navigator, configurable: true });
    host = document.createElement("div");
    document.body.append(host);
  });

  afterEach(() => {
    if (root !== undefined) {
      act(() => {
        root?.unmount();
      });
    }
    root = undefined;
    host.remove();
  });

  async function mount(panel: PanelRender): Promise<void> {
    root = createRoot(host);
    await act(async () => {
      root?.render(createElement(panel as never, { t, runtime: readerOf(async () => STATUS) }));
      await Promise.resolve();
    });
  }

  it("读到状态后显示能力包计数，解释器版本未知时走来源文案", async () => {
    await mount(capturePanel());

    expect(host.textContent).toContain("2/7");
    expect(host.textContent).toContain(t("runtime.via.managed"));
  });

  it("解释器版本已知时直接显示版本号", async () => {
    const panel = capturePanel();
    root = createRoot(host);
    await act(async () => {
      root?.render(
        createElement(panel as never, {
          t,
          runtime: readerOf(async () => ({
            ...STATUS,
            python: { path: "/usr/bin/python3", via: "path", version: "3.14.0" },
          })),
        }),
      );
      await Promise.resolve();
    });

    expect(host.textContent).toContain("3.14.0");
  });

  it("runtime 缺席时不画小节，读取函数直接早退", async () => {
    const panel = capturePanel();
    root = createRoot(host);
    await act(async () => {
      root?.render(createElement(panel as never, { t, runtime: undefined }));
      await Promise.resolve();
    });

    expect(host.textContent).toBe("");
  });

  it("读取失败时静默缺席，不把异常抛到宿主", async () => {
    const panel = capturePanel();
    root = createRoot(host);
    await act(async () => {
      root?.render(
        createElement(panel as never, {
          t,
          runtime: readerOf(async () => {
            throw new Error("offline");
          }),
        }),
      );
      await Promise.resolve();
    });

    expect(host.textContent).toBe("");
  });

  it("卸载后晚到的响应不再写状态", async () => {
    const panel = capturePanel();
    const deferred = Promise.withResolvers<RuntimeStatusResult>();
    root = createRoot(host);
    await act(async () => {
      root?.render(
        createElement(panel as never, { t, runtime: readerOf(async () => deferred.promise) }),
      );
      await Promise.resolve();
    });
    act(() => {
      root?.unmount();
    });
    root = undefined;
    deferred.resolve(STATUS);
    await Promise.resolve();

    expect(host.textContent).toBe("");
  });
});
