import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { useCodingAgentMode, useSaveCodingAgentMode } from "@/lib/codingAgentModeApi";
import { CODING_AGENT_MODE_ENTRY } from "@/pages/settings/search/catalog/general";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";

/** Chooses whether new Claude Code and Codex sessions run in a terminal or on the SDK. */
export function CodingAgentModeControl() {
  const mode = useCodingAgentMode();
  const save = useSaveCodingAgentMode();
  return (
    <SettingsItem
      entry={CODING_AGENT_MODE_ENTRY}
      className="mt-4 flex items-start justify-between gap-6 border-t border-border pt-4"
    >
      <div className="min-w-0 flex-1">
        <SettingsEntryLabel entry={CODING_AGENT_MODE_ENTRY} />
        {mode.isError && (
          <p role="alert" className="mt-1 text-sm text-destructive">
            Couldn't load this setting.
          </p>
        )}
      </div>
      {mode.isError ? (
        <Button
          variant="outline"
          size="sm"
          onClick={() => void mode.refetch()}
          {...settingsControlProps(CODING_AGENT_MODE_ENTRY, "retry")}
          componentId="settings.general.coding_agent_mode.retry"
        >
          Retry
        </Button>
      ) : (
        <Switch
          {...settingsControlProps(CODING_AGENT_MODE_ENTRY)}
          checked={mode.data === "terminal"}
          disabled={!mode.data || save.isPending}
          onCheckedChange={(terminal) =>
            save.mutate(terminal ? "terminal" : "sdk", {
              onError: (error) => toast.error(`Couldn't save the setting: ${error.message}`),
            })
          }
          className="mt-0.5 shrink-0"
          componentId="settings.general.coding_agent_mode"
        />
      )}
    </SettingsItem>
  );
}
