// Portal slots that place the chat, its Chat/Terminal switch and its task preview inside panes;
// absent slots leave them in the column and the header.

import { useCallback, useRef, useSyncExternalStore } from "react";

type SlotKind = "body" | "viewToggle" | "tasks";

const hosts = new Map<string, HTMLElement>();
const listeners = new Set<() => void>();

const slotKey = (kind: SlotKind, conversationId: string) => `${kind}:${conversationId}`;

function setHost(kind: SlotKind, conversationId: string, element: HTMLElement | null): void {
  const key = slotKey(kind, conversationId);
  if (element) {
    if (hosts.get(key) === element) return;
    hosts.set(key, element);
  } else {
    if (!hosts.has(key)) return;
    hosts.delete(key);
  }
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function useHost(kind: SlotKind, conversationId: string | null | undefined): HTMLElement | null {
  return useSyncExternalStore(subscribe, () =>
    conversationId ? (hosts.get(slotKey(kind, conversationId)) ?? null) : null,
  );
}

/** Register `element` as the slot over the agent's terminal where the web chat renders. */
export const setChatPaneBodyHost = (conversationId: string, element: HTMLElement | null) =>
  setHost("body", conversationId, element);

/** Where `conversationId`'s web chat renders as a pane of its split, or null for the column. */
export const useChatPaneBodyHost = (conversationId: string | null | undefined) =>
  useHost("body", conversationId);

// The switch's spot, and the task preview's beside it, can be claimed by two strips at once, as
// the view changes: the chat's own strip mounting while the Terminal view's lets go. Each releases
// only its own claim, and the latest claim still held is the host. A fallback claim, such as the
// floating chat card's own row, holds the spot only while no other claim does.
type ClaimedSlot = "viewToggle" | "tasks";

interface SlotClaim {
  element: HTMLElement;
  fallback: boolean;
}

const slotClaims = new Map<string, SlotClaim[]>();

function updateClaimedHost(kind: ClaimedSlot, conversationId: string): void {
  const claims = slotClaims.get(slotKey(kind, conversationId)) ?? [];
  const host = claims.findLast((claim) => !claim.fallback) ?? claims.at(-1);
  setHost(kind, conversationId, host?.element ?? null);
}

function claimSlot(
  kind: ClaimedSlot,
  conversationId: string,
  element: HTMLElement,
  fallback: boolean,
): void {
  const key = slotKey(kind, conversationId);
  const claims = (slotClaims.get(key) ?? []).filter((held) => held.element !== element);
  slotClaims.set(key, [...claims, { element, fallback }]);
  updateClaimedHost(kind, conversationId);
}

function releaseSlot(kind: ClaimedSlot, conversationId: string, element: HTMLElement): void {
  const key = slotKey(kind, conversationId);
  const claims = (slotClaims.get(key) ?? []).filter((held) => held.element !== element);
  if (claims.length > 0) slotClaims.set(key, claims);
  else slotClaims.delete(key);
  updateClaimedHost(kind, conversationId);
}

/** A ref callback that claims the element it's given and releases that one when it goes. */
function useSlotRef(
  kind: ClaimedSlot,
  conversationId: string,
  fallback: boolean,
): (element: HTMLElement | null) => void {
  const claimed = useRef<{ conversationId: string; element: HTMLElement } | null>(null);
  return useCallback(
    (element: HTMLElement | null) => {
      if (claimed.current) {
        releaseSlot(kind, claimed.current.conversationId, claimed.current.element);
        claimed.current = null;
      }
      if (element) {
        claimed.current = { conversationId, element };
        claimSlot(kind, conversationId, element, fallback);
      }
    },
    [kind, conversationId, fallback],
  );
}

/** Claim `element` as `conversationId`'s spot for the Chat/Terminal switch. */
export const claimChatPaneViewToggleHost = (
  conversationId: string,
  element: HTMLElement,
  { fallback = false }: { fallback?: boolean } = {},
) => claimSlot("viewToggle", conversationId, element, fallback);

/** Release `element`'s claim; an earlier claim still held becomes the host again. */
export const releaseChatPaneViewToggleHost = (conversationId: string, element: HTMLElement) =>
  releaseSlot("viewToggle", conversationId, element);

/**
 * A ref callback that claims the element it's given and releases that one when it goes. With
 * `fallback`, its claim never outranks another strip's.
 */
export const useChatPaneViewToggleHostRef = (
  conversationId: string,
  { fallback = false }: { fallback?: boolean } = {},
) => useSlotRef("viewToggle", conversationId, fallback);

/** Where the header's Chat/Terminal switch renders, in the chat pane's strip, or null. */
export const useChatPaneViewToggleHost = (conversationId: string | null | undefined) =>
  useHost("viewToggle", conversationId);

/** Claim `element`, in the strip that holds the switch, as the spot for the task preview. */
export const claimChatPaneTasksHost = (
  conversationId: string,
  element: HTMLElement,
  { fallback = false }: { fallback?: boolean } = {},
) => claimSlot("tasks", conversationId, element, fallback);

/** Release `element`'s claim on the task preview's spot; an earlier claim still held takes it. */
export const releaseChatPaneTasksHost = (conversationId: string, element: HTMLElement) =>
  releaseSlot("tasks", conversationId, element);

/** A ref callback claiming the element it's given as the task preview's spot, as the switch's. */
export const useChatPaneTasksHostRef = (conversationId: string) =>
  useSlotRef("tasks", conversationId, false);

/** Where `conversationId`'s task preview renders in a chat strip, or null for the thread. */
export const useChatPaneTasksHost = (conversationId: string | null | undefined) =>
  useHost("tasks", conversationId);

const tasksShownInStrip = new Set<string>();

/** Whether `conversationId`'s task preview shows in a strip now, so the strip keeps room for it. */
export function setChatPaneTasksShown(conversationId: string, shown: boolean): void {
  if (tasksShownInStrip.has(conversationId) === shown) return;
  if (shown) tasksShownInStrip.add(conversationId);
  else tasksShownInStrip.delete(conversationId);
  for (const listener of listeners) listener();
}

export const useChatPaneTasksShown = (conversationId: string | null | undefined) =>
  useSyncExternalStore(subscribe, () => !!conversationId && tasksShownInStrip.has(conversationId));

const besideSplit = new Set<string>();

/**
 * Whether `conversationId`'s split has panes besides the chat's, so it stays shown in Chat.
 * Kept in Terminal too, so switching to Chat shows the split from its first render.
 */
export function setSplitBesideChat(conversationId: string, shown: boolean): void {
  if (besideSplit.has(conversationId) === shown) return;
  if (shown) besideSplit.add(conversationId);
  else besideSplit.delete(conversationId);
  for (const listener of listeners) listener();
}

export const useSplitBesideChat = (conversationId: string | null | undefined) =>
  useSyncExternalStore(subscribe, () => !!conversationId && besideSplit.has(conversationId));

const splitOnScreen = new Set<string>();

/**
 * Whether `conversationId`'s split beside the chat is on screen now, its panes view showing. A
 * saved split stays beside the chat while that view hides, as when the agent's terminal goes.
 */
export function setSplitOnScreen(conversationId: string, shown: boolean): void {
  if (splitOnScreen.has(conversationId) === shown) return;
  if (shown) splitOnScreen.add(conversationId);
  else splitOnScreen.delete(conversationId);
  for (const listener of listeners) listener();
}

export const useSplitOnScreen = (conversationId: string | null | undefined) =>
  useSyncExternalStore(subscribe, () => !!conversationId && splitOnScreen.has(conversationId));

const otherPaneMaximized = new Set<string>();

/** Whether `conversationId` shows a pane other than the chat maximized, which hides the chat. */
export function setOtherPaneMaximized(conversationId: string, maximized: boolean): void {
  if (otherPaneMaximized.has(conversationId) === maximized) return;
  if (maximized) otherPaneMaximized.add(conversationId);
  else otherPaneMaximized.delete(conversationId);
  for (const listener of listeners) listener();
}

/** While another pane is maximized, the header's Chat/Terminal switch has no pane to switch. */
export const useOtherPaneMaximized = (conversationId: string | null | undefined) =>
  useSyncExternalStore(subscribe, () => !!conversationId && otherPaneMaximized.has(conversationId));
