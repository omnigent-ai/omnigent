import { useMemo } from "react";
import { nativeEffortOptions } from "@/components/HarnessConfigControls";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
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

/**
 * The default-model and effort choices for an agent, as the composer offers them.
 *
 * `catalogHostId` is the host whose live model catalog to read, or null for none.
 * Model ids passed to the ladder helpers are `null` for "no default".
 */
export function useAgentModelChoices(
  agent: Pick<AvailableAgent, "name" | "harness"> | null,
  catalogHostId: string | null,
) {
  const harness = nativeCodingAgentForAvailableAgent(agent)?.harness;
  // A model default applies to harnesses whose create call carries a model override:
  // the declared modelPicker capability, plus Codex, whose picker is host-resolved.
  const harnessTakesModel =
    nativeAgentHasCapability(agent, "modelPicker") || harness === "codex-native";
  const { data: hostModelOptions } = useHostModelOptions(
    catalogHostId,
    harness ?? "",
    harnessTakesModel && catalogHostId !== null,
  );
  const modelOptions = useMemo(() => {
    const live = (hostModelOptions ?? []).map((o) => ({ id: o.id, label: o.displayName ?? o.id }));
    if (live.length > 0) return live;
    return harness === "claude-native"
      ? CLAUDE_NATIVE_MODELS.map((m) => ({ id: m.id, label: m.label }))
      : [];
  }, [hostModelOptions, harness]);
  // The effort ladder follows the composer's; Codex varies per model.
  const effortLadder = (model: string | null): EffortOption[] | null =>
    harnessTakesModel ? nativeEffortOptions(harness, hostModelOptions ?? [], model) : null;
  // Codex ladders are known only once the catalog resolves the model.
  const effortLadderKnown = (model: string | null) => {
    if (harness !== "codex-native") return true;
    const options = hostModelOptions ?? [];
    const target = model === null ? options.find((m) => m.isDefault)?.id : model;
    return findNativeModelOption(options, target) !== null;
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
  /** Whether switching to `model` must clear the shown effort level. */
  const effortClearsOnModel = (shown: string | null, model: string | null) => {
    const ladder = effortLadder(model);
    // No ladder means the level is unknown here, so a model change leaves it alone.
    return (
      shown === null ||
      (ladder !== null && effortLadderKnown(model) && !ladder.some((e) => e.value === shown))
    );
  };
  return { harnessTakesModel, modelOptions, effortLadder, shownEffort, effortClearsOnModel };
}
