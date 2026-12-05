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

// The switch's spot can be claimed by two strips at once, as the view changes: the chat's own
// strip mounting while the Terminal view's lets go. Each releases only its own claim, and the
// latest claim still held is the host. A fallback claim, such as the floating chat card's own
// row, holds the switch only while no other claim does, whichever mounted last.
interface ViewToggleClaim {
  element: HTMLElement;
  fallback: boolean;
}

const viewToggleClaims = new Map<string, ViewToggleClaim[]>();

function updateViewToggleHost(conversationId: string): void {
  const claims = viewToggleClaims.get(conversationId) ?? [];
  const host = claims.findLast((claim) => !claim.fallback) ?? claims.at(-1);
  setHost("viewToggle", conversationId, host?.element ?? null);
}

/** Claim `element` as `conversationId`'s spot for the Chat/Terminal switch. */
export function claimChatPaneViewToggleHost(
  conversationId: string,
  element: HTMLElement,
  { fallback = false }: { fallback?: boolean } = {},
): void {
  const claims = (viewToggleClaims.get(conversationId) ?? []).filter(
    (held) => held.element !== element,
  );
  viewToggleClaims.set(conversationId, [...claims, { element, fallback }]);
  updateViewToggleHost(conversationId);
}

/** Release `element`'s claim; an earlier claim still held becomes the host again. */
export function releaseChatPaneViewToggleHost(conversationId: string, element: HTMLElement): void {
  const claims = (viewToggleClaims.get(conversationId) ?? []).filter(
    (held) => held.element !== element,
  );
  if (claims.length > 0) viewToggleClaims.set(conversationId, claims);
  else viewToggleClaims.delete(conversationId);
  updateViewToggleHost(conversationId);
}

/**
 * A ref callback that claims the element it's given and releases that one when it goes. With
 * `fallback`, its claim never outranks another strip's.
 */
export function useChatPaneViewToggleHostRef(
  conversationId: string,
  { fallback = false }: { fallback?: boolean } = {},
): (element: HTMLElement | null) => void {
  const claimed = useRef<{ conversationId: string; element: HTMLElement } | null>(null);
  return useCallback(
    (element: HTMLElement | null) => {
      if (claimed.current) {
        releaseChatPaneViewToggleHost(claimed.current.conversationId, claimed.current.element);
        claimed.current = null;
      }
      if (element) {
        claimed.current = { conversationId, element };
        claimChatPaneViewToggleHost(conversationId, element, { fallback });
      }
    },
    [conversationId, fallback],
  );
}

/** Where the header's Chat/Terminal switch renders, in the chat pane's strip, or null. */
export const useChatPaneViewToggleHost = (conversationId: string | null | undefined) =>
  useHost("viewToggle", conversationId);

/** Make `element` the spot in the chat card's own row where its task preview renders. */
export const claimChatPaneTasksHost = (conversationId: string, element: HTMLElement) =>
  setHost("tasks", conversationId, element);

/** Let go of `element` as that spot; a spot another row claimed since stays. */
export function releaseChatPaneTasksHost(conversationId: string, element: HTMLElement): void {
  if (hosts.get(slotKey("tasks", conversationId)) === element)
    setHost("tasks", conversationId, null);
}

/** Where `conversationId`'s task preview renders in the chat card's row, or null for the thread. */
export const useChatPaneTasksHost = (conversationId: string | null | undefined) =>
  useHost("tasks", conversationId);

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
