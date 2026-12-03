// The message input keeps focus and drives the highlighted choice in this listbox.

import { CheckIcon, LoaderCircleIcon, RotateCwIcon } from "lucide-react";
import { useEffect, useRef } from "react";
import { MobileMenuGlassSurface } from "@/components/MobileMenuGlassSurface";
import { COMPOSER_MENU_SURFACE_CLASS } from "@/components/SlashCommandMenu";
import { CompactShortcutKeys } from "@/components/ui/kbd";
import type { SlashArgumentStage } from "@/lib/slashArgumentStage";
import type { ModelPickerRow } from "@/lib/modelPickerRows";
import { cn } from "@/lib/utils";

/** The id of choice `index` in the menu `listId`, for the input's aria-activedescendant. */
export function slashArgumentOptionId(listId: string, index: number): string {
  return `${listId}-option-${index}`;
}

function statusLine(stage: SlashArgumentStage): string {
  if (stage.status === "loading") return "Loading choices…";
  if (stage.status === "error")
    return stage.retry ? "Couldn’t load the choices. Retry" : "Couldn’t load the choices.";
  if (stage.options.length === 0) return emptyLine(stage);
  return stage.options.length === 1 ? "1 choice" : `${stage.options.length} choices`;
}

const ROW_CLASS = "flex items-center gap-2 rounded-md px-2 py-1 text-ui text-foreground";
const ACTIVE_ROW_CLASS = "bg-muted dark:bg-muted/50";

/** What the list's one row says when there's nothing to choose. */
function emptyLine(stage: SlashArgumentStage): string {
  if (stage.status === "loading") return "Loading choices…";
  if (stage.status === "error") return "Couldn’t load the choices.";
  return stage.filter
    ? `Nothing matches “${stage.filter}”. Press Enter to use it as typed.`
    : `None listed for this session. Type ${stage.command} and a name, then press Enter.`;
}

export function SlashArgumentMenu({
  listId,
  stage,
  title,
  activeIndex,
  onChoose,
}: {
  listId: string;
  stage: SlashArgumentStage;
  /** What the choice is for, such as "Choose a model for this session". */
  title: string;
  activeIndex: number;
  onChoose: (option: ModelPickerRow) => void;
}) {
  const listRef = useRef<HTMLDivElement>(null);
  const rowsKey = JSON.stringify(stage.options.map((option) => option.key));
  // Keep the highlighted row in view as the arrows move past the visible window.
  useEffect(() => {
    if (activeIndex < 0) return;
    listRef.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
  }, [activeIndex, rowsKey]);
  const { options, status } = stage;
  const showRows = options.length > 0;
  const typedHint =
    stage.filter && activeIndex < 0 && showRows
      ? `↵ uses “${stage.filter}” as typed · ↓ to choose`
      : null;
  return (
    <div
      data-testid="slash-argument-menu"
      className={cn(COMPOSER_MENU_SURFACE_CLASS, "bottom-full mb-2 overflow-hidden")}
    >
      <MobileMenuGlassSurface />
      <div className="flex items-baseline gap-1.5 px-2 py-1 text-xs leading-4 text-muted-foreground">
        <span className="font-medium text-brand-accent">{stage.command}</span>
        <span>{title}</span>
        {/* How many choices match, or what the list is doing, for screen readers. */}
        <span role="status" className="sr-only">
          {statusLine(stage)}
          {typedHint ? ` ${typedHint}` : ""}
        </span>
      </div>
      {typedHint && (
        <div aria-hidden="true" className="px-2 py-1 text-xs text-muted-foreground">
          {typedHint}
        </div>
      )}
      {/* Always shown, so the input's aria-controls names a real popup in every state; when
          there's nothing to choose, its row says why (or is Retry, which ↵ runs). */}
      <div
        ref={listRef}
        id={listId}
        role="listbox"
        aria-label={title}
        aria-busy={status === "loading" ? true : undefined}
        className="max-h-[22rem] min-h-0 overflow-y-auto"
      >
        {options.map((option, index) => (
          <div
            key={option.key}
            id={slashArgumentOptionId(listId, index)}
            role="option"
            aria-selected={index === activeIndex}
            aria-disabled={option.disabled || undefined}
            data-testid={`slash-argument-option-${option.kind === "default" ? "__default__" : option.id}`}
            className={cn(
              ROW_CLASS,
              option.disabled ? "text-muted-foreground" : "cursor-pointer",
              index === activeIndex && ACTIVE_ROW_CLASS,
            )}
            // The input keeps focus while a row is clicked.
            onMouseDown={(event) => event.preventDefault()}
            onClick={() => onChoose(option)}
          >
            <span className="flex size-4 shrink-0 items-center justify-center">
              {option.checked && (
                <CheckIcon aria-label="Current" className="size-3.5 text-brand-accent" />
              )}
            </span>
            <span className="shrink-0">{option.label}</span>
            {option.detail && (
              <span className="truncate text-xs leading-4 text-muted-foreground">
                {option.detail}
              </span>
            )}
          </div>
        ))}
        {status === "error" && stage.retry && (
          <div
            id={slashArgumentOptionId(listId, options.length)}
            role="option"
            aria-selected={activeIndex === options.length}
            data-testid="slash-argument-retry"
            className={cn(
              ROW_CLASS,
              "cursor-pointer",
              activeIndex === options.length && ACTIVE_ROW_CLASS,
            )}
            onMouseDown={(event) => event.preventDefault()}
            onClick={stage.retry}
          >
            <RotateCwIcon aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
            <span>Couldn’t load the choices. Retry</span>
          </div>
        )}
        {(status === "loading" ||
          (status === "error" && !stage.retry) ||
          (!showRows && !(status === "error" && stage.retry))) && (
          <div
            role="option"
            aria-disabled="true"
            aria-selected={false}
            className={cn(ROW_CLASS, "text-muted-foreground")}
          >
            {status === "loading" && (
              <LoaderCircleIcon aria-hidden="true" className="size-3.5 shrink-0 animate-spin" />
            )}
            <span>{emptyLine(stage)}</span>
          </div>
        )}
      </div>
      <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-border px-2 pt-1.5 text-xs text-muted-foreground">
        <span className="flex items-center gap-1">
          <CompactShortcutKeys keys={["↑", "↓"]} /> choose
        </span>
        <span className="flex items-center gap-1">
          <CompactShortcutKeys keys={["↵"]} /> apply
        </span>
        <span className="flex items-center gap-1">
          <CompactShortcutKeys keys={["⇥"]} /> complete
        </span>
        <span className="flex items-center gap-1">
          <CompactShortcutKeys keys={["esc"]} /> close
        </span>
      </div>
    </div>
  );
}
