// Describing a new space: a description, suggestions to start from, and Build. The New space
// dialog, the create page and a session's New space tab show it, each building it its own way.
import { type ReactNode, useId, useState } from "react";

import {
  ARIA_MOD_KEY,
  CompactShortcutKeys,
  ENTER_KEY,
  MOD_KEY,
} from "@/components/KeyboardShortcut";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import { SpaceErrorNotice } from "./SpaceErrorNotice";

export const SPACE_DESCRIPTION_PLACEHOLDER =
  "e.g. A tracker of open incidents with owner and severity";

export const SPACE_SUGGESTIONS = [
  "A weekly KPI story from a table",
  "An incident tracker for my team",
  "A launch checklist with owners",
  "A reading list with notes",
] as const;

export interface SpaceDescribeFormProps {
  /** Shown above the description; the dialog leaves it out, its title says it. */
  heading?: ReactNode;
  explanation: ReactNode;
  /** Builds the space from the description; a rejection shows under the form and keeps it. */
  onBuild: (description: string) => Promise<void>;
  /** Shows Cancel, which calls it. */
  onCancel?: () => void;
  /** A Build past the point where it can be taken back: Cancel waits for it. */
  cancelDisabled?: boolean;
  errorTitle: string;
  /** The description to start with, such as one typed before a reload. */
  initialDescription?: string;
  onDescriptionChange?: (description: string) => void;
  /** Caps how tall the description grows, where the form shares a dialog with the templates. */
  compact?: boolean;
  /**
   * Where the build runs and with what, as the new-session composer shows them: `bar` docks
   * above the description, `pickers` sit under it beside Build, and `notices` say what is
   * still missing.
   */
  composer?: { bar: ReactNode; pickers: ReactNode; notices?: ReactNode };
  /** Why Build can't run yet, beyond an empty description; shown beside the buttons. */
  buildBlockedReason?: string | null;
}

export function SpaceDescribeForm({
  heading,
  explanation,
  onBuild,
  onCancel,
  cancelDisabled = false,
  errorTitle,
  initialDescription = "",
  onDescriptionChange,
  compact = false,
  composer,
  buildBlockedReason = null,
}: SpaceDescribeFormProps) {
  const [description, setDescriptionState] = useState(initialDescription);
  const setDescription = (next: string) => {
    setDescriptionState(next);
    onDescriptionChange?.(next);
  };
  const [building, setBuilding] = useState(false);
  const [error, setError] = useState<unknown>(undefined);
  const headingId = useId();
  const explanationId = useId();
  const build = async () => {
    const text = description.trim();
    if (!text || building || buildBlockedReason !== null) return;
    setBuilding(true);
    setError(undefined);
    try {
      await onBuild(text);
    } catch (buildError) {
      setError(buildError);
      setBuilding(false);
    }
  };
  const descriptionField = (className: string) => (
    <Textarea
      aria-label="Describe the space"
      aria-describedby={explanationId}
      // The form is the reason its dialog or tab opened.
      autoFocus
      rows={4}
      value={description}
      placeholder={SPACE_DESCRIPTION_PLACEHOLDER}
      disabled={building}
      componentId="spaces.describe.description"
      className={cn("resize-none", className)}
      onChange={(event) => setDescription(event.target.value)}
      onKeyDown={(event) => {
        if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
          event.preventDefault();
          void build();
        }
      }}
    />
  );
  const buildButton = (
    <Button
      type="button"
      loading={building}
      disabled={!description.trim() || buildBlockedReason !== null}
      title={buildBlockedReason ?? undefined}
      componentId="spaces.describe.build"
      onClick={() => void build()}
    >
      Build
    </Button>
  );
  return (
    <section
      aria-labelledby={heading ? headingId : undefined}
      aria-label={heading ? undefined : "New space"}
      className="flex flex-col gap-3"
    >
      <div className="flex flex-col gap-1">
        {heading && (
          <h2 id={headingId} className="text-base font-semibold">
            {heading}
          </h2>
        )}
        <p id={explanationId} className="text-ui text-muted-foreground">
          {explanation}
        </p>
      </div>
      {composer ? (
        // Build is under way: what it starts with can't change any more.
        <fieldset disabled={building} className="flex min-w-0 flex-col">
          {composer.bar}
          <div className="relative z-10 flex flex-col rounded-2xl border border-border bg-background transition-shadow focus-within:shadow-[var(--composer-shadow)]">
            {descriptionField(
              cn(
                "min-h-20 rounded-2xl border-0 px-3 pt-3 pb-1 focus-visible:ring-0 disabled:bg-transparent dark:disabled:bg-transparent",
                compact ? "max-h-40" : "max-h-72",
              ),
            )}
            <div className="flex min-w-0 items-center gap-1 px-2 pb-2">
              {composer.pickers}
              <span className="min-w-2 flex-1" />
              {buildButton}
            </div>
          </div>
        </fieldset>
      ) : (
        descriptionField(cn("min-h-24", compact ? "max-h-48" : "max-h-72"))
      )}
      {composer?.notices}
      <div className="flex flex-wrap gap-1.5" aria-label="Suggestions">
        {SPACE_SUGGESTIONS.map((suggestion) => (
          <Button
            key={suggestion}
            type="button"
            variant="outline"
            size="xs"
            className="rounded-full px-2.5 text-foreground/70 hover:text-foreground"
            disabled={building}
            onClick={() => setDescription(suggestion)}
          >
            {suggestion}
          </Button>
        ))}
      </div>
      <div className="flex items-center gap-2">
        {/* A keyboard hint, so touch screens leave it out. */}
        <span className="flex min-w-0 flex-1 items-center gap-1 text-sm text-muted-foreground max-md:invisible pointer-coarse:invisible">
          <CompactShortcutKeys keys={[MOD_KEY, ENTER_KEY]} />
          <span className="sr-only">{ARIA_MOD_KEY === "Meta" ? "Command" : "Control"}+Enter</span>
          to build
        </span>
        {onCancel && (
          <Button type="button" variant="outline" disabled={cancelDisabled} onClick={onCancel}>
            Cancel
          </Button>
        )}
        {!composer && buildButton}
      </div>
      {error !== undefined && <SpaceErrorNotice title={errorTitle} error={error} />}
    </section>
  );
}
