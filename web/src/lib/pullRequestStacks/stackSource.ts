// Where the page reads a pull request's stack from: GitHub's own stacks, built in, and any a
// build registers. A source only names a read-only host method and parses its answer; the page
// makes the call itself, for the session and pull request on screen.

import type { NativeStackAnswer } from "./nativeStack";

/** The built-in GitHub source's id, reserved: only its stacks merge on GitHub. */
export const GITHUB_NATIVE_SOURCE_ID = "github-native";

/**
 * The host methods a stack source may name. Each is read-only (`NO_SIDE_EFFECTS` in
 * workspace.proto) and takes only the pull request's URL.
 */
export const STACK_SOURCE_METHODS = Object.freeze(["getPullRequestNativeStack"] as const);

export type StackSourceMethod = (typeof STACK_SOURCE_METHODS)[number];

/** A source's answer for a pull request: its stack, and the account it was read as. */
export interface StackSourceAnswer {
  viewer: string;
  answer: NativeStackAnswer;
}

/** A source of pull request stacks, as data: the page reads it, the source only parses. */
export interface PullRequestStackSource {
  /** Unique among sources; never {@link GITHUB_NATIVE_SOURCE_ID}. */
  id: string;
  /** The read-only host method whose answer the source parses. */
  hostMethod: StackSourceMethod;
  /** The host's answer as a stack, or undefined where it can't say. The answer is untrusted. */
  fromWire: (wire: unknown) => StackSourceAnswer | undefined;
}

/** Whether `method` is one a stack source may name. */
export function isStackSourceMethod(method: unknown): method is StackSourceMethod {
  return (STACK_SOURCE_METHODS as readonly unknown[]).includes(method);
}

/** Why a registered source is refused, or null where it is accepted. */
export function stackSourceRefusal(source: PullRequestStackSource): string | null {
  if (typeof source.id !== "string" || !source.id) return "it has no id";
  if (source.id === GITHUB_NATIVE_SOURCE_ID) return `the id ${GITHUB_NATIVE_SOURCE_ID} is reserved`;
  if (!isStackSourceMethod(source.hostMethod)) {
    return `${String(source.hostMethod)} isn't a read-only stack method`;
  }
  if (typeof source.fromWire !== "function") return "it has no answer parser";
  return null;
}

/**
 * `current` with `added` merged in. A refused source, or one whose id another in `added`
 * already has, is left out and reported; registering a source's id again replaces it, as a hot
 * reload does.
 */
export function mergeStackSources(
  current: readonly PullRequestStackSource[],
  added: readonly PullRequestStackSource[] | undefined,
  report: (message: string) => void = (message) => console.error(message),
): readonly PullRequestStackSource[] {
  const merged = [...current];
  const seen = new Set<string>();
  for (const source of added ?? []) {
    const refusal =
      !source || typeof source !== "object"
        ? "it isn't a source"
        : seen.has(source.id)
          ? "another source has its id"
          : stackSourceRefusal(source);
    if (refusal) {
      const id = source && typeof source === "object" ? String(source.id) : String(source);
      report(`Pull request stack source ${id} isn't registered: ${refusal}.`);
      continue;
    }
    seen.add(source.id);
    const at = merged.findIndex((existing) => existing.id === source.id);
    if (at === -1) merged.push(source);
    else merged[at] = source;
  }
  return merged;
}
