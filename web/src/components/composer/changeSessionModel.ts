import { codexEffortLevelsForModel } from "@/lib/codexNativeModels";
import { effortAfterModelChange, type NativeModelPickerKind } from "@/lib/composerCapabilities";
import { isFusionModelUid } from "@/lib/devinFusion";
import type { NativeModelOption } from "@/lib/types";
import { useChatStore } from "@/store/chatStore";

/** The model applied, but a follow-up (effort reset, routing off) was refused. */
export class ModelFollowUpError extends Error {
  override readonly cause: unknown;
  constructor(message: string, cause: unknown) {
    super(message);
    this.name = "ModelFollowUpError";
    this.cause = cause;
  }
}

/**
 * Applies the model and its follow-ups (effort reset, routing off). Resolves
 * without them when the session changes first; a refused follow-up throws
 * ModelFollowUpError — the model remains applied either way.
 */
export async function changeSessionModel(
  modelId: string | null,
  {
    sessionId,
    modelPickerKind,
    modelsFromLaunchPreview,
    selectedEffort,
    codexModelOptions,
    costRoutingEligible,
    routingOn,
    nextEffort,
  }: {
    sessionId?: string;
    modelPickerKind: NativeModelPickerKind | null;
    modelsFromLaunchPreview?: boolean;
    selectedEffort: string | null;
    codexModelOptions: readonly NativeModelOption[];
    costRoutingEligible: boolean;
    routingOn: boolean;
    nextEffort?: string;
  },
): Promise<void> {
  const sourceSessionId = sessionId ?? useChatStore.getState().conversationId;
  const store = useChatStore.getState();
  // The follow-ups pin the source session even if the user moves on mid-flight.
  const target: [] | [string] = sourceSessionId === null ? [] : [sourceSessionId];
  await store.setModel(modelId, {
    expectConfirmation:
      (modelPickerKind === "claude" || modelPickerKind === "codex") && !modelsFromLaunchPreview,
    ...(sessionId === undefined ? {} : { sessionId }),
  });
  // The follow-ups pin their target session, so they run even if the user has
  // moved on: the source is left with a matching effort and routing.
  let effortFailure: unknown;
  try {
    if (
      selectedEffort !== null &&
      (isFusionModelUid(modelId) ||
        (nextEffort === undefined &&
          modelPickerKind === "codex" &&
          effortAfterModelChange(
            selectedEffort,
            codexEffortLevelsForModel(codexModelOptions, modelId),
          ) === null))
    )
      await store.setEffort(null, ...target);
  } catch (cause) {
    // Routing still turns off; the report says both failed when it does too.
    effortFailure = cause;
  }
  if (costRoutingEligible && routingOn) {
    try {
      await store.setCostControlMode("off", ...target);
    } catch (cause) {
      throw new ModelFollowUpError(
        effortFailure === undefined
          ? "The model applied, but turning routing off failed."
          : "The model applied, but clearing the effort and turning routing off failed.",
        cause,
      );
    }
  }
  if (effortFailure !== undefined)
    throw new ModelFollowUpError(
      "The model applied, but clearing the effort failed.",
      effortFailure,
    );
}
