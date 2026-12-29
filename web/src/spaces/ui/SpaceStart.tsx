// Starting a new space: describe it, or make one from a template. The New space dialog and the
// create page show it. Build makes the space and starts the session that builds it, on the host
// and with the agent chosen here, then opens that session with the space beside it.
import { useDocumentTitle } from "@/lib/documentTitle";
import { type RefObject, useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ChevronRightIcon } from "lucide-react";

import { PageScroll } from "@/components/PageScroll";
import {
  SessionStartNotices,
  SessionStartPickers,
  SessionStartWorkspaceBar,
} from "@/components/sessionStart/SessionStartControls";
import { useSessionStart } from "@/components/sessionStart/SessionStartFields";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { Link, useNavigate } from "@/lib/routing";
import { type Space, createSpace, deleteSpace, discardUnbuiltSpace } from "@/spaces/api/spaceApi";
import { composeSpaceBuildPrompt, spaceNameFrom } from "@/spaces/host/spaceBuild";
import { spaceBoardNewSessionUrl, spaceBoardPath, spaceSessionUrl } from "@/spaces/host/spacePages";
import { markSpaceSessionPending } from "@/spaces/host/spaceSession";
import type { SpaceTemplate } from "@/spaces/templates/spaceTemplates";
import { SpaceDescribeForm } from "./SpaceDescribeForm";
import { SpaceTemplatesSection } from "./SpaceTemplateGallery";
import { IN_APP_SPACE_OPEN, appPathFromUrl } from "./spaceNavigation";
import { invalidateSpaces } from "./spaceQueries";
import { adoptSpaceBuildSession, rememberUnbuiltSpace } from "./useAdoptStartedSpaceSession";

// Names what New space last started a session with, kept apart from other dialogs' choices.
const SPACE_BUILD_SCOPE = "space-build";

export const SPACE_INTRO =
  "A space is a small app you build with an agent: it keeps its own data, hands work to agents, and you can share it.";

const START_EXPLANATION = (
  <>
    <span className="block text-foreground">{SPACE_INTRO}</span>
    <span className="block">
      Say what it shows, what data it uses and what people do with it. Build starts a session that
      builds it, and opens it with the space beside it.
    </span>
  </>
);

function SpaceStartContent({
  onCancel,
  onLeave,
  onLaunchingChange,
  compact = false,
}: {
  onCancel?: () => void;
  /** After it opens the new space somewhere else. */
  onLeave?: () => void;
  /** Told while a Build's session is starting, when New space can't be closed. */
  onLaunchingChange?: (launching: boolean) => void;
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
  // Where the building session runs and with what, starting from what New space last used.
  const start = useSessionStart(SPACE_BUILD_SCOPE);
  // A space made by a Build whose session then failed to start: Build again continues with it
  // rather than leave it behind and make another.
  const unfinished = useRef<{ description: string; space: Space } | null>(null);
  // Whether the server keeps an unbuilt space as the viewer's draft, to resume from the list.
  const keepsDrafts = info !== "loading" && info.space_drafts === true;
  const dropUnfinished = useCallback(
    ({ keepDraft }: { keepDraft: boolean }) => {
      const abandoned = unfinished.current;
      unfinished.current = null;
      if (abandoned === null) return;
      if (keepDraft) {
        invalidateSpaces(queryClient);
        return;
      }
      // Only while nothing was built from it: another tab may have resumed it meanwhile. The
      // list refreshes once the space is gone, never showing it.
      void discardUnbuiltSpace(abandoned.space.id)
        .catch(() => undefined)
        .finally(() => invalidateSpaces(queryClient));
    },
    [queryClient],
  );
  // New space closed before a session started: the space stays as a draft where the server
  // keeps drafts, and is removed where it can't.
  const keepsDraftsRef = useRef(keepsDrafts);
  keepsDraftsRef.current = keepsDrafts;
  // From the session's create until it opens, a Build can't be taken back: its session exists
  // or is about to, with the build message waiting to be sent as it opens. New space stays open
  // meanwhile, and whether the space is kept is decided once the create's outcome is known.
  const launching = useRef(false);
  const [launchingNow, setLaunchingNow] = useState(false);
  const setLaunching = useCallback(
    (next: boolean) => {
      launching.current = next;
      setLaunchingNow(next);
      onLaunchingChange?.(next);
    },
    [onLaunchingChange],
  );
  useEffect(
    () => () => {
      if (!launching.current) dropUnfinished({ keepDraft: keepsDraftsRef.current });
    },
    [dropUnfinished],
  );
  const build = async (description: string) => {
    // The description changed since the failed try: its space is not this one.
    if (unfinished.current !== null && unfinished.current.description !== description) {
      dropUnfinished({ keepDraft: false });
    }
    const space =
      unfinished.current?.space ??
      (await createSpace(spaceNameFrom(description), description, {
        source: "new_dialog_custom",
      }));
    unfinished.current = { description, space };
    if (dismissed.current) {
      // Cancelled while it was being made: it was never the viewer's to keep.
      dropUnfinished({ keepDraft: false });
      return;
    }
    setLaunching(true);
    let sessionId: string;
    try {
      const { session } = await start.create({
        text: composeSpaceBuildPrompt(space, description),
        sendsTextOnOpen: true,
      });
      sessionId = session.id;
    } catch (error) {
      setLaunching(false);
      // Its page was left meanwhile: what leaving would have done to the space is done now.
      if (dismissed.current) dropUnfinished({ keepDraft: keepsDraftsRef.current });
      throw error;
    }
    // The session exists and has the build message: the space is its own from here.
    unfinished.current = null;
    invalidateSpaces(queryClient);
    try {
      // Shown beside the session, which becomes the space's session. A link that fails is
      // tried again once the session shows.
      await adoptSpaceBuildSession(space.id, sessionId);
    } finally {
      setLaunching(false);
    }
    // A page left meanwhile still opens it: the session sends its build message as it opens.
    navigate(appPathFromUrl(spaceSessionUrl(sessionId)));
    // A New space opened since is another one's to close.
    if (!dismissed.current) onLeave?.();
  };
  const onTemplateCreated = (space: Space, template: SpaceTemplate) => {
    // A Build that started meanwhile is where New space goes: this one is not opened.
    if (dismissed.current || launching.current) {
      // A template's space is complete; a blank one has nothing in it yet.
      if (!template.revision) void deleteSpace(space.id).catch(() => undefined);
      return;
    }
    if (template.revision) {
      navigate(spaceBoardPath(space.id), { state: IN_APP_SPACE_OPEN });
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
        cancelDisabled={launchingNow}
        errorTitle="Couldn’t start building the space"
        compact={compact}
        buildBlockedReason={start.ready ? null : "Choose where the session runs and its agent."}
        composer={{
          bar: <SessionStartWorkspaceBar start={start} testIdPrefix="space-build" />,
          pickers: <SessionStartPickers start={start} testIdPrefix="space-build" />,
          notices: <SessionStartNotices start={start} testIdPrefix="space-build" />,
        }}
      />
      {/* A Build's session is starting: New space goes there, so nothing else starts here. */}
      <fieldset disabled={launchingNow} className="flex min-w-0 flex-col gap-3">
        <SpaceTemplatesSection
          onCreated={onTemplateCreated}
          onCreatedFromShared={(space) => {
            if (dismissed.current || launching.current) return;
            // A space made from a shared template is complete and published, and its owner can
            // change it from its own space session.
            navigate(spaceBoardPath(space.id), { state: IN_APP_SPACE_OPEN });
            onLeave?.();
          }}
        />
      </fieldset>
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
  // While a Build's session is starting, Escape and the close button wait for it.
  const launching = useRef(false);
  const onLaunchingChange = useCallback((next: boolean) => {
    launching.current = next;
  }, []);
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (next || !launching.current) onOpenChange(next);
      }}
    >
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
          {open && (
            <SpaceStartContent
              onCancel={close}
              onLeave={close}
              onLaunchingChange={onLaunchingChange}
              compact
            />
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}

/** `/space/new`: the dialog's content as a page. */
export function SpaceStartPage() {
  useDocumentTitle("New space");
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
