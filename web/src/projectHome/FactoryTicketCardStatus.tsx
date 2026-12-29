import {
  createContext,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ComponentProps,
  type ReactNode,
} from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { BotIcon, CircleDashedIcon, HourglassIcon } from "lucide-react";
import { AvatarStack } from "@/components/PresenceAvatars";
import { RunningDot } from "@/components/RunningDot";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { Link } from "@/lib/routing";
import {
  commentOnTicket,
  factoryKeys,
  type TicketAsk,
  type TicketCardStatus,
} from "@/lib/factoryApi";
import { getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import { nativeCodingAgentForAgentName } from "@/lib/nativeCodingAgents";
import { relativeTime } from "@/lib/relativeTime";
import { cn } from "@/lib/utils";
import {
  FactoryCachedHarnessLabel,
  FactoryHarnessIcon,
  useCachedFactoryHarness,
} from "./FactoryHarnessLabel";
import { FactoryAvatar } from "./FactoryAvatar";
import {
  askAttentionText,
  askAudience,
  askNeedsViewer,
  waitingOnText,
} from "./factoryTicketDecision";
import { CARD_TOOLTIP_GUARDS } from "./FactoryTicketLabelControls";
import { apiRoleId, defaultAssigneeRoleId, personName } from "./factoryTicketLabels";
import { useFactoryIdentities } from "./FactoryTicketRoles";
import { useOwnerSettingsPush } from "./useTicketActivityPush";

const REFRESH_MS = 30_000;
const EXPIRE_MS = 60_000;
const STALL_MS = 30 * 60_000;
const NO_WORKING_AGENTS = { stale: false, workingId: undefined };
const CardStatusContext = createContext({
  enabled: false,
  viewerId: null as string | null,
  projectId: "",
  canEdit: false,
});
function createCardStatusClock(now: number) {
  const listeners = new Set<() => void>();
  return {
    now,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    tick(current: number) {
      this.now = current;
      listeners.forEach((listener) => listener());
    },
  };
}

const CardStatusClock = createContext(createCardStatusClock(0));

// Compare rendered values, including mount decisions, while every card still sees each tick.
function useCardClock<T>(
  select: (now: number) => T,
  equal: (previous: T, next: T) => boolean = Object.is,
): T {
  const clock = useContext(CardStatusClock);
  const cached = useRef<{ value: T } | null>(null);
  const snapshot = () => {
    const value = select(clock.now);
    if (cached.current === null || !equal(cached.current.value, value)) cached.current = { value };
    return cached.current.value;
  };
  return useSyncExternalStore(clock.subscribe, snapshot, snapshot);
}
export const useCardStatus = () => useContext(CardStatusContext);

/** One clock ages status and refreshes active board queries, excluding status-free search. */
export function CardStatusProvider({
  projectId,
  enabled,
  visible,
  canEdit = false,
  refreshSettings = false,
  watchSettings = false,
  children,
}: {
  projectId: string;
  enabled: boolean;
  visible: boolean;
  /** The viewer's board edit permission; a viewer who can't edit can't post a Wake comment. */
  canEdit?: boolean;
  /** Also re-read the project's settings on each refresh, for a change made by an agent. */
  refreshSettings?: boolean;
  /** Owner only: keep the settings connection open so a pushed change re-reads settings. */
  watchSettings?: boolean;
  children: ReactNode;
}) {
  const client = useQueryClient();
  useOwnerSettingsPush(projectId, watchSettings && visible);
  const [clock] = useState(() => createCardStatusClock(Date.now()));
  // The shell resolves identity; subscribing here adds no identity request when beta is off.
  const viewerId = useSyncExternalStore(subscribeIdentity, getCurrentUserId, () => null);
  const refreshedAt = useRef(Date.now());
  useEffect(() => {
    if (!enabled) return;
    const tick = () => {
      if (!visible || document.visibilityState === "hidden") return;
      const current = Date.now();
      clock.tick(current);
      if (current - refreshedAt.current >= REFRESH_MS) {
        refreshedAt.current = current;
        void client.refetchQueries(
          {
            queryKey: factoryKeys.board(projectId),
            type: "active",
            predicate: (query) =>
              query.queryKey[factoryKeys.boardView(projectId, null, {}).length] !== "search",
          },
          { cancelRefetch: false },
        );
        if (refreshSettings) {
          void client.refetchQueries(
            { queryKey: factoryKeys.settings(projectId), type: "active" },
            { cancelRefetch: false },
          );
        }
      }
    };
    tick();
    const timer = window.setInterval(tick, 1000);
    document.addEventListener("visibilitychange", tick);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [client, projectId, enabled, visible, refreshSettings, clock]);
  const value = useMemo(
    () => ({ enabled, viewerId, projectId, canEdit }),
    [enabled, viewerId, projectId, canEdit],
  );
  return (
    <CardStatusContext.Provider value={value}>
      <CardStatusClock.Provider value={clock}>{children}</CardStatusClock.Provider>
    </CardStatusContext.Provider>
  );
}

function elapsedSinceReceipt(status: TicketCardStatus, now: number): number {
  return Math.max(0, now - (status.receivedAt ?? now));
}

function waitText(
  wait: NonNullable<TicketCardStatus["wait"]>,
  serverNow: number,
  viewerId: string | null,
  ask: TicketAsk | null | undefined,
): string {
  if (wait.kind === "person") {
    const personAsk = ask ?? { reason: "question", question: null, responders: wait.responders };
    const audience = askAudience(personAsk, viewerId);
    return audience.kind === "none"
      ? askAttentionText(personAsk, viewerId)
      : waitingOnText(audience);
  }
  if (wait.kind === "sign_off") {
    if (wait.reason === "product-ok") return "Waiting on product approval";
    if (wait.reason === "risk-ok") return "Waiting on risk approval";
    if (wait.reason === "owner-ok") return "Waiting on owner approval";
  }
  if (wait.kind === "until" && wait.until !== null && Number.isFinite(wait.until)) {
    return wait.until * 1000 <= serverNow
      ? "Wait time reached"
      : `Waiting until ${new Date(wait.until * 1000).toLocaleString()}`;
  }
  return "Waiting";
}

function isStale(status: TicketCardStatus, now: number): boolean {
  return now - (status.receivedAt ?? status.observed_at * 1000) >= EXPIRE_MS;
}

function promptWaitText(
  status: TicketCardStatus | null | undefined,
  ask?: TicketAsk | null,
): string | null {
  return !ask &&
    status?.wait?.kind !== "person" &&
    status?.agents?.some((agent) => agent.state === "waiting on a prompt")
    ? "Waiting on a prompt"
    : null;
}

/** Prompt waits persist like other non-running agent states until the next board read. */
export function TicketCardPromptWait({
  status,
  ask,
}: {
  status: TicketCardStatus | null | undefined;
  ask?: TicketAsk | null;
}) {
  const { enabled } = useCardStatus();
  const text = enabled ? promptWaitText(status, ask) : null;
  return text ? (
    <span className="flex min-w-0 items-center gap-2 text-xs text-muted-foreground">
      <span className="min-w-0 flex-1 truncate">{text}</span>
    </span>
  ) : null;
}

/** The card's wait, as one line; its sessions' activity is the corner mark. */
export function TicketCardStatusLine({
  status,
  ask,
  waitChip,
}: {
  status: TicketCardStatus | null | undefined;
  ask?: TicketAsk | null;
  /** The card's needs-human chip already names who it waits on: always, or on coarse pointers. */
  waitChip?: "shown" | "coarse";
}) {
  const { enabled, viewerId } = useCardStatus();
  const personWait = status?.wait?.kind === "person";
  const text = useCardClock((now) => {
    if (!enabled || !status?.wait) return null;
    // The card's hand mark already says the ticket waits on the viewer.
    if (personWait && (askNeedsViewer(ask, viewerId) || waitChip === "shown")) return null;
    const serverNow = status.observed_at * 1000 + elapsedSinceReceipt(status, now);
    return waitText(status.wait, serverNow, viewerId, ask);
  });
  if (text === null) return null;
  return (
    <span
      data-testid="factory-card-status"
      className={cn(
        "flex min-w-0 items-center gap-2 text-xs text-muted-foreground",
        personWait && waitChip === "coarse" && "pointer-coarse:hidden",
      )}
    >
      <span data-testid="factory-card-status-text" className="min-w-0 flex-1 truncate">
        {text}
      </span>
    </span>
  );
}

/** How long the card's stall clock has run, once it's past its limit with no linked agent running. */
export function stalledFor(
  status: TicketCardStatus | null | undefined,
  now: number,
): string | null {
  const stall = status?.stall;
  // The server withholds the clock while any linked session may still be working.
  if (!status || !stall || isStale(status, now)) return null;
  const serverNow = status.observed_at * 1000 + elapsedSinceReceipt(status, now);
  if (serverNow / 1000 - stall.idle_since < stall.after_s) return null;
  return relativeTime(stall.idle_since * 1000, serverNow);
}

/**
 * Whether a router name can be @-mentioned: the ticket notification resolver blanks inline
 * code, so a name with a backtick (or a line break) never resolves to its role, and it
 * case-folds names, so one whose letters change or grow when folded (such as "ß" or "İ")
 * never matches.
 */
export function routerMentionable(name: string): boolean {
  // A case round trip that keeps every letter and the length stands in for Python's casefold.
  const lower = name.toLowerCase();
  const roundTrips = (text: string) => text.toUpperCase().toLowerCase() === lower;
  return (
    !/[`\r\n]/.test(name) && lower.length === name.length && roundTrips(name) && roundTrips(lower)
  );
}

/**
 * The form the server's mention matcher compares names in: two roles whose names share it
 * compete for one @-mention, and the earlier one can take it.
 */
function mentionForm(name: string): string {
  return name.normalize("NFKC").toLowerCase().replace(/ı/g, "i");
}

/** The card's stall note and Wake the Lead; shown only while the card reads as stalled. */
export function TicketCardStall({
  ticketId,
  status,
  descriptionId,
}: {
  ticketId: string;
  status: TicketCardStatus | null | undefined;
  descriptionId?: string;
}) {
  const { enabled, projectId, canEdit } = useCardStatus();
  const idleFor = useCardClock((now) => (enabled ? stalledFor(status, now) : null));
  if (idleFor === null) return null;
  return (
    <StalledNote
      projectId={projectId}
      ticketId={ticketId}
      idleFor={idleFor}
      canEdit={canEdit}
      descriptionId={descriptionId}
    />
  );
}

function StalledNote({
  projectId,
  ticketId,
  idleFor,
  canEdit,
  descriptionId,
}: {
  projectId: string;
  ticketId: string;
  idleFor: string;
  canEdit: boolean;
  descriptionId?: string;
}) {
  const queryClient = useQueryClient();
  const identities = useFactoryIdentities(projectId);
  // Pending state arrives a tick late, so a second click in that gap reads this instead.
  const sent = useRef(false);
  const routerId = defaultAssigneeRoleId(identities.data?.router_identity_id);
  // A comment @mentions the router by its role name, so Wake waits for that name to load.
  // A failed refresh may leave an old router cached, so Wake stays off until a read works.
  const router = identities.isError
    ? null
    : identities.data?.data.find((identity) => identity.id === routerId);
  const routerName = router?.name ?? null;
  const noSession = router?.active_session_id === null;
  const who = routerName === null ? "" : routerName === "Lead" ? "the Lead" : routerName;
  // Another role whose name the matcher can't tell apart would take the router's mention.
  const shared =
    routerName !== null &&
    (identities.data?.data ?? []).some(
      (identity) =>
        identity.id !== routerId && mentionForm(identity.name) === mentionForm(routerName),
    );
  const mentionable = routerName !== null && routerMentionable(routerName) && !shared;
  const wake = useMutation({
    mutationFn: (name: string) =>
      commentOnTicket(
        projectId,
        ticketId,
        // The router's name stands alone on its line, so the mention can't run into prose.
        `@${name}\nWake from the board: this ticket has had no one on it for ${idleFor}. ` +
          "Please find out why and get it moving.",
      ),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: factoryKeys.board(projectId) }),
    onError: () => {
      sent.current = false;
    },
  });
  return (
    <span
      data-testid="factory-card-stall"
      className="flex min-w-0 flex-wrap items-center gap-2 text-xs"
    >
      <span
        id={descriptionId}
        className="min-w-0 flex-1 truncate font-medium text-amber-800 dark:text-amber-300"
      >
        {`Stalled · no one on this for ${idleFor}`}
      </span>
      {noSession ? (
        <span className="text-muted-foreground">{routerName} has no active session</span>
      ) : wake.isSuccess ? (
        <span className="text-muted-foreground">{`Wake sent to ${who}`}</span>
      ) : (
        <Button
          // A press here is the button's, not the start of a card drag.
          {...CARD_TOOLTIP_GUARDS}
          size="sm"
          variant="outline"
          disabled={!canEdit || !mentionable || wake.isPending}
          title={
            !canEdit
              ? "You can view this board but not comment on it"
              : routerName === null
                ? "Loading the project's router"
                : mentionable
                  ? `Ask ${who} to find out why and get this moving`
                  : "This router's name can't be mentioned in a comment"
          }
          onClick={(event) => {
            event.preventDefault();
            event.stopPropagation();
            if (!canEdit || sent.current || routerName === null || !mentionable) return;
            sent.current = true;
            wake.mutate(routerName);
          }}
        >
          {mentionable ? `Wake ${who}` : "Wake"}
        </Button>
      )}
      {identities.isError && (
        <span role="alert" className="w-full text-destructive">
          Couldn't load the project's router, so Wake is unavailable.{" "}
          <Button
            {...CARD_TOOLTIP_GUARDS}
            size="sm"
            variant="ghost"
            onClick={(event) => {
              event.preventDefault();
              event.stopPropagation();
              void identities.refetch();
            }}
          >
            Retry
          </Button>
        </span>
      )}
      {!noSession && routerName !== null && !mentionable && (
        <span className="w-full text-muted-foreground">
          Wake is unavailable: a comment can't @-mention this router's name.
        </span>
      )}
      {wake.isError && (
        <span role="alert" className="w-full text-destructive">
          {`Couldn't wake ${who}: ${wake.error.message}`}
        </span>
      )}
    </span>
  );
}

/** A linked session's name, "Untitled session" when it has none, or null when it's hidden. */
function sessionName(row: { name?: string | null; redacted?: boolean }): string | null {
  // Older servers send no flag, so their null names stay hidden.
  return (
    nativeCodingAgentForAgentName(row.name)?.displayName ??
    (row.name || (row.redacted === false ? "Untitled session" : null))
  );
}

/**
 * A readable linked session's cached harness icon, else a neutral bot.
 * The filled, opaque disc still reads as an avatar when the stack half-covers it.
 */
function SessionPlaceholderAvatar({ children }: { children?: ReactNode }) {
  return (
    <Avatar
      aria-hidden
      data-testid="factory-session-placeholder"
      className="size-5 bg-card-solid after:hidden"
    >
      <AvatarFallback className="bg-muted-foreground/15 text-muted-foreground">
        {children ?? <BotIcon aria-hidden className="size-3" />}
      </AvatarFallback>
    </Avatar>
  );
}

function TicketAgentAvatar({ agent }: { agent: NonNullable<TicketCardStatus["agents"]>[number] }) {
  // Older servers leave out the role, so a named session keeps its initials.
  const role = agent.identity_id !== null && !!agent.name;
  // A session the card hides never consults its cached harness, as in its other labels.
  const harness = useCachedFactoryHarness(
    role || sessionName(agent) === null ? null : agent.session_id,
  );
  return role ? (
    <FactoryAvatar
      name={sessionName(agent)!}
      colorKey={agent.identity_id ? apiRoleId(agent.identity_id) : undefined}
    />
  ) : (
    <SessionPlaceholderAvatar>
      {harness && <FactoryHarnessIcon agent={harness.agent} className="size-3" />}
    </SessionPlaceholderAvatar>
  );
}

export interface CardActivity {
  /** A session working, every working one gone quiet, or facts too old or unclear to tell. */
  kind: "running" | "stalled" | "unknown";
  lines: { id: string; title: string; detail?: string; stalled?: boolean }[];
}

function sameActivity(previous: CardActivity | null, next: CardActivity | null): boolean {
  return (
    previous === next ||
    (previous !== null &&
      next !== null &&
      previous.kind === next.kind &&
      previous.lines.length === next.lines.length &&
      previous.lines.every((line, index) => {
        const other = next.lines[index];
        return (
          line.id === other.id &&
          line.title === other.title &&
          line.detail === other.detail &&
          line.stalled === other.stalled
        );
      }))
  );
}

/** What the card's corner mark says about its linked sessions, from recorded facts only. */
export function cardActivity(status: TicketCardStatus, now: number): CardActivity | null {
  const agents = status.agents;
  const running = agents?.filter((agent) => agent.state === "running") ?? [];
  const elapsed = elapsedSinceReceipt(status, now);
  if (running.length > 0 && !isStale(status, now)) {
    const lines = running.map((agent) => {
      const name = sessionName(agent) ?? "Linked session";
      if (agent.last_update === null)
        return { id: agent.session_id, title: `${name} · working`, stalled: false };
      const age = Math.max(0, (status.observed_at - agent.last_update) * 1000) + elapsed;
      if (age >= STALL_MS)
        return {
          id: agent.session_id,
          title: `${name} · possibly stalled`,
          detail: `No recorded session update for ${Math.floor(age / 60_000)} min`,
          stalled: true,
        };
      return {
        id: agent.session_id,
        title: `${name} · working`,
        detail: `Last update ${new Date(agent.last_update * 1000).toLocaleString()}`,
        stalled: false,
      };
    });
    return {
      kind: lines.every((line) => line.stalled) ? "stalled" : "running",
      lines,
    };
  }
  if (
    running.length > 0 ||
    agents === null ||
    agents.some((agent) => !["idle", "archived"].includes(agent.state))
  ) {
    return { kind: "unknown", lines: [{ id: "unknown", title: "Session activity unknown" }] };
  }
  return null;
}

function activityLabel(activity: CardActivity | null): string | undefined {
  return activity?.lines
    .map((line) => (line.detail ? `${line.title}, ${line.detail}` : line.title))
    .join(". ");
}

/** A bounded list of readable linked sessions, shared by card metadata and tooltips. */
function cardAgentsText(status: TicketCardStatus | null | undefined): string | null {
  const readableNames = status?.agents?.flatMap((agent) => sessionName(agent) ?? []);
  const names = readableNames?.slice(0, 3);
  const total = status?.agents_total ?? readableNames?.length ?? 0;
  const capped = status?.agents_total_capped === true;
  const remaining = Math.max(0, total - (names?.length ?? 0));
  const more =
    remaining > 0 ? ` and ${remaining}${capped ? "+" : ""} more` : capped ? " and more" : "";
  return total > 0
    ? `Agents (${total}${capped ? "+" : ""})${names?.length ? `: ${names.join(", ")}${more}` : ""}`
    : null;
}

/** The link's hover summary and rendered status descriptions, aged by the board's clock. */
export function useCardLinkMetadata(
  ownerId: string | null | undefined,
  status: TicketCardStatus | null | undefined,
  activityMark: boolean,
  ask?: TicketAsk | null,
): { title: string | undefined; statusParts: string[] } {
  const { enabled, viewerId } = useCardStatus();
  const select = useMemo(() => {
    const read = (now: number) => {
      const activity =
        enabled && status && activityMark ? activityLabel(cardActivity(status, now)) : null;
      const agents = enabled ? cardAgentsText(status) : null;
      const wait =
        enabled && status?.wait
          ? waitText(
              status.wait,
              status.observed_at * 1000 + elapsedSinceReceipt(status, now),
              viewerId,
              ask,
            )
          : null;
      const promptWait = enabled ? promptWaitText(status, ask) : null;
      const lines = [
        ownerId ? `Owner: ${personName(ownerId)}` : null,
        activity,
        wait,
        promptWait,
        agents,
      ].filter(Boolean);
      const statusParts = [
        activity && "activity",
        enabled && status?.wait && !(status.wait.kind === "person" && ask) && "status",
        promptWait && "prompt",
        enabled && stalledFor(status, now) !== null && "stall",
        enabled && status?.agents_total != null && status.agents_total > 0 && "agents",
      ].filter((part): part is string => typeof part === "string");
      return { title: lines.length ? lines.join("\n") : undefined, statusParts };
    };
    // A card without waits, stalls or sessions has no clock-dependent link metadata.
    if (!enabled || (!status?.wait && !status?.stall && !status?.agents?.length)) {
      const value = read(0);
      return () => value;
    }
    return read;
  }, [enabled, viewerId, ownerId, status, activityMark, ask]);
  return useCardClock(
    select,
    (previous, next) =>
      previous.title === next.title &&
      previous.statusParts.length === next.statusParts.length &&
      previous.statusParts.every((part, index) => part === next.statusParts[index]),
  );
}

/** The linked sessions' activity mark; its label is also in the card's description and title. */
export function TicketCardActivity({ status }: { status: TicketCardStatus | null | undefined }) {
  const { enabled } = useCardStatus();
  const activity = useCardClock(
    (now) => (enabled && status && status.agents?.length !== 0 ? cardActivity(status, now) : null),
    sameActivity,
  );
  if (!activity) return null;
  const label = activityLabel(activity);
  return (
    <span
      role="img"
      aria-label={label}
      data-testid="factory-card-activity"
      data-activity={activity.kind}
      className="inline-flex size-4 shrink-0 items-center justify-center"
    >
      {activity.kind === "running" ? (
        <RunningDot className="size-3.5" />
      ) : activity.kind === "stalled" ? (
        <HourglassIcon aria-hidden className="size-3.5 text-amber-600 dark:text-amber-400" />
      ) : (
        <CircleDashedIcon aria-hidden className="size-3.5 text-muted-foreground" />
      )}
      <span className="sr-only">{label}</span>
    </span>
  );
}

/** The footer's linked agents, with a hover summary and the card's description. */
export function TicketCardAgents({
  status,
  ask,
  activityMark = true,
  linkProps,
}: {
  /** The card's link: with it the stack opens the ticket and shows the agents on hover. */
  linkProps?: Omit<ComponentProps<typeof Link>, "ref" | "title">;
  status: TicketCardStatus | null | undefined;
  ask?: TicketAsk | null;
  /** The card shows its activity mark, whose label names each working session. */
  activityMark?: boolean;
}) {
  const { enabled } = useCardStatus();
  const { stale, workingId } = useCardClock(
    (now) => {
      if (!enabled || !status || status.agents_total === null || status.agents_total < 1)
        return NO_WORKING_AGENTS;
      const activity = cardActivity(status, now);
      return {
        stale: status.agents?.some((agent) => agent.state === "running")
          ? isStale(status, now)
          : false,
        workingId: status.agents?.find(
          (agent) =>
            sessionName(agent) !== null &&
            activity?.lines.some((line) => line.id === agent.session_id && line.stalled === false),
        )?.session_id,
      };
    },
    (previous, next) => previous.stale === next.stale && previous.workingId === next.workingId,
  );
  if (!enabled || !status) return null;
  const total = status.agents_total;
  if (total === null || total < 1) return null;
  const capped = status.agents_total_capped === true;
  const count = `${total}${capped ? "+" : ""} ${total === 1 ? "agent" : "agents"}`;
  const agents = status.agents;
  const named = (agents ?? []).flatMap((agent) => {
    const name = sessionName(agent);
    return name !== null ? [{ ...agent, name }] : [];
  });
  const avatars = agents?.length
    ? agents.map((agent) => ({
        id: agent.session_id,
        name: sessionName(agent) ?? "Linked session",
        avatar: <TicketAgentAvatar agent={agent} />,
      }))
    : [{ id: "placeholder", name: "Linked session", avatar: <SessionPlaceholderAvatar /> }];
  const working = named.find((agent) => agent.session_id === workingId);
  const stack = (
    <span
      className={cn(
        "inline-flex shrink-0 items-center",
        linkProps && "pointer-events-auto relative z-10",
      )}
    >
      <AvatarStack
        overlap
        aria-hidden
        data-testid="factory-card-agents"
        overflowTestId="factory-card-agents-more"
        countClassName="size-5 w-auto min-w-5 px-0.5 text-[0.5625rem] font-semibold"
        items={avatars}
        more={Math.max(0, total - avatars.length)}
        tooltip={false}
      />
      {linkProps && (
        <Link
          {...linkProps}
          aria-hidden
          tabIndex={-1}
          className="pointer-events-auto absolute inset-0 z-10"
        />
      )}
    </span>
  );
  return (
    <span className="flex min-w-0 items-center gap-1 tabular-nums">
      {working && (
        <span
          aria-hidden
          className="inline-flex min-w-0 items-center gap-1 truncate text-xs text-muted-foreground"
        >
          <FactoryCachedHarnessLabel sessionId={working.session_id} working />
        </span>
      )}
      {linkProps ? (
        <TooltipProvider delayDuration={0}>
          <Tooltip>
            <TooltipTrigger asChild>{stack}</TooltipTrigger>
            <TooltipContent
              {...CARD_TOOLTIP_GUARDS}
              className="max-w-72 whitespace-pre-wrap wrap-anywhere"
            >
              {cardAgentsText(status)}
            </TooltipContent>
          </Tooltip>
        </TooltipProvider>
      ) : (
        stack
      )}
      <span className="sr-only">
        {`${count}. `}
        {agents?.map((agent) => {
          if (agent.state === "unknown") return "Session activity unknown. ";
          // The corner mark already names each working session and its last update.
          const describedByMark = activityMark && agent.state === "running" && !stale;
          if (describedByMark) return null;
          const state =
            stale && agent.state === "running" ? "Session activity unknown" : agent.state;
          // The status line covers the wait; keep the session's name and last update here.
          const describedByLine =
            agent.state === "waiting on a prompt" && promptWaitText(status, ask);
          const name = sessionName(agent);
          return (
            <span key={agent.session_id}>
              {`${name ?? "Linked session"}${describedByLine ? "" : `: ${state}`}. ${agent.last_update !== null ? `Last recorded session update: ${new Date(agent.last_update * 1000).toLocaleString()}. ` : ""}`}
              <FactoryCachedHarnessLabel
                sessionId={name === null ? null : agent.session_id}
                hideIfName={name ?? undefined}
                textOnly
              />{" "}
            </span>
          );
        })}
      </span>
    </span>
  );
}
