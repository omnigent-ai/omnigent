import type { ReactElement, ReactNode } from "react";

/*
 * UI slots for a downstream build of this app that brings its own components.
 *
 * Such a build replaces this one module at build time with a file that exports
 * the same names and types. These defaults render nothing, so the app
 * as shipped here looks and lays out exactly as it would without the slots.
 * (Server-provided extension pages are a separate mechanism, in src/extensions.)
 */

/** App-wide overlays, such as a toast. Mounted once in the app shell. */
export function AppShellExtensionOverlays(): ReactNode {
  return null;
}

/** Extra banners for the transcript of the session in view. */
export interface TranscriptBanners {
  /**
   * Pinned above the transcript, under the task preview, or `null` when nothing
   * shows. An element tightens the transcript's top padding as the task preview
   * does, so return one only when the banner is visible.
   */
  pinned: ReactElement | null;
  /** Floating at the top of the transcript, after the built-in banners. */
  floating: ReactNode | null;
}

const NO_TRANSCRIPT_BANNERS: TranscriptBanners = { pinned: null, floating: null };

/**
 * Returns the transcript's extra banners. It is a hook, so a replacement may
 * call other hooks. `conversationId` is the session in view, or `null` before
 * one is open; `hasTaskBanner` says whether the task preview is pinned above
 * the transcript.
 */
export function useTranscriptBanners(_: {
  conversationId: string | null;
  hasTaskBanner: boolean;
}): TranscriptBanners {
  return NO_TRANSCRIPT_BANNERS;
}
