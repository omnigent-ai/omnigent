// The models /model offers, as argument choices: the session's model rows, and Default when
// the session can go back to the agent's own model.

import { modelPickerSelection, modelPickerValueForKey } from "@/lib/composerCapabilities";
import { formatStatusModelLabel, nativeModelLabel } from "@/lib/composerModelLabel";
import type { SlashArgumentOption } from "@/lib/slashArgumentStage";
import type { NativeModelOption } from "@/lib/types";

/** The value /model takes to go back to the agent's own model. */
export const DEFAULT_MODEL_CHOICE = "default";

export function modelArgumentChoices(
  options: readonly NativeModelOption[],
  {
    current,
    supportsModelReset,
    inferenceConfigured,
    routingOn = false,
  }: {
    current: string | null;
    supportsModelReset: boolean;
    inferenceConfigured?: boolean;
    routingOn?: boolean;
  },
): SlashArgumentOption[] {
  const selection = modelPickerSelection(
    options,
    current,
    supportsModelReset,
    inferenceConfigured,
    routingOn,
  );
  const rows: SlashArgumentOption[] = options.map((option) => {
    const label = nativeModelLabel(option);
    const detail = option.model && option.model !== label ? option.model : undefined;
    const applyValue =
      modelPickerValueForKey(options, option.id, supportsModelReset) ?? DEFAULT_MODEL_CHOICE;
    return {
      value: option.id,
      ...(applyValue !== option.id ? { applyValue } : {}),
      label,
      ...(detail ? { detail } : {}),
      current: option.id === selection.selectedModelId,
    };
  });
  if (selection.offersDefault) {
    let defaultValue = "__default__";
    while (
      rows.some((row) => row.value === defaultValue) ||
      selection.unlistedModel === defaultValue
    )
      defaultValue += "_";
    rows.unshift({
      value: defaultValue,
      applyValue: DEFAULT_MODEL_CHOICE,
      label: "Default",
      detail: "The agent's own model",
      current: selection.defaultCurrent,
    });
  }
  if (selection.unlistedModel) {
    rows.push({
      value: selection.unlistedModel,
      label: `${formatStatusModelLabel(selection.unlistedModel, options) ?? "Default"} (current)`,
      current: selection.unlistedCurrent,
      disabled: true,
    });
  }
  return rows;
}
