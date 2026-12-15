// Pins are kept per user and session on this device, independently of transcript history.

import { useMemo } from "react";
import { z } from "zod";

import { createDeviceRecentList } from "@/lib/deviceRecentList";
import { projectFileLinkWithoutSliceKey, projectViewerLinkWithoutSliceKey } from "@/lib/projectUrl";

export interface PinnedSessionLink {
  kind: "url";
  target: string;
  label: string;
}

/** How many pins one session keeps. */
export const MAX_PINNED_SESSION_LINKS = 8;

/** How many sessions keep pins for one user; pinning in another drops the least recent. */
const MAX_PINNED_SESSIONS = 200;
const MAX_TARGET_CHARS = 2048;
const MAX_LABEL_CHARS = 200;

const pinSchema = z.object({
  kind: z.literal("url"),
  target: z
    .string()
    .max(MAX_TARGET_CHARS)
    .refine((target) => normalizePinnableUrl(target)?.href === target),
  label: z.string().min(1).max(MAX_LABEL_CHARS),
});

const samePin = (left: PinnedSessionLink, right: PinnedSessionLink) => {
  if (left.target === right.target) return true;
  const unkeyedViewer = projectViewerLinkWithoutSliceKey(left.target);
  if (unkeyedViewer !== null)
    return unkeyedViewer === projectViewerLinkWithoutSliceKey(right.target);
  const unkeyed = projectFileLinkWithoutSliceKey(left.target);
  return unkeyed !== null && unkeyed === projectFileLinkWithoutSliceKey(right.target);
};

const list = createDeviceRecentList<PinnedSessionLink>({
  storagePrefix: "omnigent:pinned-session-links",
  field: "pins",
  maxItems: MAX_PINNED_SESSION_LINKS,
  maxScopes: MAX_PINNED_SESSIONS,
  item: pinSchema,
  same: (left, right) => samePin(left, right),
  // Pins are the user's own choice, so they come back after signing in again.
  retention: "every-owner",
});

const NO_PINS: PinnedSessionLink[] = [];

/** A session's pins in the order they were pinned, re-read when they change in any window. */
export function usePinnedSessionLinks(sessionId: string | null | undefined): PinnedSessionLink[] {
  const newestFirst = list.useItems(sessionId ? [sessionId] : null);
  return useMemo(
    () => (newestFirst.length === 0 ? NO_PINS : [...newestFirst].reverse()),
    [newestFirst],
  );
}

export function isPinned(pins: readonly PinnedSessionLink[], link: PinnedSessionLink): boolean {
  return pins.some((pin) => samePin(pin, link));
}

export type PinResult = "pinned" | "full" | "invalid" | "unavailable" | "unsaved";
export type UnpinResult = "unpinned" | "unsaved";

/**
 * Pin `link` for this session. A full session refuses a new pin rather than dropping an older
 * one; `invalid` means the link can't be kept, such as one too long to store; `unavailable`
 * means no signed-in user is known yet; and `unsaved` means browser storage refused the write.
 */
export function pinSessionLink(sessionId: string, link: PinnedSessionLink): PinResult {
  const owner = list.owner();
  if (owner === null) return "unavailable";
  const pins = list.read([sessionId]);
  if (isPinned(pins, link)) return "pinned";
  if (pins.length >= MAX_PINNED_SESSION_LINKS) return "full";
  const label =
    link.label.trim().slice(0, MAX_LABEL_CHARS) || link.target.slice(0, MAX_LABEL_CHARS);
  const parsed = pinSchema.safeParse({ ...link, label });
  if (!parsed.success) return "invalid";
  list.record([sessionId], [parsed.data], owner);
  return isPinned(list.read([sessionId]), parsed.data) ? "pinned" : "unsaved";
}

/** `unsaved` means browser storage refused the change. */
export function unpinSessionLink(sessionId: string, link: PinnedSessionLink): UnpinResult {
  const pins = list.read([sessionId]);
  if (!isPinned(pins, link)) return "unpinned";
  list.write(
    [sessionId],
    pins.filter((pin) => !samePin(pin, link)),
  );
  return isPinned(list.read([sessionId]), link) ? "unsaved" : "unpinned";
}

export function normalizePinnableUrl(raw: string): URL | null {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return null;
  }
  if ((url.protocol !== "http:" && url.protocol !== "https:") || url.username || url.password)
    return null;
  // Servers bound to all interfaces advertise addresses browsers cannot open.
  if (url.hostname === "0.0.0.0" || url.hostname === "[::]") url.hostname = "localhost";
  return url;
}

export function isLoopbackUrl(url: URL): boolean {
  const host = url.hostname;
  return (
    host === "localhost" ||
    host === "[::1]" ||
    host.endsWith(".localhost") ||
    /^127(?:\.\d+){3}$/.test(host)
  );
}

export function shortUrlLabel(url: URL): string {
  const path = url.pathname === "/" ? "" : url.pathname;
  return `${url.host}${path}${url.search}`.slice(0, MAX_LABEL_CHARS);
}

export function pinResultMessage(result: PinResult | UnpinResult): string | null {
  if (result === "full")
    return `Unpin a link to pin another (${MAX_PINNED_SESSION_LINKS} at most).`;
  if (result === "invalid") return "That link is too long to pin.";
  if (result === "unavailable") return "Pins are saved once you're signed in.";
  if (result === "unsaved")
    return "This browser couldn't save the change. Check its storage settings.";
  return null;
}

/**
 * The URL a user typed to pin: an address without a scheme gets `http://` for a local server or
 * an IP address, where dev servers rarely serve TLS, and `https://` otherwise. Null for anything
 * that isn't a web address.
 */
export function parsePinnableUrl(input: string): URL | null {
  const text = input.trim();
  if (!text || /\s/.test(text)) return null;
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(text)) return normalizePinnableUrl(text);
  const asLocal = normalizePinnableUrl(`http://${text}`);
  if (!asLocal) return null;
  if (isLoopbackUrl(asLocal) || isIpAddressHost(asLocal.hostname)) return asLocal;
  // A bare word like "dashboard" parses as a host; require a dot or a local name.
  if (!asLocal.hostname.includes(".")) return null;
  return normalizePinnableUrl(`https://${text}`);
}

function isIpAddressHost(hostname: string): boolean {
  return hostname.startsWith("[") || /^\d+(?:\.\d+){3}$/.test(hostname);
}

/** Forget subscriptions, so a test starts clean. */
export const resetPinnedSessionLinksForTests = list.resetForTests;
