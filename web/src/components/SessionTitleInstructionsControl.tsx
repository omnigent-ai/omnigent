import { useCallback, useEffect, useId, useRef, useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import {
  getSessionTitleInstructions,
  saveSessionTitleInstructions,
} from "@/lib/sessionTitleInstructionsApi";
import { isSupersededWrite } from "@/lib/supersededWrite";
import { cn } from "@/lib/utils";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { SESSION_TITLE_INSTRUCTIONS_ENTRY } from "@/pages/settings/search/catalog/general";
import {
  settingsControlProps,
  settingsDescriptionId,
} from "@/pages/settings/search/settingsControl";

// Matches the server limit until the first read reports it.
const DEFAULT_MAX_CHARS = 4000;

type LoadState = "loading" | "ready" | "error";

/** Edits the signed-in user's saved guidance for automatic session titles. */
export function SessionTitleInstructionsControl() {
  const [loadState, setLoadState] = useState<LoadState>("loading");
  const [saved, setSaved] = useState("");
  const [draft, setDraft] = useState("");
  const [maxChars, setMaxChars] = useState(DEFAULT_MAX_CHARS);
  const [saving, setSaving] = useState(false);
  const counterId = useId();
  // Guards every async state update, from the initial load, Retry and Save.
  const mountedRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const load = useCallback(async () => {
    setLoadState("loading");
    try {
      const current = await getSessionTitleInstructions();
      if (!mountedRef.current) return;
      setSaved(current.instructions ?? "");
      setDraft(current.instructions ?? "");
      setMaxChars(current.max_chars);
      setLoadState("ready");
    } catch {
      if (mountedRef.current) setLoadState("error");
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const persist = useCallback(async (next: string | null) => {
    setSaving(true);
    try {
      const result = await saveSessionTitleInstructions(next);
      if (mountedRef.current) {
        setSaved(result.instructions ?? "");
        setDraft(result.instructions ?? "");
      }
      toast.success(
        result.instructions ? "Title instructions saved" : "Title instructions cleared",
      );
    } catch (error) {
      // A newer save, maybe from a reopened Settings, replaced this one while it waited out a 429.
      if (isSupersededWrite(error)) return;
      const reason = error instanceof Error ? error.message : String(error);
      toast.error(`Couldn't save title instructions: ${reason}`);
    } finally {
      if (mountedRef.current) setSaving(false);
    }
  }, []);

  const trimmed = draft.trim();
  // Count code points, as the server does, so an emoji counts as one character.
  const charCount = [...trimmed].length;
  const tooLong = charCount > maxChars;
  const ready = loadState === "ready";
  const dirty = ready && trimmed !== saved;

  return (
    <SettingsItem
      entry={SESSION_TITLE_INSTRUCTIONS_ENTRY}
      className="flex flex-col gap-3"
      data-testid="session-title-instructions-control"
    >
      <SettingsEntryLabel entry={SESSION_TITLE_INSTRUCTIONS_ENTRY} />
      <Textarea
        {...settingsControlProps(SESSION_TITLE_INSTRUCTIONS_ENTRY)}
        aria-describedby={`${settingsDescriptionId(SESSION_TITLE_INSTRUCTIONS_ENTRY)} ${counterId}`}
        aria-invalid={tooLong || undefined}
        data-testid="session-title-instructions-input"
        placeholder="e.g. Start every title with the ticket id, like OMNI-123."
        rows={4}
        className="min-h-24 max-h-64"
        value={draft}
        disabled={!ready || saving}
        onChange={(event) => setDraft(event.target.value)}
        componentId="settings.general.session_title_instructions"
      />
      <div className="flex flex-wrap items-center justify-between gap-3">
        <span
          id={counterId}
          data-testid="session-title-instructions-status"
          className={cn("text-sm text-muted-foreground", tooLong && "text-destructive")}
        >
          {loadState === "loading" && "Loading…"}
          {loadState === "error" && "Couldn't load your title instructions."}
          {ready &&
            (tooLong
              ? `${charCount} / ${maxChars} characters — shorten to save`
              : `${charCount} / ${maxChars} characters`)}
        </span>
        <div className="flex items-center gap-2">
          {loadState === "error" && (
            <Button
              variant="outline"
              size="sm"
              onClick={() => void load()}
              {...settingsControlProps(SESSION_TITLE_INSTRUCTIONS_ENTRY, "retry")}
              data-testid="session-title-instructions-retry"
              componentId="settings.general.session_title_instructions.retry"
            >
              Retry
            </Button>
          )}
          {ready && saved && (
            <Button
              variant="ghost"
              size="sm"
              // Clearing would also discard the unsaved draft.
              disabled={saving || dirty}
              onClick={() => void persist(null)}
              {...settingsControlProps(SESSION_TITLE_INSTRUCTIONS_ENTRY, "clear")}
              data-testid="session-title-instructions-clear"
              componentId="settings.general.session_title_instructions.clear"
            >
              Clear
            </Button>
          )}
          {ready && (
            <Button
              size="sm"
              disabled={!dirty || tooLong || saving}
              onClick={() => void persist(trimmed || null)}
              {...settingsControlProps(SESSION_TITLE_INSTRUCTIONS_ENTRY, "save")}
              data-testid="session-title-instructions-save"
              componentId="settings.general.session_title_instructions.save"
            >
              {saving ? "Saving…" : "Save"}
            </Button>
          )}
        </div>
      </div>
    </SettingsItem>
  );
}
