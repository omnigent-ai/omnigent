import { lazy, Suspense } from "react";
import { showToast } from "@/components/ui/toast";
import { automationPagePath } from "@/lib/automationFromSession";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useNavigate } from "@/lib/routing";
import { automationCreatedMessage } from "@/lib/scheduledTasksApi";
import type { Space, SpaceAutomation } from "@/spaces/api/spaceApi";
import { composeSpaceContextPrompt } from "@/spaces/host/spacePages";

// Loaded on first open, like the session menu's, so spaces don't pull the automation form
// into their bundle.
const CreateScheduledTaskDialog = lazy(() =>
  import("@/components/scheduled/CreateScheduledTaskDialog").then((module) => ({
    default: module.CreateScheduledTaskDialog,
  })),
);

/** What New automation starts from when it's opened for a space. */
export interface SpaceAutomationDraft {
  name: string;
  prompt: string;
  schedule?: string;
}

const GENERIC_PROMPT = "Refresh this space as its guide describes.";

/**
 * The ⋯ menu's Create automation draft: the automation the published revision suggests, or a
 * generic refresh, with the space's name and ID added to the prompt.
 */
export function spaceAutomationDraft(
  space: Pick<Space, "id" | "name">,
  suggested: SpaceAutomation | null | undefined,
): SpaceAutomationDraft {
  return {
    name: suggested?.name ?? `Refresh ${space.name}`,
    prompt: composeSpaceContextPrompt(suggested?.prompt ?? GENERIC_PROMPT, space),
    ...(suggested?.schedule ? { schedule: suggested.schedule } : {}),
  };
}

/** New automation over the space, filled in from *draft* for the viewer to review and save. */
export function CreateSpaceAutomationDialog({
  draft,
  onClose,
}: {
  draft: SpaceAutomationDraft;
  onClose: () => void;
}) {
  const navigate = useNavigate();
  const info = useServerInfo();
  return (
    <Suspense fallback={null}>
      <CreateScheduledTaskDialog
        open
        onOpenChange={(open) => {
          if (!open) onClose();
        }}
        initialName={draft.name}
        initialPrompt={draft.prompt}
        initialSchedule={draft.schedule}
        onCreated={(task) => {
          showToast(automationCreatedMessage(task));
          navigate(automationPagePath(info, task));
        }}
      />
    </Suspense>
  );
}
