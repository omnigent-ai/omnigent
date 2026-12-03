import { fusionOption, isFusionModelUid } from "@/lib/devinFusion";
import { nativeModelLabel, nativeModelTooltip } from "@/lib/composerModelLabel";
import type { NativeModelOption } from "@/lib/types";

/** Catalog ids the built-in `/model` handler applies as a reset, not a model name. */
export const MODEL_RESET_KEYWORDS: readonly string[] = ["default", "off", "reset"];

/** What the built-in `/model` handler answers when a reset is not supported here. */
export const MODEL_RESET_REFUSAL =
  "This session does not support resetting the model. Choose a model with /model <name>.";

/** The hint for a filter that reads as a reset keyword, or null when it reads as a model name. */
export function resetArgumentHint(filter: string, supportsReset: boolean): string | null {
  if (!MODEL_RESET_KEYWORDS.includes(filter.toLowerCase())) return null;
  if (supportsReset) return "↵ resets the model to its default · ↓ to choose";
  return `↵ ${MODEL_RESET_REFUSAL}`;
}

interface ModelPickerRowBase {
  key: string;
  label: string;
  detail?: string;
  value: string | null;
  checked: boolean;
  disabled: boolean;
  option?: NativeModelOption;
}

export type ModelPickerRow = ModelPickerRowBase &
  (
    | { kind: "default"; id: null }
    | { kind: "catalog"; id: string }
    | { kind: "current"; id: string }
  );

export function modelPickerRows({
  options,
  selected,
  summary,
  supportsModelReset,
  inferenceConfigured,
  routingOn,
  disabled,
}: {
  options: readonly NativeModelOption[];
  selected: string | null;
  summary: string | null;
  supportsModelReset: boolean;
  inferenceConfigured?: boolean;
  routingOn: boolean;
  disabled: boolean;
}): ModelPickerRow[] {
  const fusion = fusionOption(options);
  const rows: ModelPickerRow[] = [];
  if (supportsModelReset && !inferenceConfigured && !options.some((model) => model.isDefault)) {
    rows.push({
      key: "default",
      kind: "default",
      id: null,
      label: "Default",
      value: null,
      checked: !routingOn && selected === null,
      disabled,
    });
  }
  for (const [index, model] of options.entries()) {
    const first = options.find((option) => option.id === model.id);
    const descriptor = fusion?.fusion;
    const isFusionRow = descriptor !== undefined && model.id === fusion?.id;
    let value: string | null = model.id;
    if (isFusionRow) value = descriptor.default;
    else if (model.id === "__default__" || (supportsModelReset && first?.isDefault)) value = null;
    let checked: boolean;
    if (isFusionRow) checked = !routingOn && isFusionModelUid(selected);
    else checked = !routingOn && model.id === selected;
    rows.push({
      key: `catalog:${index}:${model.id}`,
      kind: "catalog",
      id: model.id,
      label: nativeModelLabel(model),
      detail: nativeModelTooltip(model),
      value,
      checked,
      disabled,
      option: model,
    });
  }
  if (selected && !isFusionModelUid(selected) && !options.some((model) => model.id === selected)) {
    rows.push({
      key: "current",
      kind: "current",
      id: selected,
      label: `${summary ?? "Default"} (current)`,
      value: selected,
      checked: !routingOn,
      disabled: true,
    });
  }
  return rows;
}
