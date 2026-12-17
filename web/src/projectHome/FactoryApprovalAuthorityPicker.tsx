import { useInfiniteQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  factorySharesKey,
  listFactoryShares,
  writeErrorMessage,
  type FactoryApprovalAuthority,
} from "@/lib/factoryApi";

export function FactoryApprovalAuthorityPicker({
  authority,
  onChange,
  projectId,
  disabled = false,
  active = true,
}: {
  authority: FactoryApprovalAuthority;
  onChange: (authority: FactoryApprovalAuthority) => void;
  projectId: string;
  disabled?: boolean;
  active?: boolean;
}) {
  const shares = useInfiniteQuery({
    queryKey: factorySharesKey(projectId),
    queryFn: ({ pageParam }) => listFactoryShares(projectId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page, _pages, _last, cursors) =>
      page.next_cursor && !cursors.includes(page.next_cursor) ? page.next_cursor : undefined,
    enabled: active,
    staleTime: 30_000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const members = shares.isError
    ? []
    : [
        ...new Map(
          (shares.data?.pages.flatMap((page) => page.data) ?? []).map((member) => [
            member.user_id,
            member,
          ]),
        ).values(),
      ];
  const chosen = new Set(authority.member_ids);
  const visibleIds = new Set(members.map((member) => member.user_id));
  const selectMember = (id: string, checked: boolean) =>
    onChange({
      ...authority,
      member_ids: checked
        ? [...authority.member_ids, id]
        : authority.member_ids.filter((value) => value !== id),
    });
  if (!active) return null;
  return (
    <fieldset disabled={disabled} className="space-y-2 rounded-md border p-3">
      <legend className="px-1 text-sm font-medium">Who can approve</legend>
      <p className="text-xs text-muted-foreground">
        People with current Edit access or higher. Signing does not allow policy editing.
      </p>
      <label className="flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={authority.owner_included}
          onChange={(event) => onChange({ ...authority, owner_included: event.target.checked })}
        />
        Include the project owner
      </label>
      <p className="text-xs text-muted-foreground">
        Project owner {authority.owner_included ? "included" : "excluded"}.
      </p>
      {(["editor", "manager"] as const).map((role) => (
        <label key={role} className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={authority.project_roles.includes(role)}
            onChange={(event) =>
              onChange({
                ...authority,
                project_roles: event.target.checked
                  ? [...authority.project_roles, role]
                  : authority.project_roles.filter((value) => value !== role),
              })
            }
          />
          All current {role === "editor" ? "Editors (excludes Managers)" : "Managers"}, excluding
          the project owner
        </label>
      ))}
      <p className="text-sm font-medium">Named project members</p>
      {shares.isError ? (
        <div role="alert" className="text-sm">
          <p>Member choices unavailable. {writeErrorMessage(shares.error)}</p>
          <Button type="button" size="sm" variant="outline" onClick={() => void shares.refetch()}>
            Reload member choices
          </Button>
        </div>
      ) : (
        members.map((member) => (
          <label key={member.user_id} className="flex items-center gap-2 text-sm">
            <input
              type="checkbox"
              checked={chosen.has(member.user_id)}
              disabled={
                (!chosen.has(member.user_id) && authority.member_ids.length >= 20) ||
                (member.level === "viewer" && !chosen.has(member.user_id))
              }
              onChange={(event) => selectMember(member.user_id, event.target.checked)}
            />
            {member.user_id} ({member.level})
            {member.level === "viewer" && " — Edit access required"}
          </label>
        ))
      )}
      {authority.member_ids
        .filter((id) => !visibleIds.has(id))
        .map((id) => (
          <label key={id} className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked onChange={() => selectMember(id, false)} />
            {id} (saved selection; current access not verified)
          </label>
        ))}
      {shares.isPending && (
        <p role="status" className="text-sm">
          Loading member choices…
        </p>
      )}
      {shares.hasNextPage && !shares.isError && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={shares.isFetchingNextPage}
          onClick={() => void shares.fetchNextPage()}
        >
          Load more members
        </Button>
      )}
      {!authority.owner_included &&
        authority.member_ids.length === 0 &&
        authority.project_roles.length === 0 && (
          <p className="text-sm text-muted-foreground">
            Nobody can grant this approval with the current selection.
          </p>
        )}
    </fieldset>
  );
}
