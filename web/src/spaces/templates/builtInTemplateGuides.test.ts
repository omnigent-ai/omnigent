// Each built-in template's guide and action descriptions must agree with the template's own
// schema, constraints and limits. These checks read the guide text, so a contradiction in the
// wording fails here instead of reaching a session.
import { describe, expect, it } from "vitest";

import type { CreateSpaceRevisionRequest } from "../api/spaceApi";
import { SPACE_TEMPLATES } from "./spaceTemplates";
import { BUG_RECORD_BUDGET_BYTES } from "./bugBurndownTemplate";
import { SPACE_RECORD_BUDGET_BYTES, SPACE_SERVICE_LIMITS } from "./templateKit";
import { readServiceLimits, schemaViolations } from "./templateTestKit";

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

/** Numbers a revision declares as limits: constraint caps and schema bounds. */
function limitsOf(revision: Revision): Set<number> {
  const limits = new Set<number>();
  const visit = (node: unknown): void => {
    if (Array.isArray(node)) return node.forEach(visit);
    if (!node || typeof node !== "object") return;
    for (const [key, value] of Object.entries(node as Schema)) {
      if (
        typeof value === "number" &&
        ["max", "maxItems", "maxLength", "maximum", "minimum", "minItems"].includes(key)
      ) {
        limits.add(value);
      }
      visit(value);
    }
  };
  visit(revision.constraints);
  schemasOf(revision).forEach(visit);
  return limits;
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
  for (const match of text.matchAll(/\{([^{}`]*)\}/g)) {
    const segments = match[1].split(",");
    if (!segments.every((segment) => /^\s*[a-z][a-z0-9_]*\s*(:.*)?$/.test(segment))) continue;
    for (const segment of segments) names.push(segment.split(":")[0].trim());
  }
  return names;
}

/** Complete JSON object literals in the text. */
function jsonExamples(text: string): unknown[] {
  const examples: unknown[] = [];
  for (const start of [...text.matchAll(/\{\s*"/g)].map((match) => match.index ?? 0)) {
    let depth = 0;
    for (let index = start; index < text.length; index += 1) {
      if (text[index] === "{") depth += 1;
      if (text[index] === "}") depth -= 1;
      if (depth === 0) {
        try {
          examples.push(JSON.parse(text.slice(start, index + 1)));
        } catch {
          // Not JSON after all; prose braces such as {id} are not examples.
        }
        break;
      }
    }
  }
  return examples;
}

/** Byte and count limits a sentence states, as `N` followed by a limit word within a few words. */
function statedLimits(text: string): { value: number; phrase: string }[] {
  const pattern =
    /(?<!to\s)(\d[\d,]*)(?!\s+to\b)\s+(?:[\w-]+\s+){0,3}?(bytes|passes|runs|points|issues|tasks|suggestions|changes|records|entries|open|total|new|investigating|feedback)\b/gi;
  return [...text.matchAll(pattern)].map((match) => ({
    value: Number(match[1].replaceAll(",", "")),
    phrase: match[0],
  }));
}

/** Wording that lets a pull request open without the person's approval. */
const PULL_REQUEST_WITHOUT_APPROVAL =
  /(pull request|\bPRs?\b)[^.]*\bwithout\b[^.]*\bapproval|\bwithout\b[^.]*\bapproval[^.]*(pull request|\bPRs?\b)|(opening|open)\s+(PRs?|pull requests?)\b[^.]*\b(allowed|permitted)\b/i;

/**
 * Byte budgets a guide states for the session's own records, beyond the server's limits. The
 * bug burndown page enforces its record budget; the other two budgets are guide-only.
 */
const BUDGETS_BY_TEMPLATE: Record<string, number[]> = {
  "bug-burndown": [BUG_RECORD_BUDGET_BYTES, 5 * 1024],
  "kpi-keeper": [SPACE_RECORD_BUDGET_BYTES],
  "hill-climber": [SPACE_RECORD_BUDGET_BYTES],
};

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
      ].filter((name) => !terms.has(name) && !name.startsWith("sys_") && name !== "if_version");
      expect([...new Set(unknown)].sort()).toEqual([]);
    });

    it("gives JSON examples that validate against a collection schema", () => {
      const examples = jsonExamples(revision.guide);
      for (const example of examples) {
        const problems = Object.values(revision.collections).map((schema) =>
          schemaViolations(schema as Schema, example),
        );
        expect(
          problems.some((found) => found.length === 0),
          JSON.stringify(example),
        ).toBe(true);
      }
    });

    it("states only limits the revision or the server enforces", () => {
      const allowed = new Set<number>([
        ...limitsOf(revision),
        SPACE_SERVICE_LIMITS.documentBytes,
        SPACE_SERVICE_LIMITS.guardBytes,
        ...(BUDGETS_BY_TEMPLATE[id] ?? []),
      ]);
      const stated = instructionTexts(revision).flatMap(statedLimits);
      const unsupported = stated.filter((limit) => !allowed.has(limit.value));
      expect(unsupported.map((limit) => limit.phrase)).toEqual([]);
    });

    it("never lets a pull request open without the person's approval", () => {
      const offending = instructionTexts(revision).filter((sentence) =>
        PULL_REQUEST_WITHOUT_APPROVAL.test(sentence),
      );
      expect(offending).toEqual([]);
    });
  });

  it("matches the service limits the guides quote", () => {
    expect(SPACE_SERVICE_LIMITS).toEqual(readServiceLimits());
  });
});
