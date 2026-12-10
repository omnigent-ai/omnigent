// Per-user pins above a session's composer, kept on this device. A pin keeps its own target and
// label, so it outlives the loaded transcript; only the most recently pinned sessions keep pins.

import { useMemo } from "react";
import { z } from "zod";

import { createDeviceRecentList } from "@/lib/deviceRecentList";
import { isLoopbackUrl, normalizeArtifactUrl } from "@/lib/sessionArtifacts";

export interface PinnedSessionLink {
  /** `url` opens in a browser tab; `file` opens in the session's file viewer. */
  kind: "url" | "file";
  /** The http(s) URL or the file path as the agent wrote it. */
  target: string;
  label: string;
}

/** How many pins one session keeps; the composer bar has room for this many icons. */
export const MAX_PINNED_SESSION_LINKS = 8;

/** How many sessions keep pins for one user; pinning in another drops the least recent. */
const MAX_PINNED_SESSIONS = 200;
const MAX_TARGET_CHARS = 2048;
const MAX_LABEL_CHARS = 200;

const pinSchema = z.discriminatedUnion("kind", [
  z.object({
    kind: z.literal("url"),
    target: z
      .string()
      .max(MAX_TARGET_CHARS)
      .refine((target) => normalizeArtifactUrl(target)?.href === target),
    label: z.string().min(1).max(MAX_LABEL_CHARS),
  }),
  z.object({
    kind: z.literal("file"),
    target: z.string().min(1).max(MAX_TARGET_CHARS),
    label: z.string().min(1).max(MAX_LABEL_CHARS),
  }),
]);

/** Maps a file path to the file it names, so two spellings of one file match. */
export type FileIdentity = (path: string) => string;
const samePath: FileIdentity = (path) => path;

const samePin = (
  left: PinnedSessionLink,
  right: PinnedSessionLink,
  fileIdentity: FileIdentity = samePath,
) =>
  left.kind === right.kind &&
  (left.kind === "file"
    ? fileIdentity(left.target) === fileIdentity(right.target)
    : left.target === right.target);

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

export function isPinned(
  pins: readonly PinnedSessionLink[],
  link: PinnedSessionLink,
  fileIdentity: FileIdentity = samePath,
): boolean {
  return pins.some((pin) => samePin(pin, link, fileIdentity));
}

export type PinResult = "pinned" | "full" | "invalid" | "unavailable" | "unsaved";
export type UnpinResult = "unpinned" | "unsaved";

/**
 * Pin `link` for this session. A full session refuses a new pin rather than dropping an older
 * one; `invalid` means the link can't be kept, such as one too long to store; `unavailable`
 * means no signed-in user is known yet; and `unsaved` means browser storage refused the write.
 */
export function pinSessionLink(
  sessionId: string,
  link: PinnedSessionLink,
  fileIdentity: FileIdentity = samePath,
): PinResult {
  const owner = list.owner();
  if (owner === null) return "unavailable";
  const pins = list.read([sessionId]);
  if (isPinned(pins, link, fileIdentity)) return "pinned";
  if (pins.length >= MAX_PINNED_SESSION_LINKS) return "full";
  const label =
    link.label.trim().slice(0, MAX_LABEL_CHARS) || link.target.slice(0, MAX_LABEL_CHARS);
  const parsed = pinSchema.safeParse({ ...link, label });
  if (!parsed.success) return "invalid";
  list.record([sessionId], [parsed.data], owner);
  return isPinned(list.read([sessionId]), parsed.data) ? "pinned" : "unsaved";
}

/** Unpin `link` and any pin naming the same file; `unsaved` means browser storage refused it. */
export function unpinSessionLink(
  sessionId: string,
  link: PinnedSessionLink,
  fileIdentity: FileIdentity = samePath,
): UnpinResult {
  const pins = list.read([sessionId]);
  if (!isPinned(pins, link, fileIdentity)) return "unpinned";
  list.write(
    [sessionId],
    pins.filter((pin) => !samePin(pin, link, fileIdentity)),
  );
  return isPinned(list.read([sessionId]), link, fileIdentity) ? "unsaved" : "unpinned";
}

/**
 * The URL a user typed to pin: an address without a scheme gets `http://` for a local server or
 * an IP address, where dev servers rarely serve TLS, and `https://` otherwise. Null for anything
 * that isn't a web address.
 */
export function parsePinnableUrl(input: string): URL | null {
  const text = input.trim();
  if (!text || /\s/.test(text)) return null;
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(text)) return normalizeArtifactUrl(text);
  const asLocal = normalizeArtifactUrl(`http://${text}`);
  if (!asLocal) return null;
  if (isLoopbackUrl(asLocal) || isIpAddressHost(asLocal.hostname)) return asLocal;
  // A bare word like "dashboard" parses as a host; require a dot or a local name.
  if (!asLocal.hostname.includes(".")) return null;
  return normalizeArtifactUrl(`https://${text}`);
}

function isIpAddressHost(hostname: string): boolean {
  return hostname.startsWith("[") || /^\d+(?:\.\d+){3}$/.test(hostname);
}

/** Forget subscriptions, so a test starts clean. */
export const resetPinnedSessionLinksForTests = list.resetForTests;
