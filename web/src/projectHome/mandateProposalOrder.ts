import type { MandateProposal, Project, ProjectIdentity } from "@/lib/projectsApi";
import { relativeTime } from "@/lib/relativeTime";
import { routerLabel } from "./ticketStall";

/** Pending proposals, newest first; the server lists them oldest first. */
export function newestMandateProposalsFirst(
  proposals: readonly MandateProposal[],
): MandateProposal[] {
  // Reversed first, so a stable sort keeps the later-listed of two equal times on top.
  return [...proposals].reverse().sort((a, b) => b.created_at - a.created_at);
}

/** Whether accepting *newer* would overwrite what *older* changes. */
function overwrites(newer: MandateProposal, older: MandateProposal): boolean {
  if (newer.mode === "replace_all") return true;
  return (
    newer.mode === "replace_section" &&
    older.mode === "replace_section" &&
    (newer.section ?? "").trim() === (older.section ?? "").trim()
  );
}

/**
 * Ids of proposals a later one from the same agent session replaces: a full replacement
 * covers everything it proposed before, and a section replacement its earlier ones for
 * that section. Accepting the older one first would leave the newer one out of date.
 */
export function supersededMandateProposalIds(proposals: readonly MandateProposal[]): Set<string> {
  const superseded = new Set<string>();
  const ordered = newestMandateProposalsFirst(proposals);
  ordered.forEach((newer, index) => {
    if (!newer.session_id || newer.stale) return;
    for (const older of ordered.slice(index + 1))
      if (older.session_id === newer.session_id && overwrites(newer, older))
        superseded.add(older.id);
  });
  return superseded;
}

/** Who proposed it, as the server names identity proposals: a role, the Lead or an agent. */
export function mandateProposalAuthor(
  proposal: MandateProposal,
  project: Pick<Project, "main_session_id"> | undefined,
  identities: readonly Pick<ProjectIdentity, "name" | "active_session_id">[] | undefined,
): string {
  if (!proposal.session_id) return "the owner";
  if (proposal.session_id === project?.main_session_id) return routerLabel("Lead");
  const role = identities?.find((identity) => identity.active_session_id === proposal.session_id);
  return role ? routerLabel(role.name) : "an agent";
}

/** "Dec 9, 8:56 PM · 2h ago": the local date and time it was proposed, and how long ago. */
export function mandateProposalTime(epochSeconds: number, now: Date = new Date()): string {
  const date = new Date(epochSeconds * 1000);
  const when = date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    ...(date.getFullYear() === now.getFullYear() ? {} : { year: "numeric" }),
  });
  const ago = relativeTime(date.getTime(), now.getTime());
  return `${when} · ${ago === "now" ? "just now" : `${ago} ago`}`;
}
