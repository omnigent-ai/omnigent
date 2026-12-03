import { codexEffortLevelsForModel } from "@/lib/codexNativeModels";
import { effortAfterModelChange, type NativeModelPickerKind } from "@/lib/composerCapabilities";
import { isFusionModelUid } from "@/lib/devinFusion";
import type { NativeModelOption } from "@/lib/types";
import { useChatStore } from "@/store/chatStore";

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
) {
  const currentConversationId = () => sessionId ?? useChatStore.getState().conversationId;
  const sourceSessionId = currentConversationId();
  const store = useChatStore.getState();
  const target: [] | [string] = sessionId === undefined ? [] : [sessionId];
  await store.setModel(modelId, {
    expectConfirmation:
      (modelPickerKind === "claude" || modelPickerKind === "codex") && !modelsFromLaunchPreview,
    ...(sessionId === undefined ? {} : { sessionId }),
  });
  if (currentConversationId() !== sourceSessionId) return;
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
    if (costRoutingEligible && routingOn && currentConversationId() === sourceSessionId)
      await store.setCostControlMode("off", ...target);
  } catch {
    // The model itself applied; a refused follow-up is the picker's silent
    // no-op too, so neither surface may read the pick as a total failure.
  }
}
