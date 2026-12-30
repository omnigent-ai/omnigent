// A space's controls in its side panel tab: its inline-editable name, Pin, Comments, Share and a
// ⋯ menu with Space details, Make a copy and Delete. In full screen they move into the panel's
// top bar.
import { type KeyboardEvent, type Ref, type RefObject, useEffect, useRef, useState } from "react";
import {
  CheckIcon,
  CopyIcon,
  EllipsisVerticalIcon,
  MessageSquareIcon,
  PinIcon,
  UserPlusIcon,
} from "lucide-react";
import { toast } from "sonner";

import { PermissionsModal } from "@/components/PermissionsModal";
import { useAutomationsEnabled } from "@/hooks/useConversations";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { copyText } from "@/lib/clipboard";
import {
  spaceCopyAvailable,
  spaceSharingAvailable,
  spaceTemplatesAvailable,
} from "@/lib/permissionsApi";
import { useRebasePath } from "@/lib/routing";
import { cn } from "@/lib/utils";
import type { Space, SpaceContent } from "@/spaces/api/spaceApi";
import {
  type SpaceConsentKind,
  forgetSpaceConsentEverywhere,
  hasRememberedSpaceConsent,
} from "@/spaces/host/spaceConsentStore";
import { CopySpaceDialog } from "./CopySpaceDialog";
import { CreateSpaceAutomationDialog, spaceAutomationDraft } from "./CreateSpaceAutomationDialog";
import { DeleteSpaceDialog } from "./DeleteSpaceDialog";
import { MAX_SPACE_NAME_LENGTH } from "./SpaceTemplateGallery";
import { spaceErrorMessage, spaceLink } from "./spaceNavigation";
import { usePinSpace, useRenameSpace, useSpace, useSpaceShelf } from "./spaceQueries";
import type { SpaceComments } from "./useSpaceComments";

/**
 * The space's name. A viewer who can edit it clicks the name to rename it in place, as a
 * session's title in its header: Enter or leaving the field saves, Escape cancels.
 */
export function SpaceName({ space }: { space: Space }) {
  const rename = useRenameSpace();
  const [draft, setDraft] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  if (!space.permissions.publish) {
    return (
      <span className="min-w-0 truncate text-ui font-medium" title={space.name}>
        {space.name}
      </span>
    );
  }
  const save = () => {
    if (draft === null || rename.isPending) return;
    const name = draft.trim();
    if (!name || name === space.name) {
      setDraft(null);
      setError(null);
      return;
    }
    if (name.length > MAX_SPACE_NAME_LENGTH) {
      setError(`Use at most ${MAX_SPACE_NAME_LENGTH} characters.`);
      return;
    }
    setError(null);
    rename.mutate(
      { spaceId: space.id, name },
      {
        onSuccess: () => setDraft(null),
        onError: (renameError) => setError(`Couldn’t rename: ${spaceErrorMessage(renameError)}`),
      },
    );
  };
  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Enter") {
      event.preventDefault();
      save();
    } else if (event.key === "Escape") {
      event.preventDefault();
      setDraft(null);
      setError(null);
    }
  };
  return (
    <span className="flex min-w-0 items-center gap-2">
      {draft === null ? (
        <Tooltip>
          <TooltipTrigger asChild>
            <button
              type="button"
              aria-label={`Rename ${space.name}`}
              onClick={() => {
                setError(null);
                setDraft(space.name);
              }}
              // The negative margin lines the name up with the text around it, not its outline.
              className="-mx-[5px] min-w-0 cursor-text truncate rounded-md border border-transparent px-1 text-left text-ui font-medium hover:border-border"
            >
              {space.name}
            </button>
          </TooltipTrigger>
          <TooltipContent side="bottom">Rename</TooltipContent>
        </Tooltip>
      ) : (
        <input
          aria-label="Space name"
          aria-invalid={error !== null || undefined}
          // The field replaces the name the viewer just clicked.
          autoFocus
          value={draft}
          maxLength={MAX_SPACE_NAME_LENGTH}
          disabled={rename.isPending}
          onFocus={(event) => event.currentTarget.select()}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={onKeyDown}
          onBlur={save}
          className="-mx-[5px] h-6 min-w-0 rounded-md border border-ring bg-background px-1 text-ui font-medium outline-none"
          style={{ width: `${Math.max(draft.length, 8) + 2}ch`, maxWidth: "100%" }}
        />
      )}
      {error !== null && (
        <span role="alert" className="shrink-0 truncate text-sm text-destructive">
          {error}
        </span>
      )}
    </span>
  );
}

// Phones get the shell's 44 px touch floor.
const TOOLBAR_ICON_BUTTON =
  "size-6 shrink-0 text-muted-foreground hover:text-foreground mobile-touch-target";

/** Pins the space for the viewer, so the sidebar lists it under Space. */
export function SpacePinButton({ space }: { space: Pick<Space, "id"> }) {
  const shelf = useSpaceShelf();
  const pin = usePinSpace();
  const pinned = shelf.data?.pinned.some((item) => item.id === space.id) ?? false;
  // The name stays fixed and aria-pressed carries the state, so it is announced once.
  const label = "Pin to sidebar";
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label={label}
          aria-pressed={pinned}
          disabled={shelf.data === undefined || pin.isPending}
          className={TOOLBAR_ICON_BUTTON}
          componentId="spaces.pin"
          onClick={() => pin.mutate({ spaceId: space.id, pinned: !pinned })}
        >
          {/* Filled while pinned, as a pressed toggle. */}
          <PinIcon className={cn("size-4", pinned && "fill-current text-foreground")} />
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom">
        {pin.isError ? `Couldn’t change the pin: ${spaceErrorMessage(pin.error)}` : label}
      </TooltipContent>
    </Tooltip>
  );
}

/** Shows or hides the comments beside the space, with the number of open ones. */
export function SpaceCommentsButton({
  comments,
  buttonRef,
}: {
  comments: SpaceComments;
  /** Lets the comments panel's close control hand focus back to this button. */
  buttonRef?: Ref<HTMLButtonElement>;
}) {
  const count = comments.draftCount;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          ref={buttonRef}
          type="button"
          variant="ghost"
          size="xs"
          aria-pressed={comments.open}
          aria-label={count > 0 ? `Comments (${count} open)` : "Comments"}
          className={cn(
            "h-6 min-w-6 shrink-0 px-1 text-muted-foreground hover:text-foreground mobile-touch-target",
            comments.open && "bg-muted text-foreground",
          )}
          componentId="spaces.comments"
          onClick={() => comments.setOpen(!comments.open)}
        >
          <MessageSquareIcon className="size-4" />
          {count > 0 && (
            <span className="rounded-full bg-muted px-1.5 text-[10px] tabular-nums">{count}</span>
          )}
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom">
        <span className="flex flex-col items-start">
          <span>Comments</span>
          {comments.canComment && (
            <span className="opacity-70">Select something in the space and choose Add comment</span>
          )}
        </span>
      </TooltipContent>
    </Tooltip>
  );
}

const CAPABILITY_LABELS: Record<string, string> = {
  "data.read": "Read its data",
  "data.write": "Change its data",
  "sessions.read": "Read your sessions",
  "tickets.read": "Read this project's tickets",
};

// The capabilities whose Allow the browser may remember.
const REMEMBERED_CONSENT_KINDS: Record<string, SpaceConsentKind> = {
  "sessions.read": "sessions",
  "tickets.read": "tickets",
};

/** Ask again: drops the browser's remembered Allow; the running page keeps its own. */
function AskAgainButton({ kind, space }: { kind: SpaceConsentKind; space: Space }) {
  // Allows are kept per account registration, which an older server does not send.
  const viewerId = space.viewer_principal_id;
  const [remembered, setRemembered] = useState(
    () => viewerId !== undefined && hasRememberedSpaceConsent(kind, viewerId, space.id),
  );
  const [forgetFailed, setForgetFailed] = useState(false);
  if (forgetFailed) {
    return (
      <span role="alert" className="ml-1 text-destructive">
        This browser wouldn’t forget it. Omnigent will ask again in this tab only.
      </span>
    );
  }
  if (!remembered || viewerId === undefined) return null;
  return (
    <Button
      variant="ghost"
      size="xs"
      className="ml-1"
      title="Ask again the next time this space reloads"
      componentId="spaces.details.consent_forget"
      onClick={() => {
        setForgetFailed(!forgetSpaceConsentEverywhere(kind, viewerId, space.id));
        setRemembered(false);
      }}
    >
      Ask again
    </Button>
  );
}

/** The space's link, with Copy. */
function SpaceLinkField({ spaceId }: { spaceId: string }) {
  const rebasePath = useRebasePath();
  const link = spaceLink(spaceId, rebasePath);
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return undefined;
    const timer = setTimeout(() => setCopied(false), 2000);
    return () => clearTimeout(timer);
  }, [copied]);
  return (
    <span className="flex min-w-0 items-center gap-1">
      <span className="min-w-0 truncate text-muted-foreground" title={link}>
        {link}
      </span>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label={copied ? "Link copied" : "Copy link"}
            className={TOOLBAR_ICON_BUTTON}
            componentId="spaces.details.copy_link"
            onClick={() =>
              void copyText(link).then(
                () => setCopied(true),
                () => toast.error("Couldn’t copy the link"),
              )
            }
          >
            {copied ? <CheckIcon className="size-3.5" /> : <CopyIcon className="size-3.5" />}
          </Button>
        </TooltipTrigger>
        <TooltipContent side="bottom">{copied ? "Copied" : "Copy link"}</TooltipContent>
      </Tooltip>
    </span>
  );
}

/** Hands focus back to the ⋯ button a menu dialog was opened from, whose menu item is gone. */
function focusTrigger(trigger: RefObject<HTMLElement | null>) {
  return (event: Event) => {
    if (!trigger.current?.isConnected) return;
    event.preventDefault();
    trigger.current.focus();
  };
}

function SpaceDetailsDialog({
  space,
  content,
  open,
  onOpenChange,
  onCloseAutoFocus,
}: {
  space: Space;
  content: SpaceContent | undefined;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCloseAutoFocus?: (event: Event) => void;
}) {
  // Lists carry no origin, so the single space is read once the details open, unless a cached
  // copy already has it (one cached from a rename's answer doesn't); until then, or if that
  // fails, the dialog simply has no "Made from" row.
  const fetched = useSpace(open && space.origin === undefined ? space.id : null, {
    withOrigin: true,
  });
  const origin = space.origin !== undefined ? space.origin : fetched.data?.origin;
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md" onCloseAutoFocus={onCloseAutoFocus}>
        <DialogHeader>
          <DialogTitle>Space details</DialogTitle>
          <DialogDescription className="break-words">{space.name}</DialogDescription>
        </DialogHeader>
        <dl className="m-0 grid grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-3 text-ui">
          <dt className="text-muted-foreground">Status</dt>
          <dd className="m-0 min-w-0">
            {space.published_revision ? "Published" : "Not published yet"}
          </dd>
          <dt className="text-muted-foreground">Owner</dt>
          <dd className="m-0 min-w-0 break-all">
            {space.owner_id === space.viewer_id ? "You" : space.owner_id}
          </dd>
          {origin && (
            <>
              <dt className="text-muted-foreground">Made from</dt>
              <dd className="m-0 min-w-0 break-words">
                {origin.template_name ?? "A template"}
                {origin.publisher_name ? `, published by ${origin.publisher_name}` : ""}
              </dd>
            </>
          )}
          <dt className="text-muted-foreground">Link</dt>
          <dd className="m-0 min-w-0">
            <SpaceLinkField spaceId={space.id} />
          </dd>
          {content !== undefined && (
            <>
              <dt className="text-muted-foreground">Can</dt>
              <dd className="m-0 min-w-0">
                {content.capabilities.length === 0 ? (
                  "Show its page only"
                ) : (
                  <ul
                    className="m-0 flex list-none flex-wrap gap-1.5 p-0"
                    aria-label="Capabilities"
                  >
                    {content.capabilities.map((capability) => {
                      const consentKind = REMEMBERED_CONSENT_KINDS[capability];
                      return (
                        <li
                          key={capability}
                          className="rounded-full border border-border bg-muted/50 px-2 py-0.5 text-sm text-muted-foreground"
                        >
                          {CAPABILITY_LABELS[capability] ?? capability}
                          {consentKind !== undefined && (
                            <AskAgainButton kind={consentKind} space={space} />
                          )}
                        </li>
                      );
                    })}
                  </ul>
                )}
              </dd>
            </>
          )}
        </dl>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            Done
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/**
 * Share and the ⋯ menu (Share where there's little room, Space details, Create automation,
 * Make a copy, Delete).
 */
export function SpaceActions({
  space,
  content,
  onDeleted,
  shareInMenu,
}: {
  space: Space;
  /** The published revision's content, for the capabilities in the details. */
  content?: SpaceContent;
  onDeleted: () => void;
  /** Offer Share in the menu instead of as a button, where the bar has little room. */
  shareInMenu: boolean;
}) {
  const info = useServerInfo();
  const [shareOpen, setShareOpen] = useState(false);
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [copying, setCopying] = useState(false);
  const [automating, setAutomating] = useState(false);
  const automationsEnabled = useAutomationsEnabled();
  // Those who can ask for the space's actions can schedule its work too, once the published
  // revision (and the automation it suggests) has loaded.
  const canAutomate = automationsEnabled && space.permissions.publish && content !== undefined;
  const menuTriggerRef = useRef<HTMLButtonElement>(null);
  // Templates can be shared through a deployment's own access rules without grants kept here.
  const canShare =
    space.permissions.manage && (spaceSharingAvailable(info) || spaceTemplatesAvailable(info));
  return (
    <>
      {canShare && !shareInMenu && (
        // share-button-glassy (index.css) paints the session header Share button's look.
        <Button
          type="button"
          aria-label="Share space"
          componentId="spaces.share"
          className="share-button-glassy mobile-touch-target h-6 shrink-0 gap-1 rounded-[6px] px-2 text-ui font-normal text-white"
          onClick={() => setShareOpen(true)}
        >
          <span className="flex size-4 shrink-0 items-center justify-center">
            <UserPlusIcon />
          </span>
          Share
        </Button>
      )}
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button
            ref={menuTriggerRef}
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label="More space actions"
            className={TOOLBAR_ICON_BUTTON}
          >
            <EllipsisVerticalIcon className="size-3.5" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="min-w-40">
          {canShare && shareInMenu && (
            <DropdownMenuItem onSelect={() => setShareOpen(true)}>
              <UserPlusIcon className="size-4" />
              Share
            </DropdownMenuItem>
          )}
          <DropdownMenuItem onSelect={() => setDetailsOpen(true)}>Space details</DropdownMenuItem>
          {canAutomate && (
            <DropdownMenuItem onSelect={() => setAutomating(true)}>
              Create automation
            </DropdownMenuItem>
          )}
          {space.published_revision !== null && spaceCopyAvailable(info) && (
            <DropdownMenuItem onSelect={() => setCopying(true)}>Make a copy</DropdownMenuItem>
          )}
          {space.permissions.manage && (
            <>
              <DropdownMenuSeparator />
              <DropdownMenuItem variant="destructive" onSelect={() => setDeleting(true)}>
                Delete space
              </DropdownMenuItem>
            </>
          )}
        </DropdownMenuContent>
      </DropdownMenu>
      {canShare && <PermissionsModal space={space} open={shareOpen} onOpenChange={setShareOpen} />}
      <SpaceDetailsDialog
        space={space}
        content={content}
        open={detailsOpen}
        onOpenChange={setDetailsOpen}
        onCloseAutoFocus={focusTrigger(menuTriggerRef)}
      />
      {automating && (
        <CreateSpaceAutomationDialog
          draft={spaceAutomationDraft(space, content?.automation)}
          onClose={() => setAutomating(false)}
        />
      )}
      {copying && (
        <CopySpaceDialog
          space={space}
          onClose={() => setCopying(false)}
          onCloseAutoFocus={focusTrigger(menuTriggerRef)}
        />
      )}
      {deleting && (
        <DeleteSpaceDialog
          space={space}
          onClose={() => setDeleting(false)}
          onDeleted={onDeleted}
          onCloseAutoFocus={focusTrigger(menuTriggerRef)}
        />
      )}
    </>
  );
}
