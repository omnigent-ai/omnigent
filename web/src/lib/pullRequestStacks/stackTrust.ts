// What each kind of stack may be used for. A description read exactly may be rewritten, a
// loose read only navigated, and GitHub's own stack navigated and compared but never edited,
// and merged only on GitHub.

import type { StackParse, ToleratedStackParse, VerifiedStackParse } from "./stackModel";
import { GITHUB_NATIVE_SOURCE_ID } from "./stackSource";

/** Previous, Next, the stack menu and card: every stack can be moved through. */
export function navigableStack(parse: StackParse): boolean {
  switch (parse.trust) {
    case "verified":
    case "tolerated":
    case "native":
      return true;
  }
}

/** Counting a PR's own changes from its parent's head needs the parent to be certain. */
export function trustedForComparison(parse: StackParse): boolean {
  switch (parse.trust) {
    case "verified":
    case "native":
      return true;
    case "tolerated":
      return false;
  }
}

/** Only metadata matched exactly in the description may be stripped, spliced or edited. */
export function descriptionMetadataEditable(parse: StackParse): parse is VerifiedStackParse {
  switch (parse.trust) {
    case "verified":
      return true;
    case "tolerated":
    case "native":
      return false;
  }
}

/**
 * GitHub merges its own stack together, and only on GitHub; a description's PRs merge one by one,
 * unless GitHub couldn't say whether it stacks the PR, which then merges on GitHub too. Another
 * source's stack merges here: only the built-in GitHub source's id hands off.
 */
export function mergesOnGitHub(parse: StackParse): boolean {
  switch (parse.trust) {
    case "native":
      return parse.format === GITHUB_NATIVE_SOURCE_ID;
    case "verified":
      return false;
    case "tolerated":
      return unconfirmedStack(parse);
  }
}

/** Whether `parse` is a description's stack shown while GitHub couldn't say whether it stacks the PR. */
export function unconfirmedStack(parse: StackParse): boolean {
  return parse.trust === "tolerated" && parse.tolerances.includes("unconfirmed");
}

/**
 * A description's stack while GitHub couldn't say whether it stacks the PR: navigated only, so
 * nothing compares, edits or lands by it, and the PR merges on GitHub, whatever GitHub decides.
 */
export function withoutGitHubAnswer(parse: StackParse): StackParse {
  if (parse.trust === "native" || unconfirmedStack(parse)) return parse;
  const { format, nodes, dependency, selfIndex } = parse;
  const tolerances = parse.trust === "tolerated" ? parse.tolerances : [];
  const tolerated: ToleratedStackParse = {
    format,
    nodes,
    dependency,
    selfIndex,
    trust: "tolerated",
    tolerances: [...tolerances, "unconfirmed"],
  };
  return tolerated;
}
