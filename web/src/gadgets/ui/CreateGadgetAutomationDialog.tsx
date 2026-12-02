import { lazy, Suspense } from "react";
import { showToast } from "@/components/ui/toast";
import { automationPagePath } from "@/lib/automationFromSession";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useNavigate } from "@/lib/routing";
import type { Gadget, GadgetAutomation } from "@/gadgets/api/gadgetApi";
import { composeGadgetContextPrompt } from "@/gadgets/host/gadgetPages";

// Loaded on first open, like the session menu's, so gadgets don't pull the automation form
// into their bundle.
const CreateScheduledTaskDialog = lazy(() =>
  import("@/components/scheduled/CreateScheduledTaskDialog").then((module) => ({
    default: module.CreateScheduledTaskDialog,
  })),
);

/** What New automation starts from when it's opened for a gadget. */
export interface GadgetAutomationDraft {
  name: string;
  prompt: string;
  schedule?: string;
}

const GENERIC_PROMPT = "Refresh this gadget as its guide describes.";

/**
 * The ⋯ menu's Create automation draft: the automation the published revision suggests, or a
 * generic refresh, with the gadget's name and ID added to the prompt.
 */
export function gadgetAutomationDraft(
  gadget: Pick<Gadget, "id" | "name">,
  suggested: GadgetAutomation | null | undefined,
): GadgetAutomationDraft {
  return {
    name: suggested?.name ?? `Refresh ${gadget.name}`,
    prompt: composeGadgetContextPrompt(suggested?.prompt ?? GENERIC_PROMPT, gadget),
    ...(suggested?.schedule ? { schedule: suggested.schedule } : {}),
  };
}

/** New automation over the gadget, filled in from *draft* for the viewer to review and save. */
export function CreateGadgetAutomationDialog({
  draft,
  onClose,
}: {
  draft: GadgetAutomationDraft;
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
          showToast("Automation created");
          navigate(automationPagePath(info, task));
        }}
      />
    </Suspense>
  );
}
