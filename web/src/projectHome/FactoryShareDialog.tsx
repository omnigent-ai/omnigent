// Who a Factory project is shared with, and at which level. Only a Manager, the owner
// included, may see or change it; the server enforces every level and sharing mode.

import { type FormEvent, useId, useState, useSyncExternalStore } from "react";
import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { InfoIcon, ShareIcon, Trash2Icon } from "lucide-react";
import { AddUserField } from "@/components/PermissionsModal";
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
import {
  FACTORY_SHARE_LEVELS,
  type FactoryShareLevel,
  canManageShares,
  factoryKeys,
  factorySharesKey,
  listFactoryShares,
  revokeFactoryShare,
  shareFactoryProject,
  writeErrorMessage,
} from "@/lib/factoryApi";
import { getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import { ApiError } from "@/lib/sessionsApi";

const LEVEL_LABELS: Record<FactoryShareLevel, string> = {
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
}

/** Opens the project's sharing; shown only to a Manager, as the share routes refuse others. */
export function FactoryShareButton({
  projectId,
  projectName,
  owner,
  level,
}: {
  projectId: string;
  projectName: string;
  owner: boolean;
  level: number;
}) {
  const [open, setOpen] = useState(false);
  const allowed = canManageShares(level);
  // Losing Manager closes the dialog for good rather than until the access comes back.
  if (open && !allowed) setOpen(false);
  if (!allowed) return null;
  return (
    <>
      <Button size="sm" variant="outline" onClick={() => setOpen(true)}>
        <ShareIcon /> Share
      </Button>
      {open && (
        <FactoryShareDialog
          projectId={projectId}
          projectName={projectName}
          owner={owner}
          onClose={() => setOpen(false)}
        />
      )}
    </>
  );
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
  const userFieldId = useId();
  const viewerId = useSyncExternalStore(subscribeIdentity, getCurrentUserId, () => null);
  const shares = useInfiniteQuery({
    queryKey: factorySharesKey(projectId),
    queryFn: ({ pageParam }) => listFactoryShares(projectId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    retry: false,
  });
  const listed = shares.data?.pages.flatMap((page) => page.data) ?? [];
  const [newUserId, setNewUserId] = useState("");
  const [newLevel, setNewLevel] = useState<FactoryShareLevel>("viewer");
  const [error, setError] = useState<string | null>(null);
  // A change that would end the caller's own Manager access waits for them to confirm it.
  const [selfChange, setSelfChange] = useState<ShareChange | null>(null);
  // Listed and returned ids are canonical, so they name the caller exactly. Some sign-ins
  // keep case, so a typed id that differs only in case just asks first.
  const isSelf = (userId: string) => !owner && viewerId !== null && userId === viewerId;
  const maybeSelf = (typed: string) =>
    !owner && viewerId !== null && typed.toLowerCase() === viewerId.toLowerCase();
  const refreshShares = () =>
    void queryClient.invalidateQueries({ queryKey: factorySharesKey(projectId) });
  // The caller's own level decides the whole board, so re-read it after losing access.
  const refreshAccess = () => {
    void queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
    void queryClient.invalidateQueries({ queryKey: ["factory-shared-project"] });
  };
  const recheckAccess = (cause: unknown) => {
    if (cause instanceof ApiError && [403, 404].includes(cause.status)) refreshAccess();
  };
  // Access refreshes run from the mutations, so they still run if the dialog closes first.
  const grant = useMutation({
    mutationFn: (change: { userId: string; level: FactoryShareLevel }) =>
      shareFactoryProject(projectId, change.userId, change.level),
    onSuccess: (granted) => {
      if (isSelf(granted.user_id) && granted.level !== "manager") refreshAccess();
    },
    onError: recheckAccess,
    onSettled: refreshShares,
  });
  const revoke = useMutation({
    mutationFn: (userId: string) => revokeFactoryShare(projectId, userId),
    onSuccess: (_result, userId) => {
      if (isSelf(userId)) refreshAccess();
    },
    onError: recheckAccess,
    onSettled: refreshShares,
  });
  // One write at a time, so two changes to the same person can't land out of order.
  const busy = grant.isPending || revoke.isPending;

  const failed = (cause: unknown) => {
    setSelfChange(null);
    setError(writeErrorMessage(cause));
  };
  const leave = () => {
    setSelfChange(null);
    onClose();
  };

  function apply(change: ShareChange, confirmed = false) {
    const { userId, level, fromForm } = change;
    if (busy) return;
    setError(null);
    if (!confirmed && level !== "manager" && (fromForm ? maybeSelf(userId) : isSelf(userId))) {
      setSelfChange(change);
      return;
    }
    if (level === null) {
      revoke.mutate(userId, {
        onSuccess: () => {
          if (isSelf(userId)) leave();
          else setSelfChange(null);
        },
        onError: failed,
      });
      return;
    }
    grant.mutate(
      { userId, level },
      {
        onSuccess: (granted) => {
          if (fromForm) setNewUserId((current) => (current.trim() === userId ? "" : current));
          if (isSelf(granted.user_id) && granted.level !== "manager") leave();
          else setSelfChange(null);
        },
        onError: failed,
      },
    );
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const userId = newUserId.trim();
    if (userId) apply({ userId, level: newLevel, fromForm: true });
  }

  return (
    <Dialog open onOpenChange={(next) => !next && onClose()}>
      <DialogContent
        className="flex max-h-[85dvh] flex-col sm:max-w-lg"
        data-testid="factory-share-dialog"
      >
        <DialogHeader>
          <DialogTitle>Share {projectName}</DialogTitle>
          <DialogDescription>
            Viewers can read the board. Editors can also file, edit, comment on and move tickets.
            Managers can also manage the team and who has access. Some settings stay with the owner.
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={submit} className="flex items-end gap-2">
          <div className="min-w-0 flex-1">
            <label htmlFor={userFieldId} className="text-sm font-medium text-muted-foreground">
              User ID
            </label>
            <AddUserField
              id={userFieldId}
              value={newUserId}
              onChange={setNewUserId}
              disabled={busy}
            />
          </div>
          <Select
            value={newLevel}
            onValueChange={(next) => setNewLevel(next as FactoryShareLevel)}
            disabled={busy}
          >
            <SelectTrigger size="sm" className="w-28" aria-label="Level for the new share">
              <SelectValue />
            </SelectTrigger>
            <LevelOptions />
          </Select>
          <Button
            type="submit"
            size="sm"
            loading={grant.isPending}
            disabled={busy || newUserId.trim() === ""}
          >
            Share
          </Button>
        </form>
        {/* Shown above the scrolling list, so they stay in view whichever row asked. */}
        {selfChange && (
          <Alert role="alertdialog" aria-label="Change your own access" className="bg-muted/50">
            <InfoIcon />
            <AlertTitle>
              {selfChange.level === null ? "Remove your own access?" : "Give up Manager?"}
            </AlertTitle>
            <AlertDescription>
              <p>
                {selfChange.level === null
                  ? "You won’t be able to open this project again unless someone shares it with you."
                  : "You won’t be able to manage its team or who has access unless someone makes you a Manager again."}
              </p>
              <div className="mt-2 flex gap-2">
                <Button
                  size="sm"
                  variant="destructive"
                  loading={busy}
                  onClick={() => apply(selfChange, true)}
                >
                  {selfChange.level === null ? "Remove my access" : "Give up Manager"}
                </Button>
                <Button size="sm" variant="outline" onClick={() => setSelfChange(null)}>
                  Cancel
                </Button>
              </div>
            </AlertDescription>
          </Alert>
        )}
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        {/* Only the list scrolls, so the user field's suggestions aren't clipped. */}
        <div className="-mx-1 flex min-h-0 flex-col gap-4 overflow-y-auto px-1">
          <ul aria-label="People with access" className="flex flex-col gap-2">
            <li className="flex items-center justify-between gap-2 text-sm">
              <span className="truncate">{owner ? "You" : "The project owner"}</span>
              <span className="text-muted-foreground">Owner</span>
            </li>
            {listed.map((share) => (
              <li key={share.user_id} className="flex items-center gap-2 text-sm">
                <span className="flex min-w-0 flex-1 flex-col">
                  <span className="truncate">
                    {share.user_id}
                    {isSelf(share.user_id) && <span className="text-muted-foreground"> (you)</span>}
                  </span>
                  {share.factory_enabled === false && (
                    <span className="text-xs text-muted-foreground">
                      Factory is off for their account: they can use this project, but not create
                      their own.
                    </span>
                  )}
                </span>
                <Select
                  value={share.level}
                  onValueChange={(next) =>
                    apply({
                      userId: share.user_id,
                      level: next as FactoryShareLevel,
                      fromForm: false,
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
                  <LevelOptions />
                </Select>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  aria-label={`Stop sharing with ${share.user_id}`}
                  disabled={busy}
                  onClick={() => apply({ userId: share.user_id, level: null, fromForm: false })}
                >
                  <Trash2Icon />
                </Button>
              </li>
            ))}
            {shares.isSuccess && listed.length === 0 && (
              <li className="text-sm text-muted-foreground">Not shared with anyone yet.</li>
            )}
          </ul>
          {shares.isPending && (
            <Spinner className="size-4 text-muted-foreground" aria-label="Loading who has access" />
          )}
          {shares.isError && (
            <div role="alert" className="flex items-center gap-2 text-sm text-muted-foreground">
              {shares.data === undefined
                ? `Couldn’t load who has access. ${writeErrorMessage(shares.error)}`
                : shares.isFetchNextPageError
                  ? "Couldn’t load more people."
                  : "Couldn’t refresh who has access."}
              <Button
                variant="outline"
                size="xs"
                onClick={() => {
                  refreshAccess();
                  void (shares.isFetchNextPageError ? shares.fetchNextPage() : shares.refetch());
                }}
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

function LevelOptions() {
  return (
    <SelectContent>
      {FACTORY_SHARE_LEVELS.map((level) => (
        <SelectItem key={level} value={level}>
          {LEVEL_LABELS[level]}
        </SelectItem>
      ))}
    </SelectContent>
  );
}
