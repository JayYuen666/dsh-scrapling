// 详情页与本地静态图的契约门禁：深色海报版。
// 每项检查都配一条变异负例，确认检查本身真的能拒绝对应错误。
// 海报不强制图标 sprite：`<symbol>` 只在部分版式出现，`<use>` 的解析由 ID 引用判据覆盖。
import { readFile } from "node:fs/promises";
import path from "node:path";
import { describe, expect, it } from "vitest";

const pkgDir = path.join(import.meta.dirname, "..");
const DETAILS = [
  {
    file: "docs/DETAIL.md",
    locale: "locale/en.json",
    images: [
      "images/architecture.svg",
      "images/tool-selection.svg",
      "images/deploy-boundaries.svg",
      "images/settings-card.svg",
      "images/runtime-packs.svg",
    ],
  },
  {
    file: "docs/DETAIL.zh.md",
    locale: "locale/zh.json",
    images: [
      "images/architecture.zh.svg",
      "images/tool-selection.zh.svg",
      "images/deploy-boundaries.zh.svg",
      "images/settings-card.zh.svg",
      "images/runtime-packs.zh.svg",
    ],
  },
] as const;
const SVG_FILES = [
  "docs/images/architecture.svg",
  "docs/images/architecture.zh.svg",
  "docs/images/tool-selection.svg",
  "docs/images/tool-selection.zh.svg",
  "docs/images/deploy-boundaries.svg",
  "docs/images/deploy-boundaries.zh.svg",
  "docs/images/settings-card.svg",
  "docs/images/settings-card.zh.svg",
  "docs/images/runtime-packs.svg",
  "docs/images/runtime-packs.zh.svg",
] as const;
const MUTATION_TARGET = "docs/images/architecture.svg";
const EXTERNAL_REFERENCE = "external reference";
const EVENT_ATTRIBUTES = "event attributes";
const MISSING_XMLNS = "missing xmlns";
const DUPLICATE_ID = "duplicate id";
const SVG_NAMESPACE = 'xmlns="http://www.w3.org/2000/svg"';
const POSTER_VIEWBOX = 'viewBox="0 0 1180 720"';
const POSTER_ROLE = 'role="img"';
const ACCESSIBLE_NAME = 'aria-labelledby="title"';
const FORBIDDEN_TOKENS = ["<script", "<foreignObject", "animate", "@import"] as const;
const IMAGE_PATTERN = /!\[[^\]]*\]\((?<target>[^)\s]+)/gu;
const ALT_PATTERN = /!\[(?<alt>[^\]]*)\]\([^)]*\)/gu;
const ID_REF_PATTERN = /(?:href|src)\s*=\s*["']#(?<hash>[^"']+)["']|url\(#(?<url>[^)]+)\)/gu;
const DEFINED_ID_PATTERN = /\bid="(?<id>[^"]+)"/gu;
const EXTERNAL_REFERENCE_PATTERN = /(?:href|src)\s*=\s*["'](?:https?:)?\/\//u;
const EVENT_ATTRIBUTE_PATTERN = /\son[a-z]+\s*=/u;
const SVG_OPEN_PATTERN = /^<svg\b/mu;
const SVG_ROOT_PATTERN = /^<svg\b[^>]*>/mu;
const TITLE_PATTERN = /<title[^>]*>[^<]+<\/title>/u;
const DESC_PATTERN = /<desc[^>]*>[^<]+<\/desc>/u;
const TITLE_ID_PATTERN = /<title\b[^>]*\sid="(?<id>[^"]+)"/gu;
const DESC_ID_PATTERN = /<desc\b[^>]*\sid="(?<id>[^"]+)"/gu;

type DetailEntry = (typeof DETAILS)[number];
interface Mutation {
  name: string;
  change: (source: string) => string;
  expected: string;
}

function pushIf(problems: string[], condition: boolean, message: string): void {
  if (condition) {
    problems.push(message);
  }
}

function attr(tag: string, name: string): string | undefined {
  return new RegExp(`\\b${name}="([^"]*)"`, "u").exec(tag)?.[1];
}

function imageTargets(text: string): string[] {
  const targets: string[] = [];
  for (const match of text.matchAll(IMAGE_PATTERN)) {
    const target = match.groups?.["target"] ?? "";
    if (target !== "") {
      targets.push(target);
    }
  }
  return targets;
}

function allIds(source: string): string[] {
  const ids: string[] = [];
  for (const match of source.matchAll(DEFINED_ID_PATTERN)) {
    const id = match.groups?.["id"] ?? "";
    if (id !== "") {
      ids.push(id);
    }
  }
  return ids;
}

function definedIds(source: string): Set<string> {
  return new Set(allIds(source));
}

function idRefs(source: string): string[] {
  const refs: string[] = [];
  for (const match of source.matchAll(ID_REF_PATTERN)) {
    const ref = match.groups?.["hash"] ?? match.groups?.["url"] ?? "";
    if (ref !== "") {
      refs.push(ref);
    }
  }
  return refs;
}

function idsMatching(source: string, pattern: RegExp): Set<string> {
  const ids = new Set<string>();
  for (const match of source.matchAll(pattern)) {
    const id = match.groups?.["id"] ?? "";
    if (id !== "") {
      ids.add(id);
    }
  }
  return ids;
}

function shellProblems(source: string): string[] {
  if (!SVG_OPEN_PATTERN.test(source)) {
    return ["not an svg"];
  }
  const problems: string[] = [];
  pushIf(problems, !source.includes(SVG_NAMESPACE), MISSING_XMLNS);
  pushIf(
    problems,
    !source.includes('width="1180"') || !source.includes('height="720"'),
    "size must be 1180x720",
  );
  pushIf(problems, !source.includes(POSTER_VIEWBOX), "missing viewBox");
  pushIf(problems, !source.includes(POSTER_ROLE), "missing role");

  const rootTag = SVG_ROOT_PATTERN.exec(source)?.[0] ?? "";
  const labelledBy = (attr(rootTag, "aria-labelledby") ?? "").split(/\s+/u).filter(Boolean);
  const describedBy = (attr(rootTag, "aria-describedby") ?? "").split(/\s+/u).filter(Boolean);
  const defined = definedIds(source);
  if (labelledBy.length === 0) {
    problems.push("missing aria-labelledby");
  }
  for (const id of [...labelledBy, ...describedBy]) {
    pushIf(problems, !defined.has(id), `unresolved aria id #${id}`);
  }

  if (labelledBy.length > 0) {
    const titleIds = idsMatching(source, TITLE_ID_PATTERN);
    const descIds = idsMatching(source, DESC_ID_PATTERN);
    const accessible = [...labelledBy, ...describedBy];
    pushIf(
      problems,
      titleIds.size === 0 || !accessible.some((id) => titleIds.has(id)),
      "title must be referenced by aria",
    );
    pushIf(
      problems,
      descIds.size === 0 || !accessible.some((id) => descIds.has(id)),
      "desc must be referenced by aria",
    );
  }
  pushIf(problems, !TITLE_PATTERN.test(source), "empty title");
  pushIf(problems, !DESC_PATTERN.test(source), "empty desc");

  const ids = allIds(source);
  pushIf(problems, ids.length !== new Set(ids).size, DUPLICATE_ID);

  const lower = source.toLowerCase();
  for (const token of FORBIDDEN_TOKENS) {
    pushIf(problems, lower.includes(token.toLowerCase()), `forbidden ${token}`);
  }
  return problems;
}

function svgSourceProblems(source: string): string[] {
  const problems = shellProblems(source);
  pushIf(problems, EVENT_ATTRIBUTE_PATTERN.test(source), EVENT_ATTRIBUTES);
  const defined = definedIds(source);
  for (const ref of idRefs(source)) {
    pushIf(problems, !defined.has(ref), `unresolved #${ref}`);
  }
  pushIf(problems, EXTERNAL_REFERENCE_PATTERN.test(source), EXTERNAL_REFERENCE);
  return problems;
}

async function svgProblems(rel: string): Promise<string[]> {
  return svgSourceProblems(await readFile(path.join(pkgDir, rel), "utf8"));
}

async function detailProblems(entry: DetailEntry): Promise<string[]> {
  const text = await readFile(path.join(pkgDir, entry.file), "utf8");
  const refs = imageTargets(text);
  const problems: string[] = [];
  if (refs.length !== entry.images.length) {
    problems.push(`detail must contain exactly ${String(entry.images.length)} images`);
    return problems;
  }
  for (const [index, image] of entry.images.entries()) {
    if (refs[index] !== image) {
      problems.push(`image ${String(index + 1)} target must be ${image}`);
    }
    const alt = [...text.matchAll(ALT_PATTERN)][index]?.groups?.["alt"] ?? "";
    if (alt.trim().length < 20) {
      problems.push(`image ${String(index + 1)} alt too short`);
    }
  }
  return problems;
}

const SAFE_SVG = `<svg xmlns="http://www.w3.org/2000/svg" width="1180" height="720" viewBox="0 0 1180 720" role="img" aria-labelledby="title" aria-describedby="desc"><title id="title">safe</title><desc id="desc">safe diagram</desc><defs><linearGradient id="paint"></linearGradient></defs><style>.a { fill: url(#paint); }</style><rect fill="url(#paint)"/><use href="#paint"/></svg>`;

describe("detail pages reference the local images", () => {
  it("each detail lists exactly its expected images with informative alt text", async () => {
    const results = await Promise.all(DETAILS.map((entry) => detailProblems(entry)));
    for (const result of results) {
      expect(result).toStrictEqual([]);
    }
  });

  it("locale meta.detail points at the pinned detail doc", async () => {
    const entries = await Promise.all(
      DETAILS.map(async (entry) => ({
        entry,
        locale: JSON.parse(await readFile(path.join(pkgDir, entry.locale), "utf8")) as {
          meta?: { detail?: string };
        },
      })),
    );
    for (const { entry, locale } of entries) {
      expect(locale.meta?.detail).toBe(entry.file);
    }
  });
});

describe("svg poster contract", () => {
  it.each(SVG_FILES)("clean poster: %s", async (file) => {
    await expect(svgProblems(file)).resolves.toStrictEqual([]);
  });

  const mutations: Mutation[] = [
    {
      name: "non-svg documents are rejected",
      change: (source: string) => source.replace("<svg ", "<div "),
      expected: "not an svg",
    },
    {
      name: "external image reference is rejected",
      change: (source: string) =>
        source.replace('href="#paint"', 'href="https://example.com/icon.svg"'),
      expected: EXTERNAL_REFERENCE,
    },
    {
      name: "unresolved internal symbol is rejected",
      change: (source: string) => source.replace('href="#paint"', 'href="#missing-symbol"'),
      expected: "unresolved #missing-symbol",
    },
    {
      name: "missing accessible name is rejected",
      change: (source: string) => source.replace(` ${ACCESSIBLE_NAME}`, ""),
      expected: "missing aria-labelledby",
    },
    {
      name: "unresolved accessible id is rejected",
      change: (source: string) =>
        source.replace(ACCESSIBLE_NAME, 'aria-labelledby="title missing-title"'),
      expected: "unresolved aria id #missing-title",
    },
    {
      name: "title left outside the accessible name is rejected",
      change: (source: string) => source.replace(ACCESSIBLE_NAME, 'aria-labelledby="desc"'),
      expected: "title must be referenced by aria",
    },
    {
      name: "description left outside the accessible description is rejected",
      change: (source: string) => source.replace(' aria-describedby="desc"', ""),
      expected: "desc must be referenced by aria",
    },
    {
      name: "empty title is rejected",
      change: (source: string) =>
        source.replace('<title id="title">safe</title>', '<title id="title"></title>'),
      expected: "empty title",
    },
    {
      name: "empty description is rejected",
      change: (source: string) => source.replace("safe diagram", ""),
      expected: "empty desc",
    },
    {
      name: "scripts are rejected",
      change: (source: string) => source.replace("</svg>", "<script>void 0;</script></svg>"),
      expected: "forbidden <script",
    },
    {
      name: "event handler attributes are rejected",
      change: (source: string) => source.replace("<rect ", '<rect onclick="void 0" '),
      expected: EVENT_ATTRIBUTES,
    },
    {
      name: "foreignObject is rejected",
      change: (source: string) => source.replace("</svg>", "<foreignObject></foreignObject></svg>"),
      expected: "forbidden <foreignObject",
    },
    {
      name: "animation elements are rejected",
      change: (source: string) => source.replace("</svg>", "<animate/></svg>"),
      expected: "forbidden animate",
    },
    {
      name: "css imports are rejected",
      change: (source: string) => source.replace("</svg>", '<style>@import "x";</style></svg>'),
      expected: "forbidden @import",
    },
    {
      name: "missing svg namespace is rejected",
      change: (source: string) => source.replace(`${SVG_NAMESPACE} `, ""),
      expected: MISSING_XMLNS,
    },
    {
      name: "wrong poster size is rejected",
      change: (source: string) => source.replace('height="720"', 'height="721"'),
      expected: "size must be 1180x720",
    },
    {
      name: "missing viewBox is rejected",
      change: (source: string) => source.replace(` ${POSTER_VIEWBOX}`, ""),
      expected: "missing viewBox",
    },
    {
      name: "missing image role is rejected",
      change: (source: string) => source.replace(` ${POSTER_ROLE}`, ""),
      expected: "missing role",
    },
    {
      name: "duplicate ids are rejected",
      change: (source: string) => source.replace("</svg>", '<g id="paint"></g></svg>'),
      expected: DUPLICATE_ID,
    },
  ];

  it("every check rejects its own mutation", () => {
    for (const mutation of mutations) {
      const mutated = mutation.change(SAFE_SVG);

      expect(mutated).not.toBe(SAFE_SVG);
      expect(svgSourceProblems(mutated)).toStrictEqual([mutation.expected]);
    }
  });

  it("poster size and accessibility shell are structural", async () => {
    const source = await readFile(path.join(pkgDir, MUTATION_TARGET), "utf8");

    expect(source).toContain(POSTER_VIEWBOX);
    expect(source).toContain(POSTER_ROLE);
    expect(source).toContain(SVG_NAMESPACE);
  });
});
