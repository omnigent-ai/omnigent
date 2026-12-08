import { useEffect, useState, type ComponentProps } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  DndContext,
  KeyboardSensor,
  MouseSensor,
  TouchSensor,
  closestCenter,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import {
  SortableContext,
  arrayMove,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from "@dnd-kit/sortable";
import { GripVerticalIcon, PlusIcon, Trash2Icon, Undo2Icon } from "lucide-react";
import { customAlphabet } from "nanoid";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import {
  updateTicketStages,
  type TicketOutcome,
  type TicketStage,
  type TicketStageChanges,
  type TicketStages,
} from "@/lib/projectTicketsApi";
import { cn } from "@/lib/utils";
import { FactoryStagesDialog } from "./FactoryStagesDialog";
import { TicketError } from "./TicketControls";
import { TicketStageAppearancePicker, TicketStageIcon } from "./TicketStageAppearance";
import { useFactoryProject } from "./useFactoryProject";
import { useTicketProject, useTicketStages } from "./useProjectTickets";

const stageToken = customAlphabet("abcdefghijklmnopqrstuvwxyz0123456789", 12);
const NO_MOVE_DESTINATION = "__none__";
const AUTOMATIC_REVIEW_STAGE = "__automatic__";

interface StagesDialogProps {
  projectName: string;
  onClose: () => void;
  onCloseAutoFocus?: ComponentProps<typeof DialogContent>["onCloseAutoFocus"];
}

/** Edits the board's stages; Factory's own editor and rules where Factory runs the project. */
export function ProjectTicketStagesDialog(props: StagesDialogProps) {
  const factory = useFactoryProject(props.projectName);
  const client = useQueryClient();
  if (factory.projectId === null) return <BoardStagesDialog {...props} />;
  const factoryProjectId = factory.projectId;
  return (
    <FactoryStagesDialog
      projectId={factoryProjectId}
      owner={factory.owner}
      onClose={() => {
        // The board reads the same stages and may have had tickets moved.
        void client.invalidateQueries({ queryKey: ["project-tickets", factoryProjectId] });
        props.onClose();
      }}
    />
  );
}

function BoardStagesDialog({ projectName, onClose, onCloseAutoFocus }: StagesDialogProps) {
  const { projectId, projects, ensure } = useTicketProject(projectName);
  const query = useTicketStages(projectId, true);
  const [loaded, setLoaded] = useState<TicketStages | null>(null);
  useEffect(() => {
    if (!projects.isLoading && !projects.error && query.data) setLoaded(query.data);
  }, [projects.isLoading, projects.error, query.data]);
  const loadError = projects.error ?? query.error;
  const client = useQueryClient();
  const save = useMutation({
    mutationFn: async (changes: TicketStageChanges) => {
      const id = projectId ?? (await ensure.mutateAsync());
      await updateTicketStages(id, changes);
      return id;
    },
    onSuccess: (id) => {
      void client.invalidateQueries({ queryKey: ["project-tickets", id] });
      onClose();
    },
    onError: () => {
      if (projectId) void query.refetch();
    },
  });
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !save.isPending) onClose();
      }}
    >
      <DialogContent
        className="max-h-[85dvh] overflow-y-auto sm:max-w-2xl"
        aria-describedby={undefined}
        onCloseAutoFocus={onCloseAutoFocus}
      >
        <DialogHeader>
          <DialogTitle>Edit stages</DialogTitle>
        </DialogHeader>
        {loaded ? (
          <StageEditor
            configuration={loaded}
            pending={save.isPending}
            error={save.error}
            onSave={(changes) => save.mutate(changes)}
            onClose={onClose}
          />
        ) : (
          <>
            {(projects.isLoading || query.isPending) && <Spinner aria-label="Loading stages" />}
            <TicketError error={loadError} />
            {loadError && (
              <Button
                variant="ghost"
                onClick={() => void (projects.error ? projects.refetch() : query.refetch())}
              >
                Try again
              </Button>
            )}
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}

/** Active stages first, then end stages, each group keeping its own order. */
function partitioned(stages: TicketStage[]): TicketStage[] {
  return [...stages.filter((stage) => !stage.is_complete), ...stages.filter((s) => s.is_complete)];
}

function StageEditor({
  configuration,
  pending,
  error,
  onSave,
  onClose,
}: {
  configuration: TicketStages;
  pending: boolean;
  error: Error | null;
  onSave: (changes: TicketStageChanges) => void;
  onClose: () => void;
}) {
  // Servers that report outcomes keep several end stages; older ones end tickets in the last.
  const severalEnds = configuration.stages.some((stage) => stage.outcome !== undefined);
  const [edited, setStages] = useState(() =>
    partitioned(configuration.stages.map((stage) => ({ ...stage }))),
  );
  const stages = severalEnds
    ? edited
    : edited.map((stage, index) => ({ ...stage, is_complete: index === edited.length - 1 }));
  const active = stages.filter((stage) => !stage.is_complete);
  const ends = stages.filter((stage) => stage.is_complete);
  const [moves, setMoves] = useState<Record<string, string>>({});
  const pinned = configuration.pinned_review_stage_id ?? null;
  const [reviewChoice, setReviewChoice] = useState(pinned ?? AUTOMATIC_REVIEW_STAGE);
  // Servers that predate the choice don't report a review stage, and refuse one.
  const choosesReviewStage = configuration.review_stage_id !== undefined;
  // The review stage is an active stage after the first, never an end stage.
  const between = active.slice(1);
  const reviewStage = between.some((stage) => stage.id === reviewChoice)
    ? reviewChoice
    : AUTOMATIC_REVIEW_STAGE;
  const automaticName =
    !pinned && configuration.review_stage_id
      ? stages.find((stage) => stage.id === configuration.review_stage_id)?.name
      : undefined;
  const removed = configuration.stages.filter(
    (stage) => !stages.some((current) => current.id === stage.id),
  );
  const occupied = new Set(configuration.occupied_stage_ids ?? []);
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 5 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 250, tolerance: 8 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );
  const names = stages.map((stage) => stage.name.trim().toLocaleLowerCase());
  const validation = names.some((name) => !name)
    ? "Give every stage a name."
    : new Set(names).size !== names.length
      ? "Stage names must be unique."
      : ends.length === 0
        ? "Keep at least one end stage."
        : stages.length > 1 && active.length === 0
          ? "Keep at least one stage before the end stages: tickets start in the first."
          : null;
  const missingMoveDestination = removed.some(
    (stage) => occupied.has(stage.id) && !stages.some((target) => target.id === moves[stage.id]),
  );
  const canSave = !validation && !missingMoveDestination;
  const change = (id: string, fields: Partial<TicketStage>) =>
    setStages((current) =>
      current.map((stage) => (stage.id === id ? { ...stage, ...fields } : stage)),
    );
  const removeStage = (id: string) =>
    setStages((current) => current.filter((stage) => stage.id !== id));
  const groups = severalEnds
    ? [
        { key: "active", label: "Stages", hint: "Tickets start in the first.", items: active },
        { key: "end", label: "End stages", hint: "Moving a ticket here finishes it.", items: ends },
      ]
    : [{ key: "all", label: "Project stages", hint: null, items: stages }];
  return (
    <form
      className="space-y-4"
      onSubmit={(event) => {
        event.preventDefault();
        if (pending || !canSave) return;
        onSave({
          stages: stages.map((stage) => ({
            ...stage,
            name: stage.name.trim(),
            instructions: stage.instructions.trim(),
            // Older servers refuse an outcome field, so only send it to ones that report it.
            ...(severalEnds && {
              outcome: stage.is_complete ? (stage.outcome ?? "done") : null,
            }),
          })),
          initial_stage_id: stages[0].id,
          // Automatic unpins, leaving the default.
          ...(choosesReviewStage && {
            pinned_review_stage_id: reviewStage === AUTOMATIC_REVIEW_STAGE ? null : reviewStage,
          }),
          moves: Object.fromEntries(
            removed
              .filter((stage) => stages.some((target) => target.id === moves[stage.id]))
              .map((stage) => [stage.id, moves[stage.id]]),
          ),
        });
      }}
    >
      <DndContext
        sensors={sensors}
        collisionDetection={closestCenter}
        onDragEnd={({ active: dragged, over }) => {
          if (pending || !over || dragged.id === over.id) return;
          const from = edited.findIndex((stage) => stage.id === dragged.id);
          const to = edited.findIndex((stage) => stage.id === over.id);
          if (from < 0 || to < 0) return;
          // Dropped among the other group's stages, a stage joins that group.
          const target = edited[to];
          const moved = arrayMove(edited, from, to).map((stage) =>
            stage.id === dragged.id && severalEnds
              ? {
                  ...stage,
                  is_complete: target.is_complete,
                  outcome: target.is_complete ? (stage.outcome ?? "done") : null,
                }
              : stage,
          );
          setStages(severalEnds ? partitioned(moved) : moved);
        }}
      >
        {groups.map((group) => (
          <section key={group.key} className="space-y-2" aria-label={group.label}>
            {group.hint && (
              <div className="flex flex-wrap items-baseline justify-between gap-x-3">
                <p className="text-sm font-medium">{group.label}</p>
                <p className="text-sm text-muted-foreground">{group.hint}</p>
              </div>
            )}
            <SortableContext
              items={group.items.map((stage) => stage.id)}
              strategy={verticalListSortingStrategy}
            >
              <ol aria-label={group.label} className="space-y-2">
                {group.items.map((stage) => (
                  <StageRow
                    key={stage.id}
                    stage={stage}
                    index={stages.indexOf(stage)}
                    pending={pending}
                    onlyStage={stages.length === 1}
                    lastEndStage={severalEnds && stage.is_complete && ends.length === 1}
                    showOutcome={severalEnds && stage.is_complete}
                    onChange={(fields) => change(stage.id, fields)}
                    onRemove={() => removeStage(stage.id)}
                  />
                ))}
              </ol>
            </SortableContext>
            {group.key === "end" && (
              <p className="text-sm text-muted-foreground">
                Done counts as delivered; Cancelled is finished but not delivered. Changing it also
                re-counts the tickets already there.
              </p>
            )}
            {group.key !== "end" && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={pending || stages.length >= 20}
                onClick={() => {
                  const added = {
                    id: `stage-${stageToken()}`,
                    name: "",
                    instructions: "",
                    is_complete: false,
                  };
                  // With end stages, a new stage goes before them; otherwise it ends the list.
                  setStages(severalEnds ? [...active, added, ...ends] : [...stages, added]);
                }}
              >
                <PlusIcon aria-hidden /> Add stage
              </Button>
            )}
            {group.key === "end" && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={pending || stages.length >= 20}
                onClick={() =>
                  setStages([
                    ...stages,
                    {
                      id: `stage-${stageToken()}`,
                      name: "",
                      instructions: "",
                      is_complete: true,
                      outcome: "done",
                    },
                  ])
                }
              >
                <PlusIcon aria-hidden /> Add end stage
              </Button>
            )}
          </section>
        ))}
      </DndContext>
      {choosesReviewStage && (
        <div className="space-y-1.5">
          <p className="text-sm font-medium">Review stage</p>
          <Select value={reviewStage} disabled={pending} onValueChange={setReviewChoice}>
            <SelectTrigger aria-label="Review stage" className="w-full">
              <SelectValue />
            </SelectTrigger>
            <SelectContent position="popper">
              <SelectItem value={AUTOMATIC_REVIEW_STAGE}>
                {automaticName
                  ? `Automatic (${automaticName})`
                  : pinned
                    ? "Automatic"
                    : "Automatic (none found)"}
              </SelectItem>
              {between.map((stage) => (
                <SelectItem key={stage.id} value={stage.id}>
                  <TicketStageIcon stage={stage} />
                  {stage.name || "Unnamed stage"}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <p className="text-sm text-muted-foreground">
            Tickets moved into this stage go to the project's Reviewer. Automatic uses a stage with
            "review" in its name. End stages can't be the review stage.
          </p>
        </div>
      )}
      {removed.map((stage) => (
        <div key={stage.id} className="space-y-2 rounded-lg border border-border/60 p-3 text-sm">
          <div className="flex items-center justify-between gap-2">
            <p className="min-w-0 text-left wrap-anywhere">
              Move tickets from <strong className="font-semibold">{stage.name}</strong> to
            </p>
            <Button
              type="button"
              variant="outline"
              size="sm"
              aria-label={`Undo removal of ${stage.name}`}
              disabled={pending || stages.length >= 20}
              onClick={() =>
                setStages(severalEnds ? partitioned([...edited, stage]) : [...edited, stage])
              }
            >
              <Undo2Icon aria-hidden />
              Undo
            </Button>
          </div>
          <Select
            value={stages.some((target) => target.id === moves[stage.id]) ? moves[stage.id] : ""}
            disabled={pending}
            onValueChange={(value) =>
              setMoves({ ...moves, [stage.id]: value === NO_MOVE_DESTINATION ? "" : value })
            }
          >
            <SelectTrigger aria-label={`Move tickets from ${stage.name} to`} className="w-full">
              <SelectValue
                placeholder={
                  occupied.has(stage.id)
                    ? "Choose a stage…"
                    : "No tickets currently — choose a fallback (optional)"
                }
              />
            </SelectTrigger>
            <SelectContent position="popper">
              <SelectItem value={NO_MOVE_DESTINATION}>
                {occupied.has(stage.id) ? "Choose a stage…" : "No fallback"}
              </SelectItem>
              {stages.map((target) => (
                <SelectItem key={target.id} value={target.id}>
                  <TicketStageIcon stage={target} />
                  {target.name || "Unnamed stage"}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
      ))}
      {validation && <p className="text-sm text-muted-foreground">{validation}</p>}
      <TicketError error={error} />
      <DialogFooter>
        <Button type="button" variant="ghost" disabled={pending} onClick={onClose}>
          Cancel
        </Button>
        <Button type="submit" loading={pending} disabled={!canSave}>
          Save stages
        </Button>
      </DialogFooter>
    </form>
  );
}

/** Done or Cancelled for an end stage, as a two-option radio group. */
function OutcomeSwitch({
  stage,
  disabled,
  onChange,
}: {
  stage: TicketStage;
  disabled: boolean;
  onChange: (outcome: TicketOutcome) => void;
}) {
  const current = stage.outcome ?? "done";
  const name = stage.name || "this stage";
  return (
    <div
      role="radiogroup"
      aria-label={`Outcome of ${name}`}
      className="inline-flex shrink-0 rounded-lg bg-muted p-0.5 text-xs"
    >
      {(["done", "cancelled"] as const).map((outcome) => (
        <button
          key={outcome}
          type="button"
          role="radio"
          aria-checked={current === outcome}
          disabled={disabled}
          onClick={() => onChange(outcome)}
          className={cn(
            "rounded-md px-2.5 py-1 font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50",
            current === outcome
              ? "bg-background text-foreground shadow-sm ring-1 ring-border"
              : "text-muted-foreground hover:text-foreground",
          )}
        >
          {outcome === "done" ? "Done" : "Cancelled"}
        </button>
      ))}
    </div>
  );
}

function StageRow({
  stage,
  index,
  onlyStage,
  lastEndStage,
  showOutcome,
  pending,
  onChange,
  onRemove,
}: {
  stage: TicketStage;
  index: number;
  onlyStage: boolean;
  /** The only end stage left: a project needs one, so it can't be removed. */
  lastEndStage: boolean;
  showOutcome: boolean;
  pending: boolean;
  onChange: (fields: Partial<TicketStage>) => void;
  onRemove: () => void;
}) {
  const {
    attributes,
    listeners,
    setNodeRef,
    setActivatorNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id: stage.id, disabled: pending });
  return (
    <li
      ref={setNodeRef}
      className="flex items-center gap-2 rounded-lg border border-border/60 bg-background p-3"
      style={{
        transform: transform ? `translate3d(${transform.x}px, ${transform.y}px, 0)` : undefined,
        transition,
        opacity: isDragging ? 0.5 : 1,
      }}
    >
      <Button
        ref={setActivatorNodeRef}
        {...attributes}
        {...listeners}
        type="button"
        variant="ghost"
        size="icon-sm"
        className="touch-none text-muted-foreground"
        disabled={pending}
        aria-label={`Reorder ${stage.name || `stage ${index + 1}`}`}
      >
        <GripVerticalIcon aria-hidden />
      </Button>
      <TicketStageAppearancePicker stage={stage} disabled={pending} onChange={onChange} />
      <div className="grid min-w-0 flex-1 gap-2">
        <Input
          aria-label={`Stage name ${index + 1}`}
          className="focus-visible:ring-0"
          required
          maxLength={60}
          value={stage.name}
          disabled={pending}
          placeholder="Stage name"
          onChange={(event) => onChange({ name: event.target.value })}
        />
        <Input
          aria-label={`Instructions for ${stage.name || `stage ${index + 1}`}`}
          className="focus-visible:ring-0"
          value={stage.instructions}
          maxLength={500}
          disabled={pending}
          placeholder="Optional instruction for this stage…"
          onChange={(event) => onChange({ instructions: event.target.value })}
        />
      </div>
      {showOutcome && (
        <OutcomeSwitch
          stage={stage}
          disabled={pending}
          onChange={(outcome) => onChange({ outcome })}
        />
      )}
      <Button
        type="button"
        variant="ghost"
        size="icon-sm"
        disabled={pending || onlyStage || lastEndStage}
        aria-label={`Remove ${stage.name || `stage ${index + 1}`}`}
        title={lastEndStage ? "A project needs at least one end stage" : undefined}
        onClick={onRemove}
      >
        <Trash2Icon aria-hidden />
      </Button>
    </li>
  );
}
