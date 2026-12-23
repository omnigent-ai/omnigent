import { useId, useState, type KeyboardEvent } from "react";
import { InfoIcon } from "lucide-react";
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type InfiniteData,
} from "@tanstack/react-query";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ConnectionRow, ConnectionList, ConnectionListState } from "./ConnectionRow";
import { ReplySettingsSection } from "./ReplySettingsFields";
import { factoryConnectionProviders, isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import {
  factoryKeys,
  getFactoryOptInSettings,
  linkSlackChannel,
  listSlackLinks,
  repairSlackManager,
  saveSlackReplySettings,
  setSlackWatcherPaused,
  unlinkSlackChannel,
  writeErrorMessage,
  type SlackLink,
  type WatcherAction,
  type FactorySettings,
  type SlackLinkInput,
  type SlackManagerRecovery,
} from "@/lib/factoryApi";
import { Link } from "@/lib/routing";
import { projectHomePath } from "@/projectHome/projectHomeNavigation";
import { ApiError } from "@/lib/sessionsApi";
import { useFactoryFeature } from "./useFactoryProject";

function slackChannelInput(value: string, teamInferred: boolean) {
  const link = value.trim();
  const client =
    /^https:\/\/app\.slack\.com\/client\/([TE][A-Z0-9]{2,30})\/([CG][A-Z0-9]{2,30})\/?(?:[?#].*)?$/i.exec(
      link,
    );
  if (client) {
    return {
      channel_id: client[2].toUpperCase(),
      team_id: client[1].toUpperCase(),
      teamInferred: true,
    };
  }
  const archive =
    /^https:\/\/(?:[a-z0-9-]+\.)+slack\.com\/archives\/([CG][A-Z0-9]{2,30})\/?(?:[?#].*)?$/i.exec(
      link,
    );
  return {
    channel_id: archive ? archive[1].toUpperCase() : value,
    ...(teamInferred ? { team_id: "", teamInferred: false } : {}),
  };
}

const deliveryLists = [
  [
    "unknown",
    "Sent, but the outcome is unknown. These aren’t resent; check the Lead’s threads:",
    "Deliveries with an unknown outcome",
  ],
  ["failed", "Refused by the Lead. These are retried for up to 24 hours:", "Refused deliveries"],
] as const;

function RepairNotice({ recovery }: { recovery: SlackManagerRecovery }) {
  return (
    <div className="mt-1 flex flex-col gap-1 text-xs text-muted-foreground" role="note">
      {!recovery.complete && (
        <p>
          Not a full recovery: Repair couldn’t read the old manager’s tracked threads and delivery
          records. The new manager started from {recovery.since ?? "the last hour"}. Check the
          Lead’s threads for anything it missed.
        </p>
      )}
      {recovery.older && (
        <p>Repair used a record saved by an earlier Repair, so a message may be forwarded twice.</p>
      )}
      {deliveryLists.map(([key, label, name]) =>
        recovery[key].length > 0 ? (
          <div key={key}>
            <p>{label}</p>
            <ul aria-label={name} className="list-disc pl-4">
              {recovery[key].map((title) => (
                <li key={title}>{title}</li>
              ))}
            </ul>
          </div>
        ) : null,
      )}
    </div>
  );
}

/** Mount Slack-link requests only while Factory is available to this project reader. */
export function FactorySlackLinksSettings({
  projectId,
  canManage,
  selectedId,
}: {
  projectId: string;
  canManage: boolean;
  selectedId?: string;
}) {
  const info = useServerInfo();
  const sharedFactoryOn = useFactoryFeature();
  const featureOn = canManage ? isFeatureEnabled(info, "factory") : sharedFactoryOn;
  return featureOn ? (
    <ProjectSlackLinksSettings
      projectId={projectId}
      canManage={canManage}
      selectedId={selectedId}
    />
  ) : null;
}

function ProjectSlackLinksSettings({
  projectId,
  canManage,
  selectedId,
}: {
  projectId: string;
  canManage: boolean;
  selectedId?: string;
}) {
  const settings = useQuery({
    queryKey: factoryKeys.optIn(projectId),
    queryFn: () => getFactoryOptInSettings(projectId),
    retry: false,
  });
  if (settings.isPending || (settings.isError && settings.data === undefined)) {
    return (
      <ConnectionListState
        pending={settings.isPending}
        error={settings.isError}
        retry={() => void settings.refetch()}
      />
    );
  }
  if (settings.data?.enabled !== true || settings.data.beta_available !== true) {
    return (
      <p role="status">
        Slack {canManage ? "channel management is" : "channels are"} unavailable for this project.
      </p>
    );
  }
  return (
    <EnabledSlackLinksSettings
      projectId={projectId}
      canManage={canManage}
      selectedId={selectedId}
    />
  );
}

function EnabledSlackLinksSettings({
  projectId,
  canManage,
  selectedId,
}: {
  projectId: string;
  canManage: boolean;
  selectedId?: string;
}) {
  const info = useServerInfo();
  const queryClient = useQueryClient();
  const linksKey = factoryKeys.slackLinks(projectId);
  const titleId = useId();
  const linkErrorId = useId();
  const linkNoticeId = useId();
  const [draft, setDraft] = useState({
    channel_id: "",
    team_id: "",
    channel_name: "",
    teamInferred: false,
  });
  const links = useInfiniteQuery({
    queryKey: linksKey,
    queryFn: ({ pageParam }) => {
      const current = queryClient.getQueryData<FactorySettings | null>(
        factoryKeys.optIn(projectId),
      );
      if (current?.enabled !== true || current.beta_available !== true) {
        const cached =
          queryClient.getQueryData<
            InfiniteData<Awaited<ReturnType<typeof listSlackLinks>>, string | null>
          >(linksKey);
        const pageIndex = cached?.pageParams.indexOf(pageParam) ?? -1;
        const cachedPage = pageIndex >= 0 ? cached?.pages[pageIndex] : undefined;
        if (cachedPage) return cachedPage;
        throw new Error("Slack links are unavailable while Factory is off");
      }
      return listSlackLinks(projectId, pageParam);
    },
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    retry: false,
    refetchOnWindowFocus: false,
    refetchInterval: (query) =>
      query.state.data?.pages.some((page) =>
        page.data.some((link) => link.manager_state === "starting"),
      )
        ? 15000
        : false,
  });
  const refresh = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: linksKey }),
      queryClient.invalidateQueries({ queryKey: factoryKeys.connections(projectId) }),
      queryClient.invalidateQueries({ queryKey: ["scheduled-tasks"] }),
      queryClient.invalidateQueries({ queryKey: ["scheduled-task"] }),
    ]);
  const desiredState = useMutation({
    mutationFn: ({ id, paused }: { id: string; paused: boolean }) =>
      setSlackWatcherPaused(projectId, id, paused),
    onSettled: refresh,
  });
  const link = useMutation({
    mutationFn: (submitted: SlackLinkInput) => linkSlackChannel(projectId, submitted),
    onSuccess: async (_created, submitted) => {
      await refresh();
      setDraft((current) =>
        current.channel_id.trim() === submitted.channel_id &&
        current.team_id.trim() === (submitted.team_id ?? "") &&
        current.channel_name.trim() === (submitted.channel_name ?? "")
          ? { channel_id: "", team_id: "", channel_name: "", teamInferred: false }
          : current,
      );
    },
  });
  const unlink = useMutation({
    mutationFn: async (linkId: string) => {
      try {
        return await unlinkSlackChannel(projectId, linkId);
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) return;
        throw error;
      }
    },
    onSettled: refresh,
  });
  const repair = useMutation({
    mutationFn: (linkId: string) => repairSlackManager(projectId, linkId),
    onSettled: refresh,
  });
  const currentLinks = links.data?.pages.flatMap((page) => page.data) ?? [];
  const canLink =
    canManage &&
    factoryConnectionProviders(info).includes("slack") &&
    links.isSuccess &&
    currentLinks.length === 0;
  const channelId = draft.channel_id.trim();
  const submit = () => {
    if (!canLink || !channelId || link.isPending) return;
    link.mutate({
      channel_id: channelId,
      ...(draft.team_id.trim() ? { team_id: draft.team_id.trim() } : {}),
      ...(draft.channel_name.trim() ? { channel_name: draft.channel_name.trim() } : {}),
    });
  };
  const linkOnEnter = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key !== "Enter" || isImeCompositionKeyEvent(event)) return;
    event.preventDefault();
    submit();
  };

  return (
    <section className="flex flex-col gap-3 border-t pt-4" aria-labelledby={titleId}>
      <h3 id={titleId} className="sr-only">
        Slack connections
      </h3>
      {canManage && currentLinks.length > 0 && (
        <p className="text-sm text-muted-foreground">
          Disconnect this channel to connect a different one.
        </p>
      )}
      <ConnectionList
        selectedId={selectedId}
        query={links}
        label="Slack connections"
        rows={currentLinks.map((current) => {
          const label = current.channel_name ? `#${current.channel_name}` : current.channel_id;
          return (
            <ConnectionRow
              key={current.id}
              label={label}
              {...slackConnectionStatus(current, canManage)}
              actions={
                canManage && (
                  <>
                    {current.desired_state && (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={desiredState.isPending || repair.isPending || unlink.isPending}
                        onClick={() =>
                          desiredState.mutate({
                            id: current.id,
                            paused: current.desired_state !== "paused",
                          })
                        }
                        aria-label={`${current.desired_state === "paused" ? "Resume" : "Pause"} ${label}`}
                      >
                        {current.desired_state === "paused" ? "Resume" : "Pause"}
                      </Button>
                    )}
                    {current.manager_state === "needs_repair" && (
                      <Button
                        type="button"
                        size="sm"
                        disabled={repair.isPending || unlink.isPending || desiredState.isPending}
                        onClick={() => repair.mutate(current.id)}
                        aria-label={`Repair ${label}`}
                      >
                        Repair
                      </Button>
                    )}
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={unlink.isPending || repair.isPending || desiredState.isPending}
                      onClick={() => unlink.mutate(current.id)}
                      aria-label={`Disconnect ${label}`}
                    >
                      Disconnect
                    </Button>
                  </>
                )
              }
            >
              <p>
                Channel: {current.channel_id}
                {current.team_id ? ` · ${current.team_id}` : ""}
              </p>
              {canManage && current.manager_reason && <p>{current.manager_reason}</p>}
              {canManage && current.manager_recovery && (
                <RepairNotice recovery={current.manager_recovery} />
              )}
              {canManage && current.manager_task_id && (
                <Link
                  to={`/tasks/${encodeURIComponent(current.manager_task_id)}`}
                  className="underline"
                >
                  Open watcher
                </Link>
              )}
              <ReplySettingsSection
                row={current}
                editable={canManage}
                label={label}
                queryKey={linksKey}
                save={(settings) => saveSlackReplySettings(projectId, current.id, settings)}
              />
            </ConnectionRow>
          );
        })}
      />
      {canManage && desiredState.isError && (
        <p role="alert" className="text-destructive text-sm">
          {writeErrorMessage(desiredState.error)}
        </p>
      )}
      {canManage && repair.isError && (
        <p role="alert" className="text-destructive text-sm">
          {writeErrorMessage(repair.error)}
        </p>
      )}
      {canManage && unlink.isError && (
        <p role="alert" className="text-destructive text-sm">
          {writeErrorMessage(unlink.error)}
        </p>
      )}

      {canLink && (
        <div className="grid gap-2 sm:grid-cols-2">
          <label className="flex flex-col gap-1 text-sm">
            <span>Channel link or ID</span>
            <Input
              value={draft.channel_id}
              onChange={(event) =>
                setDraft((current) => ({
                  ...current,
                  ...slackChannelInput(event.target.value, current.teamInferred),
                }))
              }
              placeholder="https://example.slack.com/archives/C0123ABCD"
              maxLength={512}
              onKeyDown={linkOnEnter}
              aria-describedby={link.isError ? linkErrorId : undefined}
            />
          </label>
          <label className="flex flex-col gap-1 text-sm">
            <span>Workspace ID (optional)</span>
            <Input
              value={draft.team_id}
              onChange={(event) =>
                setDraft((current) => ({
                  ...current,
                  team_id: event.target.value,
                  teamInferred: false,
                }))
              }
              placeholder="T0123ABCD"
              maxLength={32}
              onKeyDown={linkOnEnter}
              aria-describedby={link.isError ? linkErrorId : undefined}
            />
          </label>
          <label className="flex flex-col gap-1 text-sm sm:col-span-2">
            <span>Channel name (optional)</span>
            <Input
              value={draft.channel_name}
              onChange={(event) =>
                setDraft((current) => ({ ...current, channel_name: event.target.value }))
              }
              placeholder="project-updates"
              maxLength={80}
              onKeyDown={linkOnEnter}
              aria-describedby={link.isError ? linkErrorId : undefined}
            />
          </label>
        </div>
      )}
      {canLink && link.isError && (
        <p id={linkErrorId} role="alert" className="text-destructive text-sm">
          <LinkErrorMessage error={link.error} />
        </p>
      )}
      {canLink && (
        <>
          <Alert id={linkNoticeId} role="note" className="bg-muted/50">
            <InfoIcon />
            <AlertDescription>
              Anyone who can see this project’s board can open its Lead session and read the Slack
              messages it receives from this channel, including who sent them. The bot forwards
              messages that @mention it, and replies in those threads.
            </AlertDescription>
          </Alert>
          <div>
            <Button
              type="button"
              size="sm"
              disabled={!channelId}
              loading={link.isPending}
              onClick={submit}
              aria-describedby={linkNoticeId}
            >
              Link channel
            </Button>
          </div>
        </>
      )}
    </section>
  );
}

/** Slack still reports manager state instead of separate watcher health. */
function slackConnectionStatus(link: SlackLink, canManage: boolean) {
  return {
    state: link.desired_state ?? link.manager_state ?? "unknown",
    health:
      link.manager_state === "active" || link.manager_state === "paused"
        ? "healthy"
        : link.manager_state,
    action:
      canManage && link.manager_state === "needs_repair"
        ? ("repair_watcher" as WatcherAction)
        : undefined,
  };
}

/** A link conflict's message, with the holding project's name linked when the server says which. */
function LinkErrorMessage({ error }: { error: unknown }) {
  const text = writeErrorMessage(error);
  const holder = error instanceof ApiError ? error.responseDetails?.holder_project : undefined;
  if (holder === null || typeof holder !== "object") return text;
  const { id, name } = holder as { id?: unknown; name?: unknown };
  const at = typeof name === "string" && name ? text.indexOf(name) : -1;
  if (typeof id !== "string" || typeof name !== "string" || at < 0) return text;
  return (
    <>
      {text.slice(0, at)}
      <Link to={projectHomePath(name, id)} className="underline">
        {name}
      </Link>
      {text.slice(at + name.length)}
    </>
  );
}
