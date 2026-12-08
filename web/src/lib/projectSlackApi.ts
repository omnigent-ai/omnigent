import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

export type ProjectSlackState = "claimed" | "active" | "disabled" | "error" | "needs_reconnect";

/** A project's Slack channel link as Project settings shows it. */
export interface ProjectSlackLink {
  object: "project.slack";
  linked: boolean;
  can_manage: boolean;
  id?: string;
  slack_team_id?: string | null;
  channel_id?: string;
  channel_name?: string | null;
  state?: ProjectSlackState;
  destination?: Record<string, string>;
  automation_id?: string | null;
  /** The watcher's page on the automation service, once it exists. */
  automation_link?: string | null;
  last_error?: string | null;
  /** Whether the watcher's setup is still running on the server. */
  setting_up?: boolean;
  /** When a setup that failed in transit is tried again, in epoch seconds. */
  retrying_at?: number | null;
  owner_user_id?: string;
  updated_by_user_id?: string;
  updated_at?: number;
  overlaps?: string[];
  /** The role whose setup answers Slack threads; the Lead unless one is chosen. */
  answering_role?: ProjectSlackAnsweringRole;
  /** Whether only project members are in the channel; answers may then use the board. */
  members_only?: boolean;
  /** Posts and replies not yet in Slack, oldest first; only for people who manage the link. */
  outbox?: ProjectSlackOutboxItem[];
  /** Whether the channel watcher is calling in for what waits on it. */
  watcher?: ProjectSlackWatcher;
}

/** The channel watcher's check-ins, for the posts and replies that wait on it. */
export interface ProjectSlackWatcher {
  /** False when items have waited past the server's threshold with no call from it. */
  checking_in: boolean;
  /** Its last call to the factory, in epoch seconds, once one is recorded. */
  last_call_at: number | null;
  waiting: number;
  waiting_since: number | null;
  note: string | null;
}

export type ProjectSlackOutboxState = "pending" | "claimed" | "uncertain" | "failed" | "cancelled";

/** A queued Slack post or reply that hasn't gone out, and why. */
export interface ProjectSlackOutboxItem {
  id: string;
  kind: "post" | "reply";
  thread: string | null;
  state: ProjectSlackOutboxState;
  posted: boolean;
  queued_at: number;
  waited_s: number;
  attempts: number;
  stuck: boolean;
  /** Slack's managed-service refusal code for the last try, or "unknown" for one it doesn't know. */
  reason: string | null;
  /** The start of the text, without its footer. */
  preview: string;
  /** Where it stands and, when refused, why and the fix, in plain words. */
  note: string;
}

export interface ProjectSlackAnsweringRole {
  id: string;
  name: string;
  is_default: boolean;
}

export interface ProjectSlackLinkInput {
  channel_link?: string;
  slack_team_id?: string;
  channel_id?: string;
  channel_name?: string;
  /** automation_url, agent, model, mcp_services; omitted ones use the defaults. */
  destination?: Record<string, string>;
}

function slackPath(projectId: string, suffix = ""): string {
  return `/v1/projects/${encodeURIComponent(projectId)}/slack${suffix}`;
}

async function readLink(res: Response): Promise<ProjectSlackLink> {
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectSlackLink;
}

export async function getProjectSlack(projectId: string): Promise<ProjectSlackLink> {
  return readLink(await authenticatedFetch(slackPath(projectId)));
}

export async function linkProjectSlack(
  projectId: string,
  input: ProjectSlackLinkInput,
): Promise<ProjectSlackLink> {
  return readLink(
    await authenticatedFetch(slackPath(projectId), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    }),
  );
}

export async function setProjectSlackEnabled(
  projectId: string,
  enabled: boolean,
): Promise<ProjectSlackLink> {
  return readLink(
    await authenticatedFetch(slackPath(projectId, enabled ? "/enable" : "/disable"), {
      method: "POST",
    }),
  );
}

/** Withdraw a queued post or reply that hasn't gone out; it's never posted. */
export async function cancelProjectSlackItem(
  projectId: string,
  itemId: string,
): Promise<ProjectSlackOutboxItem> {
  const res = await authenticatedFetch(
    slackPath(projectId, `/outbox/${encodeURIComponent(itemId)}/cancel`),
    { method: "POST" },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectSlackOutboxItem;
}

export async function unlinkProjectSlack(projectId: string): Promise<ProjectSlackLink> {
  return readLink(await authenticatedFetch(slackPath(projectId), { method: "DELETE" }));
}

/** Choose the role whose setup answers Slack threads; `null` restores the Lead. */
export async function setProjectSlackAnsweringRole(
  projectId: string,
  roleId: string | null,
): Promise<ProjectSlackAnsweringRole> {
  const res = await authenticatedFetch(slackPath(projectId, "/answering-role"), {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ role_id: roleId }),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectSlackAnsweringRole;
}

/** Say whether only project members are in the channel; if not, answers stay narrow. */
export async function setProjectSlackAudience(
  projectId: string,
  membersOnly: boolean,
): Promise<{ members_only: boolean }> {
  const res = await authenticatedFetch(slackPath(projectId, "/audience"), {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ members_only: membersOnly }),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as { members_only: boolean };
}
