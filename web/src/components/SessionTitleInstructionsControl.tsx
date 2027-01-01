import { useCallback, useEffect, useId, useRef, useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import {
  getDefaultSystemPrompt,
  getSessionTitleInstructions,
  saveDefaultSystemPrompt,
  saveSessionTitleInstructions,
  type SessionTitleInstructions,
} from "@/lib/sessionTitleInstructionsApi";
import { isSupersededWrite } from "@/lib/supersededWrite";
import { cn } from "@/lib/utils";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import {
  DEFAULT_SYSTEM_PROMPT_ENTRY,
  SESSION_TITLE_INSTRUCTIONS_ENTRY,
} from "@/pages/settings/search/catalog/general";
import {
  settingsControlProps,
  settingsDescriptionId,
} from "@/pages/settings/search/settingsControl";

type LoadState = "loading" | "ready" | "error";

/** The two entries declare the same parts, so one shared row can render either. */
type InstructionsEntry =
  typeof SESSION_TITLE_INSTRUCTIONS_ENTRY | typeof DEFAULT_SYSTEM_PROMPT_ENTRY;

/** What the two saved-instructions settings differ in; the rest of their row is shared. */
interface InstructionsSetting {
  entry: InstructionsEntry;
  /** The setting's own endpoints; module imports, so stable across renders. */
  api: {
    load: () => Promise<SessionTitleInstructions>;
    save: (instructions: string | null) => Promise<SessionTitleInstructions>;
  };
  /** Matches the server limit until the first read reports it. */
  defaultMaxChars: number;
  /** The setting's name in toasts and the load error, e.g. "title instructions". */
  noun: string;
  placeholder: string;
  /** Prefix of the row's test ids. */
  testId: string;
  /** Prefix of the row's analytics component ids. */
  componentId: string;
}

const TITLE_INSTRUCTIONS_SETTING: InstructionsSetting = {
  entry: SESSION_TITLE_INSTRUCTIONS_ENTRY,
  api: { load: getSessionTitleInstructions, save: saveSessionTitleInstructions },
  defaultMaxChars: 4000,
  noun: "title instructions",
  placeholder: "e.g. Start every title with the ticket id, like OMNI-123.",
  testId: "session-title-instructions",
  componentId: "settings.general.session_title_instructions",
};

const DEFAULT_SYSTEM_PROMPT_SETTING: InstructionsSetting = {
  entry: DEFAULT_SYSTEM_PROMPT_ENTRY,
  api: { load: getDefaultSystemPrompt, save: saveDefaultSystemPrompt },
  defaultMaxChars: 8000,
  noun: "default system prompt",
  placeholder: "e.g. Always run the tests before you say a change is done.",
  testId: "default-system-prompt",
  componentId: "settings.general.default_system_prompt",
};

function InstructionsControl({ setting }: { setting: InstructionsSetting }) {
  const { entry } = setting;
  const [loadState, setLoadState] = useState<LoadState>("loading");
  const [saved, setSaved] = useState("");
  const [draft, setDraft] = useState("");
  const [maxChars, setMaxChars] = useState(setting.defaultMaxChars);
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
      const current = await setting.api.load();
      if (!mountedRef.current) return;
      setSaved(current.instructions ?? "");
      setDraft(current.instructions ?? "");
      setMaxChars(current.max_chars);
      setLoadState("ready");
    } catch {
      if (mountedRef.current) setLoadState("error");
    }
  }, [setting]);

  useEffect(() => {
    void load();
  }, [load]);

  const persist = useCallback(
    async (next: string | null) => {
      const subject = setting.noun[0].toUpperCase() + setting.noun.slice(1);
      setSaving(true);
      try {
        const result = await setting.api.save(next);
        if (mountedRef.current) {
          setSaved(result.instructions ?? "");
          setDraft(result.instructions ?? "");
        }
        toast.success(result.instructions ? `${subject} saved` : `${subject} cleared`);
      } catch (error) {
        // A newer save, maybe from a reopened Settings, replaced this one while it waited out a 429.
        if (isSupersededWrite(error)) return;
        const reason = error instanceof Error ? error.message : String(error);
        toast.error(`Couldn't save ${setting.noun}: ${reason}`);
      } finally {
        if (mountedRef.current) setSaving(false);
      }
    },
    [setting],
  );

  const trimmed = draft.trim();
  // Count code points, as the server does, so an emoji counts as one character.
  const charCount = [...trimmed].length;
  const tooLong = charCount > maxChars;
  const ready = loadState === "ready";
  const dirty = ready && trimmed !== saved;

  return (
    <SettingsItem
      entry={entry}
      className="flex flex-col gap-3"
      data-testid={`${setting.testId}-control`}
    >
      <SettingsEntryLabel entry={entry} />
      <Textarea
        {...settingsControlProps(entry)}
        aria-describedby={`${settingsDescriptionId(entry)} ${counterId}`}
        aria-invalid={tooLong || undefined}
        data-testid={`${setting.testId}-input`}
        placeholder={setting.placeholder}
        rows={4}
        className="min-h-24 max-h-64"
        value={draft}
        disabled={!ready || saving}
        onChange={(event) => setDraft(event.target.value)}
        componentId={setting.componentId}
      />
      <div className="flex flex-wrap items-center justify-between gap-3">
        <span
          id={counterId}
          data-testid={`${setting.testId}-status`}
          className={cn("text-sm text-muted-foreground", tooLong && "text-destructive")}
        >
          {loadState === "loading" && "Loading…"}
          {loadState === "error" && `Couldn't load your ${setting.noun}.`}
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
              {...settingsControlProps(entry, "retry")}
              data-testid={`${setting.testId}-retry`}
              componentId={`${setting.componentId}.retry`}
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
              {...settingsControlProps(entry, "clear")}
              data-testid={`${setting.testId}-clear`}
              componentId={`${setting.componentId}.clear`}
            >
              Clear
            </Button>
          )}
          {ready && (
            <Button
              size="sm"
              disabled={!dirty || tooLong || saving}
              onClick={() => void persist(trimmed || null)}
              {...settingsControlProps(entry, "save")}
              data-testid={`${setting.testId}-save`}
              componentId={`${setting.componentId}.save`}
            >
              {saving ? "Saving…" : "Save"}
            </Button>
          )}
        </div>
      </div>
    </SettingsItem>
  );
}

/** Edits the signed-in user's saved guidance for automatic session titles. */
export function SessionTitleInstructionsControl() {
  return <InstructionsControl setting={TITLE_INSTRUCTIONS_SETTING} />;
}

/** Edits the default system prompt added to the caller's new sessions. */
export function DefaultSystemPromptControl() {
  return <InstructionsControl setting={DEFAULT_SYSTEM_PROMPT_SETTING} />;
}
