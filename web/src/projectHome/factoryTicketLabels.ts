// Ticket labels as people read and change them. The server stays the judge of who
// may add or remove a sign-off, `kind` or `risk`; these helpers only shape the write.

import {
  LEAD_IDENTITY_ID,
  TICKET_LABELS_MAX,
  type FactoryWorkRules,
  type ProjectIdentity,
  type TicketEdit,
  type TicketLabel,
} from "@/lib/factoryApi";

export const ASSIGNEE_LABEL = "assignee";
export const APPROVED_LABEL = "approved";
export const NEEDS_HUMAN_LABEL = "needs-human";
/** Prefix of a requester outside the project, such as an imported pull request's author. */
const OUTSIDE_REQUESTER_PREFIX = "github:";
const PROJECT_REQUESTER_PREFIX = "project:";
/** How labels name the Lead's stored id; the identities API calls it `orchestrator`. */
const STORED_LEAD_ID = "00000000000000000000000000000001";

/** A role id as the identities API shows it, so labels and roles compare and color alike. */
export function apiRoleId(identityId: string): string {
  return identityId === STORED_LEAD_ID ? LEAD_IDENTITY_ID : identityId;
}

/** The ticket's assignee label, or null when it has none. */
export function ticketAssignee(labels: readonly TicketLabel[]): TicketLabel | null {
  return labels.find((label) => label.key === ASSIGNEE_LABEL && label.value?.trim()) ?? null;
}

/** Whether *role* is the one an assignee label names, by id or by its shown name. */
export function assigneeIsRole(assignee: TicketLabel, role: ProjectIdentity): boolean {
  if (assignee.removed) return false;
  if (assignee.identity_id) return apiRoleId(assignee.identity_id) === role.id;
  return assignee.value.trim().toLowerCase() === role.name.trim().toLowerCase();
}

/** The role that takes unassigned tickets: the router the owner chose, else the Lead. */
export function defaultAssigneeRoleId(routerIdentityId: string | null | undefined): string {
  return routerIdentityId ?? LEAD_IDENTITY_ID;
}

/** The write that assigns *roleId*, or with null clears the assignee. */
export function assigneeEdit(roleId: string | null): TicketEdit {
  return roleId === null
    ? { remove_labels: [ASSIGNEE_LABEL] }
    : { add_labels: [{ key: ASSIGNEE_LABEL, value: roleId }] };
}

/** Why a label can't be added as typed, or null when the server may take it. */
export function labelProblem(labels: readonly TicketLabel[], key: string): string | null {
  const trimmed = key.trim();
  if (!trimmed) return "Enter a label name";
  if (labels.length >= TICKET_LABELS_MAX && !labels.some((label) => label.key === trimmed)) {
    return `A ticket holds at most ${TICKET_LABELS_MAX} labels`;
  }
  return null;
}

/** The write that adds or replaces one label; the server applies it to the labels as they are. */
export function labelAddEdit(key: string, value: string): TicketEdit {
  return { add_labels: [{ key: key.trim(), value: value.trim() }] };
}

export function labelRemoveEdit(key: string): TicketEdit {
  return { remove_labels: [key] };
}

const COMMIT_SHA = /^[0-9a-f]{40}$/;

/** Whether a label's value is a commit, which reads in its short form. */
export function isCommitSha(value: string): boolean {
  return COMMIT_SHA.test(value);
}

/** A kind label showing its name from the work rules; an id the rules lack keeps its value. */
export function labelWithKindName(
  label: TicketLabel,
  kinds: FactoryWorkRules["kinds"] | undefined,
): TicketLabel {
  if (label.key !== "kind") return label;
  const kind = kinds?.find((item) => item.id === label.value);
  return kind ? { ...label, value: kind.name } : label;
}

/** A label as it reads: "kind: fix", a commit as its short SHA, a bare key alone. */
export function labelText(label: TicketLabel): string {
  if (!label.value) return label.key;
  return `${label.key}: ${isCommitSha(label.value) ? label.value.slice(0, 7) : label.value}`;
}

/** The approved sign-off in plain words: "Approved at 3b43db9" for the commit it names. */
export function approvedText(label: TicketLabel): string {
  if (!label.value) return "Approved";
  return isCommitSha(label.value)
    ? `Approved at ${label.value.slice(0, 7)}`
    : `Approved: ${label.value}`;
}

/** Chips in reading order: who it needs and who has it first, then the rest as stored. */
export function orderedLabels(labels: readonly TicketLabel[]): TicketLabel[] {
  const rank = (label: TicketLabel) =>
    label.key === NEEDS_HUMAN_LABEL ? 0 : label.key === ASSIGNEE_LABEL ? 1 : 2;
  return [...labels].sort((left, right) => rank(left) - rank(right));
}

/** A person's name from their id: "ann.lee@example.com" reads "Ann Lee". */
export function personName(userId: string): string {
  if (userId.startsWith(OUTSIDE_REQUESTER_PREFIX)) {
    return `GitHub: ${userId.slice(OUTSIDE_REQUESTER_PREFIX.length)}`;
  }
  if (userId.startsWith(PROJECT_REQUESTER_PREFIX)) return userId;
  const local = userId.split("@", 1)[0] || userId;
  const words = local.split(/[._+-]+/).filter(Boolean);
  if (words.length === 0) return userId;
  return words.map((word) => word[0].toUpperCase() + word.slice(1)).join(" ");
}

/** "you" for the viewer, else the person's name. */
export function personLabel(userId: string, viewerId: string | null): string {
  return viewerId !== null && userId === viewerId ? "you" : personName(userId);
}
