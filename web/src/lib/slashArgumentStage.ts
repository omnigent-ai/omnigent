// A slash command's argument stage: once the draft is a command that takes a choice and a
// space, such as "/model ", the menu lists that command's choices, filtered by what follows.
// It starts where command completion ends, so the two never handle the same draft.

/** One choice for a command's argument, such as a model. */
export interface SlashArgumentOption {
  /** Catalog id used for matching and highlighting. */
  value: string;
  /** Argument to apply when it differs from the catalog id. */
  applyValue?: string;
  label: string;
  /** A second line, such as the provider-facing id. */
  detail?: string;
  /** The choice in effect now. */
  current?: boolean;
  /** A display-only choice that cannot be applied. */
  disabled?: boolean;
}

/** Where a command's choices come from, and whether they've arrived. */
export interface SlashArgumentChoices {
  options: readonly SlashArgumentOption[];
  /** Whether the catalog is empty, even if a default choice is offered. */
  empty?: boolean;
  /** Still loading, or the last load failed; "ready" once the list is what it is. */
  status: "loading" | "error" | "ready";
  /** Load the choices again after an error. */
  retry?: () => void;
}

export interface SlashArgumentStage {
  /** The command, with its prefix, such as "/model". */
  command: string;
  /** What's typed after the command and its space. */
  filter: string;
  /** The command's choices that match `filter`, best first. */
  options: SlashArgumentOption[];
  status: SlashArgumentChoices["status"];
  retry?: () => void;
  /** The command offers no choices at all, as opposed to none matching. */
  empty: boolean;
}

// The argument can't itself start a slash command or skill token: those belong to completion.
const COMMAND_WITH_ARGUMENT = /^(\/[a-z][\w-]*) ((?![/$])\S*)$/i;

/** The stage for `text` with the caret at `caret`, or null when the draft isn't one. */
export function slashArgumentStage(
  text: string,
  caret: number,
  choices: Readonly<Record<string, SlashArgumentChoices>>,
): SlashArgumentStage | null {
  if (caret !== text.length) return null;
  const match = COMMAND_WITH_ARGUMENT.exec(text);
  if (!match) return null;
  const command = match[1].toLowerCase();
  const source = choices[command];
  if (!source) return null;
  const filter = match[2];
  return {
    command,
    filter,
    options: rankChoices(source.options, filter),
    status: source.status,
    ...(source.retry ? { retry: source.retry } : {}),
    empty: source.empty ?? source.options.length === 0,
  };
}

/**
 * Choices matching `filter`, best first: an exact id or name, then those starting with it,
 * then those containing it. A typed id always wins over a longer one it begins.
 */
export function rankChoices(
  options: readonly SlashArgumentOption[],
  filter: string,
): SlashArgumentOption[] {
  const needle = filter.toLowerCase();
  if (!needle) return [...options];
  const exact: SlashArgumentOption[] = [];
  const starts: SlashArgumentOption[] = [];
  const contains: SlashArgumentOption[] = [];
  for (const option of options) {
    const label = option.label.toLowerCase();
    const value = option.value.toLowerCase();
    if (value === needle || label === needle) exact.push(option);
    else if (label.startsWith(needle) || value.startsWith(needle)) starts.push(option);
    else if (label.includes(needle) || value.includes(needle)) contains.push(option);
  }
  return [...exact, ...starts, ...contains];
}
