// Who a Factory project is shared with, and at which level. Only a Manager, the owner
// included, may see or change it; the server enforces every level and sharing mode.

import { refreshApprovalDecisions } from "./useTicketActivityPush";
import { type FormEvent, useId, useMemo, useRef, useState, useSyncExternalStore } from "react";
import {
  replaceEqualDeep,
  useInfiniteQuery,
  useIsMutating,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { InfoIcon, LinkIcon, Trash2Icon } from "lucide-react";
import { UserSuggestionCombobox } from "@/components/PermissionsModal";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { useUserSearch } from "@/hooks/useUserSearch";
import {
  type BoardLinkLevel,
  FACTORY_SHARE_LEVELS,
  type FactoryShareLevel,
  factoryKeys,
  factorySharesKey,
  listFactoryShares,
  revokeFactoryShare,
  setFactoryBoardLink,
  shareFactoryProject,
  writeErrorMessage,
} from "@/lib/factoryApi";
import { getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import type { UserSuggestion } from "@/lib/host";
import { ApiError } from "@/lib/sessionsApi";
import { useRebasePath } from "@/lib/routing";
import { getShareableAppLink } from "@/lib/shareLink";
import { copyLinkWithToast } from "@/shell/copyLinkWithToast";
import { PROJECT_ID_PARAM, projectHomePath } from "./projectHomeNavigation";
import { FACTORY_SHARED_PROJECT_KEY } from "./useFactoryProject";
import { FactoryAccessRow } from "./FactoryAccessRow";

export const FACTORY_SHARE_LEVEL_LABELS: Record<FactoryShareLevel, string> = {
  viewer: "Viewer",
  editor: "Editor",
  manager: "Manager",
};

/** A share to set; a `null` level removes it. */
interface ShareChange {
  userId: string;
  level: FactoryShareLevel | null;
  /** Typed into the add form, which clears once it's saved. */
  fromForm: boolean;
  /** A listed person's current level. */
  current?: FactoryShareLevel;
  /** Set when the change asks first: whether the caller's id was unknown then. */
  unknownCaller?: boolean;
}

/** A route this server lacks answers without an error code; Factory refusals carry one. */
export function sharingUnsupported(cause: unknown): boolean {
  return cause instanceof ApiError && [404, 405].includes(cause.status) && cause.code === null;
}

export function FactoryShareDialog({
  projectId,
  projectName,
  owner,
  onClose,
}: {
  projectId: string;
  projectName: string;
  /** Whether the caller owns the project, from their own project listing. */
  owner: boolean;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const rebasePath = useRebasePath();
  const userFieldId = useId();
  const viewerId = useSyncExternalStore(subscribeIdentity, getCurrentUserId, () => null);
  // The caller's own level decides the whole board, so re-read it after losing access.
  const refreshAccess = () => {
    void queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
    void queryClient.invalidateQueries({ queryKey: FACTORY_SHARED_PROJECT_KEY });
  };
  const recheckAccess = (cause: unknown) => {
    if (
      cause instanceof ApiError &&
      [403, 404].includes(cause.status) &&
      !sharingUnsupported(cause)
    )
      refreshAccess();
  };
  const shares = useInfiniteQuery({
    queryKey: factorySharesKey(projectId),
    queryFn: async ({ pageParam }) => {
      try {
        return await listFactoryShares(projectId, pageParam);
      } catch (cause) {
        recheckAccess(cause);
        throw cause;
      }
    },
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    retry: false,
  });
  const listed = shares.data?.pages.flatMap((page) => page.data) ?? [];
  const [newUserId, setNewUserId] = useState("");
  const userSearch = useUserSearch(newUserId);
  const previousSuggestions = useRef<UserSuggestion[]>([]);
  const suggestions = useMemo(() => {
    const query = newUserId.trim().toLowerCase();
    const visibleIds =
      shares.data?.pages.flatMap((page) => page.data.map((share) => share.user_id)) ?? [];
    const people = new Map<string, { userId: string; displayName?: string }>(
      visibleIds
        .filter((userId) => userId.toLowerCase().includes(query))
        .map((userId) => [userId, { userId }]),
    );
    for (const person of userSearch.suggestions) people.set(person.userId, person);
    previousSuggestions.current = replaceEqualDeep(previousSuggestions.current, [
      ...people.values(),
    ]);
    return previousSuggestions.current;
  }, [shares.data, newUserId, userSearch.suggestions]);
  const [newLevel, setNewLevel] = useState<FactoryShareLevel>("viewer");
  const grantableLevels = shares.data?.pages[0]?.grantable_levels ?? FACTORY_SHARE_LEVELS;
  const selectedNewLevel = grantableLevels.includes(newLevel) ? newLevel : grantableLevels[0];
  const sharingUnavailable = grantableLevels.length === 0;
  const boardLink = shares.data?.pages[0]?.board_link;
  const [error, setError] = useState<string | null>(null);
  // A change that may end the caller's own Manager access waits for them to confirm it.
  const [selfChange, setSelfChange] = useState<ShareChange | null>(null);
  // Listed and returned ids are canonical, so they name the caller exactly.
  const isSelf = (userId: string) => !owner && viewerId !== null && userId === viewerId;
  // Some sign-ins keep case, so a typed id that differs only in case may be the caller;
  // while the caller's id is unknown, any change may be theirs.
  const mayBeCaller = ({ userId, fromForm, current }: ShareChange) => {
    if (owner) return false;
    // The unknown caller manages this project, so a listed Viewer or Editor isn't them.
    if (viewerId === null) return current === undefined || current === "manager";
    return fromForm ? userId.toLowerCase() === viewerId.toLowerCase() : userId === viewerId;
  };
  const refreshShares = () => {
    void queryClient.invalidateQueries({ queryKey: factorySharesKey(projectId) });
    refreshApprovalDecisions(queryClient, projectId);
  };
  // Writes share one project-wide key, so a write that outlives a closed dialog still
  // holds back the next one, and its refreshes still run.
  const writeKey = [...factorySharesKey(projectId), "write"];
  const writeFilter = { mutationKey: writeKey, exact: true };
  const busy = useIsMutating(writeFilter) > 0;
  const changeLink = useMutation({
    mutationKey: writeKey,
    mutationFn: (level: BoardLinkLevel | null) => setFactoryBoardLink(projectId, level),
    onError: recheckAccess,
    onSettled: () => queryClient.invalidateQueries({ queryKey: factorySharesKey(projectId) }),
  });
  const grant = useMutation({
    mutationKey: writeKey,
    mutationFn: (change: { userId: string; level: FactoryShareLevel; mayBeCaller: boolean }) =>
      shareFactoryProject(projectId, change.userId, change.level),
    onSuccess: (granted, change) => {
      if (change.mayBeCaller && granted.level !== "manager") refreshAccess();
    },
    onError: recheckAccess,
    onSettled: refreshShares,
  });
  const revoke = useMutation({
    mutationKey: writeKey,
    mutationFn: (change: { userId: string; mayBeCaller: boolean }) =>
      revokeFactoryShare(projectId, change.userId),
    onSuccess: (_result, change) => {
      if (change.mayBeCaller) refreshAccess();
    },
    onError: recheckAccess,
    onSettled: refreshShares,
  });

  const failed = (cause: unknown) => {
    setSelfChange(null);
    setError(writeErrorMessage(cause));
  };
  // Leaving closes the dialog; when the caller's id is unknown, re-reading their level does.
  const done = (userId: string) => {
    setSelfChange(null);
    if (isSelf(userId)) onClose();
  };

  function apply(change: ShareChange, confirmed = false) {
    const { userId, level, fromForm } = change;
    if (queryClient.isMutating(writeFilter) > 0) return;
    if (level !== null && !grantableLevels.includes(level)) {
      setError("Sharing permissions changed. Choose an available level.");
      return;
    }
    setError(null);
    const caller = level !== "manager" && mayBeCaller(change);
    if (caller && !confirmed) {
      setSelfChange({ ...change, unknownCaller: viewerId === null });
      return;
    }
    if (level === null) {
      revoke.mutate(
        { userId, mayBeCaller: caller },
        { onSuccess: () => done(userId), onError: failed },
      );
      return;
    }
    grant.mutate(
      { userId, level, mayBeCaller: caller },
      {
        onSuccess: (granted) => {
          if (fromForm) setNewUserId((current) => (current.trim() === userId ? "" : current));
          if (granted.level === "manager") setSelfChange(null);
          else done(granted.user_id);
        },
        onError: failed,
      },
    );
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const userId = newUserId.trim();
    if (userId && selectedNewLevel) apply({ userId, level: selectedNewLevel, fromForm: true });
  }

  const header = (
    <DialogHeader className="shrink-0">
      <DialogTitle>Share {projectName}</DialogTitle>
      <DialogDescription>
        Viewers can read the board. Editors can also file, edit, comment on and move tickets.
        Managers can also manage the team and who has access. Some settings stay with the owner.
      </DialogDescription>
    </DialogHeader>
  );
  if (shares.data === undefined && sharingUnsupported(shares.error)) {
    return (
      <Dialog open onOpenChange={(next) => !next && !busy && onClose()}>
        <DialogContent
          className="sm:max-w-lg"
          data-testid="factory-share-dialog"
          showCloseButton={!busy}
        >
          {header}
          <p role="status" className="text-sm text-muted-foreground">
            This server can’t share Factory projects yet. Update Omnigent to manage who has access
            here.
          </p>
        </DialogContent>
      </Dialog>
    );
  }

  return (
    <Dialog open onOpenChange={(next) => !next && !busy && onClose()}>
      <DialogContent
        className="flex max-h-[min(85dvh,40rem)] flex-col sm:max-w-lg"
        data-testid="factory-share-dialog"
        onEscapeKeyDown={(event) => {
          // Radix listens before React's popup handler can dismiss only suggestions.
          if (
            event.target instanceof Element &&
            event.target.closest('[data-factory-suggestions-open="true"]')
          ) {
            event.preventDefault();
          }
        }}
        showCloseButton={!busy}
      >
        {header}
        <form onSubmit={submit} className="flex shrink-0 flex-wrap items-end gap-2">
          <div className="min-w-0 flex-1 basis-full sm:basis-0">
            <label htmlFor={userFieldId} className="text-sm font-medium text-muted-foreground">
              User ID
            </label>
            <UserSuggestionCombobox
              requireSuggestionSelection
              id={userFieldId}
              suggestions={suggestions}
              isLoading={userSearch.isLoading}
              isSearchSettled={userSearch.isSettled}
              searchError={userSearch.hasError ? { retry: userSearch.retrySearch } : undefined}
              value={newUserId}
              onChange={setNewUserId}
              disabled={busy || sharingUnavailable}
            />
          </div>
          <Select
            value={selectedNewLevel ?? ""}
            onValueChange={(next) => setNewLevel(next as FactoryShareLevel)}
            disabled={busy || sharingUnavailable}
          >
            <SelectTrigger size="sm" className="w-28" aria-label="Level for the new share">
              <SelectValue />
            </SelectTrigger>
            <LevelOptions levels={grantableLevels} />
          </Select>
          <Button
            type="submit"
            size="sm"
            loading={grant.isPending}
            disabled={busy || sharingUnavailable || newUserId.trim() === ""}
          >
            Share
          </Button>
        </form>
        {sharingUnavailable ? (
          <p className="text-sm text-muted-foreground" role="status">
            Sharing is turned off on this server.
          </p>
        ) : grantableLevels.length === 1 && grantableLevels[0] === "viewer" ? (
          <p className="text-sm text-muted-foreground">
            Only read-only sharing is available for this project.
          </p>
        ) : null}
        {/* Shown above the scrolling list, so they stay in view whichever row asked. */}
        {selfChange && (
          <SelfChangeAlert
            change={selfChange}
            busy={busy}
            onConfirm={() => apply(selfChange, true)}
            onCancel={() => setSelfChange(null)}
          />
        )}
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        {/* Only the list scrolls, so the user field's suggestions aren't clipped. */}
        <div className="-mx-1 flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-1">
          {boardLink && (boardLink.level || boardLink.grantable_levels.length > 0) && (
            <div className="space-y-1.5 border-b pb-3">
              <p className="text-sm font-medium">Anyone in your workspace with the link</p>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <Select
                  value={boardLink.level ?? "off"}
                  disabled={busy || shares.isError}
                  onValueChange={(level) => {
                    if (queryClient.isMutating(writeFilter) > 0) return;
                    setError(null);
                    changeLink.mutate(level === "off" ? null : (level as BoardLinkLevel), {
                      onError: failed,
                    });
                  }}
                >
                  <SelectTrigger size="sm" className="w-28" aria-label="Board link access">
                    <SelectValue />
                  </SelectTrigger>
                  <LevelOptions
                    levels={boardLink.grantable_levels}
                    current={boardLink.level ?? undefined}
                    allowOff
                  />
                </Select>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={
                    busy || shares.isError || !boardLink.level || !boardLink.grantable_levels.length
                  }
                  onClick={() =>
                    copyLinkWithToast(
                      getShareableAppLink(
                        projectHomePath(projectName),
                        rebasePath,
                        new URLSearchParams({ [PROJECT_ID_PARAM]: projectId }),
                      ),
                    )
                  }
                >
                  <LinkIcon /> Copy link
                </Button>
              </div>
              <p className="text-sm text-muted-foreground">
                {boardLink.grantable_levels.length === 0
                  ? "Link access is paused on this server. You can still turn it off."
                  : boardLink.level === "editor" && !boardLink.grantable_levels.includes("editor")
                    ? "This server currently limits the link to viewing."
                    : "The link covers tickets and comments only. Anyone listed below keeps their individual role."}
              </p>
            </div>
          )}
          <ul aria-label="People with access" className="flex flex-col gap-2">
            {listed.map((share) => (
              <li key={share.user_id}>
                <FactoryAccessRow
                  id={share.user_id}
                  name={isSelf(share.user_id) ? `${share.user_id} (you)` : undefined}
                  description={
                    share.factory_enabled === false ? (
                      <>
                        Factory is off for their account: they can use this project, but not create
                        their own.
                      </>
                    ) : undefined
                  }
                  trailing={
                    <>
                      {grantableLevels.length > 0 ? (
                        <Select
                          value={share.level}
                          onValueChange={(next) =>
                            apply({
                              userId: share.user_id,
                              level: next as FactoryShareLevel,
                              fromForm: false,
                              current: share.level,
                            })
                          }
                          disabled={busy}
                        >
                          <SelectTrigger
                            size="sm"
                            className="w-28 shrink-0"
                            aria-label={`Level for ${share.user_id}`}
                          >
                            <SelectValue />
                          </SelectTrigger>
                          <LevelOptions levels={grantableLevels} current={share.level} />
                        </Select>
                      ) : (
                        <span
                          className="w-28 shrink-0 text-muted-foreground"
                          aria-label={`Level for ${share.user_id}`}
                        >
                          {FACTORY_SHARE_LEVEL_LABELS[share.level]}
                        </span>
                      )}
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-sm"
                        aria-label={`Stop sharing with ${share.user_id}`}
                        disabled={busy}
                        onClick={() =>
                          apply({
                            userId: share.user_id,
                            level: null,
                            fromForm: false,
                            current: share.level,
                          })
                        }
                      >
                        <Trash2Icon />
                      </Button>
                    </>
                  }
                />
              </li>
            ))}
            {shares.isSuccess && listed.length === 0 && (
              <li className="text-sm text-muted-foreground">
                {boardLink?.level ? "No individual shares." : "Not shared with anyone yet."}
              </li>
            )}
          </ul>
          {shares.isPending && (
            <Spinner className="size-4 text-muted-foreground" aria-label="Loading who has access" />
          )}
          {shares.isError && (
            <div role="alert" className="flex items-center gap-2 text-sm text-muted-foreground">
              {listErrorMessage(shares)}
              <Button
                variant="outline"
                size="xs"
                onClick={() =>
                  void (shares.isFetchNextPageError ? shares.fetchNextPage() : shares.refetch())
                }
              >
                Try again
              </Button>
            </div>
          )}
          {shares.hasNextPage && !shares.isFetchNextPageError && (
            <Button
              variant="ghost"
              size="xs"
              className="self-start text-muted-foreground"
              disabled={shares.isFetchingNextPage}
              onClick={() => void shares.fetchNextPage()}
            >
              {shares.isFetchingNextPage ? "Loading…" : "Show more"}
            </Button>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}

function listErrorMessage(shares: {
  data: unknown;
  error: unknown;
  isFetchNextPageError: boolean;
}): string {
  const reason = writeErrorMessage(shares.error);
  if (shares.data === undefined) return `Couldn’t load who has access. ${reason}`;
  if (shares.isFetchNextPageError) return `Couldn’t load more people. ${reason}`;
  return `Couldn’t refresh who has access. ${reason}`;
}

/** Asks before a change that may end the caller's own Manager access. */
function SelfChangeAlert({
  change,
  busy,
  onConfirm,
  onCancel,
}: {
  change: ShareChange;
  busy: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const removing = change.level === null;
  let title = removing ? "Remove your own access?" : "Give up Manager?";
  let detail = removing
    ? "You won’t be able to open this project again unless someone shares it with you."
    : "You won’t be able to manage its team or who has access unless someone makes you a Manager again.";
  let confirm = removing ? "Remove my access" : "Give up Manager";
  if (change.unknownCaller) {
    title = "Is this your own access?";
    detail =
      "Omnigent couldn’t confirm who you’re signed in as. If this is your own access, you’ll stop managing this project’s team and who has access.";
    confirm = removing ? "Remove access" : "Change access";
  }
  return (
    <Alert role="alertdialog" aria-label="Change your own access" className="bg-muted/50">
      <InfoIcon />
      <AlertTitle>{title}</AlertTitle>
      <AlertDescription>
        <p>{detail}</p>
        <div className="mt-2 flex gap-2">
          <Button size="sm" variant="destructive" loading={busy} onClick={onConfirm}>
            {confirm}
          </Button>
          <Button size="sm" variant="outline" onClick={onCancel}>
            Cancel
          </Button>
        </div>
      </AlertDescription>
    </Alert>
  );
}

/** The grantable levels, plus a stored level above them shown disabled, so it can be lowered. */
function LevelOptions({
  levels,
  current,
  allowOff,
}: {
  levels: readonly FactoryShareLevel[];
  current?: FactoryShareLevel;
  allowOff?: boolean;
}) {
  const shown = current !== undefined && !levels.includes(current) ? [...levels, current] : levels;
  return (
    <SelectContent>
      {allowOff && <SelectItem value="off">Off</SelectItem>}
      {shown.map((level) => (
        <SelectItem key={level} value={level} disabled={!levels.includes(level)}>
          {FACTORY_SHARE_LEVEL_LABELS[level]}
        </SelectItem>
      ))}
    </SelectContent>
  );
}
