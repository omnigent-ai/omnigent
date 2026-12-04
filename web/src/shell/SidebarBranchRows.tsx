import { useState, type MouseEvent } from "react";

import { RunningDot } from "@/components/RunningDot";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import type { ProjectIdentityBranch } from "@/lib/projectsApi";

import {
  SIDEBAR_ACTIVE_HIGHLIGHT,
  SIDEBAR_FAMILY_LINE,
  SIDEBAR_HOVER_HIGHLIGHT,
  SIDEBAR_ROW,
} from "./sidebarStyles";

/** Branches shown under a role before the rest fold into "+N more". */
export const VISIBLE_BRANCHES = 3;

/** Every listed branch's session id, so the folder doesn't also list them as sessions. */
export function branchSessionIds(
  byMainSession: ReadonlyMap<string, { branches: readonly ProjectIdentityBranch[] }>,
): Set<string> {
  return new Set(
    [...byMainSession.values()].flatMap(({ branches }) => branches.map((b) => b.session_id)),
  );
}

/** A branch's name under its role, e.g. "Lead · 01". */
export function branchName(role: string, number: number): string {
  return `${role} · ${String(number).padStart(2, "0")}`;
}

/** A role's live branches, nested under its row in a project's Team group. */
export function SidebarBranchRows({
  role,
  branches,
  activeConversationId,
  onClick,
}: {
  role: string;
  branches: readonly ProjectIdentityBranch[];
  activeConversationId?: string | null;
  onClick?: (event: MouseEvent<HTMLAnchorElement>) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  if (branches.length === 0) return null;
  const shown = expanded ? branches : branches.slice(0, VISIBLE_BRANCHES);
  const hidden = branches.length - shown.length;
  const nested = "group relative ml-6";
  return (
    <>
      {shown.map((branch) => {
        const name = branchName(role, branch.number);
        const active = branch.session_id === activeConversationId;
        return (
          <li key={branch.session_id} className={nested} data-sibling-session="true">
            <span aria-hidden="true" className={SIDEBAR_FAMILY_LINE} />
            <Link
              to={`/c/${branch.session_id}`}
              onClick={onClick}
              title={branch.title ? `${name} — ${branch.title}` : name}
              data-testid="sidebar-branch-row"
              aria-current={active ? "page" : undefined}
              className={cn(
                SIDEBAR_ROW,
                "flex w-full min-w-0 items-center",
                active ? SIDEBAR_ACTIVE_HIGHLIGHT : SIDEBAR_HOVER_HIGHLIGHT,
              )}
            >
              <span className="shrink-0">{name}</span>
              {branch.title && (
                <span className="min-w-0 truncate text-muted-foreground">{branch.title}</span>
              )}
              {branch.merging && (
                <span
                  className="ml-auto shrink-0 rounded-full bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground"
                  data-testid="sidebar-branch-merging"
                  title="Waiting for the role to decide on this branch's working state"
                >
                  Merging
                </span>
              )}
              {branch.busy && (
                <RunningDot className={cn("size-2 shrink-0", !branch.merging && "ml-auto")} />
              )}
            </Link>
          </li>
        );
      })}
      {hidden > 0 && (
        <li className={nested} data-sibling-session="true">
          <span aria-hidden="true" className={SIDEBAR_FAMILY_LINE} />
          <button
            type="button"
            className={cn(
              SIDEBAR_ROW,
              SIDEBAR_HOVER_HIGHLIGHT,
              "w-full text-left text-muted-foreground",
            )}
            data-testid="sidebar-branch-more"
            onClick={() => setExpanded(true)}
          >
            +{hidden} more
          </button>
        </li>
      )}
    </>
  );
}
