// The models /model offers, as argument choices: the session's model rows, and Default when
// the session can go back to the agent's own model.

import type { SlashArgumentOption } from "@/lib/slashArgumentStage";
import type { NativeModelOption } from "@/lib/types";

/** The value /model takes to go back to the agent's own model. */
export const DEFAULT_MODEL_CHOICE = "default";

export function modelArgumentChoices(
  options: readonly NativeModelOption[],
  {
    current,
    overridden,
    offersDefault,
  }: {
    /** The model in effect: the session's override, else the agent's. */
    current: string | null;
    /** Whether `current` is an override the user chose. */
    overridden: boolean;
    offersDefault: boolean;
  },
): SlashArgumentOption[] {
  const rows = options.map((option) => {
    const label = option.displayName || option.id;
    const detail = option.model && option.model !== label ? option.model : undefined;
    return {
      value: option.id,
      label,
      ...(detail ? { detail } : {}),
      current: current !== null && (option.id === current || option.model === current),
    };
  });
  if (!offersDefault) return rows;
  return [
    ...rows,
    {
      value: DEFAULT_MODEL_CHOICE,
      label: "Default",
      detail: "The agent's own model",
      current: !overridden,
    },
  ];
}
