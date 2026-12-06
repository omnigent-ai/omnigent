// Each built-in template's guide and action descriptions must agree with the template's own
// schema, constraints and limits. These checks read the guide text, so a contradiction in the
// wording fails here instead of reaching a session.
import { describe, expect, it } from "vitest";

import type { CreateSpaceRevisionRequest } from "../api/spaceApi";
import { BUG_RECORD_BUDGET_BYTES } from "./bugBurndownTemplate";
import { SPACE_TEMPLATES } from "./spaceTemplates";
import { SPACE_RECORD_BUDGET_BYTES, SPACE_SERVICE_LIMITS } from "./templateKit";
import { readServiceLimits } from "./templateTestKit";

type Revision = CreateSpaceRevisionRequest & { guide: string };
type Schema = Record<string, unknown>;

const templatesWithRevisions = SPACE_TEMPLATES.flatMap((template) =>
  template.revision ? [{ id: template.id, revision: template.revision as Revision }] : [],
);

/** Every schema the revision's records and action requests are checked against. */
function schemasOf(revision: Revision): Schema[] {
  return [
    ...Object.values(revision.collections),
    ...(revision.actions ?? []).map((action) => action.params as Schema),
  ];
}

/**
 * Words a guide may name that are not record fields: session-tool and SDK parameters and
 * options, values the session passes to a tool, and page-script or record-ID words.
 */
const NON_SCHEMA_TERMS: readonly string[] = [
  // sys_timer_set and its result
  "durable",
  "repeat",
  "seconds",
  "timer_id",
  // SDK options and session-tool arguments
  "if_version",
  "base_revision_id",
  "cursor",
  "html",
  "version",
  "last_activity_at",
  "mine",
  "prod",
  // the record ID a template's single record uses, and page-script words
  "current",
  "kit",
  "model",
  "get",
  "create",
  "replace",
  "start",
  "end",
  "render",
  "new",
  "done",
  "entry",
];

/**
 * Property names, enum values, collection names, action names and constraint names: the terms a
 * guide may name.
 */
function termsOf(revision: Revision): Set<string> {
  const terms = new Set<string>([
    ...Object.keys(revision.collections),
    ...(revision.actions ?? []).map((action) => action.name),
    ...(revision.constraints ?? []).map((constraint) => constraint.name),
    ...NON_SCHEMA_TERMS,
  ]);
  const visit = (schema: unknown): void => {
    if (!schema || typeof schema !== "object" || Array.isArray(schema)) return;
    const node = schema as Record<string, unknown>;
    if (Array.isArray(node.enum)) {
      node.enum.forEach((option) => typeof option === "string" && terms.add(option));
    }
    for (const [name, child] of Object.entries((node.properties ?? {}) as Schema)) {
      terms.add(name);
      visit(child);
    }
    if (node.items) visit(node.items);
  };
  schemasOf(revision).forEach(visit);
  return terms;
}

/** Text the guide and the action descriptions say to a session, one sentence or line at a time. */
function instructionTexts(revision: Revision): string[] {
  return [revision.guide, ...(revision.actions ?? []).map((action) => action.description)].flatMap(
    (text) => text.split(/\n|(?<=[.!?])\s+(?=[A-Z`*(])/),
  );
}

/** Every `snake_case` word in backticks. */
function backtickedNames(text: string): string[] {
  return [...text.matchAll(/`([a-z][a-z0-9_]*)`/g)].map((match) => match[1]);
}

/** Field lists written as `{a, b, c}` or `{a: x, b: y}`: the names before each colon or comma. */
function braceFieldNames(text: string): string[] {
  const names: string[] = [];
  let work = text;
  let replaced = true;
  // Innermost blocks first: each pass reads the blocks no other block sits inside, then swaps
  // them for a placeholder so the blocks around them are read on the next pass.
  while (replaced) {
    replaced = false;
    work = work.replace(/\{([^{}`]*)\}/g, (_whole, body: string) => {
      replaced = true;
      const segments = body.split(",");
      if (segments.every((segment) => /^\s*[a-z][a-z0-9_]*\s*(:.*)?$/.test(segment))) {
        for (const segment of segments) names.push(segment.split(":")[0].trim());
      }
      return "<block>";
    });
  }
  return names;
}

/**
 * Whether a sentence lets a pull request open without the person's approval: it names a pull
 * request and either says "without approval" or says it is allowed, unless allowed only after
 * approval.
 */
function letsPullRequestOpenWithoutApproval(sentence: string): boolean {
  if (!/pull request|\bPRs?\b/i.test(sentence)) return false;
  if (/\bwithout\b[^.]*\bapprov/i.test(sentence)) return true;
  const allowed = /\b(allowed|permitted)\b/i.test(sentence);
  const onlyAfterApproval = /\b(after|once|only (after|with)|with)\b[^.;]*\bapprov/i.test(sentence);
  return allowed && !onlyAfterApproval;
}

/**
 * Each cap a guide states, with the constraint it must match. A cap that moves in the constraint
 * and not in the guide (or the reverse) fails here.
 */
const STATED_CAPS: Record<string, { constraint: string; pattern: RegExp }[]> = {
  "bug-burndown": [
    { constraint: "open_issues", pattern: /open cap is (\d+)/ },
    { constraint: "retained_issues", pattern: /at most (\d+) issues total/ },
    { constraint: "retained_tasks", pattern: /(\d+) tasks total/ },
    { constraint: "retained_suggestions", pattern: /(\d+) suggestions total/ },
    { constraint: "open_suggestions", pattern: /\(at most (\d+) open\)/ },
  ],
  "kpi-keeper": [
    { constraint: "new_changes", pattern: /capped at (\d+) `new`/ },
    { constraint: "active_investigations", pattern: /and (\d+) `investigating` records/ },
    { constraint: "retained_changes", pattern: /`investigating` records and (\d+) total/ },
    { constraint: "retained_tasks", pattern: /`tasks` is capped at (\d+) records/ },
    { constraint: "open_suggestions", pattern: /At most (\d+) open and/ },
    { constraint: "retained_suggestions", pattern: /open and (\d+) total; delete/ },
  ],
  "hill-climber": [
    { constraint: "some_suggestions", pattern: /At most (\d+) open and/ },
    { constraint: "retained_suggestions", pattern: /open and (\d+) total; before/ },
  ],
};

/** Each byte figure a guide states, with the value it must equal. */
const STATED_BYTES: Record<string, { pattern: RegExp; expected: number }[]> = {
  "bug-burndown": [
    { pattern: /within (\d[\d,]*) compact UTF-8/, expected: BUG_RECORD_BUDGET_BYTES },
  ],
  "kpi-keeper": [
    { pattern: /value exceeds (\d+) bytes/, expected: SPACE_SERVICE_LIMITS.documentBytes },
    { pattern: /(\d[\d,]*)-byte rule guard/, expected: SPACE_SERVICE_LIMITS.guardBytes },
    { pattern: /within (\d[\d,]*) bytes/, expected: SPACE_RECORD_BUDGET_BYTES },
  ],
  "hill-climber": [
    { pattern: /value exceeds (\d+) bytes/, expected: SPACE_SERVICE_LIMITS.documentBytes },
    { pattern: /(\d[\d,]*)-byte rule guard/, expected: SPACE_SERVICE_LIMITS.guardBytes },
    { pattern: /within (\d[\d,]*) bytes/, expected: SPACE_RECORD_BUDGET_BYTES },
  ],
};

function statedNumber(guide: string, pattern: RegExp): number {
  const match = guide.match(pattern);
  if (!match) throw new Error(`The guide does not state ${pattern}`);
  return Number(match[1].replaceAll(",", ""));
}

describe("built-in template guides", () => {
  it("cover every built-in template with a revision", () => {
    expect(templatesWithRevisions.map((entry) => entry.id).sort()).toEqual(
      ["bug-burndown", "data-story", "hill-climber", "kpi-keeper", "where-was-i"].sort(),
    );
  });

  describe.each(templatesWithRevisions)("$id", ({ id, revision }) => {
    it("names only fields, values, collections and actions the schema has", () => {
      const terms = termsOf(revision);
      const unknown = [
        ...backtickedNames(revision.guide),
        ...braceFieldNames(revision.guide),
      ].filter((name) => !terms.has(name) && !name.startsWith("sys_"));
      expect([...new Set(unknown)].sort()).toEqual([]);
    });

    if (STATED_CAPS[id]) {
      it("states each cap the guide names as the constraint enforces it", () => {
        for (const { constraint, pattern } of STATED_CAPS[id]) {
          const rule = revision.constraints?.find((item) => item.name === constraint);
          expect(rule, constraint).toBeDefined();
          expect(statedNumber(revision.guide, pattern), constraint).toBe(
            (rule as { max: number }).max,
          );
        }
      });
    }

    if (STATED_BYTES[id]) {
      it("states each byte figure as the server or the template enforces it", () => {
        for (const { pattern, expected } of STATED_BYTES[id]) {
          expect(statedNumber(revision.guide, pattern), String(pattern)).toBe(expected);
        }
      });
    }

    it("never lets a pull request open without the person's approval", () => {
      const offending = instructionTexts(revision).filter(letsPullRequestOpenWithoutApproval);
      expect(offending).toEqual([]);
    });
  });

  it("matches the service limits the guides quote", () => {
    expect(SPACE_SERVICE_LIMITS).toEqual(readServiceLimits());
  });

  it("reads field names inside nested field lists as well as outer ones", () => {
    expect(braceFieldNames("{id, sources: [{name, kind}], effort: quick|medium}")).toEqual(
      expect.arrayContaining(["id", "sources", "name", "kind", "effort"]),
    );
    expect(braceFieldNames("{sources: [{nam}]}")).toContain("nam");
  });

  it("flags only sentences that let a pull request open without approval", () => {
    for (const sentence of [
      "A fix may be pushed and a PR opened without another approval.",
      "Pushing and opening PRs are allowed.",
      "A fix pull request is allowed; merging needs its own answer.",
    ]) {
      expect(letsPullRequestOpenWithoutApproval(sentence), sentence).toBe(true);
    }
    for (const sentence of [
      "Opening a fix pull request needs the person's explicit approval first.",
      "A pull request is allowed once the person approves it.",
      "Pushing a fix branch is allowed.",
    ]) {
      expect(letsPullRequestOpenWithoutApproval(sentence), sentence).toBe(false);
    }
  });
});
