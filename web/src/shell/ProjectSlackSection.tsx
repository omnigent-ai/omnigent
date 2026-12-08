/**
 * The project's Slack channel bridge, opened from Sources → Slack channel: an
 * `@omni` mention in the channel reaches the project's Lead. Members see the
 * link; the owner, Managers and product approvers change it.
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ExternalLinkIcon } from "lucide-react";
import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useProjectIdentities } from "@/projectHome/useProjectIdentities";
import {
  cancelProjectSlackItem,
  getProjectSlack,
  linkProjectSlack,
  type ProjectSlackLink,
  type ProjectSlackOutboxItem,
  type ProjectSlackState,
  setProjectSlackAnsweringRole,
  setProjectSlackAudience,
  setProjectSlackEnabled,
  unlinkProjectSlack,
} from "@/lib/projectSlackApi";

// The Lead in the answering-role menu; saving it clears the setting.
const LEAD_ROLE_ID = "orchestrator";

export const SLACK_STATE_TEXT: Record<ProjectSlackState, string> = {
  claimed: "Setting up the channel watcher",
  active: "On: @omni in this channel reaches the Lead",
  disabled: "Paused: the channel is kept for this project but not watched",
  error: "Setup failed",
  needs_reconnect: "Needs the owner to sign in",
};

// States where the watcher isn't running and retrying sets it up.
const RETRY_STATES: ReadonlySet<ProjectSlackState> = new Set([
  "claimed",
  "error",
  "needs_reconnect",
]);

export function projectSlackQueryKey(projectId: string) {
  return ["project-slack", projectId];
}

// How often the link is read again while its setup runs or waits to retry.
const SETUP_POLL_MS = 3_000;
// How often it's read again while posts wait to go out, to show each try's outcome.
const OUTBOX_POLL_MS = 15_000;

/** Whether the server is still setting up the link's watcher, now or on a retry. */
export function slackSetupPending(link: ProjectSlackLink | undefined): boolean {
  return link?.setting_up === true || (link?.retrying_at ?? null) !== null;
}

export function useProjectSlack(projectId: string | null) {
  return useQuery({
    queryKey: projectSlackQueryKey(projectId ?? ""),
    queryFn: () => getProjectSlack(projectId ?? ""),
    enabled: projectId !== null,
    refetchInterval: (query) => {
      if (slackSetupPending(query.state.data)) return SETUP_POLL_MS;
      return (query.state.data?.outbox ?? []).length > 0 ? OUTBOX_POLL_MS : false;
    },
  });
}

/** The link's state as people read it, including a setup still running or retrying. */
export function slackStateText(link: ProjectSlackLink, state: ProjectSlackState): string {
  if (link.setting_up) return "Setting up the channel watcher…";
  if ((link.retrying_at ?? null) !== null) return "Retrying…";
  return SLACK_STATE_TEXT[state];
}

/** The link's saved settings to send again, minus what the server fills in. */
function savedDestination(link: ProjectSlackLink | undefined): Record<string, string> {
  const { relay_url: _relayUrl, ...rest } = link?.destination ?? {};
  return rest;
}

export function slackChannelLabel(link: ProjectSlackLink): string {
  return link.channel_name ? `#${link.channel_name}` : (link.channel_id ?? "");
}

/** Whether a waiting item's last try was refused or it won't be tried again. */
function outboxItemRefused(item: ProjectSlackOutboxItem): boolean {
  return item.state === "failed" || item.reason !== null;
}

export function ProjectSlackSection({ projectId }: { projectId: string }) {
  const queryClient = useQueryClient();
  const link = useProjectSlack(projectId);
  const [channelLink, setChannelLink] = useState("");
  const [channelName, setChannelName] = useState("");
  const onDone = (next: ProjectSlackLink) =>
    queryClient.setQueryData(projectSlackQueryKey(projectId), next);
  const save = useMutation({
    mutationFn: () =>
      linkProjectSlack(projectId, {
        channel_link: channelLink.trim(),
        channel_name: channelName.trim() || link.data?.channel_name || undefined,
        destination: savedDestination(link.data),
      }),
    onSuccess: (next) => {
      setChannelLink("");
      setChannelName("");
      onDone(next);
    },
  });
  const toggle = useMutation({
    mutationFn: (enabled: boolean) => setProjectSlackEnabled(projectId, enabled),
    onSuccess: onDone,
  });
  const unlink = useMutation({
    mutationFn: () => unlinkProjectSlack(projectId),
    onSuccess: onDone,
  });
  const cancel = useMutation({
    mutationFn: (itemId: string) => cancelProjectSlackItem(projectId, itemId),
    onSuccess: (cancelled) =>
      queryClient.setQueryData<ProjectSlackLink>(projectSlackQueryKey(projectId), (current) =>
        current
          ? {
              ...current,
              outbox: (current.outbox ?? []).filter((item) => item.id !== cancelled.id),
            }
          : current,
      ),
  });
  const chooseRole = useMutation({
    mutationFn: (roleId: string | null) => setProjectSlackAnsweringRole(projectId, roleId),
    onSuccess: (role) =>
      queryClient.setQueryData<ProjectSlackLink>(projectSlackQueryKey(projectId), (current) =>
        current ? { ...current, answering_role: role } : current,
      ),
  });
  const chooseAudience = useMutation({
    mutationFn: (membersOnly: boolean) => setProjectSlackAudience(projectId, membersOnly),
    onSuccess: ({ members_only }) =>
      queryClient.setQueryData<ProjectSlackLink>(projectSlackQueryKey(projectId), (current) =>
        current ? { ...current, members_only } : current,
      ),
  });
  const data = link.data;
  const canManage = data?.can_manage === true;
  const membersOnly = data?.members_only !== false;
  const identities = useProjectIdentities(canManage ? projectId : null);
  const answering = data?.answering_role;
  const roleName = answering?.name ?? "Lead";
  const busy =
    save.isPending ||
    toggle.isPending ||
    unlink.isPending ||
    chooseRole.isPending ||
    chooseAudience.isPending;
  const failure = [save, toggle, unlink, chooseRole, chooseAudience, cancel].find(
    (mutation) => mutation.isError,
  )?.error as Error | undefined;
  const retry = data?.state !== undefined && RETRY_STATES.has(data.state);
  const settingUp = data?.setting_up === true;
  const retrying = !settingUp && slackSetupPending(data);
  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (channelLink.trim()) save.mutate();
  };
  return (
    <section className="flex flex-col gap-3" data-testid="project-slack">
      <p className="text-muted-foreground text-sm">
        Anyone in the channel can <code className="text-xs">@omni</code> the project. Each thread is
        answered as the project&apos;s {roleName}, in a fresh session that sees only that thread;
        real work goes to the Lead. Follow-ups in the thread need no mention, and replies stay in
        the thread marked <em>via this project · Lead</em>.
      </p>
      {canManage ? (
        <label className="flex items-center gap-2 text-sm" data-testid="project-slack-role">
          <span className="text-muted-foreground shrink-0">Answers as</span>
          <Select
            value={answering?.id ?? LEAD_ROLE_ID}
            onValueChange={(roleId) => chooseRole.mutate(roleId === LEAD_ROLE_ID ? null : roleId)}
            disabled={busy}
          >
            <SelectTrigger aria-label="Role that answers Slack" className="h-8 w-56 text-ui">
              <SelectValue placeholder="Lead" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={LEAD_ROLE_ID}>Lead</SelectItem>
              {(identities.data ?? [])
                .filter((identity) => !identity.builtin)
                .map((identity) => (
                  <SelectItem key={identity.id} value={identity.id}>
                    {identity.name}
                  </SelectItem>
                ))}
            </SelectContent>
          </Select>
        </label>
      ) : (
        answering &&
        !answering.is_default && (
          <p className="text-muted-foreground text-sm" data-testid="project-slack-role">
            Answers as the {answering.name}.
          </p>
        )
      )}
      {link.isError && (
        <p className="text-destructive text-sm" role="alert">
          {(link.error as Error).message}
        </p>
      )}
      {canManage ? (
        <label className="flex items-start gap-2 text-sm" data-testid="project-slack-audience">
          <Switch
            checked={membersOnly}
            onCheckedChange={(checked) => chooseAudience.mutate(checked)}
            disabled={busy}
            aria-label="Only project members are in this channel"
          />
          <span className="flex flex-col">
            <span>Only project members are in this channel</span>
            <span className="text-muted-foreground text-xs">
              {membersOnly
                ? "Answers can use the project's board."
                : "Others are in the channel too, so answers use only the thread's own ticket and the project's name and description."}
            </span>
          </span>
        </label>
      ) : (
        !membersOnly && (
          <p className="text-muted-foreground text-sm" data-testid="project-slack-audience">
            This channel includes people outside the project, so answers stay to the thread's own
            ticket.
          </p>
        )
      )}
      {data?.linked === true && (
        <div className="flex flex-col gap-1 text-sm" data-testid="project-slack-link">
          <div className="flex items-center justify-between gap-2">
            <span className="truncate font-medium">{slackChannelLabel(data)}</span>
            {data.state !== undefined && (
              <span className="text-muted-foreground" data-testid="project-slack-state">
                {slackStateText(data, data.state)}
              </span>
            )}
          </div>
          {data.last_error && !settingUp && (
            // While a retry is due, the last failure is context, not the final word.
            <p
              className={retrying ? "text-muted-foreground" : "text-destructive"}
              role={retrying ? undefined : "alert"}
              data-testid="project-slack-error"
            >
              {data.last_error}
            </p>
          )}
          {(data.overlaps ?? []).length > 0 && (
            <p className="text-amber-600 dark:text-amber-400" data-testid="project-slack-overlap">
              Another automation also watches this channel ({data.overlaps?.join(", ")}). Turn it
              off so messages aren&apos;t answered twice.
            </p>
          )}
          {data.watcher && !data.watcher.checking_in && (
            <p
              className="text-amber-600 dark:text-amber-400"
              role="alert"
              data-testid="project-slack-watcher-quiet"
            >
              The channel watcher hasn&apos;t checked in{" "}
              {data.watcher.last_call_at !== null
                ? `since ${new Date(data.watcher.last_call_at * 1000).toLocaleString()}`
                : "since this server started tracking it"}
              , and{" "}
              {data.watcher.waiting === 1
                ? "1 post or reply waits"
                : `${data.watcher.waiting} posts or replies wait`}{" "}
              for it. It runs with the owner&apos;s Databricks login, so the usual fix is to run{" "}
              <code>databricks auth login --profile oss</code> where the watcher runs.
            </p>
          )}
          {data.automation_link && (
            <a
              href={data.automation_link}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 self-start text-xs underline underline-offset-2"
              data-testid="project-slack-automation-link"
            >
              Open the channel watcher
              <ExternalLinkIcon aria-hidden className="size-3" />
            </a>
          )}
          {canManage && (data.outbox ?? []).length > 0 && (
            <div className="flex flex-col gap-1.5 pt-1" data-testid="project-slack-outbox">
              <span className="text-muted-foreground font-medium">Not posted yet</span>
              <ul className="flex flex-col gap-1.5">
                {(data.outbox ?? []).map((item) => (
                  <li
                    key={item.id}
                    className="flex items-start justify-between gap-2 rounded-md border px-2 py-1.5"
                    data-testid="project-slack-outbox-item"
                  >
                    <span className="flex min-w-0 flex-col gap-0.5">
                      <span className="truncate">
                        {item.kind === "reply" ? "Reply: " : ""}
                        {item.preview}
                      </span>
                      <span
                        className={
                          outboxItemRefused(item) ? "text-destructive" : "text-muted-foreground"
                        }
                        data-testid="project-slack-outbox-note"
                      >
                        {item.note}
                      </span>
                    </span>
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      className="shrink-0"
                      loading={cancel.isPending && cancel.variables === item.id}
                      disabled={cancel.isPending}
                      aria-label={`Cancel: ${item.preview}`}
                      data-testid="project-slack-outbox-cancel"
                      onClick={() => cancel.mutate(item.id)}
                    >
                      Cancel
                    </Button>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {canManage && (
            <div className="flex gap-2 pt-1">
              <Button
                type="button"
                size="sm"
                variant="outline"
                loading={toggle.isPending}
                disabled={busy || settingUp}
                data-testid="project-slack-toggle"
                onClick={() => toggle.mutate(data.state === "disabled" || retry)}
              >
                {data.state === "disabled"
                  ? "Resume"
                  : retrying
                    ? "Retry now"
                    : retry
                      ? "Retry"
                      : "Pause"}
              </Button>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                loading={unlink.isPending}
                disabled={busy}
                data-testid="project-slack-unlink"
                onClick={() => unlink.mutate()}
              >
                Unlink
              </Button>
            </div>
          )}
        </div>
      )}
      {link.isSuccess && !data?.linked && !canManage && (
        <p className="text-muted-foreground text-sm">
          Not linked to a Slack channel. The project owner, a Manager or a product approver can link
          one.
        </p>
      )}
      {canManage && (
        <form onSubmit={onSubmit} className="flex flex-col gap-2" data-testid="project-slack-form">
          <Input
            value={channelLink}
            onChange={(event) => setChannelLink(event.target.value)}
            placeholder="Channel link from Slack (Copy link), e.g. https://example.slack.com/archives/C0456"
            aria-label="Slack channel link"
            data-testid="project-slack-channel-link"
          />
          <Input
            value={channelName}
            onChange={(event) => setChannelName(event.target.value)}
            placeholder="Channel name (optional)"
            aria-label="Slack channel name"
            data-testid="project-slack-channel-name"
          />
          <Button
            type="submit"
            size="sm"
            className="self-start"
            loading={save.isPending}
            disabled={busy || channelLink.trim() === ""}
            data-testid="project-slack-save"
          >
            {data?.linked ? "Change channel" : "Link channel"}
          </Button>
        </form>
      )}
      {failure !== undefined && (
        <p className="text-destructive text-sm" role="alert">
          {failure.message}
        </p>
      )}
    </section>
  );
}
