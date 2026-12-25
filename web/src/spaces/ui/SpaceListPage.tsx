/**
 * Space page (`/space`): the viewer's spaces and those shared with them, laid out like the
 * Automations page. New opens the New space dialog; a row opens its space full screen.
 */
import { useDocumentTitle } from "@/lib/documentTitle";
import { toast } from "sonner";
import { type FormEvent, useEffect, useId, useMemo, useRef, useState } from "react";
import {
  Loader2Icon,
  MoreHorizontalIcon,
  PanelsTopLeftIcon,
  PencilIcon,
  PinIcon,
  PinOffIcon,
  PlayIcon,
  PlusIcon,
  Trash2Icon,
} from "lucide-react";

import { type QueryClient, useQueryClient } from "@tanstack/react-query";

import { PageScroll } from "@/components/PageScroll";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { spaceSharingAvailable } from "@/lib/permissionsApi";
import { useNavigate } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { type SharedSpace, type Space, getSpace } from "@/spaces/api/spaceApi";
import { composeSpaceBuildPrompt } from "@/spaces/host/spaceBuild";
import { spaceBoardNewSessionUrl } from "@/spaces/host/spacePages";
import { markSpaceSessionPending } from "@/spaces/host/spaceSession";
import { DeleteSpaceDialog } from "./DeleteSpaceDialog";
import { SpaceErrorNotice } from "./SpaceErrorNotice";
import { SPACE_INTRO, SpaceStartDialog } from "./SpaceStart";
import { onSpaceOpenStart, supersedeSpaceOpens, useOpenSpaceInPlace } from "./useOpenSpaceInPlace";
import { MAX_SPACE_NAME_LENGTH } from "./SpaceTemplateGallery";
import { appPathFromUrl, spaceErrorMessage } from "./spaceNavigation";
import {
  invalidateSpaces,
  useLinkedSpacesSync,
  usePinSpace,
  useRenameSpace,
  useSharedSpaces,
  useSpaces,
  useSpaceShelf,
} from "./spaceQueries";

function sharedSubtitle(space: SharedSpace): string {
  const owner = space.owner_email ?? "someone";
  return space.shared_via === "group"
    ? `Shared by ${owner} with a group you’re in`
    : `Shared by ${owner}`;
}

/** The viewer's own space's second line, so every card has one. */
function ownSubtitle(space: Space, pinned: boolean): string {
  const state = space.draft
    ? "Draft · not built yet"
    : space.published_revision
      ? "Published"
      : "Not published yet";
  return pinned ? `${state} · Pinned to sidebar` : state;
}

// The Resume request in flight, if any: a newer Resume, or leaving the list, cancels it so its
// answer can't open a build the user has moved on from.
let pendingResume: AbortController | null = null;

function cancelPendingResume(): void {
  pendingResume?.abort();
  pendingResume = null;
}

/**
 * Opens a draft's build again in New session, with the description it was made for. The
 * server is asked first: a session may have taken the draft since the list was loaded.
 */
async function resumeDraft(
  listed: Space,
  navigate: ReturnType<typeof useNavigate>,
  queryClient: QueryClient,
): Promise<void> {
  cancelPendingResume();
  // The build it opens replaces any space still being opened from the menu.
  supersedeSpaceOpens();
  const request = new AbortController();
  pendingResume = request;
  let current: Space;
  try {
    current = await getSpace(listed.id, request.signal);
  } catch {
    if (request.signal.aborted) return;
    if (pendingResume === request) pendingResume = null;
    invalidateSpaces(queryClient);
    toast.error(`Couldn’t open “${listed.name}”.`);
    return;
  }
  if (request.signal.aborted) return;
  pendingResume = null;
  if (!current.draft) {
    invalidateSpaces(queryClient);
    toast(`“${current.name}” was started in a session, so there is no draft to resume.`);
    return;
  }
  markSpaceSessionPending(current.id);
  const prompt = composeSpaceBuildPrompt(current, current.draft.description);
  navigate(appPathFromUrl(spaceBoardNewSessionUrl(current.id, prompt)));
}

/** One space as a card like an automation's row; it opens the space full screen. A draft
 * resumes its build instead, and its ⋯ menu discards it rather than deleting it. */
function SpaceRow({
  space,
  subtitle,
  pinned,
  onDelete,
  onRename,
}: {
  space: Space;
  subtitle: string;
  /** Whether it is pinned to the sidebar; absent where the row offers no Pin. */
  pinned?: boolean;
  /** Absent for a viewer who can't delete it. */
  onDelete?: () => void;
  /** Absent for a viewer who can't rename it. */
  onRename?: () => void;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const pin = usePinSpace();
  const { open, openingId } = useOpenSpaceInPlace();
  const opening = openingId === space.id;
  const hasMenu = onDelete !== undefined || onRename !== undefined || pinned !== undefined;
  const draft = space.draft !== undefined && space.draft !== null;
  return (
    <div
      data-testid="space-row"
      data-space-id={space.id}
      className={cn(
        "group relative flex items-center gap-3 rounded-xl border border-border bg-card py-3 pl-4 transition-colors hover:bg-muted/40",
        // The card shows the keyboard focus of the button that covers it.
        "has-[[data-row-open]:focus-visible]:ring-3 has-[[data-row-open]:focus-visible]:ring-ring/50",
        hasMenu ? "pr-12" : "pr-4",
      )}
    >
      {/* The body's hit area stretches across the card, under the ⋯ trigger. */}
      <button
        type="button"
        data-row-open
        aria-label={draft ? `Resume building ${space.name}` : `Open ${space.name}`}
        aria-busy={opening || undefined}
        onClick={() => (draft ? void resumeDraft(space, navigate, queryClient) : open(space))}
        className="flex min-w-0 flex-1 cursor-pointer flex-col gap-0.5 text-left outline-none after:absolute after:inset-0 after:content-['']"
      >
        <span className="flex min-w-0 items-center gap-2">
          <span className="truncate text-[15px] font-semibold">{space.name}</span>
          {space.share_mode === "template" && <Badge variant="secondary">Template</Badge>}
          {opening && (
            <Loader2Icon
              aria-hidden
              data-testid="space-row-opening"
              className="size-3.5 shrink-0 animate-spin text-muted-foreground"
            />
          )}
        </span>
        <span className="truncate text-ui text-muted-foreground">{subtitle}</span>
      </button>
      {hasMenu && (
        // Hidden until the row is hovered or focused on desktop, as on automation rows.
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label={`Actions for ${space.name}`}
              className={cn(
                "-translate-y-1/2 absolute top-1/2 right-3 z-10 transition-opacity",
                "md:opacity-0 md:group-hover:opacity-100 md:group-has-[:focus-visible]:opacity-100",
                "md:aria-expanded:opacity-100",
              )}
            >
              <MoreHorizontalIcon className="size-4" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="min-w-40">
            {draft && (
              <DropdownMenuItem onSelect={() => void resumeDraft(space, navigate, queryClient)}>
                <PlayIcon className="size-4" />
                Resume build
              </DropdownMenuItem>
            )}
            {onRename && (
              <DropdownMenuItem onSelect={onRename}>
                <PencilIcon className="size-4" />
                Rename
              </DropdownMenuItem>
            )}
            {pinned !== undefined && (
              <DropdownMenuItem
                onSelect={() =>
                  pin.mutate(
                    { spaceId: space.id, pinned: !pinned },
                    {
                      onError: () =>
                        toast.error(pinned ? "Couldn’t unpin the space" : "Couldn’t pin the space"),
                    },
                  )
                }
              >
                {pinned ? <PinOffIcon className="size-4" /> : <PinIcon className="size-4" />}
                {pinned ? "Unpin from sidebar" : "Pin to sidebar"}
              </DropdownMenuItem>
            )}
            {onDelete && (
              <DropdownMenuItem variant="destructive" onSelect={onDelete}>
                <Trash2Icon className="size-4" />
                {draft ? "Discard draft" : "Delete space"}
              </DropdownMenuItem>
            )}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </div>
  );
}

/** Renames a space from its row, as its name does in place inside the space. */
function RenameSpaceDialog({
  space,
  onClose,
  onCloseAutoFocus,
}: {
  space: Pick<Space, "id" | "name">;
  onClose: () => void;
  onCloseAutoFocus: (event: Event) => void;
}) {
  const rename = useRenameSpace();
  const [name, setName] = useState(space.name);
  const fieldId = useId();
  const trimmed = name.trim();
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!trimmed || rename.isPending) return;
    if (trimmed === space.name) {
      onClose();
      return;
    }
    rename.mutate({ spaceId: space.id, name: trimmed }, { onSuccess: onClose });
  };
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !rename.isPending) onClose();
      }}
    >
      <DialogContent className="sm:max-w-md" onCloseAutoFocus={onCloseAutoFocus}>
        <form onSubmit={submit} className="flex flex-col gap-4">
          <DialogHeader>
            <DialogTitle>Rename space</DialogTitle>
          </DialogHeader>
          <div className="flex flex-col gap-1.5">
            <label htmlFor={fieldId} className="text-sm font-medium text-muted-foreground">
              Name
            </label>
            <Input
              id={fieldId}
              value={name}
              autoFocus
              maxLength={MAX_SPACE_NAME_LENGTH}
              onFocus={(event) => event.currentTarget.select()}
              onChange={(event) => setName(event.target.value)}
            />
          </div>
          {rename.isError && (
            <SpaceErrorNotice
              title="Couldn’t rename the space"
              error={spaceErrorMessage(rename.error)}
            />
          )}
          <DialogFooter className="border-t-0 bg-transparent">
            <Button type="button" variant="outline" disabled={rename.isPending} onClick={onClose}>
              Cancel
            </Button>
            <Button
              type="submit"
              loading={rename.isPending}
              disabled={!trimmed}
              componentId="spaces.rename"
            >
              Rename
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function Loading({ label }: { label: string }) {
  return (
    <div className="flex items-center gap-2 py-12 text-ui text-muted-foreground">
      <Loader2Icon className="size-4 animate-spin" />
      {label}
    </div>
  );
}

/** Loaded apart from the viewer's own spaces, so a slow lookup doesn't hold those up. */
function SharedSpaces({ shared }: { shared: ReturnType<typeof useSharedSpaces> }) {
  const info = useServerInfo();
  // A server that can't list shares shows the spaces the viewer has opened.
  const listsShared = info === "loading" || info.space_shared_listing !== false;
  let content;
  if (shared.isPending) {
    content = <Loading label="Looking for spaces shared with you…" />;
  } else if (shared.isError) {
    content = (
      <SpaceErrorNotice
        title="Couldn’t load the spaces shared with you"
        error={shared.error}
        onRetry={() => void shared.refetch()}
      />
    );
  } else if (shared.data.length === 0) {
    content = (
      <p className="text-ui text-muted-foreground">
        {listsShared
          ? "Nothing yet. Spaces people share with you or your groups show up here."
          : "Nothing yet. Spaces shared with you show up here after you open their link."}
      </p>
    );
  } else {
    content = (
      <div className="flex flex-col gap-2" data-testid="shared-spaces-list">
        {shared.data.map((space) => (
          <SpaceRow key={space.id} space={space} subtitle={sharedSubtitle(space)} />
        ))}
      </div>
    );
  }
  return (
    <section className="mt-8" aria-labelledby="shared-spaces-heading">
      <h2 id="shared-spaces-heading" className="mb-2 text-sm font-medium text-muted-foreground">
        Shared with you
      </h2>
      {content}
    </section>
  );
}

function EmptyState({ onCreate }: { onCreate: () => void }) {
  return (
    <div className="flex flex-col items-center gap-2 py-16 text-center" data-testid="spaces-empty">
      <PanelsTopLeftIcon className="size-8 text-muted-foreground/50" />
      <p className="text-ui font-medium">No spaces yet</p>
      <p className="max-w-sm text-sm text-muted-foreground">
        {SPACE_INTRO} Describe one and a session builds it, or start from a template.
      </p>
      <Button className="mt-2" componentId="spaces.empty.create" onClick={onCreate}>
        Create space
      </Button>
    </div>
  );
}

export function SpaceListPage() {
  useDocumentTitle("Spaces");
  const spaces = useSpaces();
  // A row's space opens beside a session, which must list it before the page moves there.
  useLinkedSpacesSync();
  // Leaving the list, or opening a space from it or the sidebar, cancels a Resume still waiting
  // on the server.
  useEffect(() => cancelPendingResume, []);
  useEffect(() => onSpaceOpenStart(cancelPendingResume), []);
  const info = useServerInfo();
  // Shared with you needs something that can share with the viewer, not the grants this
  // server keeps: a deployment's own access rules can share without them.
  const sharingAvailable =
    spaceSharingAvailable(info) || (info !== "loading" && info.space_shared_list === true);
  const shared = useSharedSpaces(sharingAvailable);
  const shelf = useSpaceShelf();
  const [creating, setCreating] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<Space | null>(null);
  const [renameTarget, setRenameTarget] = useState<Space | null>(null);
  const newButtonRef = useRef<HTMLButtonElement>(null);
  // The server lists them oldest first; the newest, usually the one just made, goes on top.
  const newestFirst = useMemo(() => spaces.data?.slice().reverse(), [spaces.data]);
  const pinnedIds = useMemo(
    () => new Set(shelf.data?.pinned.map((pin) => pin.id) ?? []),
    [shelf.data],
  );
  // A row's dialog hands focus back to the row's ⋯ button; after a delete, to the row that took
  // its place (below it, else above it), else to New.
  const rowOrder = useRef<string[]>([]);
  rowOrder.current = [...(newestFirst ?? []), ...(shared.data ?? [])].map((space) => space.id);
  const focusRow = (event: Event, spaceId: string) => {
    event.preventDefault();
    const row = (id: string) =>
      document.querySelector<HTMLElement>(
        `[data-testid=space-row][data-space-id="${CSS.escape(id)}"]`,
      );
    const own = row(spaceId);
    if (own) {
      own.querySelector<HTMLElement>("[aria-haspopup=menu]")?.focus();
      return;
    }
    const order = rowOrder.current;
    const index = order.indexOf(spaceId);
    const next = [...order.slice(index + 1), ...order.slice(0, index).reverse()]
      .map(row)
      .find((element) => element !== null);
    (next?.querySelector<HTMLElement>("[data-row-open]") ?? newButtonRef.current)?.focus();
  };

  return (
    <PageScroll
      maxWidthClassName="max-w-4xl"
      className="[scrollbar-gutter:stable]"
      contentClassName="px-4 md:px-8"
    >
      <div className="mb-6 flex items-start justify-between gap-4">
        <h1 className="text-2xl font-medium">Spaces</h1>
        <Button
          ref={newButtonRef}
          data-testid="new-space-button"
          className="shrink-0"
          componentId="spaces.new"
          onClick={() => setCreating(true)}
        >
          <PlusIcon />
          New
        </Button>
      </div>

      <section aria-label="Your spaces">
        {spaces.isError ? (
          <SpaceErrorNotice
            title="Couldn’t load your spaces"
            error={spaces.error}
            onRetry={() => void spaces.refetch()}
          />
        ) : newestFirst === undefined ? (
          <Loading label="Loading spaces…" />
        ) : newestFirst.length === 0 ? (
          <EmptyState onCreate={() => setCreating(true)} />
        ) : (
          <div className="flex flex-col gap-2" data-testid="spaces-list">
            {newestFirst.map((space) => (
              <SpaceRow
                key={space.id}
                space={space}
                subtitle={ownSubtitle(space, pinnedIds.has(space.id))}
                pinned={shelf.data ? pinnedIds.has(space.id) : undefined}
                onRename={space.permissions.publish ? () => setRenameTarget(space) : undefined}
                onDelete={space.permissions.manage ? () => setDeleteTarget(space) : undefined}
              />
            ))}
          </div>
        )}
      </section>
      {/* Nothing can be shared with one user, as Automations leaves out its Shared tab. */}
      {sharingAvailable && <SharedSpaces shared={shared} />}

      {deleteTarget && (
        <DeleteSpaceDialog
          space={deleteTarget}
          draft={deleteTarget.draft != null}
          onClose={() => setDeleteTarget(null)}
          onCloseAutoFocus={(event) => focusRow(event, deleteTarget.id)}
        />
      )}
      {renameTarget && (
        <RenameSpaceDialog
          space={renameTarget}
          onClose={() => setRenameTarget(null)}
          onCloseAutoFocus={(event) => focusRow(event, renameTarget.id)}
        />
      )}
      <SpaceStartDialog open={creating} onOpenChange={setCreating} returnFocusRef={newButtonRef} />
    </PageScroll>
  );
}
