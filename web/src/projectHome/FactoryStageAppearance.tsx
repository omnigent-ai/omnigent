// A Factory stage's color and icon: stored on the stage when someone picks them, else a
// default from its id and outcome. The board's lane headers, the panel's stage picker and
// the stage editor draw stages through these.

import { useId, useRef } from "react";
import * as RadioGroup from "radix-ui/radio-group";
import {
  CheckIcon,
  CircleCheckIcon,
  CircleDashedIcon,
  CircleDotIcon,
  CircleIcon,
  CircleSlashIcon,
  ClipboardListIcon,
  ClockIcon,
  EyeIcon,
  FlagIcon,
  PauseIcon,
  RocketIcon,
  RotateCcwIcon,
  SearchIcon,
  WrenchIcon,
  type LucideIcon,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { HoverCard, HoverCardContent, HoverCardTrigger } from "@/components/ui/hover-card";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import type { FactoryStage } from "@/lib/factoryApi";
import { cn } from "@/lib/utils";

/** The colors the server accepts for a stage, with how each draws. */
export const STAGE_COLORS = [
  { value: "gray", label: "Gray", text: "text-muted-foreground", tint: "bg-muted" },
  { value: "blue", label: "Blue", text: "text-session-active", tint: "bg-session-active/10" },
  {
    value: "purple",
    label: "Purple",
    text: "text-purple-600 dark:text-purple-400",
    tint: "bg-purple-500/10",
  },
  { value: "pink", label: "Pink", text: "text-brand-accent", tint: "bg-tag-pink" },
  { value: "red", label: "Red", text: "text-status-red", tint: "bg-status-red/10" },
  {
    value: "orange",
    label: "Orange",
    text: "text-orange-600 dark:text-orange-400",
    tint: "bg-orange-500/10",
  },
  { value: "amber", label: "Amber", text: "text-warning", tint: "bg-warning/15" },
  { value: "green", label: "Green", text: "text-success", tint: "bg-success/15" },
] as const;

/** The icons the server accepts for a stage. */
export const STAGE_ICONS = [
  { value: "circle-dashed", label: "Dashed circle", component: CircleDashedIcon },
  { value: "circle", label: "Circle", component: CircleIcon },
  { value: "circle-dot", label: "Circle with dot", component: CircleDotIcon },
  { value: "circle-check", label: "Check", component: CircleCheckIcon },
  { value: "clipboard-list", label: "Checklist", component: ClipboardListIcon },
  { value: "eye", label: "Eye", component: EyeIcon },
  { value: "clock", label: "Clock", component: ClockIcon },
  { value: "pause", label: "Pause", component: PauseIcon },
  { value: "search", label: "Search", component: SearchIcon },
  { value: "flag", label: "Flag", component: FlagIcon },
  { value: "wrench", label: "Wrench", component: WrenchIcon },
  { value: "rocket", label: "Rocket", component: RocketIcon },
] as const;

type StageColor = (typeof STAGE_COLORS)[number];
interface StageIconChoice {
  value: string;
  label: string;
  component: LucideIcon;
}

// A Map, so a stage id such as "constructor" finds no inherited value.
const DEFAULT_ICONS = new Map([
  ["open", "circle-dashed"],
  ["in_progress", "circle-dot"],
  ["review", "eye"],
]);
// Only the web draws a cancelled stage's default; it isn't a stored choice.
const CANCELLED_ICON: StageIconChoice = {
  value: "cancelled",
  label: "Cancelled",
  component: CircleSlashIcon,
};

type AppearanceStage = Pick<FactoryStage, "id" | "color" | "icon" | "is_complete" | "outcome">;

/** How *stage* draws: its stored color and icon, else defaults from its id and outcome. */
export function stageAppearance(stage: AppearanceStage | undefined): {
  color: StageColor;
  icon: StageIconChoice;
} {
  const cancelled = stage?.outcome === "cancelled";
  let defaultColor = "blue";
  if (cancelled) defaultColor = "red";
  else if (stage?.is_complete) defaultColor = "green";
  else if (stage?.id === "open") defaultColor = "gray";
  else if (stage?.id === "review") defaultColor = "amber";
  const defaultIcon = stage?.is_complete
    ? "circle-check"
    : (DEFAULT_ICONS.get(stage?.id ?? "") ?? "circle-dot");
  const stored = STAGE_ICONS.find((icon) => icon.value === stage?.icon);
  return {
    color:
      STAGE_COLORS.find((color) => color.value === stage?.color) ??
      STAGE_COLORS.find((color) => color.value === defaultColor)!,
    icon:
      stored ??
      (cancelled ? CANCELLED_ICON : STAGE_ICONS.find((icon) => icon.value === defaultIcon)!),
  };
}

export function StageIcon({
  stage,
  className,
}: {
  stage: AppearanceStage | undefined;
  className?: string;
}) {
  const { color, icon } = stageAppearance(stage);
  const Icon = icon.component;
  return <Icon aria-hidden className={cn("size-3.5 shrink-0", color.text, className)} />;
}

/** A stage's name in its color and icon; its instructions show on hover or focus. */
export function StageBadge({
  stage,
  showInstructions = false,
  className,
}: {
  stage: AppearanceStage & Pick<FactoryStage, "name" | "instructions">;
  showInstructions?: boolean;
  className?: string;
}) {
  const { color } = stageAppearance(stage);
  const descriptionId = useId();
  const hasInstructions = showInstructions && Boolean(stage.instructions);
  const badge = (
    <Badge
      data-testid="factory-stage-badge"
      // The icon carries the stage's color; the name keeps the text color for contrast.
      className={cn(
        "max-w-full min-w-0 shrink border-transparent text-foreground",
        color.tint,
        hasInstructions && "cursor-help",
        className,
      )}
      title={hasInstructions ? undefined : stage.name}
      tabIndex={hasInstructions ? 0 : undefined}
      aria-describedby={hasInstructions ? descriptionId : undefined}
    >
      <StageIcon stage={stage} />
      <span className="truncate">{stage.name}</span>
      {/* The hover card mounts only once open, so assistive tech reads this copy. */}
      {hasInstructions && (
        <span id={descriptionId} className="sr-only">
          {stage.instructions}
        </span>
      )}
    </Badge>
  );
  if (!hasInstructions) return badge;
  return (
    <HoverCard openDelay={150} closeDelay={100}>
      <HoverCardTrigger asChild>{badge}</HoverCardTrigger>
      <HoverCardContent
        side="bottom"
        align="start"
        sideOffset={8}
        collisionPadding={8}
        className="w-72 px-3 py-2 text-sm wrap-anywhere"
      >
        <p className="font-medium">{stage.name}</p>
        <p className="mt-1 whitespace-pre-wrap text-muted-foreground">{stage.instructions}</p>
      </HoverCardContent>
    </HoverCard>
  );
}

/** Picks a stage's color and icon in the stage editor; Reset returns to the defaults. */
export function StageAppearancePicker({
  stage,
  disabled,
  onChange,
}: {
  stage: AppearanceStage & { name: string };
  disabled: boolean;
  onChange: (fields: { color: string | null; icon: string | null }) => void;
}) {
  const { color, icon } = stageAppearance(stage);
  const selectedColor = useRef<HTMLButtonElement>(null);
  const label = stage.name || "this stage";
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          disabled={disabled}
          aria-label={`Color and icon for ${label}`}
          title="Change color and icon"
          className={cn("shrink-0 rounded-lg ring-1 ring-foreground/5 ring-inset", color.tint)}
        >
          <StageIcon stage={stage} className="size-4" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        sideOffset={8}
        collisionPadding={12}
        aria-label={`Color and icon for ${label}`}
        className="flex w-64 flex-col gap-3"
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          selectedColor.current?.focus();
        }}
        // Escape closes the picker, not the stage editor around it.
        onEscapeKeyDown={(event) => event.stopPropagation()}
      >
        <div className="flex min-w-0 items-center justify-between gap-2">
          <StageBadge stage={{ ...stage, name: stage.name || "Unnamed stage" }} />
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label="Reset color and icon"
            title="Reset color and icon"
            disabled={disabled || (!stage.color && !stage.icon)}
            onClick={() => onChange({ color: null, icon: null })}
          >
            <RotateCcwIcon aria-hidden />
          </Button>
        </div>
        <div className="flex flex-col gap-1.5">
          <p className="px-0.5 text-sm text-muted-foreground">Color</p>
          <RadioGroup.Root
            aria-label="Color"
            value={color.value}
            disabled={disabled}
            onValueChange={(value) => onChange({ color: value, icon: stage.icon ?? null })}
            className="grid grid-cols-8 gap-0.5"
          >
            {STAGE_COLORS.map((choice) => (
              <RadioGroup.Item
                key={choice.value}
                ref={choice.value === color.value ? selectedColor : undefined}
                value={choice.value}
                aria-label={choice.label}
                title={choice.label}
                className={cn(
                  "flex aspect-square cursor-pointer items-center justify-center rounded-md transition-colors outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50",
                  choice.text,
                )}
              >
                <span className="flex size-4.5 items-center justify-center rounded-full bg-current shadow-xs">
                  <RadioGroup.Indicator>
                    <CheckIcon aria-hidden className="size-3 text-white" strokeWidth={3} />
                  </RadioGroup.Indicator>
                </span>
              </RadioGroup.Item>
            ))}
          </RadioGroup.Root>
        </div>
        <div className="flex flex-col gap-1.5 border-t border-border/60 pt-2.5">
          <p className="px-0.5 text-sm text-muted-foreground">Icon</p>
          <RadioGroup.Root
            aria-label="Icon"
            value={icon.value}
            disabled={disabled}
            onValueChange={(value) => onChange({ color: stage.color ?? null, icon: value })}
            className="grid grid-cols-6 gap-1"
          >
            {STAGE_ICONS.map((choice) => {
              const Icon = choice.component;
              return (
                <RadioGroup.Item
                  key={choice.value}
                  value={choice.value}
                  aria-label={choice.label}
                  title={choice.label}
                  className={cn(
                    "flex aspect-square cursor-pointer items-center justify-center rounded-md transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50",
                    icon.value === choice.value
                      ? cn(color.text, color.tint, "ring-1 ring-current/30 ring-inset")
                      : "text-muted-foreground hover:bg-muted hover:text-foreground",
                  )}
                >
                  <Icon aria-hidden className="size-4" />
                </RadioGroup.Item>
              );
            })}
          </RadioGroup.Root>
        </div>
      </PopoverContent>
    </Popover>
  );
}
