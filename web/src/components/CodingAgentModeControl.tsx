import { toast } from "sonner";

import { Switch } from "@/components/ui/switch";
import { useCodingAgentMode, useSaveCodingAgentMode } from "@/lib/codingAgentModeApi";
import { CODING_AGENT_MODE_ENTRY } from "@/pages/settings/search/catalog/general";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";

/** Chooses whether new Claude Code and Codex sessions run in a terminal or on the SDK. */
export function CodingAgentModeControl() {
  const mode = useCodingAgentMode();
  const save = useSaveCodingAgentMode();
  if (!mode.data) return null;
  return (
    <SettingsItem
      entry={CODING_AGENT_MODE_ENTRY}
      className="mt-4 flex items-start justify-between gap-6 border-t border-border pt-4"
    >
      <SettingsEntryLabel entry={CODING_AGENT_MODE_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(CODING_AGENT_MODE_ENTRY)}
        checked={mode.data === "terminal"}
        disabled={save.isPending}
        onCheckedChange={(terminal) =>
          save.mutate(terminal ? "terminal" : "sdk", {
            onError: (error) => toast.error(`Couldn't save the setting: ${error.message}`),
          })
        }
        className="mt-0.5 shrink-0"
        componentId="settings.general.coding_agent_mode"
      />
    </SettingsItem>
  );
}
