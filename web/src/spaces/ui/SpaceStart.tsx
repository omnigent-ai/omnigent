// Starting a new space: describe it, or make one from a template. The New space dialog and the
// create page show it. Build makes the space and opens New session with the space beside the
// composer and the build instructions in it; the viewer picks where the session runs and sends it.
import { type RefObject, useCallback, useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ChevronRightIcon } from "lucide-react";

import { PageScroll } from "@/components/PageScroll";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { Link, useNavigate } from "@/lib/routing";
import { type Space, createSpace, deleteSpace } from "@/spaces/api/spaceApi";
import { composeSpaceBuildPrompt, spaceNameFrom } from "@/spaces/host/spaceBuild";
import { spaceBoardNewSessionUrl, spaceBoardPath } from "@/spaces/host/spacePages";
import { markSpaceSessionPending } from "@/spaces/host/spaceSession";
import { beginBuildSpace, failBuildSpace } from "@/spaces/host/spaceTelemetry";
import type { SpaceTemplate } from "@/spaces/templates/spaceTemplates";
import { SpaceDescribeForm } from "./SpaceDescribeForm";
import { SpaceTemplatesSection } from "./SpaceTemplateGallery";
import { appPathFromUrl, inAppSpaceOpen } from "./spaceNavigation";
import { invalidateSpaces } from "./spaceQueries";
import { rememberUnbuiltSpace } from "./useAdoptStartedSpaceSession";

export const SPACE_INTRO =
  "A space is a small app you build with an agent: it keeps its own data, hands work to agents, and you can share it.";

const START_EXPLANATION = (
  <>
    <span className="block text-foreground">{SPACE_INTRO}</span>
    <span className="block">
      Say what it shows, what data it uses and what people do with it. Build opens a new session
      with the space beside it; send the message there to build it.
    </span>
  </>
);

function SpaceStartContent({
  onCancel,
  onLeave,
  compact = false,
}: {
  onCancel?: () => void;
  /** After it opens the new space somewhere else. */
  onLeave?: () => void;
  /** In the dialog, the description grows less, keeping the templates in view. */
  compact?: boolean;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  // Closing New space, or Cancel, while a create is under way: the space it then makes is
  // deleted instead of opened.
  const dismissed = useRef(false);
  useEffect(() => {
    dismissed.current = false;
    return () => {
      dismissed.current = true;
    };
  }, []);
  const info = useServerInfo();
  const openNewSession = useCallback(
    (space: Space, prompt: string) => {
      // The new space is a draft in the list, which must not keep showing the old one.
      invalidateSpaces(queryClient);
      markSpaceSessionPending(space.id);
      // A server without drafts can't keep an unsent build, so leaving New session still
      // removes the space, as it always did.
      if (info !== "loading" && info.space_drafts !== true) rememberUnbuiltSpace(space.id);
      navigate(appPathFromUrl(spaceBoardNewSessionUrl(space.id, prompt)));
      onLeave?.();
    },
    [info, navigate, onLeave, queryClient],
  );
  const build = async (description: string) => {
    const startedAt = Date.now();
    const space = await createSpace(spaceNameFrom(description), description);
    beginBuildSpace(space.id, startedAt);
    if (dismissed.current) {
      // Cancelled meanwhile: the list refreshes once the space is gone, never showing it.
      void deleteSpace(space.id)
        .then(
          () => failBuildSpace(space.id),
          () => undefined,
        )
        .finally(() => invalidateSpaces(queryClient));
      return;
    }
    openNewSession(space, composeSpaceBuildPrompt(space, description));
  };
  const onTemplateCreated = (space: Space, template: SpaceTemplate) => {
    if (dismissed.current) {
      // A template's space is complete; a blank one has nothing in it yet.
      if (!template.revision) void deleteSpace(space.id).catch(() => undefined);
      return;
    }
    if (template.revision) {
      navigate(spaceBoardPath(space.id), { state: inAppSpaceOpen("new") });
      onLeave?.();
    } else {
      // A blank space is built in a new session, which then shows it beside itself.
      openNewSession(space, composeSpaceBuildPrompt(space));
    }
  };
  return (
    <>
      <SpaceDescribeForm
        explanation={START_EXPLANATION}
        onBuild={build}
        onCancel={() => {
          dismissed.current = true;
          onCancel?.();
        }}
        errorTitle="Couldn’t create the space"
        compact={compact}
      />
      <SpaceTemplatesSection
        onCreated={onTemplateCreated}
        onCreatedFromShared={(space) => {
          if (dismissed.current) return;
          // A space made from a shared template is complete and published, and its owner can
          // change it from its own space session.
          navigate(spaceBoardPath(space.id), { state: inAppSpaceOpen("template") });
          onLeave?.();
        }}
      />
    </>
  );
}

/** New space, opened by the Space page's New as Automations' New opens New automation. */
export function SpaceStartDialog({
  open,
  onOpenChange,
  returnFocusRef,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Takes focus back when the dialog closes, such as the button that opened it. */
  returnFocusRef?: RefObject<HTMLElement | null>;
}) {
  const close = useCallback(() => onOpenChange(false), [onOpenChange]);
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        aria-describedby={undefined}
        // A fixed height, so a growing description or an error scrolls inside instead of moving
        // the dialog.
        className="flex h-[min(680px,90vh)] flex-col gap-0 overflow-hidden p-0 sm:max-w-[720px]"
        data-testid="new-space-dialog"
        onCloseAutoFocus={(event) => {
          const target = returnFocusRef?.current;
          if (!target?.isConnected) return;
          event.preventDefault();
          target.focus();
        }}
      >
        <DialogHeader className="shrink-0 px-6 pt-6 pb-0">
          <DialogTitle>New space</DialogTitle>
        </DialogHeader>
        <div className="flex min-h-0 flex-1 flex-col gap-6 overflow-y-auto px-6 py-5">
          {open && <SpaceStartContent onCancel={close} onLeave={close} compact />}
        </div>
      </DialogContent>
    </Dialog>
  );
}

/** `/space/new`: the dialog's content as a page. */
export function SpaceStartPage() {
  const navigate = useNavigate();
  return (
    <PageScroll
      maxWidthClassName="max-w-4xl"
      className="[scrollbar-gutter:stable]"
      contentClassName="px-4 md:px-8"
    >
      <nav
        aria-label="Breadcrumb"
        className="mb-1 flex items-center gap-1 text-ui text-muted-foreground"
      >
        <Link to="/space" className="hover:text-foreground">
          Space
        </Link>
        <ChevronRightIcon className="size-3.5" aria-hidden />
      </nav>
      <h1 className="mb-6 text-2xl font-medium">New space</h1>
      <div className="flex flex-col gap-6">
        <SpaceStartContent onCancel={() => navigate("/space")} />
      </div>
    </PageScroll>
  );
}
