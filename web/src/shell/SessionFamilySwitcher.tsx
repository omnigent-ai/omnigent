import {
  CheckIcon,
  ChevronDownIcon,
  ListChevronsDownUpIcon,
  ListChevronsUpDownIcon,
  PlusIcon,
} from "lucide-react";
import { useMemo, type ReactNode } from "react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { Conversation } from "@/hooks/useConversations";
import { type Host, useHosts } from "@/hooks/useHosts";
import { useOptionalSidebarShow } from "@/hooks/useSidebarData";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import type { SidebarShowField } from "@/lib/sidebarViewPreferences";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import {
  SessionHarnessIcon,
  sessionLocationIcon,
  sessionLocationLabel,
  SessionMetaLine,
  SessionUpdatedLabel,
  sessionRepoName,
  useSessionBranch,
} from "./sessionRowMeta";
import { conversationDisplayLabel } from "./sidebarNav";

/**
 * The session title as a menu for switching between a session family's members, used
 * when the sidebar lists each family as one row. The menu draws the family the way the
 * sidebar does: the head with the family icon, its nested sessions indented on a line,
 * each with the details the sidebar is set to show.
 */
export function SessionFamilySwitcher({
  conversationId,
  title,
  members,
  canAddNestedAgent,
}: {
  /** The open session, a family's head or one of its nested sessions. */
  conversationId: string;
  /** The open session's display title. */
  title: string;
  /** The family, head first (see `useSessionFamilyRows`). */
  members: readonly Conversation[];
  /** Whether the viewer may add a nested agent to this family. */
  canAddNestedAgent: boolean;
}) {
  const serverInfo = useServerInfo();
  const addNestedAgent =
    canAddNestedAgent && serverInfo !== "loading" && serverInfo.sibling_sessions === true;
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={`${title}, switch between nested sessions`}
          data-testid="header-session-family-switcher"
          className={cn(
            "-mx-1 flex h-6 min-w-0 items-center gap-1.5 rounded px-1 text-left text-foreground",
            "hover:bg-muted/60 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring/60",
            "data-[state=open]:bg-muted/60",
          )}
        >
          <ListChevronsUpDownIcon aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
          <span className="min-w-0 truncate">{title}</span>
          <ChevronDownIcon aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="min-w-64 max-w-80">
        <SessionFamilyMenuRows conversationId={conversationId} members={members} />
        {addNestedAgent && (
          <>
            <DropdownMenuSeparator />
            <DropdownMenuItem asChild>
              <Link
                to={`/?sibling=${encodeURIComponent(conversationId)}`}
                data-testid="header-session-family-add"
                componentId="chat.header.session_family_add"
              >
                <PlusIcon className="size-3.5" />
                New nested agent
              </Link>
            </DropdownMenuItem>
          </>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** The family's items; mounted only while the menu is open, so hosts load only then. */
function SessionFamilyMenuRows({
  conversationId,
  members,
}: {
  conversationId: string;
  members: readonly Conversation[];
}) {
  const show = useOptionalSidebarShow();
  const { data: hosts = [] } = useHosts({
    includeSandbox: true,
    enabled: show.includes("environment"),
  });
  const hostsById = useMemo(
    () => new Map(hosts.map((host) => [host.host_id, host] as const)),
    [hosts],
  );
  const [head, ...nested] = members;
  return (
    <>
      <SessionFamilyMenuItem
        member={head}
        current={head.id === conversationId}
        show={show}
        hostsById={hostsById}
        icon={<ListChevronsDownUpIcon aria-hidden className="size-3.5" />}
        stem={nested.length > 0}
      />
      {nested.length > 0 && (
        // Nested sessions branch off a line under the head's icon, as in the sidebar.
        <div className="ml-6">
          {nested.map((member, index) => (
            <SessionFamilyMenuItem
              key={member.id}
              member={member}
              current={member.id === conversationId}
              show={show}
              hostsById={hostsById}
              branch={index === nested.length - 1 ? "last" : "middle"}
            />
          ))}
        </div>
      )}
    </>
  );
}

/** A nested item's place on the family line: the last one ends it at its middle. */
type FamilyBranch = "middle" | "last";

function SessionFamilyMenuItem({
  member,
  current,
  show,
  hostsById,
  icon,
  stem = false,
  branch,
}: {
  member: Conversation;
  current: boolean;
  /** The details the sidebar shows on each row; the family shares one project, so it's left out. */
  show: readonly SidebarShowField[];
  hostsById: ReadonlyMap<string, Host>;
  icon?: ReactNode;
  /** Start the family line just under this item's icon. */
  stem?: boolean;
  branch?: FamilyBranch;
}) {
  const branchName = useSessionBranch(member, show.includes("branch"));
  const environment = show.includes("environment")
    ? {
        icon: sessionLocationIcon(member, hostsById),
        label: sessionLocationLabel(member, hostsById),
      }
    : null;
  const repo = show.includes("repo") ? sessionRepoName(member) : null;
  return (
    <DropdownMenuItem asChild>
      <Link
        to={`/c/${member.id}`}
        aria-current={current ? "page" : undefined}
        data-testid="header-session-family-item"
        componentId="chat.header.session_family_item"
        className={cn(current && "bg-muted/60")}
      >
        {stem && (
          <span
            aria-hidden
            className="pointer-events-none absolute top-[calc(50%+13px)] bottom-0 left-[13px] w-px bg-muted-foreground/40"
          />
        )}
        {branch && (
          <>
            <span
              aria-hidden
              className={cn(
                "pointer-events-none absolute top-0 -left-[11px] w-px bg-muted-foreground/40",
                branch === "last" ? "bottom-1/2" : "bottom-0",
              )}
            />
            <span
              aria-hidden
              className="pointer-events-none absolute top-1/2 -left-[11px] h-px w-[9px] bg-muted-foreground/40"
            />
          </>
        )}
        {icon}
        {show.includes("harness") && (
          <span className="flex size-4 shrink-0 items-center justify-center">
            <SessionHarnessIcon
              conversation={member}
              testId="header-session-family-harness"
              withFallback
            />
          </span>
        )}
        <span className="flex min-w-0 flex-1 flex-col">
          <span className="truncate">{conversationDisplayLabel(member)}</span>
          <SessionMetaLine
            project={null}
            environment={environment}
            repo={repo}
            branch={branchName}
          />
        </span>
        {show.includes("updated") && (
          <span className="shrink-0 text-sm text-muted-foreground">
            <SessionUpdatedLabel updatedAt={member.updated_at} />
          </span>
        )}
        {current && <CheckIcon aria-hidden className="size-3.5" />}
      </Link>
    </DropdownMenuItem>
  );
}
