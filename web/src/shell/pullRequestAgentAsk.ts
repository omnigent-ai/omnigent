// The ready-made message an "Ask agent" action on a PR hands the session's composer: one
// line per problem the pull request has, then one instruction line the sender can trim.

/** One CI job the PR ran, as the checks list shows it. */
interface CheckRun {
  name: string;
  url: string | null;
  bucket: string;
}

export interface PullRequestAgentAsk {
  /** The pull request's web URL. */
  url: string;
  /** The PR's CI checks; only their failing side is used. */
  checks?: { failing: number; runs: readonly CheckRun[] };
  /** The provider's merge state, when reported; "DIRTY" is a conflict. */
  mergeStateStatus?: string | null;
  /** The PR's base branch, when known. */
  baseRef?: string | null;
  /** Unresolved review conversations, when their count is known; else whether
   * review feedback asks for changes. */
  unresolvedConversations?: number;
  changesRequested?: boolean;
}

/** At most this many failing jobs are named; the rest read "and N more". */
const MAX_LISTED_CHECKS = 10;

/** A provider-supplied name is outside data: bounded to one readable line. */
const MAX_NAME_LENGTH = 80;

/** `name` as one line that reads as a name: control characters and newlines
 *  out, code-span breaks out, length bounded, longer names marked. */
function readableName(name: string): string {
  const unspanned = name.replace(/`/g, "'").replace(/\p{Control}/gu, " ");
  const oneLine = unspanned.replace(/\s+/g, " ").trim();
  if (!oneLine) return "";
  const bounded = oneLine.slice(0, MAX_NAME_LENGTH);
  return bounded.length < oneLine.length ? `${bounded}…` : bounded;
}

/** The failing jobs worth naming, deduplicated, with only https run links kept. */
function namedFailingChecks(runs: readonly CheckRun[] | undefined) {
  const named: { name: string; url: string | null }[] = [];
  const seen = new Set<string>();
  for (const run of runs ?? []) {
    if (run.bucket !== "failing") continue;
    const name = readableName(run.name);
    if (!name) continue;
    const url = /^https:\/\//.test(run.url ?? "") ? run.url! : null;
    const key = `${name}\n${url ?? ""}`;
    if (seen.has(key)) continue;
    seen.add(key);
    named.push({ name, url });
  }
  return named;
}

/**
 * The message for `ask`'s problems: the PR's URL, one line per problem, and
 * one instruction line. Null when nothing asks for the agent.
 */
export function pullRequestAgentAskMessage(ask: PullRequestAgentAsk): string | null {
  const lines: string[] = [];
  const failing = ask.checks && ask.checks.failing > 0 ? namedFailingChecks(ask.checks.runs) : [];
  const named = failing
    .slice(0, MAX_LISTED_CHECKS)
    .map(({ name, url }) => (url ? `[\`${name}\`](${url})` : `\`${name}\``));
  if (named.length > 0 || (ask.checks && ask.checks.failing > 0)) {
    const more = (ask.checks?.failing ?? 0) - named.length;
    const listed =
      named.length > 0 ? named.join(", ") + (more > 0 ? `, and ${more} more` : "") : "";
    lines.push(`- The CI checks are failing${listed ? `: ${listed}` : ""}.`);
  }
  if (ask.mergeStateStatus === "DIRTY") {
    const base = readableName(ask.baseRef ?? "");
    lines.push(
      `- The branch conflicts with ${base ? `\`${base}\`` : "the base branch"}; resolve the conflict.`,
    );
  }
  const unresolved = ask.unresolvedConversations ?? 0;
  if (unresolved > 0) {
    const conversations = unresolved === 1 ? "conversation" : "conversations";
    lines.push(`- The PR has ${unresolved} unresolved ${conversations} to answer.`);
  } else if (ask.changesRequested) {
    lines.push("- A reviewer asked for changes; there is review feedback to answer on the PR.");
  }
  if (lines.length === 0) return null;
  lines.push(
    "Fix the cause rather than skipping or weakening tests, push to the PR's own branch, and say what changed.",
  );
  return `Please fix this pull request: ${ask.url}\n${lines.join("\n")}`;
}
