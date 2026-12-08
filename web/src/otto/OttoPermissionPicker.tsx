// The permission picker in Otto's composer. Otto runs as an SDK session, which has no mode
// chip of its own, so this sets the mode the person picks for Otto on the server instead.
import { toast } from "sonner";

import { ComposerPermissionPicker } from "@/components/composer/ComposerControls";
import { OTTO_PERMISSION_MODE_OPTIONS, type OttoPermissionMode } from "./ottoApi";
import { useOttoPermissionMode, useSaveOttoPermissionMode } from "./ottoQueries";

export function OttoPermissionPicker() {
  const mode = useOttoPermissionMode();
  const save = useSaveOttoPermissionMode();
  const selected = mode.data ?? "default";
  const label =
    OTTO_PERMISSION_MODE_OPTIONS.find((option) => option.value === selected)?.label ?? "Ask";
  return (
    <ComposerPermissionPicker
      label="Permission mode"
      value={label}
      selectedValue={selected}
      options={OTTO_PERMISSION_MODE_OPTIONS}
      disabled={mode.isLoading || save.isPending}
      loading={mode.isLoading}
      testIdPrefix="otto"
      onSelect={(value) =>
        save.mutate(value as OttoPermissionMode, {
          onError: () => toast.error("Couldn't change Otto's permission mode. Try again."),
        })
      }
    />
  );
}
