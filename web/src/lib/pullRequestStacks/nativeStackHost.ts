// GitHub's own record of a PR's stack, read through the session's host, and the members it
// names. Where the host can't say, the page keeps to the PR's description.

import { readPullRequestRpc } from "@/lib/pullRequestRpc";

import { pullRequestIntegrations } from "@/lib/pullRequestIntegrations";

import { readNativeStack } from "./nativeStack";
import { memberFromWire, nativeStackFromWire } from "./nativeStackWire";
import type { StackPullRequestRef, StackSelf } from "./stackModel";
import type { StackMembersAnswer } from "./stackMembers";
import {
  GITHUB_NATIVE_SOURCE_ID,
  isStackSourceMethod,
  type PullRequestStackSource,
  type StackSourceAnswer,
  type StackSourceMethod,
} from "./stackSource";

/** The page's cache of native stacks, which Refresh and the stack diff's Reload read again. */
export const NATIVE_STACK_QUERY = "pull-request-native-stack";

/** A source's stack for a PR, the account it was read as, and the source the page read. */
export interface NativeStackReadAnswer extends StackSourceAnswer {
  /** When the read was sent, epoch ms; absent for an answer from elsewhere. */
  readAt?: number;
  /** The source the page read it from; GitHub's where absent, as for the list's own read. */
  sourceId?: string;
}

/**
 * The stack's members as the page's statuses and comparison read them, as the account the
 * stack was read as. Only the entries the stack model kept count: a member it rejected, such
 * as one in another repository or listed twice, never stands in for one it kept.
 */
export function nativeStackMembers(
  { viewer, answer, readAt }: NativeStackReadAnswer,
  self: StackSelf,
): StackMembersAnswer {
  const read = readNativeStack(answer, self);
  const entries = read.kind === "stacked" || read.kind === "stacked-partial" ? read.entries : [];
  const members = entries.flatMap(({ member }) => (member.details ? [member.details] : []));
  return { viewer, members, missing: [], unread: [], ...(readAt === undefined ? {} : { readAt }) };
}

/**
 * The host method that reads GitHub's own stack for a PR. A host that doesn't serve it, such as
 * an older one, leaves the page to the description's stack.
 */
export const NATIVE_STACK_HOST_METHOD = "GetPullRequestNativeStack";

/** The host's answer as the stack model reads it, or undefined when it can't say. */
export function nativeStackAnswerFromWire(wire: unknown): StackSourceAnswer | undefined {
  if (!wire || typeof wire !== "object" || Array.isArray(wire)) return undefined;
  const { supported, viewer, native_stack: nativeStack } = wire as Record<string, unknown>;
  if (supported !== true || typeof viewer !== "string" || !viewer) return undefined;
  const answer = nativeStackFromWire(nativeStack, memberFromWire);
  return answer && { viewer, answer };
}

/** GitHub's own stacks, read through the session's host: the built-in source, always first. */
export const GITHUB_NATIVE_STACK_SOURCE: PullRequestStackSource = Object.freeze({
  id: GITHUB_NATIVE_SOURCE_ID,
  hostMethod: "getPullRequestNativeStack",
  fromWire: nativeStackAnswerFromWire,
});

/** Every stack source, in the order they're read: GitHub's, then those the build registers. */
export function stackSources(): readonly PullRequestStackSource[] {
  return [GITHUB_NATIVE_STACK_SOURCE, ...pullRequestIntegrations().stackSources];
}

/** How the page calls a source's host method for a session's PR, in the host's wire shape. */
export type StackSourceRead = (
  sessionId: string,
  method: StackSourceMethod,
  prUrl: string,
  signal?: AbortSignal,
) => Promise<unknown>;

// The request carries only the PR's URL, whichever source's method it calls.
const workspaceRead: StackSourceRead = (sessionId, method, prUrl, signal) =>
  readPullRequestRpc<unknown>(sessionId, method, (client) => client[method]({ prUrl }), signal);
let sourceRead: StackSourceRead = workspaceRead;

/** Stand in for the host's answers in a test; null restores the workspace read. */
export function setStackSourceReadForTests(read: StackSourceRead | null): void {
  sourceRead = read ?? workspaceRead;
}

/** Stand in for the host's answer to GitHub's stack read in a test; null restores it. */
export function setNativeStackHostReadForTests(
  read: ((sessionId: string, prUrl: string, signal?: AbortSignal) => Promise<unknown>) | null,
): void {
  setStackSourceReadForTests(
    read && ((sessionId, _method, prUrl, signal) => read(sessionId, prUrl, signal)),
  );
}

/** A host call for a method's answer, and when it was sent. */
interface StackSourceCall {
  sentAt: number;
  wire: Promise<unknown>;
}

/**
 * `source`'s stack for `prUrl` as `sessionId`'s host reads it, or undefined when it can't say.
 * The method is checked again here, so a source that names any other is never called.
 * `callFor` makes the host call for a method; one read passes it to share each call.
 */
export async function readStackSource(
  source: PullRequestStackSource,
  sessionId: string,
  prUrl: string,
  signal?: AbortSignal,
  callFor: (method: StackSourceMethod) => StackSourceCall = (method) => ({
    sentAt: Date.now(),
    wire: sourceRead(sessionId, method, prUrl, signal),
  }),
): Promise<NativeStackReadAnswer | undefined> {
  const method: unknown = source.hostMethod;
  if (!isStackSourceMethod(method)) {
    throw new Error(`Pull request stack source ${source.id} names a method it may not call`);
  }
  // An answer is as old as the call that brought it, whichever source reads it.
  const { sentAt, wire } = callFor(method);
  const read = source.fromWire(await wire);
  return read && { viewer: read.viewer, answer: read.answer, readAt: sentAt, sourceId: source.id };
}

/**
 * The stack `self` is in, read from `sources` in order through `sessionId`'s host, stopping at
 * the first that says it's stacked; else the first answer a source gave, or undefined. Each method is
 * called once, whichever sources share it. A failure before any source answers fails the read,
 * so no later source decides for a PR the first couldn't answer for; after one, it keeps that.
 */
export async function readPullRequestStack(
  sources: readonly PullRequestStackSource[],
  sessionId: string,
  self: StackPullRequestRef,
  signal?: AbortSignal,
): Promise<NativeStackReadAnswer | undefined> {
  const calls = new Map<StackSourceMethod, StackSourceCall>();
  const callFor = (method: StackSourceMethod) => {
    let call = calls.get(method);
    if (!call) {
      call = { sentAt: Date.now(), wire: sourceRead(sessionId, method, self.url, signal) };
      calls.set(method, call);
    }
    return call;
  };
  let answered = false;
  let first: NativeStackReadAnswer | undefined;
  for (const source of sources) {
    let read: NativeStackReadAnswer | undefined;
    try {
      // oxlint-disable-next-line no-await-in-loop -- A later source is read only if no earlier one stacks the PR.
      read = await readStackSource(source, sessionId, self.url, signal, callFor);
    } catch (error) {
      if (!answered) throw error;
      return first;
    }
    const kind = read ? readNativeStack(read.answer, self).kind : null;
    if (kind === "stacked" || kind === "stacked-partial") return read;
    first ??= read;
    answered = true;
  }
  return first;
}
