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
  type TicketStage,
  type TicketStageChanges,
  type TicketStages,
} from "@/lib/projectTicketsApi";
import { TicketError } from "./TicketControls";
import { TicketStageAppearancePicker, TicketStageIcon } from "./TicketStageAppearance";
import { useTicketProject, useTicketStages } from "./useProjectTickets";

const stageToken = customAlphabet("abcdefghijklmnopqrstuvwxyz0123456789", 12);
const NO_MOVE_DESTINATION = "__none__";
const AUTOMATIC_REVIEW_STAGE = "__automatic__";

export function ProjectTicketStagesDialog({
  projectName,
  onClose,
  onCloseAutoFocus,
}: {
  projectName: string;
  onClose: () => void;
  onCloseAutoFocus?: ComponentProps<typeof DialogContent>["onCloseAutoFocus"];
}) {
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
  const [stages, setStages] = useState(() => configuration.stages.map((stage) => ({ ...stage })));
  const [moves, setMoves] = useState<Record<string, string>>({});
  const pinned = configuration.pinned_review_stage_id ?? null;
  const [reviewChoice, setReviewChoice] = useState(pinned ?? AUTOMATIC_REVIEW_STAGE);
  // Servers that predate the choice don't report a review stage, and refuse one.
  const choosesReviewStage = configuration.review_stage_id !== undefined;
  const between = stages.slice(1, -1);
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
      : null;
  const missingMoveDestination = removed.some(
    (stage) => occupied.has(stage.id) && !stages.some((target) => target.id === moves[stage.id]),
  );
  const canSave = !validation && !missingMoveDestination;
  const change = (id: string, fields: Partial<TicketStage>) =>
    setStages((current) =>
      current.map((stage) => (stage.id === id ? { ...stage, ...fields } : stage)),
    );
  return (
    <form
      className="space-y-4"
      onSubmit={(event) => {
        event.preventDefault();
        if (pending || !canSave) return;
        onSave({
          stages: stages.map((stage, index) => ({
            ...stage,
            name: stage.name.trim(),
            instructions: stage.instructions.trim(),
            is_complete: index === stages.length - 1,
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
        onDragEnd={({ active, over }) => {
          if (pending || !over || active.id === over.id) return;
          const from = stages.findIndex((stage) => stage.id === active.id);
          const to = stages.findIndex((stage) => stage.id === over.id);
          if (from >= 0 && to >= 0) setStages(arrayMove(stages, from, to));
        }}
      >
        <SortableContext
          items={stages.map((stage) => stage.id)}
          strategy={verticalListSortingStrategy}
        >
          <ol aria-label="Project stages" className="space-y-2">
            {stages.map((stage, index) => (
              <StageRow
                key={stage.id}
                stage={{ ...stage, is_complete: index === stages.length - 1 }}
                index={index}
                pending={pending}
                onlyStage={stages.length === 1}
                onChange={(fields) => change(stage.id, fields)}
                onRemove={() => {
                  const remaining = stages.filter((current) => current.id !== stage.id);
                  setStages(remaining);
                }}
              />
            ))}
          </ol>
        </SortableContext>
      </DndContext>
      <Button
        type="button"
        variant="outline"
        size="sm"
        disabled={pending || stages.length >= 20}
        onClick={() =>
          setStages([
            ...stages,
            { id: `stage-${stageToken()}`, name: "", instructions: "", is_complete: false },
          ])
        }
      >
        <PlusIcon aria-hidden /> Add stage
      </Button>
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
                  <TicketStageIcon stage={{ ...stage, is_complete: false }} />
                  {stage.name || "Unnamed stage"}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <p className="text-sm text-muted-foreground">
            Tickets moved into this stage go to the project's Reviewer. Automatic uses a stage with
            "review" in its name.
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
              onClick={() => setStages([...stages, stage])}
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
              {stages.map((target, index) => (
                <SelectItem key={target.id} value={target.id}>
                  <TicketStageIcon
                    stage={{ ...target, is_complete: index === stages.length - 1 }}
                  />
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

function StageRow({
  stage,
  index,
  onlyStage,
  pending,
  onChange,
  onRemove,
}: {
  stage: TicketStage;
  index: number;
  onlyStage: boolean;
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
      <Button
        type="button"
        variant="ghost"
        size="icon-sm"
        disabled={pending || onlyStage}
        aria-label={`Remove ${stage.name || `stage ${index + 1}`}`}
        onClick={onRemove}
      >
        <Trash2Icon aria-hidden />
      </Button>
    </li>
  );
}
