/**
 * Permissions management modal for a session, an automation, a workflow or a space.
 *
 * Displays current grants, allows granting/revoking access, and
 * toggling public visibility. Only accessible to users with
 * manage access on the session. An automation or a workflow
 * is shared by its owner at read access only, with no public or link sharing.
 * A space is shared by its managers at Can use as template, Can view, Can edit or Can manage, also
 * without public or link sharing.
 */

import {
  type FormEvent,
  type KeyboardEvent,
  memo,
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
} from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  CheckIcon,
  ChevronDownIcon,
  InfoIcon,
  LinkIcon,
  QrCodeIcon,
  Trash2Icon,
  UserPlusIcon,
} from "lucide-react";
import { QRCodeSVG } from "qrcode.react";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  AutomationCallout,
  AutomationLink,
} from "@/components/scheduled/AutomationSourceDeleteNotice";
import {
  type ShareGrant,
  type ShareTarget,
  useGrantList,
  useGrantPermission,
  useRevokePermission,
} from "@/hooks/usePermissions";
import { sessionQueryOptions, useSession } from "@/hooks/useSession";
import { usePublicSharingMaxLevel } from "@/hooks/useSharing";
import { useUserSearch } from "@/hooks/useUserSearch";
import { useOmnigentAnalytics } from "@/lib/analytics";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { SHARING_OFF_REASON } from "@/lib/capabilities";
import { copyText } from "@/lib/clipboard";
import { updateSession } from "@/lib/sessionsApi";
import { getOmnigentUserSearch, type UserSuggestion } from "@/lib/host";
import { getSessionSharePath, getShareableSessionLink } from "@/lib/shareLink";
import {
  grantCovers,
  LEVEL_COMMENT,
  LEVEL_EDIT,
  LEVEL_MANAGE,
  LEVEL_OWNER,
  LEVEL_READ,
  workspaceSharingBlocked,
} from "@/lib/permissionsApi";
import { Link, useRebasePath } from "@/lib/routing";
import { useFactorySessionProjectSharePath } from "@/projectHome/useFactorySessionRole";
import { automationSharePath } from "@/lib/automationFromSession";
import type { ScheduledTask } from "@/lib/scheduledTasksApi";
import type { SavedWorkflow } from "@/hooks/useSavedWorkflows";
import type { Session } from "@/lib/types";
import type { Space } from "@/spaces/api/spaceApi";
import { spaceLink, spaceTemplateLink } from "@/spaces/ui/spaceNavigation";
import { cn } from "@/lib/utils";
import { isSupersededWrite } from "@/lib/supersededWrite";

const PUBLIC_USER = "__public__";

/** Numeric permission level → role name, for fixed (non-editable) rows. */
const LEVEL_LABELS: Record<number, string> = {
  [LEVEL_READ]: "Viewer",
  [LEVEL_COMMENT]: "Commenter",
  [LEVEL_EDIT]: "Editor",
  [LEVEL_MANAGE]: "Manager",
  [LEVEL_OWNER]: "Owner",
};

/** A role the dialog offers, with what it lets someone do. */
interface RoleOption {
  value: number;
  label: string;
  description: string;
}

const VIEWER_ROLE: RoleOption = {
  value: LEVEL_READ,
  label: "Viewer",
  description:
    "Reads the chat and the agent's outputs. Can't send messages. Sees files only if Viewers can see files is on.",
};

const COMMENTER_ROLE: RoleOption = {
  value: LEVEL_COMMENT,
  label: "Commenter",
  description: "Everything a Viewer can do, plus leave comments. Always sees files.",
};

const EDITOR_ROLE: RoleOption = {
  value: LEVEL_EDIT,
  label: "Editor",
  description:
    "Everything a Viewer can do, plus send messages, approve tool calls, edit files, open terminals and merge PRs.",
};

/** The roles a session's dialog grants. Manage is never granted here; existing grants still show. */
const SESSION_ROLES: readonly RoleOption[] = [VIEWER_ROLE, COMMENTER_ROLE, EDITOR_ROLE];

/** The files setting's name, also used in messages that point to it. */
const VIEWER_FILES_LABEL = "Viewers can see files";

/** Role name for a level, e.g. `"Editor"`; an unknown level shows as a Viewer, the least access. */
function roleLabel(level: number): string {
  return LEVEL_LABELS[level] ?? LEVEL_LABELS[LEVEL_READ];
}

/** A role menu option: its name, with what it lets someone do beneath. */
function RoleSelectItem({ role, disabled }: { role: RoleOption; disabled?: boolean }) {
  const id = useId();
  return (
    <SelectItem
      value={String(role.value)}
      textValue={role.label}
      disabled={disabled}
      aria-labelledby={`${id}-label`}
      aria-describedby={`${id}-description`}
      className="py-2"
    >
      <span className="flex flex-col gap-0.5">
        <span id={`${id}-label`} className="font-medium">
          {role.label}
        </span>
        <span id={`${id}-description`} className="whitespace-normal text-sm text-muted-foreground">
          {role.description}
        </span>
      </span>
    </SelectItem>
  );
}

/**
 * A session role picker as a native `<select>`: the browser owns its keyboard and focus
 * handling, and it opens without a portal. Each option's title says what the role lets
 * someone do.
 */
function RoleNativeSelect({
  id,
  ariaLabel,
  value,
  roles,
  disabled,
  className,
  componentId,
  onValueChange,
}: {
  id?: string;
  ariaLabel: string;
  value: string;
  roles: readonly RoleOption[];
  disabled?: boolean;
  className?: string;
  /** Records each choice under this id. A role carries no PII. */
  componentId?: string;
  onValueChange: (value: string) => void;
}) {
  const { trackValueChange } = useOmnigentAnalytics();
  return (
    <div className={cn("relative", className)}>
      <select
        id={id}
        aria-label={ariaLabel}
        className="h-8 w-full cursor-pointer appearance-none rounded-lg border border-input bg-transparent py-1 pr-8 pl-2.5 text-ui outline-none transition-colors focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 enabled:hover:border-border-strong disabled:cursor-not-allowed disabled:opacity-50 dark:bg-input/30 dark:hover:bg-muted"
        value={value}
        disabled={disabled}
        onChange={(event) => {
          if (componentId) {
            trackValueChange(componentId, "select", event.target.value, { valueHasNoPii: true });
          }
          onValueChange(event.target.value);
        }}
      >
        {roles.map((role) => (
          <option key={role.value} value={String(role.value)} title={role.description}>
            {role.label}
          </option>
        ))}
      </select>
      <ChevronDownIcon
        aria-hidden="true"
        className="pointer-events-none absolute top-1/2 right-2 size-4 -translate-y-1/2 text-muted-foreground"
      />
    </div>
  );
}

/**
 * Focus the dialog's first enabled control that isn't a tooltip trigger, else the dialog.
 * Radix opens a tooltip when focus lands on its trigger, so opening focus skips them.
 */
function focusFirstNonTooltipControl(content: HTMLElement) {
  const controls = content.querySelectorAll<HTMLElement>(
    'button, input, select, textarea, [tabindex]:not([tabindex="-1"])',
  );
  for (const control of controls) {
    if (
      control.tabIndex < 0 ||
      control.matches(":disabled") ||
      control.closest('[data-slot="tooltip-trigger"]')
    ) {
      continue;
    }
    control.focus();
    if (document.activeElement === control) return;
  }
  content.focus();
}

/** The automation fields its share dialog shows. */
export type SharedAutomation = Pick<ScheduledTask, "id" | "name" | "sessionMode">;

/** The workflow fields its share dialog shows. */
export type SharedWorkflow = Pick<SavedWorkflow, "id" | "name">;

/** The space fields its share dialog shows; with its owner and viewer, it lists the owner. */
export type SharedSpace = Pick<Space, "id" | "name"> &
  Partial<
    Pick<Space, "owner_id" | "viewer_id" | "share_mode" | "template_id" | "published_revision">
  >;

/**
 * The levels a space can be shared at, as its share dialog names them. "Can use as template"
 * lets someone make their own space from it under New space, without opening it.
 */
const SPACE_LEVELS = [
  { value: 0, label: "Can use as template" },
  { value: 1, label: "Can view" },
  { value: 2, label: "Can edit" },
  { value: 3, label: "Can manage" },
] as const;
const SPACE_LEVELS_WITH_OWNER = [...SPACE_LEVELS, { value: 4, label: "Owner" }] as const;

type PermissionsModalProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
} & (
  | {
      sessionId: string;
      workspace?: string | null;
      filePath?: string;
      /**
       * Sharing `filePath` may turn on workspace file sharing (the default). False for an entry
       * point that only shares a file once the owner has shared the workspace's files.
       */
      enablesWorkspaceSharing?: boolean;
      automation?: undefined;
      workflow?: undefined;
      space?: undefined;
    }
  | {
      automation: SharedAutomation;
      sessionId?: undefined;
      workspace?: undefined;
      filePath?: undefined;
      workflow?: undefined;
      space?: undefined;
    }
  | {
      workflow: SharedWorkflow;
      sessionId?: undefined;
      workspace?: undefined;
      filePath?: undefined;
      automation?: undefined;
      space?: undefined;
    }
  | {
      space: SharedSpace;
      sessionId?: undefined;
      workspace?: undefined;
      filePath?: undefined;
      automation?: undefined;
      workflow?: undefined;
    }
);

/** What sharing one file opens up: every file in the session's folder, to every Viewer. */
const FILE_SHARE_SCOPE_NOTICE =
  "Every Viewer of this session, including anyone with general access, can see all files in its folder, not just this one.";

/** Shown where the dialog shares a file only once the owner has shared the workspace's files. */
export const WORKSPACE_FILES_NOT_SHARED_MESSAGE = `Viewers can't see this session's files. Turn on ${VIEWER_FILES_LABEL} in this session's Share dialog to share this file.`;

/** A copied file link that readers can't open yet, because workspace files went unshared. */
const LINK_COPIED_FILES_NOT_SHARED_MESSAGE = `Link copied, but it won't open for anyone else until ${VIEWER_FILES_LABEL} is turned on in this session's Share dialog.`;

/** Workspace files aren't shared, and this dialog may not turn them on. */
class WorkspaceFilesNotSharedError extends Error {
  constructor() {
    super(WORKSPACE_FILES_NOT_SHARED_MESSAGE);
  }
}

function shareTarget(props: PermissionsModalProps): ShareTarget {
  if (props.automation !== undefined) return { kind: "automation", id: props.automation.id };
  if (props.workflow !== undefined) return { kind: "workflow", id: props.workflow.id };
  if (props.space !== undefined) return { kind: "space", id: props.space.id };
  return { kind: "session", id: props.sessionId };
}

export const PermissionsModal = memo(function PermissionsModal(props: PermissionsModalProps) {
  const { workspace, filePath, open, onOpenChange } = props;
  const enablesWorkspaceSharing =
    props.sessionId !== undefined ? (props.enablesWorkspaceSharing ?? true) : true;
  const target = shareTarget(props);
  // The control that had focus when the dialog opened, where focus returns on close.
  const openerRef = useRef<HTMLElement | null>(null);
  // An automation has no public access, workspace files or link: its grantees
  // read the sessions its runs create. Nor does a workflow: its grantees run it.
  const automation = props.automation ?? null;
  const workflow = props.workflow ?? null;
  const space = props.space ?? null;
  // Only a session has public access, workspace files and a link.
  const readOnlyShare = target.kind !== "session";
  // An automation or a workflow is shared at read access only; a space at any of its levels.
  const fixedReadShare = readOnlyShare && space === null;
  const sessionId = target.kind === "session" ? target.id : null;
  // Server sharing policy. While the boot probe is in flight we treat the
  // server as "on" (fail open) so the modal renders its full controls; the
  // server-side gate is the real enforcement point regardless.
  const info = useServerInfo();
  // A space is shared as a space (view, edit, manage) or as a template (template use only),
  // set when it is made. Template use is offered where the server supports template links.
  const templateLinks = info !== "loading" && info.space_template_links === true;
  const templateMode = templateLinks && space?.share_mode === "template";
  const spaceLevels = SPACE_LEVELS.filter((level) =>
    templateMode ? level.value === 0 : level.value !== 0,
  );
  const sharingMode = info === "loading" ? "on" : info.sharing_mode;
  const sharingOff = sharingMode === "off";
  const sharingReadOnly = sharingMode === "read_only" || sharingMode === "restricted_read_only";
  const { session, error: sessionError } = useSession(open && !sharingOff ? sessionId : null);
  const projectSharePath = useFactorySessionProjectSharePath(
    sessionId !== null && session?.id === sessionId
      ? {
          id: session.id,
          project_id: session.projectId,
          parent_session_id: session.parentSessionId,
        }
      : null,
  );
  // A deployment's own access rules can share templates without grants kept here; then the
  // dialog offers the template link, not a list of grants it can't read. A live Factory
  // project's Share gives its sessions' access, so their grants are managed there.
  const grantsManaged =
    !projectSharePath &&
    (!space || info === "loading" || info.space_sharing !== false || !templateLinks);
  const sharingWorkspace = workspace ?? (filePath ? session?.workspace : undefined);
  const workspaceBlocked =
    sharingMode === "restricted_read_only" && workspaceSharingBlocked(sharingWorkspace);
  // Disabling public sharing prevents new grants but still permits revocation.
  const publicSharingEnabled = info === "loading" ? true : info.public_sharing_enabled;
  const { data: livePublicMaxLevel } = usePublicSharingMaxLevel(
    open && !sharingOff && !readOnlyShare,
  );
  const publicMaxLevel =
    (livePublicMaxLevel ?? (info === "loading" ? "read" : info.public_sharing_max_level)) === "edit"
      ? LEVEL_EDIT
      : LEVEL_READ;
  // Comment grants are opt-in per server; fail closed while the probe loads so
  // the option never flashes in on a server that would reject it.
  const commentSharingEnabled = info !== "loading" && info.comment_sharing_enabled;
  // In "off" mode never fetch the grant list — the modal short-circuits to a
  // notice below. Closing keeps the loaded list through the close animation.
  // With sharing off, a space's managers still see who has access, and can take it away.
  const revokeOnly = sharingOff && space !== null;
  const {
    data: grantList,
    isLoading,
    isError: grantsFailed,
    error: grantsError,
    refetch: refreshPermissions,
  } = useGrantList(target, open && grantsManaged && (!sharingOff || revokeOnly));
  const permissions = grantList?.permissions;
  // The server names an automation only to its owner, while it replaces this
  // session's shares on each run.
  const managingAutomation = grantList?.managedByAutomation ?? null;
  const grant = useGrantPermission(target);
  const revoke = useRevokePermission(target);

  const [newUserId, setNewUserId] = useState("");
  const [newLevel, setNewLevel] = useState(String(LEVEL_READ));
  // The level a new grant starts at follows the mode: template use is the only one there.
  useEffect(() => setNewLevel(templateMode ? "0" : String(LEVEL_READ)), [templateMode]);
  // Comment sharing can turn off while Commenter is picked. The picker then leaves Commenter
  // out, so a new grant goes back to Viewer rather than ask for a level the server refuses.
  if (newLevel === String(LEVEL_COMMENT) && !commentSharingEnabled) setNewLevel(String(LEVEL_READ));
  // Likewise read-only sharing, which can arrive with the server info after Editor is picked:
  // the session picker leaves Editor out and, being native, can't show a level it doesn't list.
  if (!space && sharingReadOnly && newLevel === String(LEVEL_EDIT)) setNewLevel(String(LEVEL_READ));
  const [error, setError] = useState<string | null>(null);
  const [showQr, setShowQr] = useState(false);
  const [checkingPermissions, setCheckingPermissions] = useState(false);
  // A change that takes the viewer's own Can manage away waits for them to confirm it.
  // `level` is the level the viewer chose for themselves; `remove` means taking their access
  // away, kept apart because 0 is a level too (Can use as template).
  const [selfChange, setSelfChange] = useState<{ level: number; remove?: true } | null>(null);
  const blockedNoticeId = useId();
  const generalAccessHeadingId = useId();
  const filesHeadingId = useId();
  const filesDescriptionId = useId();

  // Whether the owner shared the workspace files with view-level collaborators.
  // Read from the (shared-cache) session snapshot; the toggle PATCHes it and
  // invalidates the snapshot so the rail's file surfaces appear/disappear.
  const queryClient = useQueryClient();
  const shareWorkspace = useMutation({
    // Only a session has workspace files, so `target` is that session.
    mutationFn: (next: boolean) => updateSession(target.id, { shareWorkspaceFiles: next }),
    onSuccess: (updated) => {
      queryClient.setQueryData<Session>(["session", sessionId], (previous) =>
        previous ? { ...previous, shareWorkspaceFiles: updated.shareWorkspaceFiles } : previous,
      );
      void queryClient.invalidateQueries({ queryKey: ["session", sessionId] });
    },
    // A newer toggle replaced this one while it waited out a rate limit; it reports for itself.
    onError: (err: Error) => {
      if (!isSupersededWrite(err)) setError(err.message);
    },
  });
  // Only a session with a workspace on disk has files to share; a plain
  // chat agent has none, so the toggle would be inert — hide it there.
  const hasWorkspace = !!session?.workspace;
  const workspaceShared = session?.shareWorkspaceFiles ?? false;
  const fileShareUnavailable = !!filePath && (!session || workspaceBlocked);
  // A link copied now wouldn't open for its readers, so this dialog doesn't offer one.
  const fileLinkWaitsForSharing = !!filePath && !enablesWorkspaceSharing && !workspaceShared;
  // Only the session's own Share dialog, or a file share allowed to, turns workspace files on.
  const mayEnableWorkspaceFiles = !filePath || enablesWorkspaceSharing;
  const shareBusy =
    checkingPermissions || grant.isPending || revoke.isPending || shareWorkspace.isPending;
  const visibleError = error ?? (fileShareUnavailable ? sessionError?.message : null);

  // Where this dialog may not turn workspace files on, it rereads the session so a share made
  // elsewhere, or turned off elsewhere, counts.
  async function requireSharedWorkspaceFiles() {
    if (!filePath || enablesWorkspaceSharing) return;
    let fresh: Session;
    try {
      fresh = await queryClient.fetchQuery({ ...sessionQueryOptions(sessionId), staleTime: 0 });
    } catch (err) {
      const message = `Couldn't check whether Viewers can see files: ${(err as Error).message}`;
      setError(message);
      throw new Error(message, { cause: err });
    }
    if (fresh.shareWorkspaceFiles === true) return;
    setError(WORKSPACE_FILES_NOT_SHARED_MESSAGE);
    throw new WorkspaceFilesNotSharedError();
  }

  async function prepareFileShare() {
    if (!filePath) return;
    if (fileShareUnavailable) {
      const message = "This session's files are unavailable for sharing.";
      setError(message);
      throw new Error(message);
    }
    await requireSharedWorkspaceFiles();
    if (!workspaceShared && enablesWorkspaceSharing) await shareWorkspace.mutateAsync(true);
  }

  async function openMobileLink() {
    setError(null);
    try {
      await prepareFileShare();
      setShowQr(true);
    } catch {
      // Each failure, a session read or the workspace change, shows its own error in the dialog.
    }
  }

  const userGrants = (permissions ?? []).filter((p) => p.user_id !== PUBLIC_USER);
  // A space's owner is not a grant; the list names them first, fixed, for its other managers.
  const spaceOwner =
    space?.owner_id !== undefined
      ? {
          user_id: space.owner_id,
          level: LEVEL_OWNER,
          display_name: space.owner_id === space.viewer_id ? "You" : space.owner_id,
        }
      : null;
  const publicGrant = (permissions ?? []).find((p) => p.user_id === PUBLIC_USER);
  // Public access is Read or Edit only; a clamp by value would read Comment (5) as Edit.
  const publicLevel = !publicGrant
    ? 0
    : publicGrant.level === LEVEL_EDIT && publicMaxLevel === LEVEL_EDIT
      ? LEVEL_EDIT
      : LEVEL_READ;
  // The files switch only changes what Viewers see, so with none it has no effect yet. It stays
  // usable: Share file needs files shared before anyone is a Viewer. Unknown until the list loads.
  const filesSwitchHasNoEffect =
    !filePath &&
    permissions !== undefined &&
    publicLevel !== LEVEL_READ &&
    !userGrants.some((userGrant) => userGrant.level === LEVEL_READ);
  // "Commenter" is longer than a session's other levels, so every row's level
  // widens once it can show; the rows stay aligned.
  const commentLevelShown =
    sessionId !== null &&
    (commentSharingEnabled || userGrants.some((p) => p.level === LEVEL_COMMENT));

  async function grantAccess(
    userId: string,
    level: number,
    existingLevel = 0,
    ensureMinimum = false,
  ) {
    // -1 is no grant (see handleGrant); it must not cover template use (0).
    let accessGranted = existingLevel >= 0 && grantCovers(existingLevel, level);
    try {
      // A file share that can't turn workspace files on grants nothing until they're shared.
      await requireSharedWorkspaceFiles();
      if (!accessGranted) {
        const saved = await grant.mutateAsync({ userId, level, ensureMinimum });
        accessGranted = true;
        // The server kept a higher grant than the one asked for: say so instead of lowering it.
        if (space && !grantCovers(level, saved.level)) {
          const name = saved.display_name ?? saved.user_id;
          const current = SPACE_LEVELS.find((l) => l.value === saved.level)?.label;
          setError(`${name} already has ${current ?? "more access"}. Change it in the list above.`);
        }
      }
      // The check above already read the session where this dialog can't turn sharing on.
      if (enablesWorkspaceSharing) await prepareFileShare();
      return true;
    } catch (err) {
      const message = (err as Error).message;
      setError(
        filePath && accessGranted
          ? `Session access is granted, but file sharing failed: ${message}`
          : message,
      );
      return false;
    }
  }

  async function handleGrant(e: FormEvent) {
    e.preventDefault();
    const trimmed = newUserId.trim();
    if (
      !trimmed ||
      shareBusy ||
      workspaceBlocked ||
      fileShareUnavailable ||
      (!!filePath && permissions === undefined)
    )
      return;
    setError(null);
    setCheckingPermissions(!!filePath);
    try {
      const currentPermissions = filePath
        ? (await refreshPermissions({ throwOnError: true })).data?.permissions
        : undefined;
      const existingGrant = currentPermissions?.find((p) => p.user_id === trimmed);
      // Granting a space grantee less than they have would quietly take access away.
      const listed = space ? permissions?.find((p) => p.user_id === trimmed) : undefined;
      if (listed && !grantCovers(parseInt(newLevel, 10), listed.level)) {
        const name = listed.display_name ?? listed.user_id;
        const current = SPACE_LEVELS.find((level) => level.value === listed.level)?.label;
        setError(`${name} already has ${current ?? "more access"}. Change it in the list above.`);
        return;
      }
      // An add never lowers access: the server keeps a higher grant, even one this list hasn't
      // loaded yet or one another manager just made.
      if (
        await grantAccess(
          trimmed,
          parseInt(newLevel, 10),
          // No grant is below every level, "Can use as template" (0) included.
          existingGrant?.level ?? -1,
          !!filePath || !!space,
        )
      ) {
        setNewUserId("");
        setNewLevel(templateMode ? "0" : String(LEVEL_READ));
      }
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setCheckingPermissions(false);
    }
  }

  // The viewer appears in a space's list only as a grantee, never as its owner.
  const viewerId = space?.viewer_id;
  const isViewerManage = (userId: string) =>
    viewerId !== undefined &&
    userId === viewerId &&
    grantCovers(permissions?.find((p) => p.user_id === userId)?.level ?? 0, LEVEL_MANAGE);
  // Losing Can manage closes the dialog, whose list only managers may read, and refreshes the
  // space, which shows the viewer's new access.
  function afterSelfChange() {
    setSelfChange(null);
    void queryClient.invalidateQueries({ queryKey: ["spaces"] });
    onOpenChange(false);
  }

  function handleRevoke(userId: string, confirmed = false) {
    setError(null);
    if (!confirmed && isViewerManage(userId)) {
      setSelfChange({ level: 0, remove: true });
      return;
    }
    revoke.mutate(userId, {
      onSuccess: () => {
        if (userId === viewerId) afterSelfChange();
      },
      onError: (err) => setError(err.message),
    });
  }

  async function handleChangeLevel(userId: string, level: number, confirmed = false) {
    if (workspaceBlocked || fileShareUnavailable) return;
    setError(null);
    if (!confirmed && !grantCovers(level, LEVEL_MANAGE) && isViewerManage(userId)) {
      setSelfChange({ level });
      return;
    }
    // A changed row is always sent: no grant is below every level, Can use as template (0) too.
    if ((await grantAccess(userId, level, -1)) && confirmed) afterSelfChange();
  }

  async function handlePublicLevel(value: string) {
    const level = Number(value);
    if (level > 0 && (workspaceBlocked || !publicSharingEnabled)) return;
    setError(null);
    if (level > 0) {
      await grantAccess(PUBLIC_USER, level);
    } else {
      revoke.mutate(PUBLIC_USER, {
        onError: (err) => setError(err.message),
      });
    }
  }

  let description = "Choose who can see this session and what they can do.";
  if (automation) {
    description = "Each run's session is shared with the people below, as Viewers.";
  } else if (workflow) {
    description =
      "The people below can view this workflow, run it and make a copy. Their runs stay private.";
  } else if (space && revokeOnly) {
    description = `${SHARING_OFF_REASON} The people below keep their access until you remove it.`;
  } else if (space && templateMode) {
    description =
      "Can use as template lets people make a space of their own from its published page, guide and sample data. They never see this space itself, its live records or its drafts.";
  } else if (space) {
    description = sharingReadOnly
      ? "This server allows read-only sharing — invite others to view this space."
      : "Can view lets people use it; Can edit also lets them change its data and publish versions, which decide what its actions ask an agent to do; Can manage also lets them share and delete it.";
  } else if (filePath) {
    description = "This link opens the selected file in full screen.";
  } else if (projectSharePath) {
    description = "People get access to this session from its project.";
  } else if (sharingReadOnly) {
    description = commentSharingEnabled
      ? "This server allows read-only sharing, so people can only be added as Viewers or Commenters."
      : "This server allows read-only sharing, so people can only be added as Viewers.";
  }

  // "off" short-circuit: sharing is disabled server-wide, so skip the whole
  // grant UI and show a plain notice instead. Mirrors the server's 403. A space
  // keeps its list, so existing grants can still be removed.
  if (sharingOff && !revokeOnly) {
    return (
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">Sharing unavailable</DialogTitle>
            <DialogDescription>{SHARING_OFF_REASON}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => onOpenChange(false)}>
              Done
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    );
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        className="sm:max-w-md"
        // Opened from a control outside a Radix trigger, so Radix has nothing to return focus to.
        onOpenAutoFocus={(event) => {
          const active = document.activeElement;
          openerRef.current =
            active instanceof HTMLElement && active !== document.body ? active : null;
          // Radix would focus the first tabbable control, which can be the files info button
          // when the add form is disabled; that opens its tooltip unasked.
          event.preventDefault();
          focusFirstNonTooltipControl(event.currentTarget as HTMLElement);
        }}
        onCloseAutoFocus={(event) => {
          const opener = openerRef.current;
          if (!opener?.isConnected) return;
          event.preventDefault();
          opener.focus();
        }}
      >
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            {automation
              ? "Share this automation"
              : workflow
                ? "Share this workflow"
                : space
                  ? "Share this space"
                  : filePath
                    ? "Share this file"
                    : "Share this session"}
          </DialogTitle>
          <DialogDescription asChild>
            <div className="space-y-3">
              <p>{description}</p>
              {automation?.sessionMode === "continue" && (
                <p>
                  Sharing it replaces the shares on the session it continues with this list,
                  including people added there by hand, even at Edit or Manage. The owner and
                  General access are kept.
                </p>
              )}
            </div>
          </DialogDescription>
        </DialogHeader>
        {managingAutomation && (
          <AutomationCallout
            title="Sharing is managed by an automation"
            testId="share-managed-by-automation"
          >
            Shares added or removed here are replaced with the automation&apos;s list on each run of{" "}
            <AutomationLink
              task={managingAutomation}
              to={automationSharePath(info, managingAutomation)}
              onNavigate={() => onOpenChange(false)}
            />{" "}
            and whenever its sharing changes. General access isn&apos;t affected.
          </AutomationCallout>
        )}
        {space && !revokeOnly && space.published_revision && (
          <Alert role="note" className="bg-muted/50">
            <InfoIcon />
            <AlertTitle>
              {templateMode ? "Its code and guide are copied" : "They will see its records"}
            </AlertTitle>
            <AlertDescription>
              {templateMode
                ? "Anyone who uses this template gets a copy of its code and guide, and can read both. Its live records aren't copied."
                : "Anyone you share this space with can see its records and comments."}
            </AlertDescription>
          </Alert>
        )}
        {filePath && (
          <Alert role="note" className="bg-muted/50">
            <InfoIcon />
            <AlertTitle>Shares the entire session and all its files</AlertTitle>
            <AlertDescription>
              {FILE_SHARE_SCOPE_NOTICE}{" "}
              {!workspaceShared &&
                (enablesWorkspaceSharing
                  ? "Sharing this file turns that on. "
                  : `${WORKSPACE_FILES_NOT_SHARED_MESSAGE} `)}
              Includes all messages. New invites default to Viewer; existing roles stay.
            </AlertDescription>
          </Alert>
        )}

        {projectSharePath && (
          <section className="min-w-0 space-y-1.5" data-testid="share-project-access">
            <h3 className="text-sm font-medium text-muted-foreground">People with access</h3>
            <p className="text-ui">
              Manage who has access in{" "}
              <Link
                to={projectSharePath}
                className="font-medium text-primary hover:underline"
                onClick={() => onOpenChange(false)}
              >
                Project Share
              </Link>
              .
            </p>
          </section>
        )}

        {/* Current grants. DialogContent is a grid, and grid items default to
            min-width:auto — without min-w-0 a long nowrap email sets the whole
            track's min-content and pushes every row past the dialog edge. */}
        <div className="min-w-0" data-testid="share-grants" hidden={!grantsManaged}>
          {/* A session's dialog names its sections; other targets keep the column headers. */}
          {sessionId !== null && grantsManaged && (
            <h3 className="pb-1.5 text-sm font-medium text-muted-foreground">People with access</h3>
          )}
          {!grantsManaged ? null : isLoading ? (
            <p className="text-ui text-muted-foreground py-2">Loading…</p>
          ) : grantsFailed && !permissions ? (
            <p role="alert" className="text-ui text-destructive py-2">
              Couldn&apos;t load who has access: {grantsError.message}
            </p>
          ) : userGrants.length === 0 && !spaceOwner ? (
            <p className="text-ui text-muted-foreground py-2">No grants yet.</p>
          ) : (
            <>
              {/* Column headers */}
              <div className="flex items-center gap-2 px-2 pb-0.5" hidden={sessionId !== null}>
                <span className="flex-1 text-sm font-medium uppercase tracking-wide text-muted-foreground">
                  Name
                </span>
                <span
                  className={cn(
                    "text-sm font-medium uppercase tracking-wide text-muted-foreground",
                    space ? "w-32" : "w-28",
                  )}
                >
                  Permission
                </span>
                <span className="size-7 shrink-0" aria-hidden="true" />
              </div>
              <div className="max-h-48 overflow-y-auto">
                {spaceOwner && (
                  <GrantRow
                    permission={spaceOwner}
                    onRevoke={handleRevoke}
                    onChangeLevel={handleChangeLevel}
                    busy={shareBusy}
                    levelDisabled
                    readOnly
                    levels={SPACE_LEVELS_WITH_OWNER}
                    commentSharingEnabled={commentSharingEnabled}
                  />
                )}
                {userGrants.map((p) => (
                  <GrantRow
                    key={p.user_id}
                    permission={p}
                    onRevoke={handleRevoke}
                    onChangeLevel={handleChangeLevel}
                    busy={shareBusy}
                    levelDisabled={fileShareUnavailable}
                    readOnly={revokeOnly || (sharingReadOnly && !space) || fixedReadShare}
                    levels={
                      space
                        ? sharingReadOnly
                          ? // Read-only sharing still lets a grant go down to Can view, or
                            // to template use.
                            spaceLevels.filter(
                              (level) =>
                                !grantCovers(level.value, LEVEL_EDIT) || level.value === p.level,
                            )
                          : spaceLevels
                        : undefined
                    }
                    youLabel={p.user_id === viewerId ? "you" : undefined}
                    commentSharingEnabled={commentSharingEnabled}
                    wideLevel={commentLevelShown}
                  />
                ))}
              </div>
            </>
          )}
        </div>

        {/* Shown above the disabled add-grant form so it reads as the reason the
            controls are inert, before the user tries them. */}
        {workspaceBlocked && (
          <p id={blockedNoticeId} className="text-sm text-destructive">
            This session&apos;s working directory (a home or root directory) cannot be shared on
            this Omnigent server.
          </p>
        )}

        {selfChange && (
          <Alert role="alertdialog" aria-label="Change your own access" className="bg-muted/50">
            <InfoIcon />
            <AlertTitle>
              {selfChange.remove ? "Remove your own access?" : "Give up Can manage?"}
            </AlertTitle>
            <AlertDescription>
              <p>
                {selfChange.remove
                  ? "You won’t be able to open this space again unless someone shares it with you."
                  : "You won’t be able to share or delete this space, or see who has access, unless someone gives you Can manage again."}
              </p>
              <div className="mt-2 flex gap-2">
                <Button
                  size="sm"
                  variant="destructive"
                  loading={shareBusy}
                  componentId="diagnostics.permissions.confirm_self_change"
                  onClick={() => {
                    if (viewerId === undefined) return;
                    if (selfChange.remove) handleRevoke(viewerId, true);
                    else void handleChangeLevel(viewerId, selfChange.level, true);
                  }}
                >
                  {selfChange.remove ? "Remove my access" : "Give up Can manage"}
                </Button>
                <Button size="sm" variant="outline" onClick={() => setSelfChange(null)}>
                  Cancel
                </Button>
              </div>
            </AlertDescription>
          </Alert>
        )}

        {/* Add grant form */}
        {!revokeOnly && grantsManaged && (
          <form onSubmit={handleGrant} className="flex items-end gap-2">
            <div className="flex-1">
              <label
                htmlFor="perm-user"
                className={cn(
                  "text-sm font-medium text-muted-foreground",
                  sessionId !== null && "sr-only",
                )}
              >
                User ID
              </label>
              <AddUserField value={newUserId} onChange={setNewUserId} disabled={workspaceBlocked} />
            </div>
            {fixedReadShare ? (
              <div>
                <span className="text-sm font-medium text-muted-foreground">Level</span>
                <p className="mt-1 flex h-8 w-24 items-center px-3 text-ui text-muted-foreground">
                  {LEVEL_LABELS[LEVEL_READ]}
                </p>
              </div>
            ) : (
              <div>
                <label
                  htmlFor="perm-level"
                  className={cn(
                    "text-sm font-medium text-muted-foreground",
                    sessionId !== null && "sr-only",
                  )}
                >
                  Level
                </label>
                {space ? (
                  <Select
                    value={newLevel}
                    onValueChange={setNewLevel}
                    disabled={workspaceBlocked}
                    componentId="diagnostics.permissions.grant_level"
                    valueHasNoPii
                  >
                    <SelectTrigger className="mt-1 w-32" aria-label="New user permission">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent position="popper" align="start">
                      {/* Read-only sharing caps new grants below Edit: view or template use. */}
                      {spaceLevels
                        .filter(
                          (level) => !sharingReadOnly || !grantCovers(level.value, LEVEL_EDIT),
                        )
                        .map((level) => (
                          <SelectItem key={level.value} value={String(level.value)}>
                            {level.label}
                          </SelectItem>
                        ))}
                    </SelectContent>
                  </Select>
                ) : (
                  <RoleNativeSelect
                    id="perm-level"
                    ariaLabel="New user permission"
                    className={cn("mt-1", commentSharingEnabled ? "w-32" : "w-24")}
                    value={newLevel}
                    disabled={workspaceBlocked}
                    componentId="diagnostics.permissions.grant_level"
                    // Read-only sharing caps new grants at Viewer or Comment; hide Editor.
                    // Comment is offered only where comment sharing is on.
                    roles={SESSION_ROLES.filter(
                      (role) =>
                        (role.value !== LEVEL_COMMENT || commentSharingEnabled) &&
                        (!sharingReadOnly || role.value !== LEVEL_EDIT),
                    )}
                    onValueChange={setNewLevel}
                  />
                )}
              </div>
            )}
            <Button
              type="submit"
              size="sm"
              loading={checkingPermissions || grant.isPending || shareWorkspace.isPending}
              disabled={
                workspaceBlocked ||
                !newUserId.trim() ||
                fileShareUnavailable ||
                (!!filePath && permissions === undefined)
              }
              aria-describedby={workspaceBlocked ? blockedNoticeId : undefined}
              componentId="diagnostics.permissions.grant"
            >
              <UserPlusIcon className="mr-1 size-3.5" />
              {sessionId !== null ? "Invite" : "Grant"}
            </Button>
          </form>
        )}

        {!readOnlyShare && grantsManaged && (publicSharingEnabled || publicGrant) && (
          <section className="min-w-0 space-y-1.5" aria-labelledby={generalAccessHeadingId}>
            <h3 id={generalAccessHeadingId} className="text-sm font-medium text-muted-foreground">
              General access
            </h3>
            <div className="flex min-w-0 items-center justify-between gap-3 rounded-lg border px-3 py-2">
              <div className="min-w-0">
                <p className="text-ui font-medium">Anyone in your workspace with the link</p>
                <p className="text-sm text-muted-foreground">
                  They need the link; it won&apos;t appear in their sidebar.
                </p>
              </div>
              <div className="flex shrink-0 items-center gap-2">
                {/* A server that allows Editors through general access gets a role menu; with
                    Viewer the only choice, the switch says it all. */}
                {publicLevel > 0 && publicMaxLevel === LEVEL_EDIT && (
                  <Select
                    value={String(publicLevel)}
                    onValueChange={handlePublicLevel}
                    disabled={isLoading || shareBusy || workspaceBlocked || fileShareUnavailable}
                    componentId="diagnostics.permissions.public_role"
                    valueHasNoPii
                  >
                    <SelectTrigger className="h-8 w-28" aria-label="General access role">
                      <SelectValue>{roleLabel(publicLevel)}</SelectValue>
                    </SelectTrigger>
                    <SelectContent position="popper" align="start" className="w-72">
                      <RoleSelectItem role={VIEWER_ROLE} disabled={!publicSharingEnabled} />
                      <RoleSelectItem
                        role={EDITOR_ROLE}
                        disabled={sharingReadOnly || !publicSharingEnabled}
                      />
                    </SelectContent>
                  </Select>
                )}
                <Switch
                  aria-label="General access"
                  checked={publicLevel > 0}
                  onCheckedChange={(checked) =>
                    void handlePublicLevel(checked ? String(LEVEL_READ) : "0")
                  }
                  // Turning it off always works; turning it on follows the sharing policy.
                  disabled={
                    isLoading ||
                    shareBusy ||
                    (!publicGrant &&
                      (workspaceBlocked || fileShareUnavailable || !publicSharingEnabled))
                  }
                  componentId="diagnostics.permissions.public_level"
                />
              </div>
            </div>
          </section>
        )}

        {/* Files switch — off by default so a Viewer never sees the session's
            files (which routinely hold secrets). Only the file surfaces open up;
            Editors already have them. Shown only for sessions with a folder on disk. */}
        {hasWorkspace && (
          <section
            className="min-w-0 space-y-1.5"
            aria-labelledby={filesHeadingId}
            data-testid="share-workspace-files"
          >
            <h3 id={filesHeadingId} className="text-sm font-medium text-muted-foreground">
              Files in this session&apos;s folder
            </h3>
            <div className="rounded-lg border px-3 py-2">
              {filePath && <p className="mb-2 break-all font-mono text-sm">{filePath}</p>}
              <div className="flex items-center justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5">
                    <p className="text-ui font-medium">{VIEWER_FILES_LABEL}</p>
                    <Tooltip>
                      <TooltipTrigger
                        type="button"
                        aria-label="About file access by role"
                        className="shrink-0 rounded text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                      >
                        <InfoIcon className="size-3.5" />
                      </TooltipTrigger>
                      <TooltipContent className="max-w-64">
                        Commenters always see files and can comment. Editors can also change files.
                      </TooltipContent>
                    </Tooltip>
                  </div>
                  <p id={filesDescriptionId} className="text-sm text-muted-foreground">
                    {!mayEnableWorkspaceFiles && !workspaceShared
                      ? "Turn this on in this session's Share dialog"
                      : "The file tree, diffs and search. Applies to every Viewer, including general access. Commenters and Editors always see files."}
                  </p>
                </div>
                <Switch
                  aria-label={VIEWER_FILES_LABEL}
                  aria-describedby={filesDescriptionId}
                  checked={workspaceShared}
                  onCheckedChange={(checked) => {
                    // Where this dialog may not share workspace files, it can only stop sharing them.
                    if (checked && !mayEnableWorkspaceFiles) return;
                    setError(null);
                    shareWorkspace.mutate(checked);
                  }}
                  disabled={shareBusy || (!workspaceShared && !mayEnableWorkspaceFiles)}
                  componentId="diagnostics.permissions.share_workspace_toggle"
                />
              </div>
              {!filePath && (
                <p className="mt-1.5 text-sm text-muted-foreground" data-testid="share-files-hint">
                  {filesSwitchHasNoEffect
                    ? "Nobody is a Viewer yet, so this has no effect until you add one."
                    : workspaceShared
                      ? "Viewers can see files now."
                      : "Viewers see the chat but not the files."}
                </p>
              )}
            </div>
          </section>
        )}

        {visibleError && <p className="text-sm text-destructive">{visibleError}</p>}

        {/* Keep the default stacking below sm: one row of Copy link + QR +
            Done overflows a phone-width dialog and widens the whole grid. */}
        <DialogFooter className="sm:justify-between">
          {space &&
            (templateMode && space.template_id ? (
              <ShareLinkCopyButton
                link={(rebase) => spaceTemplateLink(space.template_id ?? "", rebase)}
                label="Copy template link"
                componentId="diagnostics.permissions.copy_space_link"
                onError={setError}
              />
            ) : (
              <ShareLinkCopyButton
                link={(rebase) => spaceLink(space.id, rebase)}
                label="Copy link"
                componentId="diagnostics.permissions.copy_space_link"
                onError={setError}
              />
            ))}
          {sessionId !== null && (
            <div className="flex items-center gap-2">
              <CopyLinkButton
                sessionId={sessionId}
                filePath={filePath}
                beforeCopy={filePath ? prepareFileShare : undefined}
                onError={setError}
                disabled={
                  !!filePath && (fileShareUnavailable || fileLinkWaitsForSharing || shareBusy)
                }
              />
              <Button
                variant="ghost"
                onClick={openMobileLink}
                disabled={
                  !!filePath && (fileShareUnavailable || fileLinkWaitsForSharing || shareBusy)
                }
                className="gap-1.5 text-primary"
              >
                <QrCodeIcon className="size-3.5" />
                Open in mobile app
              </Button>
            </div>
          )}
          {/* Right-aligned with or without the link buttons, e.g. for an automation. */}
          <Button variant="outline" className="sm:ml-auto" onClick={() => onOpenChange(false)}>
            Done
          </Button>
        </DialogFooter>
      </DialogContent>

      {/* Separate modal for the QR code so the share dialog stays compact. */}
      {sessionId !== null && (
        <QrCodeDialog
          sessionId={sessionId}
          filePath={filePath}
          open={showQr}
          onOpenChange={setShowQr}
        />
      )}
    </Dialog>
  );
});

interface AddUserFieldProps {
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  /** The input's id, for its label; defaults to this modal's field. */
  id?: string;
}

/**
 * The permissions "add user" field. Stays a plain text input unless the host
 * injects a `searchUsers` provider (see `lib/host.ts`), in which case it becomes
 * a free-text suggestion combobox. Free typing is always allowed; suggestions
 * are an aid, not a constraint.
 */
export function AddUserField({ value, onChange, disabled, id = "perm-user" }: AddUserFieldProps) {
  // Read once: the host installs config eagerly before first render, so the
  // branch is stable for the lifetime of the modal.
  const searchUsers = getOmnigentUserSearch();
  if (!searchUsers) {
    return (
      <Input
        id={id}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder="alice@example.com"
        className="mt-1 h-8"
        disabled={disabled}
      />
    );
  }
  return <AddUserCombobox value={value} onChange={onChange} disabled={disabled} id={id} />;
}

// Hand-rolled accessible combobox/listbox rendered INLINE (no Radix Popover).
//
// Two reasons we don't portal this into a Radix Popover:
//   1. cmdk/Popover keyboard + scroll behavior only works when their own input
//      owns focus, but the typing field here is the form's native `Input`.
//   2. This field lives inside a Radix `Dialog`, whose scroll lock
//      (react-remove-scroll) `preventDefault`s wheel events over any portaled
//      content rendered OUTSIDE the dialog content subtree — that's what made
//      the suggestion list visually scrollable but impossible to wheel over.
//
// Rendering the list as an absolutely-positioned descendant of the dialog keeps
// it inside the scroll-lock's allow-list (wheel works) and lets us own the
// combobox a11y roles + keyboard handling directly.
function AddUserCombobox(props: AddUserFieldProps) {
  const results = useUserSearch(props.value);
  return <UserSuggestionCombobox {...props} {...results} />;
}

/** Suggests only the people supplied by the caller, without performing a directory search. */
export function UserSuggestionCombobox({
  value,
  onChange,
  disabled,
  id,
  suggestions,
  isLoading = false,
  isSearchSettled = true,
  requireSuggestionSelection = false,
  searchError,
}: AddUserFieldProps & {
  suggestions: UserSuggestion[];
  isLoading?: boolean;
  /** Factory waits through debounce and lookup before Enter can submit a typed ID. */
  isSearchSettled?: boolean;
  /** Keep Enter in the open list until a suggestion is selected or no matches remain. */
  requireSuggestionSelection?: boolean;
  /** Optional lookup recovery, supplied by Factory sharing only. */
  searchError?: { retry: () => void };
}) {
  const [open, setOpen] = useState(false);
  const [activeIndex, setActiveIndex] = useState(-1);
  const hasQuery = value.trim().length > 0;
  // `disabled` can flip on while the list is open (the sharing policy resolves
  // after the dialog mounts), so close it rather than leave it clickable.
  const isOpen = open && hasQuery && !disabled;

  const listId = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const showSuggestions = suggestions.length > 0 && (!isLoading || requireSuggestionSelection);

  // Reset the active option whenever the result set changes.
  useEffect(() => {
    setActiveIndex(-1);
  }, [suggestions]);

  // Keep the active option scrolled into view during keyboard navigation.
  useEffect(() => {
    if (activeIndex < 0) return;
    const el = listRef.current?.children[activeIndex] as HTMLElement | undefined;
    el?.scrollIntoView({ block: "nearest" });
  }, [activeIndex]);

  const optionId = (index: number) => `${listId}-opt-${index}`;
  const activeId = activeIndex >= 0 ? optionId(activeIndex) : undefined;

  function commit(index: number) {
    const suggestion = suggestions[index];
    if (!suggestion) return;
    onChange(suggestion.userId);
    setOpen(false);
  }

  function handleKeyDown(e: KeyboardEvent<HTMLInputElement>) {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (!isOpen) {
        setOpen(true);
        return;
      }
      setActiveIndex((i) => Math.min(i + 1, suggestions.length - 1));
    } else if (e.key === "ArrowUp") {
      if (!isOpen) return;
      e.preventDefault();
      setActiveIndex((i) => (suggestions.length > 0 ? Math.max(i - 1, 0) : -1));
    } else if (e.key === "Enter") {
      // Ordinary sharing permits typed IDs; callers can opt into stricter selection.
      if (isOpen && suggestions[activeIndex]) {
        e.preventDefault();
        if (!requireSuggestionSelection || !isLoading) commit(activeIndex);
      } else if (
        requireSuggestionSelection &&
        (!isSearchSettled || (isOpen && (isLoading || suggestions.length > 0)))
      ) {
        e.preventDefault();
        setOpen(true);
      }
    } else if (e.key === "Escape") {
      // When the dropdown is open, Escape dismisses only the suggestions.
      // Stop it from bubbling to the enclosing Radix Dialog, which would
      // otherwise close the whole modal in the same keystroke.
      if (isOpen) {
        e.preventDefault();
        e.stopPropagation();
        setOpen(false);
      }
    }
  }

  return (
    <div
      className="relative"
      data-factory-suggestions-open={requireSuggestionSelection && isOpen ? true : undefined}
      onKeyDown={
        requireSuggestionSelection
          ? (event) => {
              if (event.key === "Escape" && isOpen) {
                event.preventDefault();
                event.stopPropagation();
                inputRef.current?.focus();
                setOpen(false);
              }
            }
          : undefined
      }
      onBlur={
        requireSuggestionSelection
          ? (event) => {
              if (!event.currentTarget.contains(event.relatedTarget)) setOpen(false);
            }
          : undefined
      }
    >
      <Input
        ref={inputRef}
        id={id}
        role="combobox"
        aria-expanded={isOpen}
        aria-controls={listId}
        aria-autocomplete="list"
        aria-activedescendant={isOpen ? activeId : undefined}
        value={value}
        onChange={(e) => {
          onChange(e.target.value);
          if (requireSuggestionSelection) setActiveIndex(-1);
          setOpen(true);
        }}
        onFocus={() => setOpen(true)}
        // Closes when focus leaves the field. Option clicks use `mousedown` +
        // preventDefault below, so they don't blur the input before committing.
        onBlur={() => {
          if (!requireSuggestionSelection) setOpen(false);
        }}
        onKeyDown={handleKeyDown}
        placeholder="alice@example.com"
        className="mt-1 h-8"
        autoComplete="off"
        disabled={disabled}
      />
      {isOpen && (
        // Wider than the (narrow) field so suggested emails aren't truncated.
        <div className="absolute left-0 top-full z-50 mt-1 w-96 rounded-[12px] border border-border bg-popover p-2 text-popover-foreground shadow-menu">
          {requireSuggestionSelection && !isSearchSettled && !searchError && (
            <p role="status" className="pb-2 text-ui text-muted-foreground">
              Enter waits for people search. Use Share to submit this ID now.
            </p>
          )}
          {searchError ? (
            <div role="status" className="py-3 text-center text-ui text-muted-foreground">
              <p>People search failed. Retry, or use Share to submit this ID.</p>
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="mt-2"
                disabled={disabled}
                onMouseDown={(event) => event.preventDefault()}
                onClick={() => {
                  inputRef.current?.focus();
                  searchError.retry();
                }}
              >
                Retry search
              </Button>
            </div>
          ) : isLoading ? (
            <div className="py-6 text-center text-ui text-muted-foreground">Searching…</div>
          ) : suggestions.length === 0 ? (
            <div className="py-6 text-center text-ui text-muted-foreground">No matches</div>
          ) : null}
          {showSuggestions && (
            <div ref={listRef} id={listId} role="listbox" className="max-h-72 overflow-y-auto">
              {suggestions.map((s, index) => (
                <div
                  key={s.userId}
                  id={optionId(index)}
                  role="option"
                  aria-selected={index === activeIndex}
                  onMouseEnter={() => setActiveIndex(index)}
                  onMouseDown={(e) => {
                    e.preventDefault();
                    commit(index);
                  }}
                  className={cn(
                    "flex cursor-pointer items-center gap-2 rounded-md px-1.5 py-1 text-ui",
                    index === activeIndex && "bg-muted dark:bg-muted/50",
                  )}
                >
                  {/* Primary label fills the row and truncates. When the host
                      provides only an email (no display name), it shows alone;
                      the muted secondary email is only rendered when there's a
                      distinct display name to pair it with. */}
                  <span className="min-w-0 flex-1 truncate">{s.displayName ?? s.userId}</span>
                  {s.displayName && s.displayName !== s.userId && (
                    <span className="ml-2 shrink-0 truncate text-sm text-muted-foreground">
                      {s.userId}
                    </span>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/**
 * The `omnigent://<host>/c/<session_id>` deep link encoded into the share QR
 * code. The host (with port when non-default) is parsed from the same shareable
 * URL `getShareableSessionLink` resolves — so standalone and embedded (host-transformed)
 * origins agree on the same server the desktop shell's deep-link handler keys
 * off of (see `electron/src/deepLink.js`). The path is always basename-less
 * `/c/<id>` with optional `file` and `fullscreen` query parameters; the workspace
 * mount is server-determined and intentionally absent.
 */
function getDeepLink(
  sessionId: string,
  rebasePath: (path: string) => string,
  filePath?: string,
): string {
  const url = getShareableSessionLink(sessionId, rebasePath, filePath);
  const path = getSessionSharePath(sessionId, filePath);
  try {
    const { host } = new URL(url);
    return `omnigent://${host}${path}`;
  } catch {
    // Unparseable transform output: fall back to the current origin's host.
    return `omnigent://${window.location.host}${path}`;
  }
}

/** A share dialog's "Copy link" button: copies *link* and shows "Copied" for 2 s. */
export function ShareLinkCopyButton({
  link,
  label,
  componentId,
  onError,
}: {
  link: (rebasePath: (path: string) => string) => string;
  label: string;
  componentId: string;
  onError: (message: string | null) => void;
}) {
  const [copied, setCopied] = useState(false);
  const rebasePath = useRebasePath();
  useEffect(() => {
    if (!copied) return;
    const id = setTimeout(() => setCopied(false), 2000);
    return () => clearTimeout(id);
  }, [copied]);
  return (
    <Button
      variant="ghost"
      className="gap-1.5 text-primary"
      componentId={componentId}
      onClick={() => {
        onError(null);
        copyText(link(rebasePath)).then(
          () => setCopied(true),
          () => onError("Couldn’t copy the link."),
        );
      }}
    >
      {copied ? <CheckIcon className="size-3.5" /> : <LinkIcon className="size-3.5" />}
      {copied ? "Copied" : label}
    </Button>
  );
}

function CopyLinkButton({
  sessionId,
  filePath,
  beforeCopy,
  onError,
  disabled,
}: {
  sessionId: string;
  filePath?: string;
  beforeCopy?: () => Promise<void>;
  onError: (message: string | null) => void;
  disabled?: boolean;
}) {
  const [copied, setCopied] = useState(false);
  const rebasePath = useRebasePath();
  const label = filePath ? "Copy file link" : "Copy link";

  useEffect(() => {
    if (!copied) return;
    const id = setTimeout(() => setCopied(false), 2000);
    return () => clearTimeout(id);
  }, [copied]);

  const handleCopy = useCallback(async () => {
    const url = getShareableSessionLink(sessionId, rebasePath, filePath);
    setCopied(false);
    onError(null);
    const [clipboard, prepared] = await Promise.allSettled([copyText(url), beforeCopy?.()]);
    if (clipboard.status === "rejected") {
      console.warn("Failed to copy link to clipboard", clipboard.reason);
    }
    if (prepared.status === "rejected" && prepared.reason instanceof WorkspaceFilesNotSharedError) {
      // Workspace files went unshared after the dialog opened; trying again wouldn't help.
      onError(
        clipboard.status === "fulfilled"
          ? LINK_COPIED_FILES_NOT_SHARED_MESSAGE
          : WORKSPACE_FILES_NOT_SHARED_MESSAGE,
      );
      return;
    }
    if (prepared.status === "rejected") {
      console.warn("Failed to prepare file share", prepared.reason);
      // The sentence goes on after the reason, so its own full stop is dropped.
      const message = (prepared.reason as Error).message.replace(/\.$/, "");
      if (clipboard.status === "fulfilled") {
        onError(
          `Link copied, but file sharing failed: ${message}. Please try again before sharing this link.`,
        );
      } else {
        onError(`Could not copy the link, and file sharing failed: ${message}. Please try again.`);
      }
      return;
    }
    if (clipboard.status === "rejected") {
      if (filePath) {
        onError(
          "Could not copy the link. Every Viewer can now see this session's files. Please try copying again.",
        );
      } else {
        onError("Could not copy the link. Please try again or use the mobile QR code.");
      }
      return;
    }
    setCopied(true);
  }, [sessionId, rebasePath, filePath, beforeCopy, onError]);

  return (
    <Button
      variant="ghost"
      onClick={handleCopy}
      disabled={disabled}
      className="gap-1.5 text-primary"
      componentId="diagnostics.permissions.copy_link"
    >
      {copied ? <CheckIcon className="size-3.5" /> : <LinkIcon className="size-3.5" />}
      {copied ? "Copied!" : label}
    </Button>
  );
}

/**
 * A separate modal showing a QR code encoding the session's
 * `omnigent://<host>/c/<id>` deep link so a user can scan it with their phone
 * to open the session in the Omnigent app. The code is rendered on a fixed
 * white tile so it stays scannable regardless of the app's dark/light theme
 * (a dark-on-dark QR won't read). Error correction is bumped to M for
 * resilience against partial occlusion.
 */
function QrCodeDialog({
  sessionId,
  filePath,
  open,
  onOpenChange,
}: {
  sessionId: string;
  filePath?: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const rebasePath = useRebasePath();
  const deepLink = getDeepLink(sessionId, rebasePath, filePath);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-sm">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <QrCodeIcon className="size-4" />
            Open in mobile app
          </DialogTitle>
          <DialogDescription>
            {filePath
              ? "Scan with your phone's camera to open this file in the Omnigent app."
              : "Scan with your phone's camera to open this session in the Omnigent app."}
          </DialogDescription>
        </DialogHeader>
        <div className="flex justify-center">
          <div className="rounded-lg bg-white p-3">
            <QRCodeSVG
              value={deepLink}
              size={200}
              level="M"
              // White tile + explicit module colors keep the code scannable in dark
              // mode; the padding also serves as the QR quiet zone.
              bgColor="#ffffff"
              fgColor="#000000"
              aria-label={`QR code to open this ${filePath ? "file" : "session"} in the Omnigent app`}
            />
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            Close
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function GrantRow({
  permission,
  onRevoke,
  onChangeLevel,
  busy,
  levelDisabled,
  readOnly,
  levels,
  youLabel,
  commentSharingEnabled,
  wideLevel = false,
}: {
  permission: ShareGrant;
  onRevoke: (userId: string) => void;
  onChangeLevel: (userId: string, level: number) => void;
  busy: boolean;
  levelDisabled: boolean;
  readOnly: boolean;
  /** The levels the row offers, when the target names its own (a space). */
  levels?: readonly { value: number; label: string }[];
  /** Marks the viewer's own row. */
  youLabel?: string;
  commentSharingEnabled: boolean;
  /** Fits the longest level the dialog can show (a session's Commenter). */
  wideLevel?: boolean;
}) {
  const isOwner = permission.level === LEVEL_OWNER;
  // Manage is not grantable from a session's dialog, so a pre-existing manage
  // grant renders as a fixed label rather than a dropdown choice. Unlike the
  // owner row it can still be revoked.
  const isManage = permission.level === LEVEL_MANAGE && levels === undefined;
  // Read-only sharing mode: existing grants can't be re-leveled, so the level
  // shows as a fixed label (like owner/manage) — but the row stays revocable.
  const fixedLevel = isOwner || isManage || readOnly || (levels !== undefined && levels.length < 2);
  // A space's levels, and a session's Commenter, are longer words than a session's Read and Edit.
  const levelWidth = levels || wideLevel ? "w-32" : "w-28";
  // An automation's grants carry a display name; the ID follows when it differs.
  const name = permission.display_name ?? permission.user_id;

  return (
    <div className="flex items-center gap-2 rounded-md px-2 py-0.5 hover:bg-muted/50">
      {/* Tail truncation keeps the local part — the distinguishing half when
          every grantee shares one company domain — and the title tooltip
          carries the full id. */}
      <span className="flex-1 truncate text-ui" title={permission.user_id}>
        {name}
        {youLabel && <span className="ml-1 text-muted-foreground">({youLabel})</span>}
        {name !== permission.user_id && (
          <span className="ml-2 text-sm text-muted-foreground">{permission.user_id}</span>
        )}
      </span>
      {fixedLevel ? (
        <span
          className={cn("flex h-8 items-center px-3 text-ui text-muted-foreground", levelWidth)}
        >
          {levels?.find((level) => level.value === permission.level)?.label ??
            roleLabel(permission.level)}
        </span>
      ) : levels ? (
        <Select
          value={String(permission.level)}
          onValueChange={(v) => onChangeLevel(permission.user_id, parseInt(v, 10))}
          disabled={busy || levelDisabled}
        >
          <SelectTrigger
            className={cn("h-8", levelWidth)}
            aria-label={`Permission level for ${permission.user_id}`}
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent position="popper" align="start">
            {levels.map((level) => (
              <SelectItem key={level.value} value={String(level.value)}>
                {level.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      ) : (
        <RoleNativeSelect
          ariaLabel={`Permission level for ${permission.user_id}`}
          className={levelWidth}
          value={String(permission.level)}
          disabled={busy || levelDisabled}
          // Keep an existing comment grant's value renderable even after the server turns
          // comment sharing off.
          roles={SESSION_ROLES.filter(
            (role) =>
              role.value !== LEVEL_COMMENT ||
              commentSharingEnabled ||
              permission.level === LEVEL_COMMENT,
          )}
          onValueChange={(v) => onChangeLevel(permission.user_id, parseInt(v, 10))}
        />
      )}
      {isOwner ? (
        <span className="size-7 shrink-0" aria-hidden="true" />
      ) : (
        <Button
          variant="ghost"
          size="icon-sm"
          onClick={() => onRevoke(permission.user_id)}
          disabled={busy}
          className="shrink-0 text-muted-foreground hover:text-destructive"
          componentId="diagnostics.permissions.revoke"
          aria-label={`Revoke access for ${name}`}
        >
          <Trash2Icon className="size-3.5" />
        </Button>
      )}
    </div>
  );
}
