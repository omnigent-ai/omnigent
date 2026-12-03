import { fusionOption, isFusionModelUid } from "@/lib/devinFusion";
import { nativeModelLabel, nativeModelTooltip } from "@/lib/composerModelLabel";
import type { NativeModelOption } from "@/lib/types";

/** Catalog ids the built-in `/model` handler applies as a reset, not a model name. */
export const MODEL_RESET_KEYWORDS: readonly string[] = ["default", "off", "reset"];

/** What the built-in `/model` handler answers when a reset is not supported here. */
export const MODEL_RESET_REFUSAL =
  "This session does not support resetting the model. Choose a model with /model <name>.";

/** What the composer answers while a session config change is still applying. */
export const SESSION_CHANGE_PENDING_NOTICE =
  "A session change is still applying. Try again in a moment.";

/** Whether a filter reads as one of the reset keywords. */
export function filterIsResetKeyword(filter: string): boolean {
  return MODEL_RESET_KEYWORDS.includes(filter.toLowerCase());
}

/** What Enter does with a filter that reads as a reset keyword, or null for a model name. */
export function resetArgumentHint(filter: string, supportsReset: boolean): string | null {
  if (!filterIsResetKeyword(filter)) return null;
  if (supportsReset) return "↵ resets the model to its default";
  return `↵ ${MODEL_RESET_REFUSAL}`;
}

/**
 * Whether Tab may complete *row*'s catalog id into the draft: the id must be
 * the one Enter would apply unchanged, as a single token the handler reads as
 * a model name.
 */
export function tabCompletesRow(
  row: ModelPickerRow | undefined,
): row is Extract<ModelPickerRow, { kind: "catalog" }> {
  return (
    row !== undefined &&
    row.kind === "catalog" &&
    !row.disabled &&
    !/\s/.test(row.id) &&
    !MODEL_RESET_KEYWORDS.includes(row.id.toLowerCase()) &&
    row.value === row.id
  );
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

// Synthetic keys are prefixed with a NUL byte, which no catalog id contains.
const DEFAULT_KEY = "\u0000default";
const CURRENT_KEY = "\u0000current";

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
      key: DEFAULT_KEY,
      kind: "default",
      id: null,
      label: "Default",
      value: null,
      checked: !routingOn && selected === null,
      disabled,
    });
  }
  // Keys are the model id, with an occurrence suffix only for a duplicate id,
  // so they stay stable when the catalog reorders or grows.
  const keyUses = new Map<string, number>();
  for (const model of options) {
    const uses = (keyUses.get(model.id) ?? 0) + 1;
    keyUses.set(model.id, uses);
    const descriptor = fusion?.fusion;
    const isFusionRow = descriptor !== undefined && model.id === fusion?.id;
    let value: string | null = model.id;
    if (isFusionRow) value = descriptor.default;
    else if (
      supportsModelReset &&
      options.some((option) => option.id === model.id && option.isDefault)
    )
      value = null;
    let checked: boolean;
    if (isFusionRow) checked = !routingOn && isFusionModelUid(selected);
    else checked = !routingOn && (model.id === selected || (value === null && selected === null));
    rows.push({
      key: uses === 1 ? model.id : `${model.id}#${uses}`,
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
  if (
    selected &&
    !(fusion !== undefined && isFusionModelUid(selected)) &&
    !options.some((model) => model.id === selected)
  ) {
    rows.push({
      key: CURRENT_KEY,
      kind: "current",
      id: selected,
      label: `${summary ?? selected} (current)`,
      value: selected,
      checked: !routingOn,
      disabled: true,
    });
  }
  return rows;
}
