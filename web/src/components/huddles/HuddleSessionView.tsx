import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircleIcon,
  ArrowLeftIcon,
  CheckCircle2Icon,
  ChevronDownIcon,
  ChevronRightIcon,
  Columns2Icon,
  ExternalLinkIcon,
  GavelIcon,
  HandIcon,
  Loader2Icon,
  MenuIcon,
  MessagesSquareIcon,
  PauseIcon,
  PencilIcon,
  PlayIcon,
  SendIcon,
  Settings2Icon,
  Trash2Icon,
  TrophyIcon,
} from "lucide-react";
import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { Link, useNavigate } from "@/lib/routing";
import { ProseMarkdown } from "@/components/blocks/ChatMarkdown";
import { ComposerTextarea } from "@/components/composer/ChatComposer";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { HuddleRosterEditor } from "@/components/huddles/HuddleRosterEditor";
import { useAutoGrowTextarea } from "@/hooks/useAutoGrowTextarea";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useHostModelOptions, useHosts } from "@/hooks/useHosts";
import { useMenuCloseHandOff } from "@/hooks/useMenuCloseHandOff";
import { compactModelTriggerLabel, formatStatusModelLabel } from "@/lib/composerModelLabel";
import { formatSessionCostUsd, formatTokenCount } from "@/lib/formatCost";
import { subscribeHuddleEvents } from "@/lib/huddleEvents";
import { authenticatedFetch } from "@/lib/identity";
import {
  HUDDLE_DEFAULT_MODEL,
  type HuddleDraftParticipant,
  type HuddleMessageMeta,
  type HuddleParticipant,
  type HuddleState,
  type HuddleUsage,
  callDebateVerdict,
  huddleAgentOptions,
  pauseHuddle,
  pickCompetitionWinner,
  postHuddleMessage,
  resumeHuddle,
  roundsUsedInRun,
  setHuddleParticipantPaused,
  speakingParticipantIds,
  toParticipantInput,
  updateHuddleConfig,
} from "@/lib/huddlesApi";
import { nativeCodingAgentForHarness } from "@/lib/nativeCodingAgents";
import { cn } from "@/lib/utils";

interface WireMessageItem {
  id: string;
  type: string;
  created_at?: number;
  data?: {
    role?: "user" | "assistant";
    content?: { type?: string; text?: string }[];
    model?: string;
    agent?: string;
    huddle_meta?: HuddleMessageMeta | null;
  };
}

interface HuddleSessionSnapshot {
  id: string;
  title?: string | null;
  host_id?: string | null;
  labels?: Record<string, string>;
  items?: WireMessageItem[];
  huddle?: HuddleState | null;
}

interface ChildSessionSummary {
  id: string;
  title?: string | null;
}

/** Text streaming from a participant's turn that is not on the timeline yet. */
type LiveText = Record<string, { round: number; text: string }>;

export interface HuddleSessionViewProps {
  sessionId: string;
  title?: string | null;
  huddlesEnabled: boolean;
}

// The stream drives updates; this only covers a stream that is not delivering,
// and still shows a turn's text as it grows.
const FALLBACK_POLL_MS = 3000;

function extractItemText(item: WireMessageItem): string {
  const blocks = item.data?.content;
  if (!Array.isArray(blocks)) return "";
  return blocks
    .filter(
      (b) =>
        (b.type === "input_text" || b.type === "output_text" || b.type === "text") &&
        typeof b.text === "string",
    )
    .map((b) => b.text ?? "")
    .join("\n")
    .trim();
}

function statusBadgeMeta(status: HuddleState["status"]): { label: string; className: string } {
  switch (status) {
    case "running":
      return { label: "Running", className: "bg-blue-500/15 text-blue-700 dark:text-blue-300" };
    case "paused":
      return { label: "Paused", className: "bg-amber-500/15 text-amber-700 dark:text-amber-300" };
    case "converged":
      return {
        label: "Converged",
        className: "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300",
      };
    case "verdict_reached":
      return {
        label: "Verdict reached",
        className: "bg-amber-500/20 text-amber-800 dark:text-amber-200",
      };
    case "max_rounds_reached":
      return { label: "Max rounds reached", className: "bg-muted text-muted-foreground" };
    case "failed":
      return { label: "Failed", className: "bg-destructive/15 text-destructive" };
    case "dissolving":
      return { label: "Converting", className: "bg-muted text-muted-foreground" };
    default:
      return { label: "Idle", className: "bg-muted text-muted-foreground" };
  }
}

// A catalog namespace such as `example_catalog.default.`; `gpt-5.4` is not one.
const MODEL_NAMESPACE = /^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*\.(?=.)/i;

/**
 * A participant's harness and model as people name them ("Claude Code ·
 * Sonnet"), with the exact ids in the tooltip. The model's name comes from
 * its host's catalog, as in New session.
 */
function ParticipantIdentity({
  harness,
  model,
  hostId,
  className,
}: {
  harness: string;
  model: string;
  hostId: string | null;
  className?: string;
}) {
  const { data: models } = useHostModelOptions(hostId, harness, hostId !== null, {
    poll: false,
  });
  const harnessName = nativeCodingAgentForHarness(harness)?.displayName ?? harness;
  let modelName = "default model";
  if (model !== HUDDLE_DEFAULT_MODEL) {
    const named = formatStatusModelLabel(model, models ?? []) ?? model;
    // Until the catalog loads (or for a model it no longer lists), at least
    // drop the id's namespace.
    modelName = named === model ? model.replace(MODEL_NAMESPACE, "") : named;
  }
  return (
    <span className={className} title={`${harness} · ${model}`}>
      {harnessName} · {compactModelTriggerLabel(modelName)}
    </span>
  );
}

/**
 * One agent in the huddle header: a link to its session, and a menu to pause,
 * rename or remove it.
 */
function ParticipantChip({
  participant: p,
  colorDot,
  hostId,
  isSpeaking,
  needsInput,
  busy,
  fixedCast,
  canPause,
  rosterLock,
  removeBlock,
  onSetPaused,
  onRename,
  onRemove,
}: {
  participant: HuddleParticipant;
  /** The agent's colour in the timeline, where turns are coloured by agent. */
  colorDot?: string;
  hostId: string | null;
  isSpeaking: boolean;
  needsInput: boolean;
  busy: boolean;
  /** A Debate's Judge can be renamed, not paused or removed. */
  fixedCast: boolean;
  /** False for the last agent still taking part. */
  canPause: boolean;
  /** Why renaming and removing are unavailable right now, if they are. */
  rosterLock: string | null;
  /** Why this agent cannot be removed, if it cannot. */
  removeBlock: string | null;
  onSetPaused: (paused: boolean) => void;
  onRename: (name: string) => void;
  onRemove: () => void;
}) {
  // The name being typed while renaming; `null` otherwise.
  const [draftName, setDraftName] = useState<string | null>(null);
  const menu = useMenuCloseHandOff();
  const paused = p.paused === true;

  const submitRename = () => {
    const name = draftName?.trim();
    setDraftName(null);
    if (name && name !== p.display_name) onRename(name);
  };

  return (
    <span
      className={cn(
        "inline-flex items-center rounded-full border text-[11px] transition-colors",
        needsInput
          ? "border-amber-500 bg-amber-500/15 text-amber-800 dark:text-amber-200"
          : isSpeaking
            ? "border-blue-500/60 bg-blue-500/10 text-blue-700 dark:text-blue-300"
            : p.role === "judge"
              ? "border-amber-500/40 bg-amber-500/10 text-amber-800 dark:text-amber-200"
              : "border-border bg-background text-muted-foreground",
        paused && "border-dashed opacity-70",
      )}
    >
      {draftName !== null ? (
        <form
          className="py-0.5 pl-2"
          onSubmit={(event) => {
            event.preventDefault();
            submitRename();
          }}
        >
          <input
            autoFocus
            aria-label={`New name for ${p.display_name}`}
            data-testid={`huddle-chip-rename-${p.id}`}
            value={draftName}
            maxLength={80}
            onChange={(event) => setDraftName(event.target.value)}
            onBlur={() => setDraftName(null)}
            onKeyDown={(event) => {
              if (event.key === "Escape") setDraftName(null);
            }}
            className="w-32 bg-transparent font-medium text-foreground outline-none"
          />
        </form>
      ) : (
        <Link
          to={p.child_session_id ? `/c/${p.child_session_id}` : "#"}
          data-testid={`huddle-chip-${p.id}`}
          title={
            needsInput ? "Waiting for your answer in its session" : "Open this agent's session"
          }
          className="inline-flex items-center gap-1 rounded-l-full py-0.5 pr-1 pl-2 hover:bg-muted"
        >
          {needsInput ? (
            <HandIcon className="size-2.5" />
          ) : paused ? (
            <PauseIcon className="size-2.5" />
          ) : (
            isSpeaking && <Loader2Icon className="size-2.5 animate-spin" />
          )}
          {p.role === "judge" ? (
            <GavelIcon className="size-2.5" />
          ) : (
            colorDot && <span aria-hidden className={cn("size-2 rounded-full", colorDot)} />
          )}
          <span className="font-medium text-foreground">{p.display_name}</span>
          <ParticipantIdentity
            harness={p.harness}
            model={p.model}
            hostId={hostId}
            className="text-[10px] opacity-80"
          />
          {needsInput && <span className="font-medium">needs your input</span>}
          {paused && <span className="font-medium">paused</span>}
        </Link>
      )}
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <button
            type="button"
            aria-label={`Actions for ${p.display_name}`}
            data-testid={`huddle-chip-menu-${p.id}`}
            className="rounded-r-full py-1 pr-1.5 pl-0.5 text-muted-foreground outline-none hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/50"
          >
            <MenuIcon className="size-3" />
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="start" onCloseAutoFocus={menu.onCloseAutoFocus}>
          {!fixedCast && (
            <DropdownMenuItem
              disabled={busy || (!paused && !canPause)}
              data-testid={`huddle-chip-pause-${p.id}`}
              onSelect={() => onSetPaused(!paused)}
            >
              {paused ? <PlayIcon /> : <PauseIcon />}
              {paused ? "Resume agent" : "Pause agent"}
            </DropdownMenuItem>
          )}
          <DropdownMenuItem
            disabled={busy || rosterLock !== null}
            data-testid={`huddle-chip-rename-item-${p.id}`}
            // The name field takes the caret once the menu has closed.
            onSelect={() => menu.runAfterClose(() => setDraftName(p.display_name))}
          >
            <PencilIcon />
            Rename
          </DropdownMenuItem>
          {!fixedCast && (
            <>
              <DropdownMenuSeparator />
              <DropdownMenuItem
                variant="destructive"
                disabled={busy || rosterLock !== null || removeBlock !== null}
                data-testid={`huddle-chip-remove-${p.id}`}
                onSelect={onRemove}
              >
                <Trash2Icon />
                Remove
              </DropdownMenuItem>
            </>
          )}
          {(rosterLock ?? removeBlock) && (
            <DropdownMenuLabel className="max-w-56 text-xs font-normal text-muted-foreground">
              {rosterLock ?? removeBlock}
            </DropdownMenuLabel>
          )}
        </DropdownMenuContent>
      </DropdownMenu>
    </span>
  );
}

function toDraftParticipants(participants: HuddleParticipant[]): HuddleDraftParticipant[] {
  return [...participants]
    .filter((p) => p.active)
    .sort((a, b) => a.order - b.order)
    .map((p) => ({
      localId: p.id,
      id: p.id,
      displayName: p.display_name,
      customName: true,
      harness: p.harness,
      model: p.model === HUDDLE_DEFAULT_MODEL ? "" : p.model,
      agentId: p.agent_id ?? undefined,
      role: p.role,
      stance: p.stance ?? "",
    }));
}

function usageSummary(usage: HuddleUsage | undefined): string | null {
  if (!usage) return null;
  const tokens = usage.input_tokens + usage.output_tokens;
  if (tokens === 0 && usage.total_cost_usd === null) return null;
  const parts = [`${formatTokenCount(tokens)} tokens`];
  if (usage.total_cost_usd !== null) parts.unshift(formatSessionCostUsd(usage.total_cost_usd));
  return parts.join(" · ");
}

export function HuddleChildBreadcrumb({ parentId }: { parentId: string }) {
  return (
    // Floats just under the app's title bar, which overlays the top of the pane.
    <div
      data-testid="huddle-child-breadcrumb"
      className="pointer-events-none absolute inset-x-0 top-[78px] z-20 flex justify-center md:top-12"
    >
      <Link
        to={`/c/${parentId}`}
        className="pointer-events-auto inline-flex items-center gap-1.5 rounded-full border border-border bg-background/95 px-3 py-1 text-xs font-medium text-foreground shadow-sm hover:bg-muted"
      >
        <ArrowLeftIcon className="size-3.5" />
        Back to huddle
      </Link>
    </div>
  );
}

export function HuddleSessionView({ sessionId, title, huddlesEnabled }: HuddleSessionViewProps) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const [followUp, setFollowUp] = useState("");
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [editingRoster, setEditingRoster] = useState(false);
  const [draftParticipants, setDraftParticipants] = useState<HuddleDraftParticipant[]>([]);
  // The newest state from the stream, until a snapshot at least as new arrives.
  const [streamed, setStreamed] = useState<HuddleState | null>(null);
  const [liveText, setLiveText] = useState<LiveText>({});
  const followUpRef = useRef<HTMLTextAreaElement>(null);
  useAutoGrowTextarea(followUpRef, followUp, 8);

  const { data: snapshot, refetch } = useQuery<HuddleSessionSnapshot>({
    queryKey: ["huddle-session", sessionId],
    queryFn: async () => {
      const res = await authenticatedFetch(
        `/v1/sessions/${encodeURIComponent(sessionId)}?include_items=true&include_liveness=false&include_live_status=false`,
      );
      if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
      return (await res.json()) as HuddleSessionSnapshot;
    },
    refetchInterval: (query) =>
      huddlesEnabled && query.state.data?.huddle?.status === "running" ? FALLBACK_POLL_MS : false,
  });

  const { data: fallbackChildren } = useQuery<ChildSessionSummary[]>({
    queryKey: ["huddle-fallback-children", sessionId],
    enabled: !huddlesEnabled || (snapshot != null && snapshot.huddle == null),
    queryFn: async () => {
      const res = await authenticatedFetch(
        `/v1/sessions/${encodeURIComponent(sessionId)}/child_sessions`,
      );
      if (!res.ok) return [];
      const body = (await res.json()) as { data?: ChildSessionSummary[] } | ChildSessionSummary[];
      return Array.isArray(body) ? body : (body.data ?? []);
    },
  });

  // Live updates arrive on the session stream the chat page already holds open.
  useEffect(() => {
    if (!huddlesEnabled) return;
    setStreamed(null);
    setLiveText({});
    return subscribeHuddleEvents(sessionId, (event) => {
      if (event.type === "session_huddle_delta") {
        setLiveText((current) => {
          const previous = current[event.participantId];
          const text = previous?.round === event.round ? previous.text + event.delta : event.delta;
          return { ...current, [event.participantId]: { round: event.round, text } };
        });
        return;
      }
      const next = event.huddle as unknown as HuddleState;
      setStreamed(next);
      // A participant that is no longer speaking has its turn on the timeline.
      const speaking = new Set(speakingParticipantIds(next));
      setLiveText((current) =>
        Object.fromEntries(Object.entries(current).filter(([id]) => speaking.has(id))),
      );
      void refetch();
      if (next.status !== "running") {
        void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      }
    });
  }, [huddlesEnabled, sessionId, refetch, queryClient]);

  const snapshotHuddle = snapshot?.huddle ?? null;
  // A snapshot carries the text streamed so far, for a page opened mid-turn
  // or a stream that dropped; never shorter than what the stream delivered.
  const snapshotLiveText = snapshotHuddle?.live_text;
  useEffect(() => {
    if (!snapshotLiveText) return;
    setLiveText((current) => {
      const next = { ...current };
      for (const [participantId, live] of Object.entries(snapshotLiveText)) {
        const shown = current[participantId];
        if (shown?.round !== live.round || live.text.length > shown.text.length) {
          next[participantId] = live;
        }
      }
      return next;
    });
  }, [snapshotLiveText]);
  const huddle = useMemo(() => {
    if (snapshotHuddle === null) return null;
    if (streamed === null || (streamed.revision ?? 0) <= (snapshotHuddle.revision ?? 0)) {
      return snapshotHuddle;
    }
    // Usage is computed for snapshots only.
    return { ...streamed, usage: snapshotHuddle.usage };
  }, [snapshotHuddle, streamed]);
  const items = useMemo(() => snapshot?.items ?? [], [snapshot?.items]);
  const isRunning = huddle?.status === "running";

  useEffect(() => {
    if (huddle && !editingRoster) {
      setDraftParticipants(toDraftParticipants(huddle.participants));
    }
  }, [huddle, editingRoster]);

  const activeParticipants = useMemo(
    () =>
      huddle
        ? [...huddle.participants].filter((p) => p.active).sort((a, b) => a.order - b.order)
        : [],
    [huddle],
  );

  const { data: hosts } = useHosts();
  const { data: agents } = useAvailableAgents({ enabled: editingRoster });
  const hostId = snapshot?.host_id ?? null;
  const agentOptions = useMemo(
    () => huddleAgentOptions(agents ?? [], hosts?.find((host) => host.host_id === hostId) ?? null),
    [agents, hosts, hostId],
  );

  // Read-only fallback: Huddles is off, or a newer server wrote a state this
  // one cannot read. Either way the huddle's sessions stay reachable.
  const unreadable = snapshot != null && snapshot.huddle == null;
  if (!huddlesEnabled || unreadable) {
    return (
      <div
        className="flex h-full flex-col overflow-hidden pt-14 md:pt-12"
        data-testid="huddle-readonly-fallback"
      >
        <div className="border-b border-border bg-amber-500/10 px-4 py-3 text-sm">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 font-medium text-amber-800 dark:text-amber-200">
              <AlertCircleIcon className="size-4 shrink-0" />
              <span>
                {unreadable && huddlesEnabled
                  ? "This huddle was saved by a newer version of the server and is read-only here."
                  : "Huddles is currently disabled. This huddle is read-only until Huddles is re-enabled."}
              </span>
            </div>
            {fallbackChildren && fallbackChildren.length > 0 && (
              <div className="flex flex-wrap items-center gap-1.5">
                {fallbackChildren.map((child) => (
                  <Link
                    key={child.id}
                    to={`/c/${child.id}`}
                    className="inline-flex items-center gap-1 rounded-md border border-border bg-background px-2 py-0.5 text-xs font-medium text-foreground hover:bg-muted"
                  >
                    {child.title || child.id}
                    <ExternalLinkIcon className="size-3" />
                  </Link>
                ))}
              </div>
            )}
          </div>
        </div>

        <div className="flex-1 overflow-y-auto px-4 py-5 md:px-8">
          <div className="mx-auto flex max-w-4xl flex-col gap-3">
            <h1 className="text-lg font-medium">{snapshot?.title || title || "Huddle"}</h1>
            {items.map((item) => {
              const text = extractItemText(item);
              if (!text) return null;
              const isUser = item.data?.role === "user";
              const speaker = isUser
                ? "You"
                : (item.data?.huddle_meta?.display_name ?? item.data?.agent ?? "Agent");
              return (
                <div
                  key={item.id}
                  className={cn(
                    "rounded-xl border p-3.5 text-sm",
                    isUser ? "border-border bg-muted/40" : "border-border bg-card",
                  )}
                >
                  <div className="mb-1 text-xs font-medium text-muted-foreground">{speaker}</div>
                  <ProseMarkdown>{text}</ProseMarkdown>
                </div>
              );
            })}
          </div>
        </div>
      </div>
    );
  }

  if (!huddle) {
    return (
      <div className="flex h-full items-center justify-center p-6 text-sm text-muted-foreground">
        <Loader2Icon className="mr-2 size-4 animate-spin" />
        Loading huddle…
      </div>
    );
  }

  const badge = statusBadgeMeta(huddle.status);
  const ModeIcon =
    huddle.mode === "debate"
      ? GavelIcon
      : huddle.mode === "competition"
        ? Columns2Icon
        : MessagesSquareIcon;
  const modeName =
    huddle.mode === "debate"
      ? "Debate"
      : huddle.mode === "competition"
        ? "Competition"
        : "Collaboration";
  const roundsUsed = roundsUsedInRun(huddle);
  const awaitingInput = new Set(huddle.awaiting_input_participant_ids ?? []);
  // Competition's columns already tell the agents apart.
  const chipColors = huddle.mode === "competition" ? null : agentColors(huddle.participants);
  const speakingIds = speakingParticipantIds(huddle);
  const usage = usageSummary(huddle.usage);
  const canResume =
    huddle.status === "paused" ||
    huddle.status === "failed" ||
    (huddle.status === "max_rounds_reached" && roundsUsed < huddle.max_rounds);

  const run = async (action: string, fallback: string, work: () => Promise<void>) => {
    setBusyAction(action);
    setActionError(null);
    try {
      await work();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : fallback);
    } finally {
      setBusyAction(null);
    }
  };

  const handlePause = () =>
    run("pause", "Failed to pause huddle", async () => {
      await pauseHuddle(sessionId);
      await refetch();
      await queryClient.invalidateQueries({ queryKey: ["conversations"] });
    });

  // Names, order, stances or models changed in the open editor and not saved yet.
  const rosterDirty =
    editingRoster &&
    !isRunning &&
    JSON.stringify(draftParticipants.map(toParticipantInput)) !==
      JSON.stringify(toDraftParticipants(huddle.participants).map(toParticipantInput));

  /**
   * Send a roster or settings change. Returns false when the page moved on
   * (a Forum reduced to one agent became a regular session).
   */
  const applyRoster = async (patch: Parameters<typeof updateHuddleConfig>[1]): Promise<boolean> => {
    const res = await updateHuddleConfig(sessionId, patch);
    await queryClient.invalidateQueries({ queryKey: ["conversations"] });
    if (res.dissolved && res.session_id) {
      navigate(`/c/${res.session_id}`, { replace: true });
      return false;
    }
    return true;
  };

  /** Save the editor's pending changes. */
  const saveRoster = async (): Promise<boolean> => {
    const saved = await applyRoster({
      participants: draftParticipants.map(toParticipantInput),
    });
    if (saved) setEditingRoster(false);
    return saved;
  };

  // An interrupted conversion to a regular session is finished by saving again.
  const handleFinishDissolve = () =>
    run("dissolve", "Failed to finish converting this forum", async () => {
      await applyRoster({});
    });

  // An agent's own menu changes one thing in the stored roster.
  const editRoster = (change: (roster: HuddleDraftParticipant[]) => HuddleDraftParticipant[]) =>
    run("config", "Failed to update the agents", async () => {
      const roster = change(toDraftParticipants(huddle.participants));
      if (await applyRoster({ participants: roster.map(toParticipantInput) })) await refetch();
    });

  const handleRenameAgent = (participantId: string, name: string) =>
    editRoster((roster) =>
      roster.map((p) => (p.id === participantId ? { ...p, displayName: name } : p)),
    );

  const handleRemoveAgent = (participant: HuddleParticipant) => {
    const last = activeParticipants.find((p) => p.id !== participant.id);
    if (
      huddle.mode === "forum" &&
      activeParticipants.length === 2 &&
      !window.confirm(
        `Removing ${participant.display_name} leaves one agent, so this forum becomes a regular ` +
          `session with ${last?.display_name}. The huddle's timeline and ` +
          `${participant.display_name}'s session are deleted.`,
      )
    ) {
      return;
    }
    void editRoster((roster) => roster.filter((p) => p.id !== participant.id));
  };

  const handlePauseAgent = (participantId: string, paused: boolean) =>
    run("agent-pause", "Failed to update the agent", async () => {
      await setHuddleParticipantPaused(sessionId, participantId, paused);
      await refetch();
    });

  // Renaming and removing are roster edits, so they wait for a paused huddle.
  const rosterLock = isRunning
    ? "Pause the huddle first to rename or remove agents."
    : editingRoster
      ? "Close the agent editor to rename or remove agents here."
      : null;
  // A Debate keeps two debaters in play; the other modes, one agent.
  const isDebate = huddle.mode === "debate";
  const inPlay = activeParticipants.filter((p) => !isDebate || p.role === "debater");
  const canPauseAgent = inPlay.filter((p) => !p.paused).length > (isDebate ? 2 : 1);
  const removeBlock = isDebate
    ? inPlay.length <= 2
      ? "A debate needs at least 2 debaters."
      : null
    : huddle.mode === "competition" && inPlay.length <= 2
      ? "A competition needs at least 2 agents."
      : null;

  // Continuing the huddle applies what was edited: the agents must not start
  // working under the names and settings the user just replaced.
  const applyPendingEdits = async (): Promise<boolean> => !rosterDirty || (await saveRoster());

  const handleResume = () =>
    run("resume", "Failed to resume huddle", async () => {
      if (!(await applyPendingEdits())) return;
      await resumeHuddle(sessionId);
      setEditingRoster(false);
      await refetch();
    });

  const handleCallVerdict = () =>
    run("verdict", "Failed to call verdict", async () => {
      if (!(await applyPendingEdits())) return;
      // Returns once the Judge's turn is scheduled; Pause can still stop it.
      await callDebateVerdict(sessionId);
      setEditingRoster(false);
      await refetch();
    });

  const handlePickWinner = (participantId: string) =>
    run(`winner:${participantId}`, "Failed to pick winner", async () => {
      const result = await pickCompetitionWinner(sessionId, participantId);
      await refetch();
      navigate(`/c/${result.child_session_id}`);
    });

  const handleSaveRoster = () =>
    run("config", "Failed to save roster changes", async () => {
      if (await saveRoster()) await refetch();
    });

  const sendFollowUp = () => {
    const cleaned = followUp.trim();
    if (!cleaned || isRunning || busyAction !== null) return;
    void run("send", "Failed to send follow-up", async () => {
      if (!(await applyPendingEdits())) return;
      await postHuddleMessage(sessionId, cleaned);
      setFollowUp("");
      setEditingRoster(false);
      await refetch();
    });
  };

  const handleFollowUpKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey && !event.altKey) {
      event.preventDefault();
      sendFollowUp();
    }
  };

  return (
    <div
      // The app's title bar overlays the top of the pane; start below it.
      className="flex h-full flex-col overflow-hidden pt-14 md:pt-12"
      data-testid="huddle-session-view"
      data-huddle-mode={huddle.mode}
    >
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-border bg-card/60 px-4 py-3 md:px-6">
        <div className="flex min-w-0 items-center gap-2.5">
          <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-muted">
            <ModeIcon className="size-4 text-foreground" />
          </span>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-sm font-semibold">{modeName}</span>
              <span
                data-testid="huddle-status-badge"
                className={cn("rounded-md px-2 py-0.5 text-[11px] font-medium", badge.className)}
              >
                {badge.label}
              </span>
              <span className="text-xs text-muted-foreground" data-testid="huddle-round-counter">
                Round {roundsUsed}
              </span>
              {usage && (
                <span className="text-xs text-muted-foreground" data-testid="huddle-usage">
                  {usage}
                </span>
              )}
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-1.5">
              {activeParticipants.map((p) => (
                <ParticipantChip
                  key={p.id}
                  participant={p}
                  colorDot={chipColors?.get(p.id)?.dot}
                  hostId={hostId}
                  isSpeaking={speakingIds.includes(p.id)}
                  needsInput={awaitingInput.has(p.id)}
                  busy={busyAction !== null}
                  fixedCast={p.role === "judge"}
                  canPause={canPauseAgent}
                  rosterLock={rosterLock}
                  removeBlock={removeBlock}
                  onSetPaused={(paused) => handlePauseAgent(p.id, paused)}
                  onRename={(name) => handleRenameAgent(p.id, name)}
                  onRemove={() => handleRemoveAgent(p)}
                />
              ))}
            </div>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {isRunning ? (
            <Button
              type="button"
              variant="destructive"
              size="sm"
              disabled={busyAction !== null}
              data-testid="huddle-pause-button"
              onClick={handlePause}
            >
              <PauseIcon className="size-3.5" />
              Pause
            </Button>
          ) : (
            canResume && (
              <Button
                type="button"
                variant="default"
                size="sm"
                disabled={busyAction !== null}
                data-testid="huddle-resume-button"
                onClick={handleResume}
              >
                <PlayIcon className="size-3.5" />
                {rosterDirty ? "Save & resume" : "Resume"}
              </Button>
            )
          )}

          {huddle.mode === "debate" && huddle.status !== "verdict_reached" && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={busyAction !== null}
              data-testid="huddle-call-verdict-button"
              onClick={handleCallVerdict}
            >
              <GavelIcon className="size-3.5" />
              Call Verdict
            </Button>
          )}

          <Button
            type="button"
            variant="outline"
            size="sm"
            data-testid="huddle-edit-roster-button"
            onClick={() => setEditingRoster((open) => !open)}
          >
            <Settings2Icon className="size-3.5" />
            {editingRoster ? (rosterDirty ? "Discard changes" : "Close editor") : "Edit agents"}
          </Button>
        </div>
      </header>

      {actionError && (
        <Banner tone="error" testId="huddle-action-error">
          {actionError}
        </Banner>
      )}
      {huddle.last_error && <Banner tone="error">{huddle.last_error}</Banner>}
      {huddle.status === "max_rounds_reached" && (
        <Banner tone="info" testId="huddle-max-rounds-banner">
          This run reached its limit of {huddle.max_rounds} rounds. Send a follow-up to start
          another run.
        </Banner>
      )}
      {huddle.status === "dissolving" && (
        <Banner tone="info" testId="huddle-dissolving-banner">
          This forum is being turned into a regular session with its last agent.{" "}
          <button
            type="button"
            className="font-medium underline"
            disabled={busyAction !== null}
            onClick={handleFinishDissolve}
          >
            Finish
          </button>
        </Banner>
      )}
      {awaitingInput.size > 0 && (
        <Banner tone="warn" testId="huddle-awaiting-input-banner">
          {activeParticipants
            .filter((p) => awaitingInput.has(p.id))
            .map((p) => p.display_name)
            .join(", ")}{" "}
          is waiting for your approval or answer. Open its session above to respond.
        </Banner>
      )}

      {editingRoster && (
        <section
          data-testid="huddle-roster-drawer"
          className="border-b border-border bg-muted/20 px-4 py-4 md:px-6"
        >
          <div className="mx-auto max-w-4xl">
            <HuddleRosterEditor
              mode={huddle.mode}
              participants={draftParticipants}
              onChangeParticipants={setDraftParticipants}
              agentOptions={agentOptions}
              hostId={hostId}
              disabled={isRunning || busyAction !== null}
              disabledReason="Pause the huddle first to add, remove, rename, or reorder agents."
              swapNotice="Changing an agent's harness or model starts it in a fresh session, briefed on the discussion so far."
            />
            {!isRunning && (
              <div className="mt-3 flex items-center justify-end gap-2">
                {rosterDirty && (
                  <span
                    className="mr-auto text-xs text-muted-foreground"
                    data-testid="huddle-unsaved-notice"
                  >
                    Unsaved changes. They are applied when you save or continue the huddle.
                  </span>
                )}
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    setDraftParticipants(toDraftParticipants(huddle.participants));
                    setEditingRoster(false);
                  }}
                >
                  Cancel
                </Button>
                <Button
                  type="button"
                  size="sm"
                  disabled={busyAction !== null}
                  data-testid="huddle-save-roster-button"
                  onClick={handleSaveRoster}
                >
                  {huddle.mode === "forum" && draftParticipants.length === 1
                    ? "Convert to regular session"
                    : "Save changes"}
                </Button>
              </div>
            )}
          </div>
        </section>
      )}

      <div className="flex-1 overflow-y-auto px-4 py-5 md:px-6">
        {huddle.mode === "competition" ? (
          <CompetitionGrid
            huddle={huddle}
            hostId={hostId}
            items={items}
            liveText={liveText}
            canPickWinner={!isRunning && huddle.current_round > 0}
            busyAction={busyAction}
            onPickWinner={handlePickWinner}
          />
        ) : huddle.mode === "debate" ? (
          <DebateThread huddle={huddle} hostId={hostId} items={items} liveText={liveText} />
        ) : (
          <CollaborationThread huddle={huddle} hostId={hostId} items={items} liveText={liveText} />
        )}
      </div>

      <form
        onSubmit={(event: FormEvent) => {
          event.preventDefault();
          sendFollowUp();
        }}
        className="border-t border-border bg-card/60 px-4 py-3 md:px-6"
      >
        <div className="mx-auto flex max-w-4xl items-end gap-2 rounded-xl border border-border bg-background px-3 py-2">
          <ComposerTextarea
            ref={followUpRef}
            rows={1}
            value={followUp}
            disabled={isRunning || busyAction !== null}
            data-testid="huddle-followup-input"
            aria-label="Follow-up message"
            onChange={(e) => setFollowUp(e.target.value)}
            onKeyDown={handleFollowUpKeyDown}
            placeholder={
              isRunning
                ? "Pause the huddle to send a follow-up message…"
                : "Send a follow-up message to continue the huddle…"
            }
            className="md:min-h-0"
          />
          <Button
            type="submit"
            size="sm"
            disabled={isRunning || !followUp.trim() || busyAction !== null}
            data-testid="huddle-followup-send"
          >
            <SendIcon className="size-3.5" />
            Send
          </Button>
        </div>
      </form>
    </div>
  );
}

function Banner({
  tone,
  testId,
  children,
}: {
  tone: "error" | "warn" | "info";
  testId?: string;
  children: ReactNode;
}) {
  return (
    <div
      role={tone === "error" ? "alert" : "status"}
      data-testid={testId}
      className={cn(
        "border-b px-4 py-2 text-xs",
        tone === "error" && "border-destructive/30 bg-destructive/10 text-destructive",
        tone === "warn" && "border-amber-500/30 bg-amber-500/10 text-amber-800 dark:text-amber-200",
        tone === "info" && "border-border bg-muted/40 text-muted-foreground",
      )}
    >
      {children}
    </div>
  );
}

function UserPrompt({ text, label = "You" }: { text: string; label?: string }) {
  return (
    <div className="rounded-2xl border border-border bg-muted/50 px-4 py-3 text-sm">
      <div className="mb-1 text-xs font-medium text-muted-foreground">{label}</div>
      <ProseMarkdown>{text}</ProseMarkdown>
    </div>
  );
}

function RoundDivider({ round }: { round: number }) {
  return (
    <div className="my-1 flex items-center gap-3 text-[11px] font-medium text-muted-foreground">
      <span className="h-px flex-1 bg-border" />
      <span>Round {round}</span>
      <span className="h-px flex-1 bg-border" />
    </div>
  );
}

/** One agent's colour in the timeline: a left rail, a tinted name and a dot. */
interface AgentColor {
  rail: string;
  name: string;
  dot: string;
}

// Hues that stay apart from amber (the Judge) and red (errors), in light and dark.
const AGENT_COLORS: readonly AgentColor[] = [
  { rail: "border-l-sky-500", name: "text-sky-700 dark:text-sky-300", dot: "bg-sky-500" },
  {
    rail: "border-l-emerald-500",
    name: "text-emerald-700 dark:text-emerald-300",
    dot: "bg-emerald-500",
  },
  {
    rail: "border-l-violet-500",
    name: "text-violet-700 dark:text-violet-300",
    dot: "bg-violet-500",
  },
  { rail: "border-l-rose-500", name: "text-rose-700 dark:text-rose-300", dot: "bg-rose-500" },
  { rail: "border-l-teal-500", name: "text-teal-700 dark:text-teal-300", dot: "bg-teal-500" },
  {
    rail: "border-l-orange-500",
    name: "text-orange-700 dark:text-orange-300",
    dot: "bg-orange-500",
  },
  {
    rail: "border-l-fuchsia-500",
    name: "text-fuchsia-700 dark:text-fuchsia-300",
    dot: "bg-fuchsia-500",
  },
  { rail: "border-l-lime-500", name: "text-lime-700 dark:text-lime-300", dot: "bg-lime-500" },
];
const JUDGE_COLOR: AgentColor = {
  rail: "border-l-amber-500",
  name: "text-amber-800 dark:text-amber-200",
  dot: "bg-amber-500",
};
// An agent whose session was deleted has left the roster.
const FORMER_AGENT_COLOR: AgentColor = {
  rail: "border-l-border",
  name: "text-foreground",
  dot: "bg-muted-foreground/50",
};

/** Each agent's colour, by when it joined the huddle, so reordering keeps it. */
function agentColors(participants: readonly HuddleParticipant[]): Map<string, AgentColor> {
  const colors = new Map<string, AgentColor>();
  let next = 0;
  for (const participant of participants) {
    colors.set(
      participant.id,
      participant.role === "judge" ? JUDGE_COLOR : AGENT_COLORS[next++ % AGENT_COLORS.length],
    );
  }
  return colors;
}

type ThreadBlock =
  | { kind: "user"; item: WireMessageItem }
  | { kind: "round"; key: string; round: number; turns: WireMessageItem[] };
type RoundBlock = Extract<ThreadBlock, { kind: "round" }>;

/**
 * The timeline as prompts and rounds of turns. A round with a turn still
 * being written is included even before its first turn is recorded.
 */
function threadBlocks(items: readonly WireMessageItem[], liveRound: number | null): ThreadBlock[] {
  const blocks: ThreadBlock[] = [];
  let lastRound = 0;
  const roundBlock = (round: number): RoundBlock => {
    const last = blocks.at(-1);
    if (last?.kind === "round" && last.round === round) return last;
    // A round has one block; the count only keeps keys apart if one is ever split.
    const earlier = blocks.filter((block) => block.kind === "round" && block.round === round);
    const key = `round-${round}${earlier.length > 0 ? `-${earlier.length + 1}` : ""}`;
    const block: RoundBlock = { kind: "round", key, round, turns: [] };
    blocks.push(block);
    return block;
  };
  for (const item of items) {
    if (!extractItemText(item)) continue;
    if (item.data?.role === "user") {
      blocks.push({ kind: "user", item });
      continue;
    }
    lastRound = item.data?.huddle_meta?.round ?? lastRound;
    roundBlock(lastRound).turns.push(item);
  }
  if (liveRound !== null) roundBlock(liveRound);
  return blocks;
}

function speakingParticipants(huddle: HuddleState): HuddleParticipant[] {
  return speakingParticipantIds(huddle)
    .map((id) => huddle.participants.find((p) => p.id === id))
    .filter((p): p is HuddleParticipant => p !== undefined);
}

/** The first words of a reply, for its folded line. */
function replySnippet(text: string): string {
  const words = text
    .replace(/```[\s\S]*?(?:```|$)/g, " ")
    .replace(/[#>*_`]+/g, "")
    .replace(/\s+/g, " ")
    .trim();
  return words.slice(0, 200) || "…";
}

/** A turn's harness and model, with a link to the agent's own session. */
function TurnSource({ meta, hostId }: { meta: HuddleMessageMeta; hostId: string | null }) {
  return (
    <div className="flex shrink-0 items-center gap-2 text-[11px] text-muted-foreground">
      <ParticipantIdentity harness={meta.harness} model={meta.model} hostId={hostId} />
      {meta.child_session_id && (
        <Link
          to={`/c/${meta.child_session_id}`}
          className="inline-flex items-center gap-0.5 hover:text-foreground"
          title="Open participant session"
        >
          <ExternalLinkIcon className="size-3" />
        </Link>
      )}
    </div>
  );
}

function TurnBody({ item }: { item: WireMessageItem }) {
  const text = extractItemText(item);
  return item.data?.huddle_meta?.kind === "error" ? (
    <div className="whitespace-pre-wrap leading-relaxed">{text}</div>
  ) : (
    <ProseMarkdown>{text}</ProseMarkdown>
  );
}

function PassRow({
  item,
  meta,
  color,
}: {
  item: WireMessageItem;
  meta: HuddleMessageMeta;
  color: AgentColor;
}) {
  return (
    <div
      data-testid={`huddle-pass-row-${item.id}`}
      className="flex items-center gap-2 px-2 py-1.5 text-xs text-muted-foreground"
    >
      <span aria-hidden className={cn("size-2 shrink-0 rounded-full", color.dot)} />
      <span>
        <strong className={cn("font-medium", color.name)}>{meta.display_name}</strong> passed —
        nothing more to add.
      </span>
    </div>
  );
}

/** An agent's reply, shown in full: its colour on the left edge and on its name. */
function AgentTurn({
  item,
  color,
  hostId,
  onFold,
}: {
  item: WireMessageItem;
  color: AgentColor;
  hostId: string | null;
  /** Set where the reply can be folded back to one line. */
  onFold?: () => void;
}) {
  const meta = item.data?.huddle_meta ?? null;
  const name = meta?.display_name ?? item.data?.agent ?? "Agent";
  const title = (
    <>
      <span className={cn("font-semibold", color.name)}>{name}</span>
      {meta?.stance && (
        <span className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground">
          Stance: {meta.stance}
        </span>
      )}
    </>
  );
  return (
    <article
      data-testid="huddle-message-card"
      className={cn(
        "rounded-xl border border-l-[3px] p-4 text-sm",
        meta?.kind === "error"
          ? "border-destructive/40 bg-destructive/10"
          : cn("border-border bg-card", color.rail),
      )}
    >
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        {onFold ? (
          <button
            type="button"
            aria-expanded
            data-testid={`huddle-reply-toggle-${item.id}`}
            onClick={onFold}
            className="-ml-1 flex flex-wrap items-center gap-2 rounded-md px-1 text-left hover:bg-muted/60"
          >
            {title}
            <ChevronDownIcon aria-hidden className="size-3.5 text-muted-foreground" />
          </button>
        ) : (
          <div className="flex flex-wrap items-center gap-2">{title}</div>
        )}
        {meta && <TurnSource meta={meta} hostId={hostId} />}
      </div>
      <TurnBody item={item} />
    </article>
  );
}

/** A turn still being written, in its agent's colour. */
function LiveTurn({
  speaker,
  round,
  color,
  hostId,
  liveText,
}: {
  speaker: HuddleParticipant;
  round: number;
  color: AgentColor;
  hostId: string | null;
  liveText: LiveText;
}) {
  const live = liveText[speaker.id];
  // Text left over from this agent's earlier round is not this turn's.
  const streaming = live?.round === round ? live.text : "";
  return (
    <article
      data-testid="huddle-active-indicator"
      className={cn(
        "rounded-xl border border-l-[3px] border-border bg-card p-4 text-sm",
        color.rail,
      )}
    >
      <div className="mb-2 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <Loader2Icon className={cn("size-3.5 animate-spin", color.name)} />
        <span className={cn("font-semibold", color.name)}>{speaker.display_name}</span>
        <span>Round {round}</span>
        <ParticipantIdentity harness={speaker.harness} model={speaker.model} hostId={hostId} />
      </div>
      {streaming ? (
        <ProseMarkdown>{streaming}</ProseMarkdown>
      ) : (
        <span className="text-xs text-muted-foreground">Working…</span>
      )}
    </article>
  );
}

interface ThreadProps {
  huddle: HuddleState;
  hostId: string | null;
  items: WireMessageItem[];
  liveText: LiveText;
}

// One step in from the prompt, along a line that ties a round's replies together.
const THREAD_INDENT = "ml-2 flex flex-col border-l border-border pl-4 md:ml-3 md:pl-6";

/**
 * A Debate as a thread: the debaters' replies sit one step in under the
 * prompt, and the Judge comes back out to the margin to close each round.
 */
function DebateThread({ huddle, hostId, items, liveText }: ThreadProps) {
  const colors = useMemo(() => agentColors(huddle.participants), [huddle.participants]);
  const colorOf = (id: string | undefined) => (id && colors.get(id)) || FORMER_AGENT_COLOR;
  const speakers = speakingParticipants(huddle);
  const liveRound = speakers.length > 0 ? huddle.current_round : null;
  const blocks = threadBlocks(items, liveRound);

  const roundRows = (block: RoundBlock) => {
    const rows: ReactNode[] = [];
    let replies: ReactNode[] = [];
    const closeReplies = () => {
      if (replies.length === 0) return;
      rows.push(
        <div
          key={`replies-${rows.length}`}
          data-testid="huddle-debate-replies"
          className={cn(THREAD_INDENT, "gap-2")}
        >
          {replies}
        </div>,
      );
      replies = [];
    };
    for (const item of block.turns) {
      const meta = item.data?.huddle_meta ?? null;
      if (meta?.role === "judge") {
        closeReplies();
        rows.push(<JudgeTurn key={item.id} item={item} meta={meta} hostId={hostId} />);
      } else {
        replies.push(
          <AgentTurn
            key={item.id}
            item={item}
            color={colorOf(meta?.participant_id)}
            hostId={hostId}
          />,
        );
      }
    }
    for (const speaker of block.round === liveRound ? speakers : []) {
      const live = (
        <LiveTurn
          key={`live-${speaker.id}`}
          speaker={speaker}
          round={block.round}
          color={colorOf(speaker.id)}
          hostId={hostId}
          liveText={liveText}
        />
      );
      if (speaker.role === "judge") {
        closeReplies();
        rows.push(live);
      } else {
        replies.push(live);
      }
    }
    closeReplies();
    return rows;
  };

  return (
    <div className="mx-auto flex max-w-4xl flex-col gap-3" data-testid="huddle-unified-timeline">
      {blocks.map((block) =>
        block.kind === "user" ? (
          <UserPrompt key={block.item.id} text={extractItemText(block.item)} />
        ) : (
          <div key={block.key} className="flex flex-col gap-2">
            <RoundDivider round={block.round} />
            {roundRows(block)}
          </div>
        ),
      )}
    </div>
  );
}

/** The Judge's commentary or Final Verdict, at the margin. */
function JudgeTurn({
  item,
  meta,
  hostId,
}: {
  item: WireMessageItem;
  meta: HuddleMessageMeta;
  hostId: string | null;
}) {
  const isVerdict = meta.kind === "verdict";
  return (
    <article
      data-testid={isVerdict ? "huddle-verdict-card" : "huddle-judge-card"}
      className={cn(
        "rounded-xl border p-4 text-sm",
        isVerdict
          ? "border-amber-500 bg-amber-500/10 ring-1 ring-amber-500/30"
          : meta.kind === "error"
            ? "border-destructive/40 bg-destructive/10"
            : "border-amber-500/50 bg-amber-500/5",
      )}
    >
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <GavelIcon className="size-4 text-amber-600 dark:text-amber-400" />
          <span className="font-semibold text-foreground">{meta.display_name}</span>
          {isVerdict ? (
            <span className="inline-flex items-center gap-1 rounded-full bg-amber-500/20 px-2 py-0.5 text-[11px] font-semibold text-amber-800 dark:text-amber-200">
              <CheckCircle2Icon className="size-3" />
              Final Verdict
            </span>
          ) : (
            <span className="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] font-medium text-amber-800 dark:text-amber-200">
              Judge
            </span>
          )}
        </div>
        <TurnSource meta={meta} hostId={hostId} />
      </div>
      <TurnBody item={item} />
    </article>
  );
}

/** What a round holds, for its header: "3 replies · 1 passed". */
function roundSummary(turns: readonly WireMessageItem[], live: boolean): string {
  const passes = turns.filter((item) => item.data?.huddle_meta?.kind === "pass").length;
  const replies = turns.length - passes;
  const parts = [
    replies > 0 && `${replies} ${replies === 1 ? "reply" : "replies"}`,
    passes > 0 && `${passes} passed`,
    live && "in progress",
  ].filter(Boolean);
  return parts.join(" · ");
}

/**
 * A Collaboration as a conversation: earlier rounds fold to a header and
 * earlier replies to one line each, leaving the newest reply open. What the
 * user opens or folds by hand stays that way.
 */
function CollaborationThread({ huddle, hostId, items, liveText }: ThreadProps) {
  const colors = useMemo(() => agentColors(huddle.participants), [huddle.participants]);
  const colorOf = (id: string | undefined) => (id && colors.get(id)) || FORMER_AGENT_COLOR;
  const speakers = speakingParticipants(huddle);
  const liveRound = speakers.length > 0 ? huddle.current_round : null;
  const blocks = threadBlocks(items, liveRound);
  const [roundChoices, setRoundChoices] = useState<Record<number, boolean>>({});
  const [replyChoices, setReplyChoices] = useState<Record<string, boolean>>({});

  const rounds = blocks.filter((block): block is RoundBlock => block.kind === "round");
  const latestRound = rounds.at(-1)?.round ?? null;
  const isReply = (item: WireMessageItem) => item.data?.huddle_meta?.kind !== "pass";
  const newestReply = rounds.flatMap((block) => block.turns).findLast(isReply);
  // The latest round is open, and so is the one holding the newest reply: a
  // round that has only just started must not fold away what is being read.
  const roundOpen = (block: RoundBlock) =>
    roundChoices[block.round] ??
    (block.round === latestRound ||
      (newestReply !== undefined && block.turns.includes(newestReply)));
  // Errors are short and need acting on, so they are never folded.
  const replyOpen = (item: WireMessageItem) =>
    item.data?.huddle_meta?.kind === "error" || (replyChoices[item.id] ?? item === newestReply);

  return (
    <div className="mx-auto flex max-w-4xl flex-col gap-3" data-testid="huddle-unified-timeline">
      {blocks.map((block) => {
        if (block.kind === "user") {
          return <UserPrompt key={block.item.id} text={extractItemText(block.item)} />;
        }
        const open = roundOpen(block);
        const live = block.round === liveRound;
        const speakerIds = [
          ...new Set(block.turns.flatMap((item) => item.data?.huddle_meta?.participant_id ?? [])),
        ];
        return (
          <section key={block.key} className="flex flex-col gap-1">
            <button
              type="button"
              aria-expanded={open}
              data-testid={`huddle-round-toggle-${block.round}`}
              onClick={() => setRoundChoices((current) => ({ ...current, [block.round]: !open }))}
              className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-xs text-muted-foreground hover:bg-muted/60"
            >
              {open ? (
                <ChevronDownIcon aria-hidden className="size-3.5 shrink-0" />
              ) : (
                <ChevronRightIcon aria-hidden className="size-3.5 shrink-0" />
              )}
              <span className="font-medium text-foreground">Round {block.round}</span>
              <span>{roundSummary(block.turns, live)}</span>
              {!open && (
                <span aria-hidden className="flex items-center gap-1">
                  {speakerIds.map((id) => (
                    <span key={id} className={cn("size-2 rounded-full", colorOf(id).dot)} />
                  ))}
                </span>
              )}
              {live && <Loader2Icon aria-hidden className="size-3 animate-spin" />}
            </button>
            {open && (
              <div className={cn(THREAD_INDENT, "gap-1.5")}>
                {block.turns.map((item) => {
                  const meta = item.data?.huddle_meta ?? null;
                  const color = colorOf(meta?.participant_id);
                  if (meta?.kind === "pass") {
                    return <PassRow key={item.id} item={item} meta={meta} color={color} />;
                  }
                  const setOpen = (next: boolean) =>
                    setReplyChoices((current) => ({ ...current, [item.id]: next }));
                  if (replyOpen(item)) {
                    return (
                      <AgentTurn
                        key={item.id}
                        item={item}
                        color={color}
                        hostId={hostId}
                        onFold={meta?.kind === "error" ? undefined : () => setOpen(false)}
                      />
                    );
                  }
                  return (
                    <button
                      key={item.id}
                      type="button"
                      aria-expanded={false}
                      data-testid={`huddle-reply-toggle-${item.id}`}
                      onClick={() => setOpen(true)}
                      className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-sm hover:bg-muted/60"
                    >
                      <span aria-hidden className={cn("size-2 shrink-0 rounded-full", color.dot)} />
                      <span className={cn("shrink-0 font-medium", color.name)}>
                        {meta?.display_name ?? item.data?.agent ?? "Agent"}
                      </span>
                      <span className="min-w-0 flex-1 truncate text-muted-foreground">
                        {replySnippet(extractItemText(item))}
                      </span>
                      <ChevronRightIcon
                        aria-hidden
                        className="size-3.5 shrink-0 text-muted-foreground"
                      />
                    </button>
                  );
                })}
                {live &&
                  speakers.map((speaker) => (
                    <LiveTurn
                      key={`live-${speaker.id}`}
                      speaker={speaker}
                      round={block.round}
                      color={colorOf(speaker.id)}
                      hostId={hostId}
                      liveText={liveText}
                    />
                  ))}
              </div>
            )}
          </section>
        );
      })}
    </div>
  );
}

type GridBlock =
  | { kind: "user"; item: WireMessageItem }
  | { kind: "round"; key: string; round: number; entries: Map<string, WireMessageItem> };

function CompetitionGrid({
  huddle,
  hostId,
  items,
  liveText,
  canPickWinner,
  busyAction,
  onPickWinner,
}: {
  huddle: HuddleState;
  hostId: string | null;
  items: WireMessageItem[];
  liveText: LiveText;
  canPickWinner: boolean;
  busyAction: string | null;
  onPickWinner: (participantId: string) => void;
}) {
  // Every prompt and every round, in timeline order, so follow-ups stay visible.
  const blocks = useMemo(() => {
    const result: GridBlock[] = [];
    for (const item of items) {
      const meta = item.data?.huddle_meta;
      if (!meta) {
        if (item.data?.role === "user" && extractItemText(item)) {
          result.push({ kind: "user", item });
        }
        continue;
      }
      const last = result.at(-1);
      if (last?.kind === "round" && last.round === meta.round) {
        last.entries.set(meta.participant_id, item);
      } else {
        result.push({
          kind: "round",
          key: item.id,
          round: meta.round,
          entries: new Map([[meta.participant_id, item]]),
        });
      }
    }
    return result;
  }, [items]);

  // Current competitors, then removed ones that still have answers to show.
  // One whose session was deleted has left the roster, so its column is
  // rebuilt from what its answers recorded.
  const columns = useMemo(() => {
    const answered = new Map<string, HuddleMessageMeta>();
    for (const block of blocks) {
      if (block.kind !== "round") continue;
      for (const [participantId, item] of block.entries) {
        const meta = item.data?.huddle_meta;
        if (meta) answered.set(participantId, meta);
      }
    }
    const sorted = [...huddle.participants].sort((a, b) => a.order - b.order);
    const known = new Set(sorted.map((p) => p.id));
    const deleted = [...answered.values()]
      .filter((meta) => !known.has(meta.participant_id))
      .map((meta, index): HuddleParticipant => ({
        id: meta.participant_id,
        display_name: meta.display_name,
        harness: meta.harness,
        model: meta.model,
        role: meta.role,
        order: sorted.length + index,
        active: false,
      }));
    return [
      ...sorted.filter((p) => p.active),
      ...sorted.filter((p) => !p.active && answered.has(p.id)),
      ...deleted,
    ];
  }, [huddle.participants, blocks]);

  const speakingIds = speakingParticipantIds(huddle);
  const liveRound = speakingIds.length > 0 ? huddle.current_round : null;
  const lastRound = blocks.findLast((block) => block.kind === "round");
  const showLiveRow =
    liveRound !== null && !(lastRound?.kind === "round" && lastRound.round === liveRound);
  const gridStyle = {
    gridTemplateColumns: `repeat(${Math.max(columns.length, 1)}, minmax(280px, 1fr))`,
  };

  const cell = (participant: HuddleParticipant, round: number, entry?: WireMessageItem) => {
    const live =
      liveRound === round && speakingIds.includes(participant.id)
        ? liveText[participant.id]?.round === round
          ? liveText[participant.id].text
          : ""
        : null;
    if (!entry && live === null) return <div key={participant.id} />;
    const kind = entry?.data?.huddle_meta?.kind;
    return (
      <div
        key={participant.id}
        data-testid={`competition-cell-${participant.id}-${round}`}
        className={cn(
          "rounded-xl border p-3 text-sm",
          kind === "pass"
            ? "border-dashed border-border/70 bg-muted/30 text-xs text-muted-foreground"
            : kind === "error"
              ? "border-destructive/40 bg-destructive/10"
              : !entry
                ? "border-blue-500/30 bg-blue-500/5"
                : "border-border/80 bg-background",
        )}
      >
        {!entry ? (
          live ? (
            <ProseMarkdown>{live}</ProseMarkdown>
          ) : (
            <span className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
              <Loader2Icon className="size-3 animate-spin" />
              Working…
            </span>
          )
        ) : kind === "pass" ? (
          "Passed — no further changes."
        ) : kind === "error" ? (
          <div className="whitespace-pre-wrap">{extractItemText(entry)}</div>
        ) : (
          <ProseMarkdown>{extractItemText(entry)}</ProseMarkdown>
        )}
      </div>
    );
  };

  return (
    // Scrolls sideways once the competitors no longer fit.
    <div className="overflow-x-auto pb-2" data-testid="huddle-competition-grid">
      <div className="flex min-w-fit flex-col gap-3">
        <div className="grid gap-4" style={gridStyle}>
          {columns.map((participant) => {
            const isWinner = huddle.winner_participant_id === participant.id;
            const removed = !participant.active;
            return (
              <div
                key={participant.id}
                data-testid={`competition-column-${participant.id}`}
                className={cn(
                  "flex items-start justify-between gap-2 rounded-2xl border p-3",
                  isWinner
                    ? "border-emerald-500 bg-emerald-500/5 ring-1 ring-emerald-500/30"
                    : "border-border bg-card",
                  removed && "opacity-70",
                )}
              >
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5">
                    <span className="truncate text-sm font-semibold">
                      {participant.display_name}
                    </span>
                    {isWinner && (
                      <span
                        data-testid={`competition-winner-badge-${participant.id}`}
                        className="inline-flex items-center gap-1 rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold text-emerald-700 dark:text-emerald-300"
                      >
                        <TrophyIcon className="size-3" />
                        Winner
                      </span>
                    )}
                    {removed && (
                      <span className="rounded-full bg-muted px-2 py-0.5 text-[10px] text-muted-foreground">
                        {participant.child_session_id ? "Removed" : "Deleted"}
                      </span>
                    )}
                  </div>
                  <ParticipantIdentity
                    harness={participant.harness}
                    model={participant.model}
                    hostId={hostId}
                    className="mt-0.5 block text-[11px] text-muted-foreground"
                  />
                  {participant.workspace_subdir && (
                    <div className="mt-0.5 font-mono text-[10px] text-muted-foreground/80">
                      subdir: {participant.workspace_subdir}
                    </div>
                  )}
                </div>
                {canPickWinner && !removed && (
                  <Button
                    type="button"
                    size="xs"
                    variant={isWinner ? "default" : "outline"}
                    disabled={busyAction !== null}
                    data-testid={`competition-pick-winner-${participant.id}`}
                    onClick={() => onPickWinner(participant.id)}
                  >
                    <TrophyIcon className="size-3" />
                    {isWinner ? "Continue" : "Pick winner"}
                  </Button>
                )}
              </div>
            );
          })}
        </div>

        {blocks.map((block, index) =>
          block.kind === "user" ? (
            <UserPrompt
              key={block.item.id}
              text={extractItemText(block.item)}
              label={index === 0 ? "Challenge" : "Follow-up"}
            />
          ) : (
            <div key={block.key} className="flex flex-col gap-2">
              <RoundDivider round={block.round} />
              <div className="grid gap-4" style={gridStyle}>
                {columns.map((participant) =>
                  cell(participant, block.round, block.entries.get(participant.id)),
                )}
              </div>
            </div>
          ),
        )}

        {showLiveRow && liveRound !== null && (
          <div className="flex flex-col gap-2">
            <RoundDivider round={liveRound} />
            <div className="grid gap-4" style={gridStyle}>
              {columns.map((participant) => cell(participant, liveRound))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
