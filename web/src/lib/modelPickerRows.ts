import { fusionOption, isFusionModelUid } from "@/lib/devinFusion";
import { nativeModelLabel, nativeModelTooltip } from "@/lib/composerModelLabel";
import type { NativeModelOption } from "@/lib/types";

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
