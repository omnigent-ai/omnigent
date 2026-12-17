import { useEffect, useSyncExternalStore, type ReactNode } from "react";
import { skipToken, useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { FactoryApprovalPolicyEditor } from "./FactoryApprovalPolicyEditor";
import { sharingUnsupported } from "./FactoryShareDialog";
import { Button } from "@/components/ui/button";
import {
  factoryKeys,
  factorySharesKey,
  listFactoryShares,
  listIdentities,
  type FactorySettings,
  type FactoryLandingProfile,
} from "@/lib/factoryApi";
import { LEVEL_EDIT, LEVEL_MANAGE } from "@/lib/permissionsApi";
import { ApiError } from "@/lib/sessionsApi";
import { BadgeCheckIcon, FileTextIcon, LinkIcon, Settings2Icon } from "lucide-react";
import { toast } from "sonner";
import { copyText } from "@/lib/clipboard";
import { isEndStage } from "@/lib/factoryStages";
import { StageIcon } from "./FactoryStageAppearance";
import { useLocation, useRebasePath } from "@/lib/routing";
import { getShareableAppLink } from "@/lib/shareLink";
import { FactoryBoardReadersField } from "./FactoryBoardReadersField";
import { FactoryWorkRulesEditor, workRuleSignOffs } from "./FactoryWorkRulesEditor";
import { FactoryHelperLimitField } from "./FactoryHelperLimitField";
import { FactorySessionDefaults } from "./FactorySessionDefaults";
import { AttentionCount } from "./FactoryAttentionBadges";
import { pendingProposalsLabel, usePendingMandateProposals } from "./usePendingMandateProposals";

export type RulesSectionKey = "mandate" | "stages" | "approvals" | "team" | "people" | "advanced";

function denied(error: unknown) {
  return error instanceof ApiError && [401, 403, 404].includes(error.status);
}
function Section({
  title,
  edit,
  children,
}: {
  title: string;
  edit?: { label: string; open: () => void; badge?: ReactNode };
  children: ReactNode;
}) {
  return (
    <section aria-label={title} className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-lg font-medium">{title}</h3>
        {edit && (
          <Button size="sm" variant="outline" onClick={edit.open}>
            {edit.label}
            {edit.badge}
          </Button>
        )}
      </div>
      <div className="space-y-3 rounded-2xl border border-border/60 bg-background p-4 shadow-sm">
        {children}
      </div>
    </section>
  );
}
function profile(value: FactoryLandingProfile | null | undefined) {
  if (value === undefined) return "Not available yet";
  if (value === null) return "Not configured; no landing allowance is configured";
  return `${value.allowed ? "Allowed" : "Not allowed"}; configured requirements: ${(value.requires ?? []).join(", ")}`;
}

/** Existing settings plus bounded roster/share pages; never a resolved policy engine. */
export function FactoryRulesOverview({
  projectId,
  settings,
  owner,
  active,
  onMandate,
  onTeam,
  onStages,
  onShare,
  onSettings,
  selected,
}: {
  projectId: string;
  settings: FactorySettings;
  owner: boolean;
  active: boolean;
  onMandate: () => void;
  onTeam: () => void;
  onStages?: () => void;
  onShare: () => void;
  onSettings?: () => void;
  selected: RulesSectionKey;
}) {
  const client = useQueryClient();
  const { pathname } = useLocation();
  const rebasePath = useRebasePath();
  const refusalKey = ["factory", projectId, "rules-refused"] as const;
  const refusal = useQuery({
    queryKey: refusalKey,
    queryFn: skipToken,
    initialData: false,
    gcTime: Infinity,
  });
  const sharesRefusalKey = ["factory", projectId, "rules-shares-refused"] as const;
  const sharesRefusal = useQuery<"unsupported" | "denied" | null>({
    queryKey: sharesRefusalKey,
    queryFn: skipToken,
    initialData: null,
    gcTime: Infinity,
  });
  const identitiesKey = [...factoryKeys.identities(projectId), "rules"] as const;
  const manage = settings.permission_level >= LEVEL_MANAGE;
  const pendingProposals = usePendingMandateProposals(
    projectId,
    active && manage && !refusal.data,
    settings.beta_available === true,
  );
  // Observe Team's cache without changing its query function or starting a read.
  const teamError = useSyncExternalStore(
    (changed) => client.getQueryCache().subscribe(changed),
    () => client.getQueryState(factoryKeys.identities(projectId))?.error,
    () => undefined,
  );
  async function read<T>(fetch: () => Promise<T>, sharing = false): Promise<T> {
    try {
      return await fetch();
    } catch (error) {
      if (!sharing && denied(error)) client.setQueryData(refusalKey, true);
      throw error;
    }
  }
  const options = {
    retry: false,
    staleTime: 30_000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  } as const;
  const identities = useInfiniteQuery({
    ...options,
    queryKey: identitiesKey,
    queryFn:
      active && !refusal.data
        ? ({ pageParam, signal }) =>
            read(() => listIdentities(projectId, { after: pageParam, signal }))
        : skipToken,
    initialPageParam: null as string | null,
    getNextPageParam: (page, _pages, _last, cursors) =>
      page.next_cursor && !cursors.includes(page.next_cursor) ? page.next_cursor : undefined,
  });
  const shares = useInfiniteQuery({
    ...options,
    queryKey: factorySharesKey(projectId),
    queryFn:
      active && manage && !refusal.data && !sharesRefusal.data
        ? ({ pageParam }) => read(() => listFactoryShares(projectId, pageParam), true)
        : skipToken,
    initialPageParam: null as string | null,
    getNextPageParam: (page, _pages, _last, cursors) =>
      page.next_cursor && !cursors.includes(page.next_cursor) ? page.next_cursor : undefined,
  });
  const refused = refusal.data || denied(identities.error) || denied(teamError);
  const shareUnsupported = manage && sharingUnsupported(shares.error);
  const shareDenied = manage && denied(shares.error) && !shareUnsupported;
  useEffect(() => {
    if ((!shareDenied && !shareUnsupported) || sharesRefusal.data) return;
    client.setQueryData(
      ["factory", projectId, "rules-shares-refused"],
      shareUnsupported ? "unsupported" : "denied",
    );
    void client.cancelQueries({ queryKey: factorySharesKey(projectId) });
    if (shareDenied) void client.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
  }, [shareDenied, shareUnsupported, sharesRefusal.data, client, projectId]);
  useEffect(() => {
    if (!refused) return;
    client.setQueryData(["factory", projectId, "rules-refused"], true);
    void client.cancelQueries({ queryKey: factoryKeys.identities(projectId) });
    void client.cancelQueries({ queryKey: factorySharesKey(projectId) });
  }, [refused, client, projectId]);
  if (refused)
    return active ? (
      <p role="status">Rules are unavailable. Reload the page to check access again.</p>
    ) : null;
  const pages = identities.isError ? [] : (identities.data?.pages ?? []);
  const roles = [
    ...new Map(pages.flatMap((page) => page.data).map((role) => [role.id, role])).values(),
  ];
  const head = pages[0];
  const name = (id: string) => roles.find((role) => role.id === id)?.name ?? id;
  const reviewers =
    head?.reviewer_identity_ids ??
    (head?.reviewer_identity_id ? [head.reviewer_identity_id] : undefined);
  const work = [1, 2].includes(settings.work_rules?.format ?? 0) ? settings.work_rules : undefined;
  function copyProjectUrl() {
    const url = getShareableAppLink(
      pathname,
      rebasePath,
      new URLSearchParams({ tab: "rules", rules_section: "people" }),
    );
    void copyText(url).then(
      () => toast.success("Link copied"),
      () => toast.error("Couldn't copy the link", { description: url }),
    );
  }
  return (
    <div className="space-y-4 text-sm">
      <div hidden={selected !== "mandate"}>
        <Section
          title="Mandate"
          edit={
            manage
              ? {
                  label: "Edit mandate",
                  open: onMandate,
                  badge: (
                    <AttentionCount
                      count={pendingProposals}
                      label={pendingProposalsLabel(pendingProposals)}
                    />
                  ),
                }
              : undefined
          }
        >
          <h4 className="flex items-center gap-3 font-medium">
            <FileTextIcon aria-hidden className="size-5 text-brand-accent" />
            Agent instructions
          </h4>
          <p className="whitespace-pre-wrap break-words">
            {typeof settings.mandate !== "string"
              ? "Not available yet"
              : settings.mandate || "No mandate configured."}
          </p>
        </Section>
      </div>
      <div hidden={selected !== "stages"}>
        <Section
          title="Stages"
          edit={
            settings.permission_level >= LEVEL_EDIT && onStages
              ? { label: "Edit stages", open: onStages }
              : undefined
          }
        >
          <ol className="divide-y divide-border/60">
            {settings.stages.stages.map((stage) => (
              <li key={stage.id} className="flex gap-3 py-4 first:pt-0 last:pb-0">
                <StageIcon stage={stage} className="mt-1 size-5" />
                <div className="min-w-0 flex-1 space-y-2">
                  <div className="flex flex-wrap items-center gap-2 font-medium">
                    {stage.name}
                    {stage.id === settings.review_stage && (
                      <span className="rounded-full bg-muted px-2 py-0.5 text-xs">
                        Review stage
                      </span>
                    )}
                    {isEndStage(settings.stages.stages, stage) && (
                      <span className="rounded-full bg-muted px-2 py-0.5 text-xs">
                        Ends · {stage.outcome === "cancelled" ? "Cancelled" : "Done"}
                      </span>
                    )}
                  </div>
                  <p className="whitespace-pre-wrap break-words text-muted-foreground">
                    {stage.instructions}
                  </p>
                </div>
              </li>
            ))}
          </ol>
          {settings.review_stage === undefined && <p>Review stage: Not available yet</p>}
          {settings.review_stage === null && <p>Review stage: None configured</p>}
        </Section>
      </div>
      <div hidden={selected !== "approvals"} className="space-y-4">
        <h3 className="text-lg font-medium">Who approves what</h3>
        <FactoryApprovalPolicyEditor
          projectId={projectId}
          owner={owner}
          active={active && selected === "approvals"}
          available={settings.approval_policy_available === true}
        />
        {work?.format === 2 ? (
          <Section title="Configured approval policy">
            <p>
              {work.requirements?.length
                ? "Requirements apply only under the conditions below."
                : "Explicitly empty requirements: no approvals are required."}
            </p>
            <p>
              Only the project owner edits this policy. Ordinary ticket labels do not count as
              grants.
            </p>
            {work.approvals?.map((approval) => (
              <div key={approval.id} className="border-t pt-2">
                <p className="font-medium">
                  {approval.name} ({approval.id})
                </p>
                <p>
                  Scope:{" "}
                  {approval.scope === "ticket"
                    ? "Whole ticket, without a Git commit"
                    : "Specific deliverable revision"}
                </p>
                <p>
                  Owner {approval.authority.owner_included ? "included" : "excluded"}; named
                  members: {approval.authority.member_ids.join(", ") || "none"}; exact human roles:{" "}
                  {approval.authority.project_roles.join(", ") || "none"} (excluding owner).
                </p>
              </div>
            ))}
            {work.requirements?.map((row) => (
              <p key={row.id}>
                {row.approval_id}: kinds {row.when.kinds.join(", ") || "any"}; risk {row.when.risk};
                requester {row.when.requesters.join(", ") || "any"}.
              </p>
            ))}
            <p>
              The ticket approval view shows applicable requirements, trusted giver and revision,
              and reasons an action is unavailable.
            </p>
          </Section>
        ) : (
          <>
            <p className="text-muted-foreground">
              Effective sign-off policy: Not available yet. The configured requirements below do not
              resolve the policy for an individual ticket.
            </p>
            <dl className="grid gap-4 @min-[36rem]/rules:grid-cols-2">
              {workRuleSignOffs.map(({ name: title, label }) => (
                <div
                  key={label}
                  className="space-y-4 rounded-2xl border border-border/60 bg-background p-4 shadow-sm"
                >
                  <dt className="flex items-center gap-3 font-medium">
                    <BadgeCheckIcon aria-hidden className="size-5 text-brand-accent" />
                    {title}
                  </dt>
                  <dd className="rounded-lg bg-muted/40 p-3">
                    Ticket label: <code>{label}</code>
                  </dd>
                  <dd className="text-muted-foreground">
                    See the configured landing requirements for when this sign-off is needed.
                  </dd>
                </div>
              ))}
            </dl>
            <details className="rounded-2xl border border-border/60 p-4 shadow-sm">
              <summary className="cursor-pointer text-muted-foreground">Ticket labels</summary>
              <p className="mt-2">Each sign-off is recorded as a label on its ticket.</p>
            </details>
            <Section title="Product approvers">
              <p>Product-approver configuration is not available yet in these settings.</p>
            </Section>
            <Section title="Ticket kinds and configured work rules">
              <p className="text-muted-foreground">
                Configured values only. This view does not calculate filing permissions, landing
                decisions or the effective sign-off policy for a ticket.
              </p>
              {owner && work && !settings.work_rules_error && (
                <FactoryWorkRulesEditor
                  key={projectId}
                  projectId={projectId}
                  rules={work}
                  active={active && selected === "approvals"}
                />
              )}
              {!work ? (
                <p>
                  {settings.work_rules_error
                    ? owner
                      ? settings.work_rules_error
                      : "Stored work rules are invalid. Ask the project owner to repair them."
                    : "Work rules are not available on this server."}
                </p>
              ) : (
                work.kinds.map((kind) => (
                  <div key={kind.id} className="space-y-1 border-t pt-3">
                    <h4 className="font-medium">
                      {kind.name}{" "}
                      <span className="font-normal text-muted-foreground">({kind.id})</span>
                    </h4>
                    <p>
                      Filing:{" "}
                      {kind.file_by === "owner"
                        ? "Owner"
                        : kind.file_by === "existing_editors"
                          ? "Existing Editors"
                          : "Not available yet"}
                    </p>
                    <p className="whitespace-pre-wrap">
                      {kind.start?.instructions === undefined
                        ? "Start guidance: Not available yet"
                        : kind.start.instructions || "No start guidance configured."}
                    </p>
                    <p>Owner landing profile (configured): {profile(kind.land?.owner)}</p>
                    <p>Non-owner landing profile (configured): {profile(kind.land?.non_owner)}</p>
                  </div>
                ))
              )}
            </Section>
          </>
        )}
        <Section
          title="Reviewers, roles and routing"
          edit={manage ? { label: "Edit team and routing", open: onTeam } : undefined}
        >
          {identities.isError ? (
            <p role="status">
              Roles are not available.{" "}
              <Button variant="outline" size="sm" onClick={() => void identities.refetch()}>
                Retry roles
              </Button>
            </p>
          ) : identities.isPending ? (
            <p role="status">Loading roles…</p>
          ) : (
            <>
              <p>Loaded roles only; additional pages may contain more names.</p>
              <ul className="list-inside list-disc">
                {roles.map((role) => (
                  <li key={role.id}>
                    {role.name}
                    {role.is_lead ? " · Lead" : ""}
                    {role.retired ? " · Retired" : ""}
                  </li>
                ))}
              </ul>
              <p>
                Router:{" "}
                {head?.router_identity_id === undefined
                  ? "Not available yet"
                  : head.router_identity_id === null
                    ? "Not configured"
                    : name(head.router_identity_id)}
              </p>
              <p>
                Ordered reviewers:{" "}
                {reviewers
                  ? reviewers.map(name).join(" → ") || "None configured"
                  : head?.reviewer_identity_id === null
                    ? "None configured"
                    : "Not available yet"}
              </p>
              {identities.hasNextPage && (
                <Button
                  variant="outline"
                  size="sm"
                  disabled={!active || identities.isFetching}
                  onClick={() => void identities.fetchNextPage()}
                >
                  Load more roles
                </Button>
              )}
            </>
          )}
          <p className="text-muted-foreground">
            Full role instructions stay in Team. Owners and Managers can change reviewers.
          </p>
          {!manage && (
            <Button variant="outline" size="sm" onClick={onTeam}>
              Open Team
            </Button>
          )}
        </Section>
      </div>
      <div hidden={selected !== "people"} className="space-y-4">
        <Section
          title="Ownership & access"
          edit={manage ? { label: "Edit access", open: onShare } : undefined}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h4 className="font-medium">Sharing</h4>
            <Button size="sm" variant="ghost" onClick={copyProjectUrl}>
              <LinkIcon aria-hidden />
              Copy URL
            </Button>
          </div>
          <p>
            {owner ? "You own this project." : "You do not own this project."} Your access:{" "}
            {owner
              ? "Owner"
              : (({ 1: "Viewer", 2: "Editor", 3: "Manager", 4: "Owner" } as Record<number, string>)[
                  settings.permission_level
                ] ?? "Not available yet")}
            .
          </p>
          {!manage ? (
            <p>Only a Manager or the owner can view shared access.</p>
          ) : sharesRefusal.data || shareDenied || shareUnsupported ? (
            <p role="status">
              {sharesRefusal.data === "unsupported" || shareUnsupported
                ? "Shared access is not available on this server."
                : "Shared access is unavailable. Reload the page to check access again."}
            </p>
          ) : shares.isError ? (
            <p role="status">
              Shared access is not available.{" "}
              <Button variant="outline" size="sm" onClick={() => void shares.refetch()}>
                Retry access
              </Button>
            </p>
          ) : shares.isPending ? (
            <p role="status">Loading shared access…</p>
          ) : (
            <>
              <p>The owner has implicit access and is not listed here.</p>
              {shares.data?.pages.some((page) => page.data.length > 0) ? (
                <>
                  <p>Explicit shared-access grants:</p>
                  <ul>
                    {shares.data.pages
                      .flatMap((page) => page.data)
                      .map((share) => (
                        <li key={share.user_id}>
                          {share.user_id} · {share.level}
                        </li>
                      ))}
                  </ul>
                </>
              ) : (
                <p>
                  {shares.hasNextPage ? "No explicit shares loaded yet." : "No explicit shares."}
                </p>
              )}
              {shares.hasNextPage && (
                <Button
                  variant="outline"
                  size="sm"
                  disabled={!active || shares.isFetching}
                  onClick={() => void shares.fetchNextPage()}
                >
                  Load more access
                </Button>
              )}
            </>
          )}
          {owner && (
            <div className="space-y-3 border-t border-border/60 pt-3">
              <h4 className="font-medium">Other projects' Leads that may read this board</h4>
              <p className="text-muted-foreground">
                A listed project's Lead may read this board's tickets, comments and stages, never
                its chats, files or mandate. Anyone with access to a listed project may see what its
                Lead reads here. The reading session still needs access to this project.
              </p>
              {settings.board_readers ? (
                <FactoryBoardReadersField
                  key={projectId}
                  projectId={projectId}
                  readers={settings.board_readers}
                />
              ) : (
                <p>Board readers: Not available yet</p>
              )}
            </div>
          )}
        </Section>
      </div>
      <div hidden={selected !== "advanced"}>
        <Section title="Advanced">
          <div className="flex flex-wrap items-center gap-3">
            <Settings2Icon aria-hidden className="size-5 text-brand-accent" />
            <div className="min-w-0 flex-1">
              <h4 className="font-medium">Session defaults</h4>
              <p className="text-muted-foreground">
                Host, working directory, worktree, agent, model and effort for new sessions.
              </p>
            </div>
            {onSettings && (
              <Button variant="outline" size="sm" onClick={onSettings}>
                Session defaults…
              </Button>
            )}
          </div>
          {!onSettings && manage && (
            <FactorySessionDefaults
              projectId={projectId}
              enabled={active && selected === "advanced"}
            />
          )}
          {!onSettings && !manage && (
            <p className="text-muted-foreground">
              Session defaults are read-only. Managers can change model and effort; only the owner
              can change where and what runs as them.
            </p>
          )}
          {settings.max_concurrent_helpers !== undefined && (
            <div className="space-y-3 border-t border-border/60 pt-3">
              <h4 className="font-medium">Helpers per role</h4>
              {manage ? (
                <FactoryHelperLimitField
                  projectId={projectId}
                  limit={settings.max_concurrent_helpers}
                />
              ) : (
                <p className="text-muted-foreground">
                  Roles are asked to run at most {settings.max_concurrent_helpers} helper sessions
                  at once. Managers can change this.
                </p>
              )}
            </div>
          )}
        </Section>
      </div>
    </div>
  );
}
