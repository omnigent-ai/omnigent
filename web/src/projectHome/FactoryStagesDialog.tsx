// Edit a Factory project's stages: the active stages tickets move through, then the end
// stages that finish them, each Done or Cancelled. Saving needs Editor; the server decides.

import { useState, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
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
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from "@dnd-kit/sortable";
import {
  ArrowDownToLineIcon,
  ArrowUpToLineIcon,
  GripVerticalIcon,
  PlusIcon,
  Trash2Icon,
  Undo2Icon,
} from "lucide-react";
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
import { RadioGroup, RadioGroupSwatch } from "@/components/ui/radio-group";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import {
  editStages,
  factoryKeys,
  getFactorySettings,
  getTicketSummary,
  writeErrorMessage,
  type FactorySettings,
  type FactoryStage,
  type StageEdit,
  type StageOutcome,
} from "@/lib/factoryApi";
import { supportsOutcomes } from "@/lib/factoryStages";
import {
  ACTIVE_GROUP,
  END_GROUP,
  addStage,
  editedStages,
  moveStage,
  restoreStage,
  stageEdit,
  stageProblem,
  type EditedStage,
} from "./factoryStageEdit";

const STAGES_MAX = 20;
const stageToken = customAlphabet("abcdefghijklmnopqrstuvwxyz0123456789", 12);

export function FactoryStagesDialog({
  projectId,
  onClose,
}: {
  projectId: string;
  onClose: () => void;
}) {
  // Edit only what the server says now: a cached copy could undo another editor's change.
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId),
    queryFn: () => getFactorySettings(projectId),
    staleTime: 0,
  });
  const summary = useQuery({
    queryKey: [...factoryKeys.board(projectId), "summary"],
    queryFn: () => getTicketSummary(projectId),
    staleTime: 0,
  });
  // The first fresh stages, kept so a later refresh doesn't change what's being edited.
  const [loaded, setLoaded] = useState<FactoryStage[] | null>(null);
  // A refetch that fails keeps the cached copy, so only a successful one counts.
  const fresh =
    settings.isSuccess && settings.isFetchedAfterMount ? settings.data.stages.stages : undefined;
  if (loaded === null && fresh !== undefined) setLoaded(fresh);
  const queryClient = useQueryClient();
  const save = useMutation({
    mutationFn: (edit: StageEdit) => editStages(projectId, edit),
    onSuccess: (stages) => {
      queryClient.setQueryData<FactorySettings>(
        factoryKeys.settings(projectId),
        (current) => current && { ...current, stages },
      );
      void queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
      void queryClient.invalidateQueries({ queryKey: factoryKeys.board(projectId) });
      // Tickets in a removed stage moved, so an open ticket's stage may have changed.
      void queryClient.invalidateQueries({ queryKey: factoryKeys.tickets(projectId) });
      onClose();
    },
  });
  let content: ReactNode = (
    <Spinner className="size-5 text-muted-foreground" aria-label="Loading stages" />
  );
  if (loaded !== null) {
    content = (
      <StageEditor
        stages={loaded}
        occupancy={{
          counts:
            summary.isSuccess && summary.isFetchedAfterMount ? summary.data.stages : undefined,
          failed: summary.isError && !summary.isFetching,
          retry: () => void summary.refetch(),
        }}
        pending={save.isPending}
        error={save.isError ? save.error : null}
        onSave={(edit) => save.mutate(edit)}
        onClose={onClose}
      />
    );
  } else if (settings.isError && !settings.isFetching) {
    content = (
      <div role="alert" className="flex flex-col items-start gap-2 text-sm">
        <span className="text-muted-foreground">Couldn’t load the stages.</span>
        <Button variant="outline" size="sm" onClick={() => void settings.refetch()}>
          Try again
        </Button>
      </div>
    );
  }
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
      >
        <DialogHeader>
          <DialogTitle>Edit stages</DialogTitle>
        </DialogHeader>
        {content}
      </DialogContent>
    </Dialog>
  );
}

/** What a removed stage's destination picker says before one is chosen. */
function movePlaceholder(failed: boolean, known: boolean, holdsTickets: boolean): string {
  if (failed) return "Couldn’t check its tickets";
  if (!known) return "Checking its tickets…";
  return holdsTickets ? "Choose a stage…" : "It has no tickets";
}

/** Which stages hold tickets: the board summary's counts, once freshly read. */
interface Occupancy {
  counts?: { id: string; count: number; more: boolean }[];
  failed: boolean;
  retry: () => void;
}

function StageEditor({
  stages: original,
  occupancy,
  pending,
  error,
  onSave,
  onClose,
}: {
  stages: FactoryStage[];
  occupancy: Occupancy;
  pending: boolean;
  error: unknown;
  onSave: (edit: StageEdit) => void;
  onClose: () => void;
}) {
  // Only servers that report outcomes keep several end stages; older ones end in the last.
  const severalEnds = supportsOutcomes(original);
  const [rows, setRows] = useState(() => editedStages(original));
  const [moves, setMoves] = useState<Record<string, string>>({});
  const stages = severalEnds
    ? rows
    : rows.map((row, index) => ({ ...row, isEnd: index === rows.length - 1 }));
  const active = stages.filter((row) => !row.isEnd);
  const ends = stages.filter((row) => row.isEnd);
  const removed = original.filter((stage) => !stages.some((row) => row.id === stage.id));
  const { counts } = occupancy;
  const occupied = new Set(
    (counts ?? []).filter((stage) => stage.count > 0 || stage.more).map((stage) => stage.id),
  );
  const problem = stageProblem(stages);
  // Until the counts load, a removed stage might hold tickets that need a destination.
  const unknownTickets = removed.length > 0 && counts === undefined;
  const unmoved = removed.filter(
    (stage) => occupied.has(stage.id) && !stages.some((row) => row.id === moves[stage.id]),
  );
  const canSave = problem === null && !unknownTickets && unmoved.length === 0;
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 5 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 250, tolerance: 8 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );
  const change = (id: string, fields: Partial<EditedStage>) =>
    setRows((current) => current.map((row) => (row.id === id ? { ...row, ...fields } : row)));
  const add = (isEnd: boolean) => {
    const row = { id: `stage-${stageToken()}`, name: "", instructions: "", isEnd };
    setRows((current) => addStage(current, { ...row, outcome: "done" }, severalEnds));
  };
  const groups = severalEnds
    ? [
        {
          key: ACTIVE_GROUP,
          label: "Stages",
          hint: "Tickets start in the first.",
          items: active,
        },
        {
          key: END_GROUP,
          label: "End stages",
          hint: "Moving a ticket here finishes it.",
          items: ends,
        },
      ]
    : [
        {
          key: ACTIVE_GROUP,
          label: "Stages",
          hint: "The last stage finishes a ticket.",
          items: stages,
        },
      ];

  return (
    <form
      className="space-y-4"
      onSubmit={(event) => {
        event.preventDefault();
        if (!pending && canSave) onSave(stageEdit(stages, removed, moves, severalEnds));
      }}
    >
      <DndContext
        sensors={sensors}
        collisionDetection={closestCenter}
        onDragEnd={({ active: dragged, over }) => {
          if (pending || !over) return;
          setRows((current) =>
            moveStage(current, String(dragged.id), String(over.id), severalEnds),
          );
        }}
      >
        {groups.map((group) => (
          <section key={group.key} aria-label={group.label} className="space-y-2">
            <div className="flex flex-wrap items-baseline justify-between gap-x-3">
              <h3 className="text-sm font-medium">{group.label}</h3>
              <p className="text-sm text-muted-foreground">{group.hint}</p>
            </div>
            <SortableContext
              items={group.items.map((row) => row.id)}
              strategy={verticalListSortingStrategy}
            >
              <ol aria-label={group.label} className="space-y-2">
                {group.items.map((row) => (
                  <StageRow
                    key={row.id}
                    stage={row}
                    position={stages.indexOf(row) + 1}
                    pending={pending}
                    removable={
                      stages.length > 1 && !(severalEnds && row.isEnd && ends.length === 1)
                    }
                    showOutcome={severalEnds && row.isEnd}
                    // Each group keeps one stage: tickets start in an active one and end in another.
                    onMoveGroup={
                      severalEnds && (row.isEnd ? ends : active).length > 1
                        ? () =>
                            setRows((current) =>
                              moveStage(
                                current,
                                row.id,
                                row.isEnd ? ACTIVE_GROUP : END_GROUP,
                                true,
                              ),
                            )
                        : undefined
                    }
                    onChange={(fields) => change(row.id, fields)}
                    onRemove={() => setRows((current) => current.filter((r) => r.id !== row.id))}
                  />
                ))}
              </ol>
            </SortableContext>
            {group.key === END_GROUP && (
              <p className="text-sm text-muted-foreground">
                Done counts as delivered; Cancelled is finished but not delivered.
              </p>
            )}
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={pending || stages.length >= STAGES_MAX}
              onClick={() => add(group.key === END_GROUP)}
            >
              <PlusIcon aria-hidden /> {group.key === END_GROUP ? "Add end stage" : "Add stage"}
            </Button>
          </section>
        ))}
      </DndContext>
      {removed.map((stage) => (
        <div key={stage.id} className="space-y-2 rounded-lg border p-3 text-sm">
          <div className="flex items-center justify-between gap-2">
            <p className="min-w-0 wrap-anywhere">
              Move tickets from <strong className="font-semibold">{stage.name}</strong> to
            </p>
            <Button
              type="button"
              variant="outline"
              size="sm"
              aria-label={`Undo removal of ${stage.name}`}
              disabled={pending || stages.length >= STAGES_MAX}
              onClick={() => {
                const restored = editedStages(original).find((row) => row.id === stage.id);
                if (restored) {
                  setRows((current) => restoreStage(current, restored, original, severalEnds));
                }
              }}
            >
              <Undo2Icon aria-hidden /> Undo
            </Button>
          </div>
          <Select
            value={stages.some((row) => row.id === moves[stage.id]) ? moves[stage.id] : ""}
            disabled={pending}
            onValueChange={(value) => setMoves((current) => ({ ...current, [stage.id]: value }))}
          >
            <SelectTrigger aria-label={`Move tickets from ${stage.name} to`} className="w-full">
              <SelectValue
                placeholder={movePlaceholder(
                  occupancy.failed,
                  counts !== undefined,
                  occupied.has(stage.id),
                )}
              />
            </SelectTrigger>
            <SelectContent position="popper">
              {stages
                .filter((row) => row.name.trim())
                .map((row) => (
                  <SelectItem key={row.id} value={row.id}>
                    {row.name}
                  </SelectItem>
                ))}
            </SelectContent>
          </Select>
        </div>
      ))}
      {unknownTickets && occupancy.failed && (
        <div role="alert" className="flex items-center gap-2 text-sm text-muted-foreground">
          Couldn’t check which stages hold tickets.
          <Button type="button" variant="outline" size="xs" onClick={occupancy.retry}>
            Try again
          </Button>
        </div>
      )}
      {problem && <p className="text-sm text-muted-foreground">{problem}</p>}
      {error !== null && (
        <p role="alert" className="text-sm text-destructive">
          {writeErrorMessage(error)}
        </p>
      )}
      <DialogFooter>
        <Button type="button" variant="ghost" disabled={pending} onClick={onClose}>
          Cancel
        </Button>
        <Button type="submit" disabled={pending || !canSave}>
          {pending ? "Saving…" : "Save stages"}
        </Button>
      </DialogFooter>
    </form>
  );
}

function StageRow({
  stage,
  position,
  pending,
  removable,
  showOutcome,
  onMoveGroup,
  onChange,
  onRemove,
}: {
  stage: EditedStage;
  position: number;
  pending: boolean;
  /** A project keeps at least one stage, and one end stage. */
  removable: boolean;
  showOutcome: boolean;
  /** Moves the stage to the other group: an end stage becomes active, or the reverse. */
  onMoveGroup?: () => void;
  onChange: (fields: Partial<EditedStage>) => void;
  onRemove: () => void;
}) {
  const sortable = useSortable({ id: stage.id, disabled: pending });
  const label = stage.name || `stage ${position}`;
  return (
    <li
      ref={sortable.setNodeRef}
      className="flex items-center gap-2 rounded-lg border bg-background p-3"
      style={{
        transform: sortable.transform
          ? `translate3d(${sortable.transform.x}px, ${sortable.transform.y}px, 0)`
          : undefined,
        transition: sortable.transition,
        opacity: sortable.isDragging ? 0.5 : 1,
      }}
    >
      <Button
        ref={sortable.setActivatorNodeRef}
        {...sortable.attributes}
        {...sortable.listeners}
        type="button"
        variant="ghost"
        size="icon-sm"
        className="touch-none text-muted-foreground"
        disabled={pending}
        aria-label={`Reorder ${label}`}
      >
        <GripVerticalIcon aria-hidden />
      </Button>
      <div className="grid min-w-0 flex-1 gap-2">
        <Input
          aria-label={`Stage name ${position}`}
          required
          maxLength={60}
          value={stage.name}
          disabled={pending}
          placeholder="Stage name"
          onChange={(event) => onChange({ name: event.target.value })}
        />
        <Input
          aria-label={`Instructions for ${label}`}
          value={stage.instructions}
          maxLength={500}
          disabled={pending}
          placeholder="Optional instruction for this stage…"
          onChange={(event) => onChange({ instructions: event.target.value })}
        />
      </div>
      {showOutcome && (
        <RadioGroup
          aria-label={`Outcome of ${stage.name || "this stage"}`}
          value={stage.outcome}
          disabled={pending}
          onValueChange={(outcome) => onChange({ outcome: outcome as StageOutcome })}
          className="flex shrink-0 gap-0.5 rounded-lg bg-muted p-0.5"
        >
          <RadioGroupSwatch value="done" className="h-7 w-auto px-2.5 text-xs font-medium">
            Done
          </RadioGroupSwatch>
          <RadioGroupSwatch value="cancelled" className="h-7 w-auto px-2.5 text-xs font-medium">
            Cancelled
          </RadioGroupSwatch>
        </RadioGroup>
      )}
      {onMoveGroup && (
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          disabled={pending}
          aria-label={`Move ${label} to ${stage.isEnd ? "stages" : "end stages"}`}
          title={stage.isEnd ? "Make it an active stage" : "Make it an end stage"}
          onClick={onMoveGroup}
        >
          {stage.isEnd ? <ArrowUpToLineIcon aria-hidden /> : <ArrowDownToLineIcon aria-hidden />}
        </Button>
      )}
      <Button
        type="button"
        variant="ghost"
        size="icon-sm"
        disabled={pending || !removable}
        aria-label={`Remove ${label}`}
        title={removable ? undefined : "A project keeps at least one stage and one end stage"}
        onClick={onRemove}
      >
        <Trash2Icon aria-hidden />
      </Button>
    </li>
  );
}
