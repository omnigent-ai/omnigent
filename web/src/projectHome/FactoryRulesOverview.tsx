import { useEffect, useSyncExternalStore, type ReactNode } from "react";
import { skipToken, useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { FACTORY_SHARE_LEVEL_LABELS, sharingUnsupported } from "./FactoryShareDialog";
import { Button } from "@/components/ui/button";
import { FilePathAwareMessageResponse } from "@/components/blocks/ChatMarkdown";
import { MANDATE_PREVIEW_CLASS } from "./mandateText";
import {
  factoryKeys,
  factorySharesKey,
  listFactoryShares,
  type FactorySettings,
} from "@/lib/factoryApi";
import { grantCovers, LEVEL_EDIT, LEVEL_MANAGE } from "@/lib/permissionsApi";
import { ApiError } from "@/lib/sessionsApi";
import { FileTextIcon, LinkIcon, Settings2Icon } from "lucide-react";
import { toast } from "sonner";
import { copyText } from "@/lib/clipboard";
import { isEndStage } from "@/lib/factoryStages";
import { StageIcon } from "./FactoryStageAppearance";
import { useLocation, useRebasePath } from "@/lib/routing";
import { getShareableAppLink } from "@/lib/shareLink";
import { FactoryBoardReadersField } from "./FactoryBoardReadersField";
import { FactoryAccessRow } from "./FactoryAccessRow";
import { FactoryApprovalRules } from "./FactoryApprovalRules";
import { FactoryWorkRulesEditor } from "./FactoryWorkRulesEditor";
import { FactoryHelperLimitField } from "./FactoryHelperLimitField";
import { FactoryOptInField } from "./FactoryOptInField";
import { FactorySessionDefaults } from "./FactorySessionDefaults";
import { AttentionCount } from "./FactoryAttentionBadges";
import { pendingProposalsLabel, usePendingMandateProposals } from "./usePendingMandateProposals";

export type RulesSectionKey =
  "mandate" | "stages" | "kinds" | "approvals" | "team" | "people" | "advanced";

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
/** Existing settings plus bounded share pages; never a resolved policy engine. */
export function FactoryRulesOverview({
  projectId,
  settings,
  owner,
  creatorControls,
  active,
  onMandate,
  onStages,
  onShare,
  onSettings,
  selected,
}: {
  projectId: string;
  settings: FactorySettings;
  owner: boolean;
  creatorControls: boolean;
  active: boolean;
  onMandate: () => void;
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
  // A Comment grant's raw level is above Manage's, so rank levels rather than compare them.
  const manage = grantCovers(settings.permission_level, LEVEL_MANAGE);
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
  const options = {
    retry: false,
    staleTime: 30_000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  } as const;
  const shares = useInfiniteQuery({
    ...options,
    queryKey: factorySharesKey(projectId),
    queryFn:
      active && manage && !refusal.data && !sharesRefusal.data
        ? ({ pageParam }) => listFactoryShares(projectId, pageParam)
        : skipToken,
    initialPageParam: null as string | null,
    getNextPageParam: (page, _pages, _last, cursors) =>
      page.next_cursor && !cursors.includes(page.next_cursor) ? page.next_cursor : undefined,
  });
  const refused = refusal.data || denied(teamError);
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
      <p role="status">Config is unavailable. Reload the page to check access again.</p>
    ) : null;
  const sharedPeople = shares.data?.pages.flatMap((page) => page.data) ?? [];
  // Deprecated format-2 response support; remove in 0.30.0.
  const work = [2, 3].includes(settings.work_rules?.format ?? 0) ? settings.work_rules : undefined;
  const approvals = work?.approvals;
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
          <div className="max-h-[55dvh] overflow-y-auto break-words">
            {typeof settings.mandate === "string" && settings.mandate.trim() ? (
              <FilePathAwareMessageResponse
                mode="static"
                breaks
                literalHtml
                className={MANDATE_PREVIEW_CLASS}
              >
                {settings.mandate}
              </FilePathAwareMessageResponse>
            ) : (
              <p>
                {typeof settings.mandate !== "string"
                  ? "Not available yet"
                  : "No mandate configured."}
              </p>
            )}
          </div>
        </Section>
      </div>
      <div hidden={selected !== "stages"}>
        <Section
          title="Stages"
          edit={
            grantCovers(settings.permission_level, LEVEL_EDIT) && onStages
              ? { label: "Edit stages", open: onStages }
              : undefined
          }
        >
          <ol className="divide-y divide-border/60">
            {settings.stages.stages.map((stage) => (
              <li key={stage.id} className="py-4 first:pt-0 last:pb-0">
                <div className="min-w-0 flex-1 space-y-2">
                  <div className="flex flex-wrap items-center gap-2 font-medium">
                    <StageIcon stage={stage} className="size-5" />
                    <span>{stage.name}</span>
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
                  <p className="pl-7 whitespace-pre-wrap break-words text-muted-foreground">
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
      <div hidden={selected !== "kinds"} className="space-y-4">
        <Section title="Ticket kinds">
          <p className="text-muted-foreground">
            Classify tickets and give agents optional instructions. Tickets can have no kind.
          </p>
          {!work ? (
            <p>
              {settings.work_rules_error
                ? owner
                  ? settings.work_rules_error
                  : "Stored work rules are invalid. Ask the project owner to repair them."
                : "Work rules are not available on this server."}
            </p>
          ) : (
            <FactoryWorkRulesEditor
              key={projectId + String(manage)}
              projectId={projectId}
              rules={work}
              canEdit={(owner || manage) && !!settings.work_rules_fingerprint}
              limitReached={settings.kind_limit_reached}
              slots={settings.kind_slots_available}
              fingerprint={settings.work_rules_fingerprint}
            />
          )}
        </Section>
      </div>
      <div hidden={selected !== "approvals"} className="space-y-4">
        <Section title="Approvals">
          {work && approvals ? (
            <FactoryApprovalRules
              stages={settings.stages.stages}
              key={projectId + String(creatorControls)}
              projectId={projectId}
              work={work}
              rules={approvals}
              labelFilters={settings.approval_label_filters === true}
              people={{
                supported: settings.approval_delegation === true,
                members:
                  refused || sharesRefusal.data || shares.isError
                    ? []
                    : sharedPeople
                        .filter((person) => person.level === "editor" || person.level === "manager")
                        .map((person) => person.user_id),
                unavailable: !!(refused || sharesRefusal.data || shares.isError),
                loading: shares.isFetching,
                loadMore:
                  active &&
                  shares.hasNextPage &&
                  !shares.isFetching &&
                  !refused &&
                  !sharesRefusal.data &&
                  !shares.isError
                    ? () => void shares.fetchNextPage()
                    : undefined,
              }}
              template={settings.software_template}
              limits={settings.approval_limits}
              fingerprint={creatorControls ? settings.work_rules_fingerprint : undefined}
            />
          ) : (
            <p className="text-muted-foreground">
              Effective approval policy: Not available yet. Check the ticket for current
              requirements.
            </p>
          )}
        </Section>
      </div>
      <div hidden={selected !== "people"} className="space-y-4">
        <Section
          title="Ownership & access"
          edit={manage ? { label: "Share", open: onShare } : undefined}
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
              : ((
                  { 1: "Viewer", 2: "Editor", 3: "Manager", 4: "Owner", 5: "Commenter" } as Record<
                    number,
                    string
                  >
                )[settings.permission_level] ?? "Not available yet")}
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
              {sharedPeople.length > 0 ? (
                <ul
                  aria-label="People with access"
                  className="flex max-h-48 flex-col gap-2 overflow-y-auto rounded-lg border border-border/60 p-3"
                >
                  {sharedPeople.map((share) => (
                    <li key={share.user_id}>
                      <FactoryAccessRow
                        id={share.user_id}
                        trailing={
                          <span className="shrink-0 text-muted-foreground">
                            {FACTORY_SHARE_LEVEL_LABELS[share.level]}
                          </span>
                        }
                      />
                    </li>
                  ))}
                </ul>
              ) : (
                <p>
                  {shares.hasNextPage
                    ? "Sharing details are incomplete."
                    : "Not shared with anyone."}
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
          {creatorControls && (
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
                  active={active && selected === "people"}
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
                {onSettings
                  ? "Host, working directory, worktree, agent, model and effort for new sessions."
                  : "Model and effort for new sessions."}
              </p>
            </div>
            {onSettings && (
              <Button variant="outline" size="sm" onClick={onSettings}>
                Session defaults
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
              Session defaults are read-only. The project owner or a Manager can change them.
            </p>
          )}
          {!onSettings && creatorControls && active && selected === "advanced" && (
            <FactoryOptInField projectId={projectId} />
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
