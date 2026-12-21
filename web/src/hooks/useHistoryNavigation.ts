// Desktop: ⌘[ / ⌘], the Go menu, swipes and mouse buttons step through in-app history.
// The sidebar Back/Forward buttons work everywhere; browser tabs keep native Back. Bind ONCE.

import { useCallback, useEffect, useState, useSyncExternalStore } from "react";

import { useDesktopCommand } from "@/lib/desktopCommands";
import { useIsEmbedded } from "@/lib/embedded";
import { isMacPlatform } from "@/lib/hotkeys";
import { isElectronShell } from "@/lib/nativeBridge";
import { useLocation, useNavigate, useNavigationType } from "@/lib/routing";
import { matchesShortcut } from "@/lib/shortcuts/registry";

/** Surfaces that keep bracket chords (Monaco outdent/indent, the PTY, the palette). */
const BRACKET_OWNING_SURFACES = ".xterm, .monaco-editor, [cmdk-input]";
/** Sent by the Back/Forward buttons; the bound hook takes the step. */
const HISTORY_NAVIGATION_REQUEST_EVENT = "omnigent:history-navigation";

export type HistoryNavigationDirection = -1 | 1;

/** React Router's position in the history stack. */
function historyIndex(): number {
  const index = (window.history.state as { idx?: unknown } | null)?.idx;
  return typeof index === "number" ? index : 0;
}

/**
 * The first in-app history entry: 0 standalone. Embedded, the host's router owns
 * the history and its own pages come first, so it is the entry the app opened on.
 */
let firstAppEntry = 0;

/** The last entry Forward can reach; a push drops the entries after it. */
let lastReachableIndex: number | null = null;

/** How long requested steps have to land before the next one counts from the current entry. */
const STEP_LANDING_TIMEOUT_MS = 1_000;

interface PendingSteps {
  /** The entry the last step landed on, or the current one when the first was requested. */
  landedIndex: number;
  /** The last entry known to exist, so Forward up to it moves. */
  lastKnownIndex: number;
  /** Requested steps that have not landed, in the order they land. */
  steps: HistoryNavigationDirection[];
  requestedAt: number;
}
let pendingSteps: PendingSteps | null = null;

function unlandedSteps(): PendingSteps | null {
  if (!pendingSteps || performance.now() - pendingSteps.requestedAt >= STEP_LANDING_TIMEOUT_MS) {
    return null;
  }
  // A push moves to a new entry without a popstate and drops the entries after it.
  const current = historyIndex();
  if (current !== pendingSteps.landedIndex) {
    pendingSteps.landedIndex = current;
    pendingSteps.lastKnownIndex = current;
  }
  return pendingSteps;
}

/**
 * The last entry Forward from `current` can reach, or `current` where the browser lists none.
 * Not `lastReachableIndex`: a render can skip a push that Back undoes, keeping dropped entries.
 */
function lastEntryIndex(current: number): number {
  const entry = "navigation" in window ? window.navigation.currentEntry : null;
  if (!entry || entry.index < 0) return current;
  return current + window.navigation.entries().length - 1 - entry.index;
}

/** The entry the requested steps reach at the least: Forward past the known entries may find none. */
function lowestReach({ landedIndex, lastKnownIndex, steps }: PendingSteps): number {
  let index = landedIndex;
  for (const step of steps) if (step === -1 || index < lastKnownIndex) index += step;
  return index;
}

/** Each step that moves lands with one popstate, before React renders it. */
function recordLandedStep(): void {
  if (!pendingSteps) return;
  const landed = historyIndex();
  const { steps } = pendingSteps;
  // Steps land in order, so a Forward still ahead of a later landing found no entry.
  while (steps[0] === 1 && landed !== pendingSteps.landedIndex + 1) steps.shift();
  // A popstate from elsewhere moves the start of the remaining steps instead.
  if (steps.length > 0 && landed === pendingSteps.landedIndex + steps[0]) steps.shift();
  pendingSteps.landedIndex = landed;
  pendingSteps.lastKnownIndex = Math.max(pendingSteps.lastKnownIndex, landed);
  if (steps.length === 0) pendingSteps = null;
}

interface HistoryNavigationAvailability {
  canGoBack: boolean;
  canGoForward: boolean;
}
const NO_HISTORY: HistoryNavigationAvailability = { canGoBack: false, canGoForward: false };
let availability = NO_HISTORY;
const availabilityListeners = new Set<() => void>();

/** Record a navigation. The always-mounted shell hook calls this, so none are missed. */
function recordNavigation(navigationType: string): void {
  const index = historyIndex();
  lastReachableIndex =
    lastReachableIndex === null || navigationType === "PUSH"
      ? index
      : Math.max(lastReachableIndex, index);
  const canGoBack = index > firstAppEntry;
  const canGoForward = index < lastReachableIndex;
  if (canGoBack === availability.canGoBack && canGoForward === availability.canGoForward) return;
  availability = { canGoBack, canGoForward };
  for (const listener of availabilityListeners) listener();
}

function subscribeToAvailability(listener: () => void): () => void {
  availabilityListeners.add(listener);
  return () => availabilityListeners.delete(listener);
}

/** Whether Back and Forward have an in-app entry to step to, for the buttons. */
export function useHistoryNavigationAvailability(): HistoryNavigationAvailability {
  return useSyncExternalStore(subscribeToAvailability, () => availability);
}

/** Forget recorded history between tests. */
export function resetHistoryNavigationForTests(): void {
  firstAppEntry = 0;
  lastReachableIndex = null;
  pendingSteps = null;
  availability = NO_HISTORY;
}

/** Step back or forward the way ⌘[ / ⌘] do. */
export function requestHistoryNavigation(direction: HistoryNavigationDirection): void {
  window.dispatchEvent(new CustomEvent(HISTORY_NAVIGATION_REQUEST_EVENT, { detail: direction }));
}

export function useHistoryNavigation(isMac = isMacPlatform()): void {
  const navigate = useNavigate();
  const location = useLocation();
  const navigationType = useNavigationType();
  const embedded = useIsEmbedded();
  // Set during the first render, before anything below reads it.
  useState(() => {
    firstAppEntry = embedded ? historyIndex() : 0;
  });
  useEffect(() => recordNavigation(navigationType), [location, navigationType]);
  // Back stops at the first in-app entry rather than leaving for a sign-in or setup page.
  const go = useCallback(
    (delta: HistoryNavigationDirection) => {
      // Steps land asynchronously, so a repeat counts from where the earlier ones go.
      const pending = unlandedSteps();
      const from = pending ? lowestReach(pending) : historyIndex();
      if (delta === -1 && from <= firstAppEntry) return;
      pendingSteps = pending ?? {
        landedIndex: from,
        lastKnownIndex: lastEntryIndex(from),
        steps: [],
        requestedAt: 0,
      };
      pendingSteps.steps.push(delta);
      pendingSteps.requestedAt = performance.now();
      void navigate(delta);
    },
    [navigate],
  );

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.repeat || event.defaultPrevented) return;
      let delta: -1 | 1;
      if (matchesShortcut(event, "history.back", { mac: isMac })) delta = -1;
      else if (matchesShortcut(event, "history.forward", { mac: isMac })) delta = 1;
      else return;
      const focused = document.activeElement;
      if (focused instanceof Element && focused.closest(BRACKET_OWNING_SURFACES)) return;
      event.preventDefault();
      go(delta);
    };
    // Chromium already maps the mouse back/forward buttons to history; taking them here
    // also stops them at the first in-app entry.
    const onMouseUp = (event: MouseEvent) => {
      const delta = event.button === 3 ? -1 : event.button === 4 ? 1 : 0;
      if (delta === 0) return;
      event.preventDefault();
      go(delta);
    };
    const onRequest = (event: Event) => {
      const { detail } = event as CustomEvent<unknown>;
      if (detail === -1 || detail === 1) go(detail);
    };
    const electron = isElectronShell();
    window.addEventListener(HISTORY_NAVIGATION_REQUEST_EVENT, onRequest);
    window.addEventListener("popstate", recordLandedStep);
    if (electron) {
      window.addEventListener("keydown", onKeyDown);
      window.addEventListener("mouseup", onMouseUp);
    }
    return () => {
      window.removeEventListener(HISTORY_NAVIGATION_REQUEST_EVENT, onRequest);
      window.removeEventListener("popstate", recordLandedStep);
      if (electron) {
        window.removeEventListener("keydown", onKeyDown);
        window.removeEventListener("mouseup", onMouseUp);
      }
    };
  }, [go, isMac]);

  useDesktopCommand("go-back", () => go(-1));
  useDesktopCommand("go-forward", () => go(1));
}
