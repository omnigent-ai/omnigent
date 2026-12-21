import { SESSION_EFFORT_VALUES } from "./sessionCapabilities";
import type { NativeModelOption } from "./types";

/** Catalog prefixes a gateway model id carries, mirroring the server's fold. */
const CATALOG_PREFIXES = ["databricks-", "system.ai."] as const;

/**
 * Fold a model id to the spelling Codex row ids compare in.
 *
 * Comparison only, never a value to send anywhere: Codex spells versions with
 * dots (``gpt-5.6-luna``) where the catalog spells them with dashes
 * (``databricks-gpt-5-6-luna``), and Codex's bundled rows carry its own
 * spelling in both ``id`` and ``model``. Mirrors the server's
 * ``comparable_model_id``.
 */
function comparableModelId(model: string | null | undefined): string {
  // Null-safe: a picker row may carry a null ``model`` (cursor rows have
  // only ``id`` + ``displayName``), and folding it must not throw. An empty
  // fold never equals a real (non-empty) target, so it simply never matches.
  const raw = model?.trim();
  if (!raw) return "";
  let bare = raw.toLowerCase();
  if (bare.endsWith("[1m]")) bare = bare.slice(0, -"[1m]".length);
  for (const prefix of CATALOG_PREFIXES) {
    if (bare.startsWith(prefix)) {
      bare = bare.slice(prefix.length);
      break;
    }
  }
  return bare.replaceAll(".", "-");
}

/**
 * Find a native picker option by its UI alias or provider-facing model id.
 *
 * Exact matches win, followed by prefix/dot aliases. Finally, a unique
 * three-part namesake across the system.ai boundary matches, mirroring the
 * runner's ``qualified_codex_namesake``; ambiguous namesakes do not match.
 *
 * @param options - Native model options from the session snapshot.
 * @param model - Candidate model id, e.g. ``"gpt-5.5"``.
 * @returns The matching option, or ``null`` when unknown.
 */
export function findNativeModelOption(
  options: readonly NativeModelOption[],
  model: string | null | undefined,
): NativeModelOption | null {
  const raw = model?.trim();
  if (!raw) return null;
  const exact = options.find((option) => option.id === raw || option.model === raw);
  if (exact !== undefined) return exact;
  const target = comparableModelId(raw);
  const folded = target
    ? options.find(
        (option) =>
          (option.id != null && comparableModelId(option.id) === target) ||
          (option.model != null && comparableModelId(option.model) === target),
      )
    : undefined;
  if (folded !== undefined) return folded;

  const pickParts = raw.split(".");
  if (pickParts.length !== 3 || pickParts.some((part) => !part.trim())) return null;
  const pickIsSystem = raw.startsWith("system.ai.");
  let namesake: NativeModelOption | null = null;
  for (const option of options) {
    const matches = [option.id, option.model].some((value) => {
      if (typeof value !== "string") return false;
      const parts = value.split(".");
      return (
        parts.length === 3 &&
        parts.every((part) => part.trim()) &&
        parts[2] === pickParts[2] &&
        value.startsWith("system.ai.") !== pickIsSystem
      );
    });
    if (matches) {
      if (namesake !== null) return null;
      namesake = option;
    }
  }
  return namesake;
}

/**
 * Whether a sticky model id is one Codex advertised for this session.
 *
 * @param options - Codex model options from the session snapshot.
 * @param model - Candidate model id.
 * @returns True only when the candidate matches a Codex-returned option.
 */
export function isCodexNativeModel(
  options: readonly NativeModelOption[],
  model: string | null | undefined,
): boolean {
  return findNativeModelOption(options, model) !== null;
}

/**
 * Effort levels for the currently selected Codex model.
 *
 * Codex's ``isDefault`` is a static property of its bundled catalog, not the
 * model a session launched with, so it cannot stand in for an unresolved
 * model — it would offer levels the running model rejects. An unknown model
 * yields no levels and the caller hides the picker until the model resolves.
 * Levels outside the server's session vocabulary are dropped, since create
 * and update would reject them.
 *
 * @param options - Codex model options from the session snapshot.
 * @param currentModel - Active override or bound model id.
 * @returns Model-specific effort values from Codex ``model/list``.
 */
export function codexEffortLevelsForModel(
  options: readonly NativeModelOption[],
  currentModel: string | null | undefined,
): readonly string[] {
  const selected = findNativeModelOption(options, currentModel);
  if (selected === null) return [];
  const efforts = selected.supportedReasoningEfforts ?? [];
  return Array.from(
    new Set(
      efforts
        .map((option) => option.reasoningEffort)
        .filter(
          (effort): effort is string =>
            typeof effort === "string" && SESSION_EFFORT_VALUES.includes(effort),
        ),
    ),
  );
}
