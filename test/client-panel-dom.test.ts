// 会话侧栏小节的真实渲染：happy-dom + react-dom，覆盖读取中、读失败、读到值与 runtime 缺席四条路径。
/// <reference types="node" />
import { Window } from "happy-dom";
import { act, createElement } from "react";
import type { ReactNode } from "react";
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
const formattedText = (key: string, params?: Record<string, unknown>): string => {
  let result = t(key);
  if (params === undefined) {
    return result;
  }
  for (const [name, value] of Object.entries(params)) {
    const rendered = typeof value === "string" || typeof value === "number" ? String(value) : "";
    result = result.replaceAll(`{${name}}`, rendered);
  }
  return result;
};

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

type HeroRender = (props: {
  readonly t: typeof t;
  readonly runtime: RuntimeReader | undefined;
  readonly children?: ReactNode;
}) => ReactNode;

interface HeroOptions {
  readonly name?: string;
  readonly id?: string;
  readonly inject?: () => { readonly t: typeof t; readonly runtime: RuntimeReader | undefined };
}

function captureHero(): HeroRender {
  Reflect.deleteProperty(globalThis, GLOBAL_FLAG);
  let hero: HeroRender | undefined;
  let optionsOf: HeroOptions | undefined;
  const ctx = {
    slots: {
      inject: (_slot: string, register: () => () => void): void => {
        register();
      },
      register: (options: HeroOptions, render: HeroRender): (() => void) => {
        if (options.name === "conversation.hero.headline") {
          hero = render;
          optionsOf = options;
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
  if (hero === undefined) {
    throw new Error("首页头条没有注册");
  }
  if (optionsOf?.inject === undefined) {
    throw new Error("首页头条没有 inject");
  }
  if (optionsOf.inject().t !== t) {
    throw new Error("首页头条没有拿到 locale 席位");
  }

  return hero;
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

describe("首页头条运行环境提示", () => {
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

  async function mount(runtime: RuntimeReader | undefined): Promise<void> {
    root = createRoot(host);
    const hero = captureHero();
    await act(async () => {
      root?.render(createElement(hero, { t: formattedText, runtime }, "默认标题"));
      await Promise.resolve();
    });
  }

  it("核心就绪时保留默认标题并追加就绪计数", async () => {
    await mount(readerOf(async () => ({ ...STATUS, packs: { core: "ready", browser: "ready" } })));

    expect(host.textContent).toContain("默认标题");
    expect(host.textContent).toContain(formattedText("heroReady", { ready: 2, total: 7 }));
  });

  it("核心未就绪时显示未就绪，不报可用计数", async () => {
    await mount(
      readerOf(async () => ({ ...STATUS, packs: { core: "missing", browser: "ready" } })),
    );

    expect(host.textContent).toContain("默认标题");
    expect(host.textContent).toContain(t("heroNotReady"));
    expect(host.textContent).not.toContain("2/7");
  });

  it("runtime 缺席时保留宿主默认标题", async () => {
    await mount(undefined);

    expect(host.textContent).toBe("默认标题");
  });

  it("未传默认标题时渲染为空", async () => {
    root = createRoot(host);
    const hero = captureHero();
    await act(async () => {
      root?.render(createElement(hero, { t: formattedText, runtime: undefined }));
      await Promise.resolve();
    });

    expect(host.textContent).toBe("");
  });

  it("读取失败时保留宿主默认标题", async () => {
    await mount(
      readerOf(async () => {
        throw new Error("offline");
      }),
    );

    expect(host.textContent).toBe("默认标题");
  });

  it("卸载后晚到的响应不再写状态", async () => {
    const deferred = Promise.withResolvers<RuntimeStatusResult>();
    root = createRoot(host);
    const hero = captureHero();
    await act(async () => {
      root?.render(
        createElement(
          hero,
          {
            t: formattedText,
            runtime: readerOf(async () => deferred.promise),
          },
          "默认标题",
        ),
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
