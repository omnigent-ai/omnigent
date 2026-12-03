// The message input keeps focus and drives the highlighted choice in this listbox.

import { CheckIcon, LoaderCircleIcon, RotateCwIcon } from "lucide-react";
import { useEffect, useRef } from "react";
import { MobileMenuGlassSurface } from "@/components/MobileMenuGlassSurface";
import { COMPOSER_MENU_SURFACE_CLASS } from "@/components/SlashCommandMenu";
import { CompactShortcutKeys } from "@/components/ui/kbd";
import type { SlashArgumentStage } from "@/lib/slashArgumentStage";
import { tabCompletesRow, type ModelPickerRow } from "@/lib/modelPickerRows";
import { cn } from "@/lib/utils";

/** The id of choice `index` in the menu `listId`, for the input's aria-activedescendant. */
export function slashArgumentOptionId(listId: string, index: number): string {
  return `${listId}-option-${index}`;
}

const ERROR_TEXT = "Couldn’t load the choices.";
const PENDING_TEXT = "Applying a change…";

/** The Retry row's label, naming the failure it would retry. */
function retryLabel(errorText: string | null | undefined): string {
  return `${errorText ?? ERROR_TEXT} Retry`;
}

/** The live-region count for *n* choices. */
function choiceCount(n: number): string {
  return n === 1 ? "1 choice" : `${n} choices`;
}

function statusLine(
  stage: SlashArgumentStage,
  pending: boolean,
  errorText: string | null | undefined,
  typedHint: string | null | undefined,
): string {
  if (stage.status === "error" && stage.retry) {
    const retry = retryLabel(errorText);
    if (stage.options.length === 0) return retry;
    return `${choiceCount(stage.options.length)}. ${retry}`;
  }
  if (stage.status !== "ready" || stage.options.length === 0)
    return emptyLine(stage, pending, errorText, typedHint);
  return choiceCount(stage.options.length);
}

const ROW_CLASS = "flex items-center gap-2 rounded-md px-2 py-1 text-ui text-foreground";
const ACTIVE_ROW_CLASS = "bg-muted dark:bg-muted/50";

/** What the list's one row says when there's nothing to choose. */
function emptyLine(
  stage: SlashArgumentStage,
  pending: boolean,
  errorText: string | null | undefined,
  typedHint: string | null | undefined,
): string {
  if (stage.status === "loading") return "Loading choices…";
  if (stage.status === "error") return errorText ?? ERROR_TEXT;
  if (pending) return PENDING_TEXT;
  const enterHint = typedHint ?? "Press Enter to use it as typed.";
  return stage.filter
    ? `Nothing matches “${stage.filter}”. ${enterHint}`
    : `None listed for this session. Type ${stage.command} and a name, then press Enter.`;
}

/** What the footer's ↵ says, so it matches what ↵ does with the key. */
function enterFooterHint(
  active: ModelPickerRow | undefined,
  onRetryRow: boolean,
  filter: string,
  typedAction: "reset" | "use as typed" | null,
): string | null {
  if (onRetryRow) return "retry";
  if (active !== undefined && !active.disabled) {
    // Confirming the current choice with nothing typed only closes the list.
    if (filter === "" && active.checked) return "close";
    return "apply";
  }
  // No action for an unsupported reset: the hint line above says why.
  if (filter !== "") return typedAction;
  return null;
}

export function SlashArgumentMenu({
  listId,
  stage,
  title,
  activeIndex,
  pending,
  typedHint,
  typedAction,
  errorText,
  onChoose,
  onRetry,
}: {
  listId: string;
  stage: SlashArgumentStage;
  /** What the choice is for, such as "Choose a model for this session". */
  title: string;
  activeIndex: number;
  pending: boolean;
  /** What Enter does with the typed filter, when that differs from using it as typed. */
  typedHint?: string | null;
  /** What the footer's Enter hint says the key does. */
  typedAction?: "reset" | "use as typed" | null;
  /** The failure to report, when the caller knows more than the list does. */
  errorText?: string | null;
  onChoose: (option: ModelPickerRow) => void;
  /** Runs the Retry row's refetch, guarded by the caller's stage. */
  onRetry?: () => void;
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
  const showRetryRow = status === "error" && !!stage.retry;
  const showPlaceholderRow =
    status === "loading" || (status === "error" && !stage.retry) || (!showRows && !showRetryRow);
  const onRetryRow = showRetryRow && activeIndex === options.length;
  const enterAction = pending
    ? null
    : enterFooterHint(options[activeIndex], onRetryRow, stage.filter, typedAction ?? null);
  const tabAction = tabCompletesRow(options[activeIndex]) ? "complete" : null;
  let hint: string | null = null;
  if (pending && (status !== "ready" || showRows)) hint = PENDING_TEXT;
  else if (!pending && stage.filter && activeIndex < 0 && showRows)
    hint = typedHint
      ? `${typedHint} · ↓ to choose`
      : `↵ uses “${stage.filter}” as typed · ↓ to choose`;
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
          {statusLine(stage, pending, errorText, typedHint)}
          {hint ? ` ${hint}` : ""}
        </span>
      </div>
      {hint && (
        <div aria-hidden="true" className="px-2 py-1 text-xs text-muted-foreground">
          {hint}
        </div>
      )}
      {/* Always render the listbox so aria-controls resolves in every state. */}
      <div
        ref={listRef}
        id={listId}
        role="listbox"
        aria-label={title}
        aria-busy={status === "loading" || pending ? true : undefined}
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
        {showRetryRow && (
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
            onClick={() => onRetry?.()}
          >
            <RotateCwIcon aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
            <span>{retryLabel(errorText)}</span>
          </div>
        )}
        {showPlaceholderRow && (
          <div
            role="option"
            aria-disabled="true"
            aria-selected={false}
            className={cn(ROW_CLASS, "text-muted-foreground")}
          >
            {status === "loading" && (
              <LoaderCircleIcon aria-hidden="true" className="size-3.5 shrink-0 animate-spin" />
            )}
            <span>{emptyLine(stage, pending, errorText, typedHint)}</span>
          </div>
        )}
      </div>
      <div
        data-testid="slash-argument-footer"
        className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-border px-2 pt-1.5 text-xs text-muted-foreground"
      >
        <span className="flex items-center gap-1">
          <CompactShortcutKeys keys={["↑", "↓"]} /> choose
        </span>
        {enterAction !== null && (
          <span className="flex items-center gap-1">
            <CompactShortcutKeys keys={["↵"]} /> {enterAction}
          </span>
        )}
        {tabAction !== null && (
          <span className="flex items-center gap-1">
            <CompactShortcutKeys keys={["⇥"]} /> complete
          </span>
        )}
        <span className="flex items-center gap-1">
          <CompactShortcutKeys keys={["esc"]} /> close
        </span>
      </div>
    </div>
  );
}
