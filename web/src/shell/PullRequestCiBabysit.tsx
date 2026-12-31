import { useState, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { BotIcon, CircleAlertIcon, RadioIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Popover,
  PopoverContent,
  PopoverDescription,
  PopoverHeader,
  PopoverTitle,
  PopoverTrigger,
} from "@/components/ui/popover";
import { useCanChangePullRequests } from "@/hooks/usePermissions";
import { useSession } from "@/hooks/useSession";
import { apiErrorFromResponse } from "@/lib/apiError";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { authenticatedFetch } from "@/lib/identity";
import { isLastingRefusal } from "@/lib/queryRetry";
import { sessionTakesSavedTimers } from "@/lib/sessionTimersApi";

interface WatchStatus {
  state: "off" | "watching" | "cooldown" | "paused";
  wakes: number;
  last_head: string | null;
}

export function ChecksHeading({
  id,
  className,
  action,
}: {
  id?: string;
  className: string;
  action: ReactNode;
}) {
  const heading = (
    <h3 id={id} className={className}>
      Checks
    </h3>
  );
  return action ? (
    <div className="flex flex-wrap items-center justify-between gap-2">
      {heading}
      {action}
    </div>
  ) : (
    heading
  );
}

interface Target {
  sessionId: string;
  url: string;
  number: number;
  draft: boolean;
}

interface Overview {
  provider: string | null;
  selected_pr_url?: string;
  auth: { selected_account: string | null };
  owner_only_changes?: boolean;
  read_only?: boolean;
  pr?: {
    number: number;
    author: string | null;
    url: string;
    state: string;
    is_draft: boolean;
    checks_supported?: boolean;
  } | null;
}

/** Both PR layouts use the machine's selected account for this repository. */
export function useCiBabysitAction(sessionId: string, info: Overview | undefined): ReactNode {
  const enabled = isFeatureEnabled(useServerInfo(), "ci_babysit");
  const pr = info?.pr;
  if (
    !enabled ||
    !pr ||
    info.provider !== "github" ||
    info.owner_only_changes ||
    info.read_only ||
    info.selected_pr_url !== pr.url ||
    pr.state !== "OPEN" ||
    pr.checks_supported === false ||
    !pr.author ||
    pr.author.toLowerCase() !== info.auth.selected_account?.toLowerCase()
  )
    return null;
  return (
    <OwnerAction
      key={JSON.stringify([sessionId, pr.url])}
      sessionId={sessionId}
      url={pr.url}
      number={pr.number}
      draft={pr.is_draft}
    />
  );
}

function OwnerAction(target: Target) {
  const canChange = useCanChangePullRequests(target.sessionId);
  const { session } = useSession(target.sessionId);
  if (!canChange || !session || session.archived || !sessionTakesSavedTimers(session)) return null;
  return <CiBabysitButton {...target} />;
}

async function watchStatus(
  target: Target,
  options: { signal: AbortSignal } | { enabled: boolean },
) {
  const path = `/v1/sessions/${encodeURIComponent(target.sessionId)}/pull-requests/ci-babysit`;
  const url = target.url;
  const response =
    "enabled" in options
      ? await authenticatedFetch(path, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url, enabled: options.enabled }),
          retryRateLimited: true,
          replaces: `${path}:${url}`,
        })
      : await authenticatedFetch(`${path}?${new URLSearchParams({ url })}`, {
          signal: options.signal,
        });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as WatchStatus;
}

function CiBabysitButton(target: Target) {
  const [open, setOpen] = useState(false);
  const queryClient = useQueryClient();
  const queryKey = ["ci-babysit", target.sessionId, target.url];
  const status = useQuery({
    queryKey,
    queryFn: ({ signal }) => watchStatus(target, { signal }),
    refetchOnWindowFocus: true,
    refetchInterval: (query) => {
      if (isLastingRefusal(query.state.error)) return false;
      const state = query.state.data?.state;
      return state === "watching" || state === "cooldown" ? (open ? 15_000 : 120_000) : false;
    },
  });
  const change = useMutation({
    mutationFn: (enabled: boolean) => watchStatus(target, { enabled }),
    onMutate: () => queryClient.cancelQueries({ queryKey }),
    onSuccess: async (value) => {
      await queryClient.cancelQueries({ queryKey });
      queryClient.setQueryData(queryKey, value);
      setOpen(false);
    },
    // A lost reply can follow a saved change. Read the server's choice before another attempt.
    onError: () => queryClient.invalidateQueries({ queryKey }),
  });
  if (isLastingRefusal(status.error)) return null;
  const watch = status.data;
  const paused = watch?.state === "paused";
  const active = watch?.state === "watching" || watch?.state === "cooldown";
  const label = paused ? "Babysitting paused" : active ? "Babysitting CI" : "Babysit CI";
  const Icon = paused || status.isError ? CircleAlertIcon : active ? RadioIcon : BotIcon;

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (!next && !change.isPending) change.reset();
        if (next && status.isStale && !change.isPending) void status.refetch();
      }}
    >
      <PopoverTrigger asChild>
        <Button
          type="button"
          size="sm"
          variant="outline"
          loading={status.isPending}
          componentId="github.ci-babysit"
        >
          <Icon
            aria-hidden
            data-icon="inline-start"
            className={active ? "text-status-green" : undefined}
          />
          {label}
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        aria-label={`CI babysitting for #${target.number}`}
        className="w-80 max-w-[calc(100vw-2rem)] gap-3 p-4"
      >
        <PopoverHeader className="gap-1.5">
          <PopoverTitle>CI babysitting for #{target.number}</PopoverTitle>
          <PopoverDescription>
            If CI fails, the agent can retry a flaky job or test and push a fix using this session’s
            permissions.
          </PopoverDescription>
        </PopoverHeader>
        <p className="text-xs text-muted-foreground">
          {target.draft ? "Monitoring starts when this draft is ready for review. " : null}
          Omnigent checks every 2 minutes while the machine is online, even with this tab closed.
          Limit of 6 agent turns per hour and 30 per watch.
        </p>
        {watch && watch.wakes > 0 && (
          <p className="text-xs" role="status">
            {watch.wakes} {watch.wakes === 1 ? "agent turn" : "agent turns"}
            {watch.last_head && (
              <>
                {" "}
                · Last on <code>{watch.last_head.slice(0, 7)}</code>
              </>
            )}
          </p>
        )}
        {watch?.state === "cooldown" && (
          <p role="status">Hourly limit reached. Monitoring will resume automatically.</p>
        )}
        {paused && (
          <p role="status">This watch has paused. Restart it to check for failures again.</p>
        )}
        {change.isError && (
          <p role="alert" className="text-destructive">
            {change.error.message}
          </p>
        )}
        {status.isError && (
          <p role="alert" className="text-destructive">
            Couldn’t check the watch. {status.error.message}
          </p>
        )}
        <div className="flex flex-wrap justify-end gap-2">
          {status.isError ? (
            <Button
              type="button"
              size="sm"
              variant="outline"
              loading={status.isFetching}
              onClick={() => void status.refetch()}
            >
              Try again
            </Button>
          ) : (
            <>
              {(active || paused) && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  loading={change.isPending && !change.variables}
                  disabled={change.isPending}
                  onClick={() => change.mutate(false)}
                >
                  Stop babysitting
                </Button>
              )}
              {!active && (
                <Button
                  type="button"
                  size="sm"
                  loading={change.isPending && change.variables}
                  disabled={!watch || change.isPending}
                  onClick={() => change.mutate(true)}
                >
                  {paused ? "Restart" : "Start babysitting"}
                </Button>
              )}
            </>
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
}
