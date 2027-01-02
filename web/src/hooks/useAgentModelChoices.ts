import { useMemo } from "react";
import { nativeEffortOptions } from "@/components/HarnessConfigControls";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import {
  newSandboxModelOptions,
  useNewSandboxModelCatalog,
} from "@/hooks/useNewSandboxModelCatalog";
import { useViewerId } from "@/hooks/useViewerId";
import { nativeModelLabel } from "@/lib/composerModelLabel";
import type { NativeModelOption } from "@/lib/types";
import { useHostModelOptions } from "@/hooks/useHosts";
import { CLAUDE_NATIVE_MODELS } from "@/lib/claudeNativeModels";
import { findNativeModelOption } from "@/lib/codexNativeModels";
import {
  nativeAgentHasCapability,
  nativeCodingAgentForAvailableAgent,
} from "@/lib/nativeCodingAgents";

export interface EffortOption {
  value: string;
  label: string;
}

type ModelAgent = Pick<AvailableAgent, "name" | "harness">;

function modelPickerHarness(agent: ModelAgent | null) {
  const harness = nativeCodingAgentForAvailableAgent(agent)?.harness;
  // Codex has a host-resolved picker; other project defaults use the declared capability.
  return nativeAgentHasCapability(agent, "modelPicker") || harness === "codex-native"
    ? harness
    : undefined;
}

/**
 * The default-model and effort choices for an agent, as the composer offers them.
 *
 * `catalogHostId` is the host whose live model catalog to read, or null for none.
 * Model ids passed to the ladder helpers are `null` for "no default".
 */
export function useAgentModelChoices(
  agent: ModelAgent | null,
  catalogHostId: string | null,
  { poll = true, sandboxModels }: { poll?: boolean; sandboxModels?: NativeModelOption[] } = {},
) {
  const harness = modelPickerHarness(agent);
  const harnessTakesModel = harness !== undefined;
  const { data: hostModelOptions } = useHostModelOptions(
    catalogHostId,
    harness ?? "",
    harnessTakesModel && catalogHostId !== null,
    { poll },
  );
  const catalog = sandboxModels ?? hostModelOptions ?? [];
  const modelOptions = useMemo(() => {
    if (sandboxModels)
      return sandboxModels.map((row) => ({ id: row.id, label: nativeModelLabel(row) }));
    const live = (hostModelOptions ?? []).map((o) => ({ id: o.id, label: o.displayName ?? o.id }));
    if (live.length > 0) return live;
    return harness === "claude-native"
      ? CLAUDE_NATIVE_MODELS.map((m) => ({ id: m.id, label: m.label }))
      : [];
  }, [hostModelOptions, harness, sandboxModels]);
  const resolveModelId = (model: string) =>
    harness === "codex-native"
      ? findNativeModelOption(catalog, model)?.id
      : modelOptions.find((row) => row.id === model)?.id;
  // The effort ladder follows the composer's; Codex varies per model.
  const effortLadder = (model: string | null): EffortOption[] | null =>
    harnessTakesModel ? nativeEffortOptions(harness, catalog, model) : null;
  // Codex ladders are known only once the catalog resolves the model.
  const effortLadderKnown = (model: string | null) => {
    if (harness !== "codex-native") return true;
    const target = model === null ? catalog.find((m) => m.isDefault)?.id : model;
    return findNativeModelOption(catalog, target) !== null;
  };
  /** The effort to show for a model: a known ladder that lacks the saved level shows none. */
  const shownEffort = (effort: string | null, model: string | null) => {
    const options = effortLadder(model);
    const inLadder = (level: string) => (options ?? []).some((e) => e.value === level);
    const value = effort !== null && effortLadderKnown(model) && !inLadder(effort) ? null : effort;
    return {
      options,
      value,
      dropped: effort !== null && value === null,
      missing: value !== null && !inLadder(value),
    };
  };
  /**
   * The levels `model` supports, possibly none, or null when they aren't known:
   * no ladder applies to this harness, or the catalog hasn't resolved the model.
   */
  const knownEffortLevels = (model: string | null): EffortOption[] | null => {
    const ladder = effortLadder(model);
    return ladder !== null && effortLadderKnown(model) ? ladder : null;
  };
  /** Whether switching to `model` must clear the shown level; an unknown ladder never does. */
  const effortClearsOnModel = (shown: string | null, model: string | null) => {
    const known = knownEffortLevels(model);
    return shown === null || (known !== null && !known.some((e) => e.value === shown));
  };
  return {
    harnessTakesModel,
    modelOptions,
    resolveModelId,
    usingBuiltInModels:
      sandboxModels === undefined && !hostModelOptions?.length && modelOptions.length > 0,
    effortLadder,
    knownEffortLevels,
    shownEffort,
    effortClearsOnModel,
  };
}

/** A sandbox choice (including an unnamed provider) never reads a personal host's models. */
export function useProjectAgentModelChoices(
  agent: AvailableAgent | null,
  hostId: string | null,
  sandboxProvider: string | null | undefined,
  poll = true,
) {
  const viewer = useViewerId();
  const sandboxSelected = sandboxProvider !== undefined;
  const harness = modelPickerHarness(agent) ?? null;
  const preview = useNewSandboxModelCatalog(
    sandboxProvider ?? null,
    harness,
    agent?.id ?? null,
    viewer,
    sandboxSelected && harness !== null,
    poll,
  );
  const catalogFailed = Boolean(preview.boundCatalogError || preview.defaultCatalogError);
  // A failed refresh keeps the models already loaded, so a picked one stays valid.
  const { data: loaded, isError } = preview.preview;
  const lastModels =
    catalogFailed && isError && loaded?.status === "ready" ? loaded.models : undefined;
  const unavailable = preview.unsupported || (catalogFailed && lastModels === undefined);
  const sandboxModels = sandboxSelected
    ? newSandboxModelOptions(
        harness,
        preview.pending || unavailable ? undefined : (lastModels ?? preview.catalog),
        preview.pending || unavailable,
      )
    : undefined;
  const choices = useAgentModelChoices(agent, sandboxSelected ? null : hostId, {
    poll,
    sandboxModels,
  });
  return {
    ...choices,
    usingBuiltInModels: sandboxSelected
      ? preview.catalog === undefined && choices.modelOptions.length > 0
      : choices.usingBuiltInModels,
    fromLastSession: preview.sessionCatalog !== undefined,
    scopeKey: JSON.stringify([
      viewer,
      sandboxSelected ? sandboxProvider : hostId,
      sandboxSelected,
      agent?.id,
      harness,
    ]),
    pending: preview.pending,
    unsupported: preview.unsupported,
    unavailable,
  };
}
