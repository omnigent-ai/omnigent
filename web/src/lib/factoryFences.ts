// Fenced blocks a Factory role writes in its chat replies, which the chat draws as cards.
// The server writes them too (`mandate_proposal_fence` in omnigent/factory/beta/mandates.py);
// the setup-project skill writes the team and question blocks. Both sides' tests pin the format.
import { LEAD_IDENTITY_ID } from "@/lib/factoryApi";

/** The info string of a block that shows one mandate proposal as its card. */
export const MANDATE_PROPOSAL_FENCE = "factory-mandate-proposal";
export const WORK_RULES_PROPOSAL_FENCE = "factory-work-rules-proposal";

export interface WorkRulesProposalFence {
  kind: "work-rules-proposal";
  proposalId: string;
}

/** A block asking for a mandate proposal's card; the card loads the proposal by id. */
export interface MandateProposalFence {
  kind: "mandate-proposal";
  proposalId: string;
}

/** The info string of a block that shows a project's team as its card. */
export const TEAM_FENCE = "factory-team";
export const TEAM_FENCE_TITLE_MAX_CHARS = 80;
export const TEAM_FENCE_SUMMARY_MAX_CHARS = 120;
export const TEAM_FENCE_MAX_ROLES = 20;

/** A block listing roles by id, each with a line on what it does; names come from the team. */
export interface TeamFence {
  kind: "team";
  title?: string;
  roles: { id: string; summary: string }[];
}

/** The info string of a block that ends a reply waiting on the owner's answer. */
export const QUESTION_FENCE = "factory-question";
export const QUESTION_FENCE_QUESTION_MAX_CHARS = 300;
export const QUESTION_FENCE_SUGGESTION_MAX_CHARS = 600;

/** One question to the owner, with the answer the role would pick. */
export interface QuestionFence {
  kind: "question";
  question: string;
  suggestion?: string;
}

/** Every card a fenced block can ask for. */
export type FactoryFence =
  MandateProposalFence | WorkRulesProposalFence | TeamFence | QuestionFence;

// Proposal and role ids are 32 lowercase hex digits, as the server mints them.
const PROPOSAL_ID = /^[0-9a-f]{32}$/;
const ROLE_ID = PROPOSAL_ID;

/**
 * The card a fenced block asks for, or `null` for any other block, which stays code.
 *
 * @param language - The block's info string, lowercased.
 * @param body - The block's text: a JSON object for the mandate and team blocks, such as
 *   `{"id": "<proposal id>"}`, and plain text for the question block. Unknown keys are
 *   ignored, so a newer writer can add one without older clients dropping the card.
 */
export function parseFactoryFence(language: string, body: string): FactoryFence | null {
  if (language === QUESTION_FENCE) return questionFence(body);
  if (
    language !== MANDATE_PROPOSAL_FENCE &&
    language !== WORK_RULES_PROPOSAL_FENCE &&
    language !== TEAM_FENCE
  )
    return null;
  const value = jsonObject(body);
  if (value === null) return null;
  if (language === TEAM_FENCE) return teamFence(value);
  const { id } = value;
  if (typeof id !== "string" || !PROPOSAL_ID.test(id)) return null;
  return {
    kind: language === WORK_RULES_PROPOSAL_FENCE ? "work-rules-proposal" : "mandate-proposal",
    proposalId: id,
  };
}

function jsonObject(body: string): Record<string, unknown> | null {
  let value: unknown;
  try {
    value = JSON.parse(body);
  } catch {
    return null;
  }
  return isObject(value) ? value : null;
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * *value* as one trimmed plain line of 1 to *max* characters, counted as code points: no
 * control characters, and no Unicode line or paragraph separators.
 */
function line(value: unknown, max: number): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  const length = [...text].length;
  return length > 0 && length <= max && !/[\p{Cc}\p{Zl}\p{Zp}]/u.test(text) ? text : null;
}

/**
 * `{"title"?: "...", "roles": [{"id": "<identity id>", "summary": "<one line>"}]}`: the
 * Lead's `orchestrator` or a 32-hex role id, each once, with 1 to 20 roles. Unknown keys
 * are ignored.
 */
function teamFence(value: Record<string, unknown>): TeamFence | null {
  const { roles } = value;
  if (!Array.isArray(roles) || roles.length === 0 || roles.length > TEAM_FENCE_MAX_ROLES)
    return null;
  const parsed: TeamFence["roles"] = [];
  const seen = new Set<string>();
  for (const role of roles) {
    if (!isObject(role) || typeof role.id !== "string") return null;
    const { id } = role;
    if ((id !== LEAD_IDENTITY_ID && !ROLE_ID.test(id)) || seen.has(id)) return null;
    const summary = line(role.summary, TEAM_FENCE_SUMMARY_MAX_CHARS);
    if (summary === null) return null;
    seen.add(id);
    parsed.push({ id, summary });
  }
  // A null title, as a model may write for one it left out, is no title.
  if (value.title === undefined || value.title === null) return { kind: "team", roles: parsed };
  const title = line(value.title, TEAM_FENCE_TITLE_MAX_CHARS);
  return title === null ? null : { kind: "team", title, roles: parsed };
}

// A plain-text field line, `Key: value`; keys are matched case-insensitively.
const FIELD_LINE = /^([A-Za-z][A-Za-z _-]*):(.*)$/;

/**
 * `Question: <one line>` and an optional `Suggested answer: <one line>`, one field a line,
 * so a client that doesn't know the block still shows it readably. Blank lines and unknown
 * keys that start with a capital are ignored; any other line, or a known key twice, keeps
 * the block as code, so a question wrapped onto `example: billing?` isn't cut short.
 */
function questionFence(body: string): QuestionFence | null {
  const fields = new Map<string, string>();
  for (const text of body.split("\n")) {
    if (text.trim() === "") continue;
    const [, key, value] = FIELD_LINE.exec(text.trim()) ?? [];
    if (key === undefined || value === undefined) return null;
    const name = key.trim().toLowerCase();
    if (name !== "question" && name !== "suggested answer") {
      if (!/^[A-Z]/.test(key)) return null;
      continue;
    }
    if (fields.has(name)) return null;
    fields.set(name, value);
  }
  const question = line(fields.get("question"), QUESTION_FENCE_QUESTION_MAX_CHARS);
  if (question === null) return null;
  if (!fields.has("suggested answer")) return { kind: "question", question };
  const suggestion = line(fields.get("suggested answer"), QUESTION_FENCE_SUGGESTION_MAX_CHARS);
  return suggestion === null ? null : { kind: "question", question, suggestion };
}
