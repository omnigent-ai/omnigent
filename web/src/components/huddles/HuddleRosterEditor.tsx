import {
  ArrowDownIcon,
  ArrowUpIcon,
  GavelIcon,
  PlusIcon,
  Trash2Icon,
  UsersIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useHostModelOptions } from "@/hooks/useHosts";
import {
  type HuddleAgentOption,
  type HuddleDraftParticipant,
  type HuddleMode,
  MAX_HUDDLE_PARTICIPANTS,
  newDraftParticipant,
  reindexDraftParticipants,
} from "@/lib/huddlesApi";
import { cn } from "@/lib/utils";

export interface HuddleRosterEditorProps {
  mode: HuddleMode;
  participants: HuddleDraftParticipant[];
  onChangeParticipants: (next: HuddleDraftParticipant[]) => void;
  /** The coding agents available on the huddle's host. */
  agentOptions: readonly HuddleAgentOption[];
  /** The host whose model lists the pickers show; `null` shows the default only. */
  hostId: string | null;
  disabled?: boolean;
  disabledReason?: string;
  /** Shown under the roster of a live huddle, where a swap restarts the agent. */
  swapNotice?: string;
}

// A native select dressed like the app's `Input`, so a row's fields share one
// height, radius and border.
const SELECT =
  "h-8 w-full min-w-0 rounded-lg border border-input bg-transparent px-2 text-ui outline-none transition-colors focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:cursor-not-allowed disabled:opacity-50";

// One grid for every row: slot badge, name, harness, model, row actions. The
// fixed tracks keep the fields of different rows in the same columns.
const ROW_GRID =
  "grid grid-cols-1 items-center gap-2 md:grid-cols-[5.5rem_minmax(0,1fr)_11rem_13rem_auto]";

export function HuddleRosterEditor({
  mode,
  participants,
  onChangeParticipants,
  agentOptions,
  hostId,
  disabled = false,
  disabledReason,
  swapNotice,
}: HuddleRosterEditorProps) {
  const canAdd = agentOptions.length > 0 && participants.length < MAX_HUDDLE_PARTICIPANTS;
  const debaterCount = participants.filter((p) => p.role === "debater").length;
  // A Debate keeps its Judge and at least two debaters; the others, a minimum headcount.
  const canRemoveParticipant = (participant: HuddleDraftParticipant) =>
    mode === "debate"
      ? participant.role === "debater" && debaterCount > 2
      : participants.length > (mode === "competition" ? 2 : 1);

  const updateParticipant = (
    localId: string,
    updater: (current: HuddleDraftParticipant) => HuddleDraftParticipant,
  ) => {
    const next = participants.map((p) => (p.localId === localId ? updater(p) : p));
    onChangeParticipants(reindexDraftParticipants(next));
  };

  const handleAddAgent = () => {
    if (!canAdd || disabled) return;
    const picked = agentOptions[participants.length % agentOptions.length];
    if (mode !== "debate") {
      onChangeParticipants(
        reindexDraftParticipants([...participants, newDraftParticipant(picked)]),
      );
      return;
    }
    // A Debate gains a debater, who speaks after the others and before the Judge.
    const judgeIndex = participants.findIndex((p) => p.role === "judge");
    const next = [...participants];
    next.splice(
      judgeIndex === -1 ? next.length : judgeIndex,
      0,
      newDraftParticipant(picked, "debater"),
    );
    onChangeParticipants(reindexDraftParticipants(next));
  };

  const handleRemoveAgent = (participant: HuddleDraftParticipant) => {
    if (disabled || !canRemoveParticipant(participant)) return;
    onChangeParticipants(
      reindexDraftParticipants(participants.filter((p) => p.localId !== participant.localId)),
    );
  };

  const handleMove = (index: number, delta: -1 | 1) => {
    if (disabled) return;
    const target = index + delta;
    if (target < 0 || target >= participants.length) return;
    // In Debate, only the Debater slots swap; the Judge stays fixed.
    if (
      mode === "debate" &&
      (participants[index].role === "judge" || participants[target].role === "judge")
    ) {
      return;
    }
    const next = [...participants];
    const [moved] = next.splice(index, 1);
    next.splice(target, 0, moved);
    onChangeParticipants(next);
  };

  const names = participants.map((p) => p.displayName.trim().toLowerCase());

  return (
    <div className="flex flex-col gap-4" data-testid="huddle-roster-editor">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <UsersIcon className="size-4 text-muted-foreground" />
          <h2 className="text-sm font-medium">
            {mode === "debate"
              ? `Debate roster (${debaterCount} Debaters + 1 Judge)`
              : mode === "competition"
                ? `Competitors (${participants.length} side-by-side columns)`
                : `Forum agents (${participants.length})`}
          </h2>
        </div>
        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            disabled={disabled || !canAdd}
            data-testid="huddle-add-agent-button"
            onClick={handleAddAgent}
          >
            <PlusIcon className="size-3.5" />
            {mode === "debate" ? "Add debater" : "Add agent"}
          </Button>
        </div>
      </div>

      {disabled && disabledReason && (
        <p
          className="rounded-lg border border-border/70 bg-muted/40 px-3 py-2 text-xs text-muted-foreground"
          data-testid="huddle-roster-locked-notice"
        >
          {disabledReason}
        </p>
      )}

      {mode === "forum" && participants.length === 1 && (
        <p
          className="rounded-lg border border-border/70 bg-muted/40 px-3 py-2 text-xs text-muted-foreground"
          data-testid="huddle-solo-forum-notice"
        >
          With 1 agent selected, this will run as a standard single-agent session.
        </p>
      )}

      {agentOptions.length === 0 && participants.length === 0 && (
        <p
          className="rounded-lg border border-border/70 bg-muted/40 px-3 py-2 text-xs text-muted-foreground"
          data-testid="huddle-no-agents-notice"
        >
          No coding agents are set up on this host yet.
        </p>
      )}

      <div className="flex flex-col gap-2.5">
        {participants.map((participant, index) => (
          <ParticipantRow
            key={participant.localId}
            mode={mode}
            index={index}
            debaterNumber={
              participants.slice(0, index + 1).filter((p) => p.role === "debater").length
            }
            participant={participant}
            neighbours={[participants[index - 1], participants[index + 1]]}
            duplicateName={
              names[index] !== "" && names.indexOf(names[index]) !== names.lastIndexOf(names[index])
            }
            agentOptions={agentOptions}
            hostId={hostId}
            disabled={disabled}
            canRemove={!disabled && canRemoveParticipant(participant)}
            onUpdate={(updater) => updateParticipant(participant.localId, updater)}
            onMove={(delta) => handleMove(index, delta)}
            onRemove={() => handleRemoveAgent(participant)}
          />
        ))}
      </div>

      {swapNotice && !disabled && (
        <p className="text-xs text-muted-foreground" data-testid="huddle-swap-notice">
          {swapNotice}
        </p>
      )}
    </div>
  );
}

function ParticipantRow({
  mode,
  index,
  debaterNumber,
  participant,
  neighbours,
  duplicateName,
  agentOptions,
  hostId,
  disabled,
  canRemove,
  onUpdate,
  onMove,
  onRemove,
}: {
  mode: HuddleMode;
  index: number;
  /** Debate: this debater's place in the speaking order, from 1. */
  debaterNumber: number;
  participant: HuddleDraftParticipant;
  neighbours: [HuddleDraftParticipant | undefined, HuddleDraftParticipant | undefined];
  duplicateName: boolean;
  agentOptions: readonly HuddleAgentOption[];
  hostId: string | null;
  disabled: boolean;
  canRemove: boolean;
  onUpdate: (updater: (current: HuddleDraftParticipant) => HuddleDraftParticipant) => void;
  onMove: (delta: -1 | 1) => void;
  onRemove: () => void;
}) {
  // The models this harness offers on the huddle's host, as in New session.
  const { data: hostModels } = useHostModelOptions(hostId, participant.harness, true, {
    poll: false,
  });
  const models = hostModels ?? [];
  const isJudge = participant.role === "judge";
  const [previous, next] = neighbours;
  const fixedSlot = (other: HuddleDraftParticipant | undefined) =>
    mode === "debate" && (isJudge || other?.role === "judge");
  const canMoveUp = !disabled && previous !== undefined && !fixedSlot(previous);
  const canMoveDown = !disabled && next !== undefined && !fixedSlot(next);
  // Keep a harness or model the host no longer lists selectable, so saving does not change it.
  const harnessListed = agentOptions.some((option) => option.harness === participant.harness);
  const modelListed =
    participant.model === "" || models.some((model) => model.id === participant.model);
  const label = participant.displayName || `agent ${index + 1}`;

  return (
    <div
      data-testid={`huddle-participant-row-${index}`}
      className={cn(
        "flex flex-col gap-2.5 rounded-xl border p-3 transition-colors",
        isJudge ? "border-amber-500/40 bg-amber-500/5" : "border-border bg-card",
      )}
    >
      <div className={ROW_GRID}>
        <span
          className={cn(
            "inline-flex h-8 items-center justify-center gap-1 justify-self-start rounded-lg px-2.5 text-xs font-medium md:justify-self-stretch",
            isJudge
              ? "bg-amber-500/15 text-amber-700 dark:text-amber-300"
              : "bg-muted text-muted-foreground",
          )}
        >
          {isJudge ? (
            <>
              <GavelIcon className="size-3" />
              Judge
            </>
          ) : mode === "debate" ? (
            `Debater ${debaterNumber}`
          ) : (
            `#${index + 1}`
          )}
        </span>

        <Input
          type="text"
          value={participant.displayName}
          disabled={disabled}
          maxLength={80}
          aria-label={`Agent ${index + 1} name`}
          aria-invalid={duplicateName}
          data-testid={`huddle-participant-name-${index}`}
          onChange={(e) =>
            onUpdate((cur) => ({
              ...cur,
              displayName: e.target.value,
              // Clearing the field goes back to the generated name on blur, not while typing.
              customName: true,
            }))
          }
          onBlur={() => {
            if (!participant.displayName.trim()) {
              onUpdate((cur) => ({ ...cur, customName: false }));
            }
          }}
          placeholder="Agent name"
          className="font-medium"
        />

        <select
          aria-label={`Agent ${index + 1} harness`}
          data-testid={`huddle-participant-harness-${index}`}
          value={participant.harness}
          disabled={disabled}
          onChange={(e) => {
            const option = agentOptions.find((o) => o.harness === e.target.value);
            if (!option) return;
            onUpdate((cur) => ({
              ...cur,
              harness: option.harness,
              agentId: option.agentId,
              model: "",
            }));
          }}
          className={SELECT}
        >
          {!harnessListed && <option value={participant.harness}>{participant.harness}</option>}
          {agentOptions.map((option) => (
            <option key={option.harness} value={option.harness}>
              {option.label}
            </option>
          ))}
        </select>

        <select
          aria-label={`Agent ${index + 1} model`}
          data-testid={`huddle-participant-model-${index}`}
          value={participant.model}
          disabled={disabled}
          onChange={(e) => onUpdate((cur) => ({ ...cur, model: e.target.value }))}
          className={SELECT}
        >
          <option value="">Default model</option>
          {!modelListed && <option value={participant.model}>{participant.model}</option>}
          {models.map((model) => (
            <option key={model.id} value={model.id}>
              {model.displayName || model.id}
            </option>
          ))}
        </select>

        <div className="flex items-center justify-end gap-0.5">
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            disabled={!canMoveUp}
            aria-label={`Move ${label} up`}
            data-testid={`huddle-participant-up-${index}`}
            onClick={() => onMove(-1)}
          >
            <ArrowUpIcon className="size-3.5" />
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            disabled={!canMoveDown}
            aria-label={`Move ${label} down`}
            data-testid={`huddle-participant-down-${index}`}
            onClick={() => onMove(1)}
          >
            <ArrowDownIcon className="size-3.5" />
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            disabled={!canRemove}
            aria-label={`Remove ${label}`}
            data-testid={`huddle-participant-remove-${index}`}
            onClick={onRemove}
          >
            <Trash2Icon className="size-3.5" />
          </Button>
        </div>
      </div>

      {duplicateName && (
        <p className="text-xs text-destructive md:pl-[6rem]">Each agent needs a different name.</p>
      )}

      {mode === "debate" && participant.role === "debater" && (
        <div className={ROW_GRID}>
          <label
            htmlFor={`huddle-stance-${participant.localId}`}
            className="text-xs text-muted-foreground md:text-center"
          >
            Stance
          </label>
          <Input
            id={`huddle-stance-${participant.localId}`}
            type="text"
            value={participant.stance}
            disabled={disabled}
            maxLength={500}
            aria-label={`Debater ${debaterNumber} stance`}
            data-testid={`huddle-participant-stance-${index}`}
            onChange={(e) => onUpdate((cur) => ({ ...cur, stance: e.target.value }))}
            placeholder="Optional, e.g. argue in favor of a modular monolith"
            className="md:col-span-3"
          />
        </div>
      )}
    </div>
  );
}
