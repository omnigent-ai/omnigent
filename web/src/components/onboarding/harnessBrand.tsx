// Colored harness glyphs and the bordered tile they sit in, shared by the
// onboarding panel band and the post-setup import modal.

import type { ReactNode } from "react";
// The Color subpath keeps antd out of the bundle. Cursor has no Color
// variant, so it uses Mono.
import ClaudeCodeColor from "@lobehub/icons/es/ClaudeCode/components/Color";
import CodexColor from "@lobehub/icons/es/Codex/components/Color";
import CursorMono from "@lobehub/icons/es/Cursor/components/Mono";
import { CopilotIcon } from "@/components/icons/CopilotIcon";
import { NATIVE_CODING_AGENTS, type NativeCodingAgentIconKind } from "@/lib/nativeCodingAgents";
import { cn } from "@/lib/utils";

/** Harnesses with a brand glyph, keyed like `NATIVE_CODING_AGENTS`. */
export type BrandHarness = Extract<NativeCodingAgentIconKind, "claude" | "codex" | "cursor">;

/** All harnesses with a brand icon and label, including SDK harnesses. */
export type HarnessBrandKey = BrandHarness | "copilot";

export const BRAND_HARNESSES: readonly BrandHarness[] = ["claude", "codex", "cursor"];

export const HARNESS_BRAND_COLORS: Readonly<Record<HarnessBrandKey, string>> = {
  claude: "#D97757",
  codex: "#7A9DFF",
  cursor: "#171717",
  copilot: "#8B5CF6",
};

export function HarnessBrandIcon({ harness, size }: { harness: HarnessBrandKey; size: number }) {
  if (harness === "claude") return <ClaudeCodeColor size={size} />;
  if (harness === "codex") return <CodexColor size={size} />;
  if (harness === "copilot") return <CopilotIcon size={size} />;
  return <CursorMono size={size} />;
}

export function harnessDisplayName(harness: HarnessBrandKey): string {
  if (harness === "copilot") return "Copilot";
  return NATIVE_CODING_AGENTS.find((agent) => agent.key === harness)?.displayName ?? harness;
}

/** 48px bordered tile for the panel band; `accent` tints it with the brand pink. */
export function HarnessIconTile({
  children,
  accent = false,
}: {
  children: ReactNode;
  accent?: boolean;
}) {
  return (
    <span
      className={cn(
        "flex size-12 items-center justify-center rounded-xl border bg-background",
        accent ? "border-brand-accent/25 text-brand-accent" : "border-border",
      )}
    >
      {children}
    </span>
  );
}
