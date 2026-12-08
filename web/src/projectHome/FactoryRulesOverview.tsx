import { useEffect, useSyncExternalStore, type ReactNode } from "react";
import { skipToken, useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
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

function denied(error: unknown) {
  return error instanceof ApiError && [401, 403, 404].includes(error.status);
}
function Section({
  title,
  edit,
  children,
}: {
  title: string;
  edit?: { label: string; open: () => void };
  children: ReactNode;
}) {
  return (
    <section aria-label={title} className="space-y-3 rounded-lg border p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="font-medium">{title}</h3>
        {edit && (
          <Button size="sm" variant="outline" onClick={edit.open}>
            {edit.label}
          </Button>
        )}
      </div>
      {children}
    </section>
  );
}
function profile(value: FactoryLandingProfile | null | undefined) {
  if (value === undefined) return "Not available yet";
  if (value === null) return "Not configured; no landing allowance is configured";
  return `${value.allowed ? "Allowed" : "Not allowed"}; configured requirements: ${value.requires.join(", ")}`;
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
}) {
  const client = useQueryClient();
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
    return <p role="status">Rules are unavailable. Reload the page to check access again.</p>;
  const pages = identities.isError ? [] : (identities.data?.pages ?? []);
  const roles = [
    ...new Map(pages.flatMap((page) => page.data).map((role) => [role.id, role])).values(),
  ];
  const head = pages[0];
  const name = (id: string) => roles.find((role) => role.id === id)?.name ?? id;
  const reviewers =
    head?.reviewer_identity_ids ??
    (head?.reviewer_identity_id ? [head.reviewer_identity_id] : undefined);
  const work = settings.work_rules?.format === 1 ? settings.work_rules : undefined;
  return (
    <div className="space-y-4 text-sm">
      <Section
        title="Mandate"
        edit={manage ? { label: "Edit mandate", open: onMandate } : undefined}
      >
        <p className="whitespace-pre-wrap break-words">
          {typeof settings.mandate !== "string"
            ? "Not available yet"
            : settings.mandate || "No mandate configured."}
        </p>
      </Section>
      <Section
        title="Stages"
        edit={
          settings.permission_level >= LEVEL_EDIT && onStages
            ? { label: "Edit stages", open: onStages }
            : undefined
        }
      >
        <ol className="list-inside list-decimal space-y-2">
          {settings.stages.stages.map((stage) => (
            <li key={stage.id}>
              {stage.name}
              {stage.id === settings.review_stage && " · Review stage"}
              <p className="whitespace-pre-wrap text-muted-foreground">{stage.instructions}</p>
            </li>
          ))}
        </ol>
        {settings.review_stage === undefined && <p>Review stage: Not available yet</p>}
        {settings.review_stage === null && <p>Review stage: None configured</p>}
      </Section>
      <Section title="Ticket kinds and configured work rules">
        <p className="text-muted-foreground">
          Configured values only. This view does not calculate filing permissions, landing decisions
          or the effective sign-off policy for a ticket.
        </p>
        {!work ? (
          <p>
            {settings.work_rules_error
              ? "Stored work rules are invalid. Ask the project owner to repair them."
              : "Work rules are not available on this server."}
          </p>
        ) : (
          work.kinds.map((kind) => (
            <div key={kind.id} className="space-y-1 border-t pt-3">
              <h4 className="font-medium">
                {kind.name} <span className="font-normal text-muted-foreground">({kind.id})</span>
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
        <p className="text-muted-foreground">Editing work rules is not available yet.</p>
      </Section>
      <Section
        title="Lead, roles and routing"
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
          Full role instructions stay in Team. Only the owner can change reviewers.
        </p>
      </Section>
      <Section
        title="Ownership and access"
        edit={manage ? { label: "Edit access", open: onShare } : undefined}
      >
        <p>
          {owner ? "You own this project." : "You do not own this project."} Your access:{" "}
          {({ 1: "Viewer", 2: "Editor", 3: "Manager", 4: "Owner" } as Record<number, string>)[
            settings.permission_level
          ] ?? "Not available yet"}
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
            <p>Loaded shares (the owner is not listed):</p>
            <ul>
              {shares.data?.pages
                .flatMap((page) => page.data)
                .map((share) => (
                  <li key={share.user_id}>
                    {share.user_id} · {share.level}
                  </li>
                ))}
            </ul>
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
          <p>
            Board readers:{" "}
            {settings.board_readers?.join(", ") ||
              (settings.board_readers ? "None configured" : "Not available yet")}
          </p>
        )}
      </Section>
      <Section title="Who approves what">
        <p>
          Effective sign-off policy: Not available yet. Product approvers and ownership transfer are
          not available in these settings.
        </p>
        <Button variant="outline" size="sm" onClick={onSettings ?? onTeam}>
          {onSettings ? "View project settings" : "Open Team"}
        </Button>
      </Section>
    </div>
  );
}
