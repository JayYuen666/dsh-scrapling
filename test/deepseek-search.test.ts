import { describe, expect, it, vi } from "vitest";
import {
  DEEPSEEK_MAX_RESULTS,
  DEEPSEEK_SEARCH_REQUESTS_PER_SECOND,
  DeepSeekRateLimiter,
  DEEPSEEK_SEARCH_ENDPOINT,
  deepseekReady,
  discoverDeepSeek,
  discoverDeepSeekImages,
  isDeepSeekAuth,
} from "../lib/deepseek-search.ts";
import type {
  DeepSeekAuthLike,
  DeepSeekAuthorizationLike,
  DeepSeekSearchDeps,
} from "../lib/deepseek-search.ts";

const ENDPOINT = "https://api.deepseek.test/v1/tools/search";
const PAGE_A = "https://a.test";
const PAGE_B = "https://b.test";
const PAGE_C = "https://c.test";
const EXPECTED_JSON_BODY = "expected JSON body";
const QUERY_IMAGE_URL = "https://query.test/q.png";
const UNREACHABLE_MESSAGE = "unable to fetch image";
const AUTHORIZATION: DeepSeekAuthorizationLike = {
  kind: "api-key",
  endpoint: ENDPOINT,
  headers: { authorization: "Bearer secret" },
};

function auth(over: Partial<DeepSeekAuthLike> = {}): DeepSeekAuthLike {
  return {
    candidates: () => [],
    authorize: () => Promise.resolve(AUTHORIZATION),
    ...over,
  };
}

async function responseOf(status: number, body: BodyInit): Promise<Response> {
  return new Response(body, { status });
}

function deps(over: Partial<DeepSeekSearchDeps> = {}): DeepSeekSearchDeps {
  return {
    deepseekAuth: auth(),
    deepseekEndpoint: () => ENDPOINT,
    fetchImpl: () => Promise.resolve(Response.json({ results: [] })),
    ...over,
  };
}

async function failureOf(run: () => Promise<unknown>): Promise<Error & { code?: string }> {
  try {
    await run();
  } catch (error) {
    return error as Error & { code?: string };
  }
  throw new Error("expected rejection");
}

describe("deepseek auth shape", () => {
  it("accepts only objects with callable candidates and authorize", () => {
    expect(DEEPSEEK_SEARCH_ENDPOINT).toBe("https://api.deepseek.com/v1/tools/search");
    expect(isDeepSeekAuth(undefined)).toBe(false);
    expect(isDeepSeekAuth(null)).toBe(false);
    expect(isDeepSeekAuth({})).toBe(false);
    expect(isDeepSeekAuth({ candidates: 1 })).toBe(false);
    expect(isDeepSeekAuth({ candidates: () => [] })).toBe(false);
    expect(isDeepSeekAuth({ candidates: () => [], authorize: 1 })).toBe(false);
    expect(isDeepSeekAuth(auth())).toBe(true);
  });
});

describe("deepseek ready", () => {
  it("returns false without auth or with invalid endpoint", async () => {
    await expect(deepseekReady(deps({ deepseekAuth: undefined }), undefined)).resolves.toBe(false);
    await expect(
      deepseekReady(deps({ deepseekEndpoint: () => "http://api.deepseek.test/search" }), undefined),
    ).resolves.toBe(false);
    await expect(
      deepseekReady(
        deps({ deepseekEndpoint: () => "https://user:pass@api.deepseek.test/search" }),
        undefined,
      ),
    ).resolves.toBe(false);
    await expect(
      deepseekReady(deps({ deepseekEndpoint: () => "not a url" }), undefined),
    ).resolves.toBe(false);
  });

  it("walks candidates in order and stops at the first configured credential", async () => {
    const calls: string[] = [];
    const service = auth({
      candidates: () => [
        {
          kind: "account",
          endpoint: ENDPOINT,
          configured: () => {
            calls.push("account");
            return Promise.resolve(false);
          },
          resolve: () => Promise.resolve(undefined),
        },
        {
          kind: "api-key",
          endpoint: ENDPOINT,
          configured: () => {
            calls.push("api-key");
            return Promise.resolve(true);
          },
          resolve: () => Promise.resolve(AUTHORIZATION),
        },
        {
          kind: "account",
          endpoint: ENDPOINT,
          configured: () => {
            calls.push("unused");
            return Promise.resolve(true);
          },
          resolve: () => Promise.resolve(undefined),
        },
      ],
    });

    await expect(deepseekReady(deps({ deepseekAuth: service }), "route")).resolves.toBe(true);
    expect(calls).toStrictEqual(["account", "api-key"]);
  });

  it("returns false for empty, unresolved, or throwing candidates", async () => {
    await expect(deepseekReady(deps(), undefined)).resolves.toBe(false);

    const unresolved = auth({
      candidates: () => [
        { kind: "account", unresolved: "connection", error: new Error("missing") },
      ],
    });

    await expect(deepseekReady(deps({ deepseekAuth: unresolved }), undefined)).resolves.toBe(false);

    const throwingCandidate = auth({
      candidates: () => [
        {
          kind: "api-key",
          endpoint: ENDPOINT,
          configured: () => Promise.reject(new Error("store failed")),
          resolve: () => Promise.resolve(undefined),
        },
      ],
    });

    await expect(deepseekReady(deps({ deepseekAuth: throwingCandidate }), undefined)).resolves.toBe(
      false,
    );

    const throwingCandidates = auth({
      candidates: () => {
        throw new Error("connection failed");
      },
    });

    await expect(
      deepseekReady(deps({ deepseekAuth: throwingCandidates }), undefined),
    ).resolves.toBe(false);
  });
});

describe("deepseek discovery", () => {
  it("paces the sixth request in a one-second window", async () => {
    vi.useFakeTimers();
    try {
      const starts: number[] = [];
      const rateLimiter = new DeepSeekRateLimiter();
      const pending = Array.from({ length: DEEPSEEK_SEARCH_REQUESTS_PER_SECOND + 1 }, () =>
        discoverDeepSeek(
          deps({
            rateLimiter,
            fetchImpl: () => {
              starts.push(Date.now());
              return Promise.resolve(Response.json({ results: [] }));
            },
          }),
          "q",
          { maxResults: 1 },
        ),
      );
      await vi.advanceTimersByTimeAsync(0);

      expect(starts).toHaveLength(DEEPSEEK_SEARCH_REQUESTS_PER_SECOND);

      await vi.advanceTimersByTimeAsync(1001);
      await Promise.all(pending);

      expect(starts).toHaveLength(DEEPSEEK_SEARCH_REQUESTS_PER_SECOND + 1);
      expect((starts[5] ?? 0) - (starts[0] ?? 0)).toBeGreaterThanOrEqual(1001);
    } finally {
      vi.useRealTimers();
    }
  });

  it("cancels a request waiting for a rate-limit slot without dispatching it", async () => {
    vi.useFakeTimers();
    try {
      const rateLimiter = new DeepSeekRateLimiter();
      let dispatched = 0;
      const base = deps({
        rateLimiter,
        fetchImpl: () => {
          dispatched += 1;
          return Promise.resolve(Response.json({ results: [] }));
        },
      });
      const fillWindow = async (remaining: number): Promise<void> => {
        if (remaining === 0) {
          return;
        }
        await discoverDeepSeek(base, "q", { maxResults: 1 });
        return fillWindow(remaining - 1);
      };
      await fillWindow(DEEPSEEK_SEARCH_REQUESTS_PER_SECOND);
      const controller = new AbortController();
      const waiting = discoverDeepSeek(base, "q", {
        maxResults: 1,
        signal: controller.signal,
      });
      await vi.advanceTimersByTimeAsync(0);
      controller.abort();

      await expect(waiting).rejects.toMatchObject({ name: "AbortError" });
      expect(dispatched).toBe(DEEPSEEK_SEARCH_REQUESTS_PER_SECOND);
    } finally {
      vi.useRealTimers();
    }
  });

  it("rejects missing auth, pre-aborted calls, and unresolved authorization", async () => {
    const missing = await failureOf(() =>
      discoverDeepSeek(deps({ deepseekAuth: undefined }), "q", { maxResults: 10 }),
    );

    expect(missing.code).toBe("SEARCH_AUTH");

    const controller = new AbortController();
    controller.abort();
    const aborted = await failureOf(() =>
      discoverDeepSeek(deps(), "q", { maxResults: 10, signal: controller.signal }),
    );

    expect(aborted.name).toBe("AbortError");

    const unresolved = await failureOf(() =>
      discoverDeepSeek(
        deps({ deepseekAuth: auth({ authorize: () => Promise.resolve(undefined) }) }),
        "q",
        { maxResults: 10 },
      ),
    );

    expect(unresolved.code).toBe("SEARCH_AUTH");
  });

  it("maps results, preserves optional metadata, and caps count at 50", async () => {
    let body: unknown;
    const result = await discoverDeepSeek(
      deps({
        fetchImpl: (_input, init) => {
          if (typeof init?.body !== "string") {
            return Promise.reject(new TypeError(EXPECTED_JSON_BODY));
          }
          body = JSON.parse(init.body);
          return Promise.resolve(
            Response.json({
              results: [
                {
                  url: PAGE_A,
                  title: "A",
                  snippet: "snippet",
                  summary: "summary",
                  date: "2026-11-20",
                },
                { url: PAGE_B, title: "", snippet: "", date: null },
              ],
            }),
          );
        },
      }),
      "query",
      { maxResults: 100, route: "deepseek-official" },
    );

    expect(body).toStrictEqual({
      query: "query",
      count: DEEPSEEK_MAX_RESULTS,
      need_content: false,
    });
    expect(result.truncated).toBe(true);
    expect(result.hits).toStrictEqual([
      {
        url: PAGE_A,
        title: "A",
        snippet: "snippet",
        summary: "summary",
        publishedAt: "2026-11-20",
      },
      { url: PAGE_B },
    ]);
  });

  it("applies offset after over-fetching and reports the capped count", async () => {
    let body: unknown;
    const result = await discoverDeepSeek(
      deps({
        fetchImpl: (_input, init) => {
          if (typeof init?.body !== "string") {
            return Promise.reject(new TypeError(EXPECTED_JSON_BODY));
          }
          body = JSON.parse(init.body);
          return Promise.resolve(
            Response.json({
              results: [
                { url: PAGE_A, title: "A", snippet: "A", date: null },
                { url: PAGE_B, title: "B", snippet: "B", date: null },
                { url: PAGE_C, title: "C", snippet: "C", date: null },
              ],
            }),
          );
        },
      }),
      "q",
      { maxResults: 1, offset: 1 },
    );

    expect(body).toStrictEqual({ query: "q", count: 2, need_content: false });
    expect(result.truncated).toBe(true);
    expect(result.hits).toStrictEqual([{ url: PAGE_B, title: "B", snippet: "B" }]);
  });

  it("rejects malformed roots and items", async () => {
    const payloads: unknown[] = [
      null,
      {},
      { results: "nope" },
      { results: [null] },
      { results: [{ title: "A", snippet: "S", date: null }] },
      { results: [{ url: "", title: "A", snippet: "S", date: null }] },
      { results: [{ url: PAGE_A, snippet: "S", date: null }] },
      { results: [{ url: PAGE_A, title: "A", date: null }] },
      {
        results: [{ url: PAGE_A, title: "A", snippet: "S", summary: 1, date: null }],
      },
      {
        results: [{ url: PAGE_A, title: "A", snippet: "S", date: undefined }],
      },
    ];
    const errors = await Promise.all(
      payloads.map((payload) =>
        failureOf(() =>
          discoverDeepSeek(
            deps({ fetchImpl: () => Promise.resolve(Response.json(payload)) }),
            "q",
            { maxResults: 10 },
          ),
        ),
      ),
    );

    expect(errors.map((error) => error.code)).toStrictEqual(
      payloads.map(() => "SCRAPLING_SEARCH_FAILED"),
    );
  });

  it("maps 401, rejected cleanup, 429, 5xx, network failure, and invalid JSON", async () => {
    const rejected: DeepSeekAuthorizationLike = {
      ...AUTHORIZATION,
      reject: () => Promise.reject(new Error("cleanup failed")),
    };
    const unauthorized = await failureOf(() =>
      discoverDeepSeek(
        deps({
          deepseekAuth: auth({ authorize: () => Promise.resolve(rejected) }),
          fetchImpl: () => Promise.resolve(new Response("no", { status: 401 })),
        }),
        "q",
        { maxResults: 10 },
      ),
    );

    expect(unauthorized.code).toBe("SEARCH_AUTH");

    const noReject = await failureOf(() =>
      discoverDeepSeek(
        deps({ fetchImpl: () => Promise.resolve(new Response("no", { status: 401 })) }),
        "q",
        { maxResults: 10 },
      ),
    );

    expect(noReject.code).toBe("SEARCH_AUTH");

    const limited = await failureOf(() =>
      discoverDeepSeek(
        deps({ fetchImpl: () => Promise.resolve(new Response("no", { status: 429 })) }),
        "q",
        { maxResults: 10 },
      ),
    );

    expect(limited.code).toBe("SEARCH_RATE_LIMIT");

    const server = await failureOf(() =>
      discoverDeepSeek(
        deps({ fetchImpl: () => Promise.resolve(new Response("no", { status: 503 })) }),
        "q",
        { maxResults: 10 },
      ),
    );

    expect(server.code).toBe("SCRAPLING_SEARCH_FAILED");

    const network = await failureOf(() =>
      discoverDeepSeek(deps({ fetchImpl: () => Promise.reject(new Error("offline")) }), "q", {
        maxResults: 10,
      }),
    );

    expect(network.code).toBe("SCRAPLING_SEARCH_FAILED");

    const json = await failureOf(() =>
      discoverDeepSeek(
        deps({ fetchImpl: () => Promise.resolve(new Response("not-json", { status: 200 })) }),
        "q",
        { maxResults: 10 },
      ),
    );

    expect(json.code).toBe("SCRAPLING_SEARCH_FAILED");
  });

  it("preserves caller aborts and maps credential revocation", async () => {
    const caller = new AbortController();
    const callerAbort = await failureOf(() =>
      discoverDeepSeek(
        deps({
          fetchImpl: () => {
            caller.abort();
            return Promise.reject(new DOMException("aborted", "AbortError"));
          },
        }),
        "q",
        { maxResults: 10, signal: caller.signal },
      ),
    );

    expect(callerAbort.name).toBe("AbortError");

    const revoked = new AbortController();
    const revokedError = await failureOf(() =>
      discoverDeepSeek(
        deps({
          deepseekAuth: auth({
            authorize: () => Promise.resolve({ ...AUTHORIZATION, revoked: revoked.signal }),
          }),
          fetchImpl: () => {
            revoked.abort();
            return Promise.reject(new DOMException("aborted", "AbortError"));
          },
        }),
        "q",
        { maxResults: 10 },
      ),
    );

    expect(revokedError.code).toBe("SEARCH_AUTH");
  });

  it("combines caller and revocation signals and supports signal-free requests", async () => {
    const seen: (AbortSignal | null | undefined)[] = [];
    await discoverDeepSeek(
      deps({
        deepseekAuth: auth({
          authorize: () =>
            Promise.resolve({ ...AUTHORIZATION, revoked: new AbortController().signal }),
        }),
        fetchImpl: (_input, init) => {
          seen.push(init?.signal);
          return Promise.resolve(Response.json({ results: [] }));
        },
      }),
      "q",
      { maxResults: 10, signal: new AbortController().signal },
    );

    expect(seen[0]).toBeInstanceOf(AbortSignal);

    await discoverDeepSeek(deps(), "q", { maxResults: 10 });

    expect(seen[1]).toBeUndefined();
  });
});

describe("deepseek image discovery", () => {
  const HOSTED = "https://search-image.test/k1.full";
  const THUMBNAIL = "https://search-image.test/k1.thumb";
  const ORIGIN = "https://img.page.test/poster.png";

  it("posts text_to_image and maps page fields plus hosted, thumbnail, origin and alt", async () => {
    let body: unknown;
    const result = await discoverDeepSeekImages(
      deps({
        fetchImpl: (_input, init) => {
          if (typeof init?.body !== "string") {
            return Promise.reject(new TypeError(EXPECTED_JSON_BODY));
          }
          body = JSON.parse(init.body);
          return Promise.resolve(
            Response.json({
              type: "text_to_image",
              results: [
                {
                  url: PAGE_A,
                  title: "Poster",
                  snippet: "short",
                  summary: "long",
                  date: "2026-06-01T08:00:00+08:00",
                  image: {
                    url: HOSTED,
                    originurl: ORIGIN,
                    thumbnail_url: THUMBNAIL,
                    image_alt: "Launch poster",
                  },
                },
                {
                  url: PAGE_B,
                  title: "",
                  snippet: "",
                  summary: "",
                  date: "",
                  image: { url: null, originurl: ORIGIN, thumbnail_url: null, image_alt: "" },
                },
                {
                  url: PAGE_C,
                  title: "Same",
                  snippet: "",
                  date: null,
                  image: { url: HOSTED, originurl: HOSTED },
                },
                {
                  url: "https://d.test",
                  title: "Dropped",
                  snippet: "",
                  date: null,
                  image: { url: null, originurl: null, image_alt: "no address" },
                },
              ],
            }),
          );
        },
      }),
      { query: "poster" },
      { maxResults: 100, route: "deepseek-official" },
    );

    expect(body).toStrictEqual({
      type: "text_to_image",
      query: "poster",
      count: DEEPSEEK_MAX_RESULTS,
      need_content: false,
    });
    expect(result.truncated).toBe(true);
    expect(result.hits).toStrictEqual([
      {
        url: PAGE_A,
        title: "Poster",
        snippet: "short",
        summary: "long",
        publishedAt: "2026-06-01T08:00:00+08:00",
        image: {
          url: HOSTED,
          thumbnailUrl: THUMBNAIL,
          originUrl: ORIGIN,
          alt: "Launch poster",
        },
      },
      { url: PAGE_B, image: { url: ORIGIN } },
      { url: PAGE_C, title: "Same", image: { url: HOSTED } },
    ]);
  });

  it("omits an empty text query and reports truncation when the response exceeds maxResults", async () => {
    let body: unknown;
    const result = await discoverDeepSeekImages(
      deps({
        fetchImpl: (_input, init) => {
          if (typeof init?.body !== "string") {
            return Promise.reject(new TypeError(EXPECTED_JSON_BODY));
          }
          body = JSON.parse(init.body);
          return Promise.resolve(
            Response.json({
              results: [
                { url: PAGE_A, title: "", snippet: "", date: null, image: { url: HOSTED } },
                { url: PAGE_B, title: "", snippet: "", date: null, image: { url: ORIGIN } },
              ],
            }),
          );
        },
      }),
      { query: "" },
      { maxResults: 1 },
    );

    expect(body).toStrictEqual({
      type: "text_to_image",
      count: 1,
      need_content: false,
    });
    expect(result.truncated).toBe(true);
    expect(result.hits).toStrictEqual([{ url: PAGE_A, image: { url: HOSTED } }]);

    const bounded = await discoverDeepSeekImages(deps(), { query: "q" }, { maxResults: 10 });

    expect(bounded.truncated).toBe(false);
  });

  it("posts image_to_image by URL with and without a region and optional query", async () => {
    const seen: unknown[] = [];
    const image = { kind: "url" as const, url: QUERY_IMAGE_URL };
    await discoverDeepSeekImages(
      deps({
        fetchImpl: (_input, init) => {
          if (typeof init?.body !== "string") {
            return Promise.reject(new TypeError(EXPECTED_JSON_BODY));
          }
          seen.push(JSON.parse(init.body));
          return Promise.resolve(Response.json({ results: [] }));
        },
      }),
      { image },
      { maxResults: 10 },
    );
    await discoverDeepSeekImages(
      deps({
        fetchImpl: (_input, init) => {
          if (typeof init?.body !== "string") {
            return Promise.reject(new TypeError(EXPECTED_JSON_BODY));
          }
          seen.push(JSON.parse(init.body));
          return Promise.resolve(Response.json({ results: [] }));
        },
      }),
      {
        query: "night",
        image: { ...image, region: { xMin: 0.2, yMin: 0.1, xMax: 0.8, yMax: 0.9 } },
      },
      { maxResults: 4 },
    );

    expect(seen).toStrictEqual([
      {
        type: "image_to_image",
        image: { url: QUERY_IMAGE_URL },
        count: 10,
        need_content: false,
      },
      {
        type: "image_to_image",
        image: {
          url: QUERY_IMAGE_URL,
          region: { x_min: 0.2, y_min: 0.1, x_max: 0.8, y_max: 0.9 },
        },
        query: "night",
        count: 4,
        need_content: false,
      },
    ]);
  });

  it("encodes bytes views as standard Base64 with region and query", async () => {
    const seen: unknown[] = [];
    const data = new Uint8Array(new Uint8Array([0, 251, 255, 254, 0]).buffer, 1, 3);
    await discoverDeepSeekImages(
      deps({
        fetchImpl: (_input, init) => {
          if (typeof init?.body !== "string") {
            return Promise.reject(new TypeError(EXPECTED_JSON_BODY));
          }
          seen.push(JSON.parse(init.body));
          return Promise.resolve(Response.json({ results: [] }));
        },
      }),
      {
        query: "night",
        image: { kind: "bytes", data, region: { xMin: 0.2, yMin: 0.1, xMax: 0.8, yMax: 0.9 } },
      },
      { maxResults: 4 },
    );
    await discoverDeepSeekImages(
      deps({
        fetchImpl: (_input, init) => {
          if (typeof init?.body !== "string") {
            return Promise.reject(new TypeError(EXPECTED_JSON_BODY));
          }
          seen.push(JSON.parse(init.body));
          return Promise.resolve(Response.json({ results: [] }));
        },
      }),
      { image: { kind: "bytes", data } },
      { maxResults: 10 },
    );

    expect(seen).toStrictEqual([
      {
        type: "image_to_image",
        image: {
          base64: "+//+",
          region: { x_min: 0.2, y_min: 0.1, x_max: 0.8, y_max: 0.9 },
        },
        query: "night",
        count: 4,
        need_content: false,
      },
      {
        type: "image_to_image",
        image: { base64: "+//+" },
        count: 10,
        need_content: false,
      },
    ]);
  });

  it("rejects missing auth, aborts before dispatch, and rejects unresolved authorization", async () => {
    const missingAuth = await failureOf(() =>
      discoverDeepSeekImages(deps({ deepseekAuth: undefined }), { query: "q" }, { maxResults: 1 }),
    );

    expect(missingAuth.code).toBe("SEARCH_AUTH");

    const controller = new AbortController();
    controller.abort();
    const aborted = await failureOf(() =>
      discoverDeepSeekImages(deps(), { query: "q" }, { maxResults: 1, signal: controller.signal }),
    );

    expect(aborted.name).toBe("AbortError");

    const unresolved = await failureOf(() =>
      discoverDeepSeekImages(
        deps({ deepseekAuth: auth({ authorize: () => Promise.resolve(undefined) }) }),
        { query: "q" },
        { maxResults: 1 },
      ),
    );

    expect(unresolved.code).toBe("SEARCH_AUTH");
  });

  it("shares the request-rate window with text search", async () => {
    vi.useFakeTimers();
    try {
      const rateLimiter = new DeepSeekRateLimiter();
      let dispatched = 0;
      const base = deps({
        rateLimiter,
        fetchImpl: () => {
          dispatched += 1;
          return Promise.resolve(Response.json({ results: [] }));
        },
      });
      const fill = Array.from({ length: DEEPSEEK_SEARCH_REQUESTS_PER_SECOND }, () =>
        discoverDeepSeek(base, "q", { maxResults: 1 }),
      );
      await vi.advanceTimersByTimeAsync(0);
      await Promise.all(fill);

      expect(dispatched).toBe(DEEPSEEK_SEARCH_REQUESTS_PER_SECOND);

      const image = discoverDeepSeekImages(base, { query: "poster" }, { maxResults: 1 });
      await vi.advanceTimersByTimeAsync(0);

      expect(dispatched).toBe(DEEPSEEK_SEARCH_REQUESTS_PER_SECOND);

      await vi.advanceTimersByTimeAsync(1001);

      await expect(image).resolves.toStrictEqual({ hits: [], truncated: false });
      expect(dispatched).toBe(DEEPSEEK_SEARCH_REQUESTS_PER_SECOND + 1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("rejects malformed responses and optional image field types", async () => {
    const validImage = { url: HOSTED };
    const payloads: unknown[] = [
      null,
      {},
      { results: "nope" },
      { results: [null] },
      { results: [{ title: "", snippet: "", date: null, image: validImage }] },
      { results: [{ url: "", title: "", snippet: "", date: null, image: validImage }] },
      { results: [{ url: PAGE_A, title: 1, snippet: "", date: null, image: validImage }] },
      { results: [{ url: PAGE_A, title: "", snippet: 1, date: null, image: validImage }] },
      {
        results: [
          { url: PAGE_A, title: "", snippet: "", summary: 1, date: null, image: validImage },
        ],
      },
      { results: [{ url: PAGE_A, title: "", snippet: "", date: 1, image: validImage }] },
      { results: [{ url: PAGE_A, title: "", snippet: "", image: validImage }] },
      { results: [{ url: PAGE_A, title: "", snippet: "", date: null, image: null }] },
      { results: [{ url: PAGE_A, title: "", snippet: "", date: null, image: { url: 1 } }] },
      {
        results: [
          {
            url: PAGE_A,
            title: "",
            snippet: "",
            date: null,
            image: { url: HOSTED, originurl: {} },
          },
        ],
      },
      {
        results: [
          {
            url: PAGE_A,
            title: "",
            snippet: "",
            date: null,
            image: { url: HOSTED, thumbnail_url: 1 },
          },
        ],
      },
      {
        results: [
          { url: PAGE_A, title: "", snippet: "", date: null, image: { url: HOSTED, image_alt: 1 } },
        ],
      },
    ];
    const errors = await Promise.all(
      payloads.map((payload) =>
        failureOf(() =>
          discoverDeepSeekImages(
            deps({ fetchImpl: () => Promise.resolve(Response.json(payload)) }),
            { query: "q" },
            { maxResults: 10 },
          ),
        ),
      ),
    );

    expect(errors.map((error) => error.code)).toStrictEqual(
      payloads.map(() => "SCRAPLING_SEARCH_FAILED"),
    );
  });

  it("recognizes unreachable query image URLs only from structured HTTP 400 JSON error text", async () => {
    const urlImage = { kind: "url" as const, url: QUERY_IMAGE_URL };

    const unreachable = await failureOf(() =>
      discoverDeepSeekImages(
        deps({
          fetchImpl: () =>
            responseOf(
              400,
              JSON.stringify({ error: { message: "unable to fetch image from 'image.url'" } }),
            ),
        }),
        { image: urlImage },
        { maxResults: 10 },
      ),
    );

    expect(unreachable.code).toBe("WEB_SEARCH_IMAGE_UNREACHABLE");
    expect(unreachable.message).toContain(UNREACHABLE_MESSAGE);

    const unreachableBodies = [
      JSON.stringify({ error: UNREACHABLE_MESSAGE }),
      JSON.stringify({ message: UNREACHABLE_MESSAGE }),
    ];
    const unreachableErrors = await Promise.all(
      unreachableBodies.map((body) =>
        failureOf(() =>
          discoverDeepSeekImages(
            deps({ fetchImpl: () => responseOf(400, body) }),
            { image: urlImage },
            { maxResults: 10 },
          ),
        ),
      ),
    );

    expect(unreachableErrors.map((error) => error.code)).toStrictEqual(
      unreachableBodies.map(() => "WEB_SEARCH_IMAGE_UNREACHABLE"),
    );

    const otherBodies = [
      UNREACHABLE_MESSAGE,
      "[]",
      JSON.stringify({ error: { message: "" } }),
      JSON.stringify({ error: { message: "Content Exists Risk" } }),
      JSON.stringify({ error: 1, message: 2 }),
    ];
    const otherErrors = await Promise.all(
      otherBodies.map((body) =>
        failureOf(() =>
          discoverDeepSeekImages(
            deps({ fetchImpl: () => responseOf(400, body) }),
            { image: urlImage },
            { maxResults: 10 },
          ),
        ),
      ),
    );

    expect(otherErrors.map((error) => error.code)).toStrictEqual(
      otherBodies.map(() => "SCRAPLING_SEARCH_FAILED"),
    );

    const bytes = await failureOf(() =>
      discoverDeepSeekImages(
        deps({
          fetchImpl: () =>
            responseOf(400, JSON.stringify({ error: { message: UNREACHABLE_MESSAGE } })),
        }),
        { image: { kind: "bytes", data: new Uint8Array([1]) } },
        { maxResults: 10 },
      ),
    );

    expect(bytes.code).toBe("SCRAPLING_SEARCH_FAILED");

    const limited = await failureOf(() =>
      discoverDeepSeekImages(
        deps({ fetchImpl: () => responseOf(429, "no") }),
        { image: urlImage },
        { maxResults: 10 },
      ),
    );

    expect(limited.code).toBe("SEARCH_RATE_LIMIT");

    const other = await failureOf(() =>
      discoverDeepSeekImages(
        deps({ fetchImpl: () => responseOf(503, "no") }),
        { image: urlImage },
        { maxResults: 10 },
      ),
    );

    expect(other.code).toBe("SCRAPLING_SEARCH_FAILED");

    const json = await failureOf(() =>
      discoverDeepSeekImages(
        deps({ fetchImpl: () => responseOf(200, "not-json") }),
        { query: "q" },
        { maxResults: 10 },
      ),
    );

    expect(json.code).toBe("SCRAPLING_SEARCH_FAILED");
  });
});
