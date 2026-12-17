import { useState } from "react";
import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { randomUUID } from "@/lib/randomUUID";
import {
  factoryKeys,
  listFactoryShares,
  updateSignOffs,
  writeErrorMessage,
  type FactorySettings,
  type FactorySignOff,
} from "@/lib/factoryApi";

export function FactorySignOffEditor({
  projectId,
  settings,
  owner,
}: {
  projectId: string;
  settings: FactorySettings;
  owner: boolean;
}) {
  const client = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [entries, setEntries] = useState<(FactorySignOff & { draftId: string })[]>([]);
  const [work, setWork] = useState(settings.work_rules);
  const [originalWork, setOriginalWork] = useState(settings.work_rules);
  const [fingerprint, setFingerprint] = useState(settings.sign_offs_fingerprint);
  const people = useInfiniteQuery({
    queryKey: ["factory", projectId, "sign-off-people"],
    queryFn: ({ pageParam }) => listFactoryShares(projectId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    enabled: editing,
  });
  const save = useMutation({
    mutationFn: () =>
      updateSignOffs(
        projectId,
        entries.map(({ draftId: _draftId, ...entry }) => entry),
        owner && JSON.stringify(work) !== JSON.stringify(originalWork) ? work : undefined,
        fingerprint,
      ),
    onError: () => {
      void client.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
    },
    onSuccess: (next) => {
      client.setQueryData(factoryKeys.settings(projectId), next);
      void client.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
      void client.invalidateQueries({ queryKey: factoryKeys.tickets(projectId) });
      setEditing(false);
    },
  });
  function change(index: number, patch: Partial<FactorySignOff>) {
    setEntries(
      entries.map((entry, position) => (position === index ? { ...entry, ...patch } : entry)),
    );
    save.reset();
  }
  if (!editing)
    return (
      <Button
        variant="outline"
        size="sm"
        onClick={() => {
          setEntries(
            structuredClone(settings.sign_offs ?? []).map((entry) => ({
              ...entry,
              draftId: randomUUID(),
            })),
          );
          setWork(structuredClone(settings.work_rules));
          setOriginalWork(structuredClone(settings.work_rules));
          setFingerprint(settings.sign_offs_fingerprint);
          save.reset();
          setEditing(true);
        }}
      >
        Edit sign-offs
      </Button>
    );
  return (
    <div className="space-y-3">
      <p>The owner can always sign. Agents cannot sign. Removing gates is a project choice.</p>
      {entries.map((entry, index) => (
        <fieldset
          key={entry.draftId}
          className="space-y-2 rounded-md border p-3"
          disabled={save.isPending}
        >
          <legend>Sign-off {index + 1}</legend>
          <label className="block">
            Label ID
            <Input
              value={entry.id}
              maxLength={32}
              onChange={(event) => change(index, { id: event.target.value })}
            />
          </label>
          <label className="block">
            Display name
            <Input
              value={entry.name}
              maxLength={40}
              onChange={(event) => change(index, { name: event.target.value })}
            />
          </label>
          <label className="block">
            <input
              type="checkbox"
              checked={entry.givers.managers}
              onChange={(event) =>
                change(index, { givers: { ...entry.givers, managers: event.target.checked } })
              }
            />{" "}
            Managers may sign
          </label>
          <p>Named members may sign alongside the owner:</p>
          {(entry.givers.people ?? []).map((person) => (
            <label key={person} className="block">
              <input
                type="checkbox"
                checked
                onChange={() =>
                  change(index, {
                    givers: {
                      ...entry.givers,
                      people: entry.givers.people?.filter((value) => value !== person),
                    },
                  })
                }
              />{" "}
              {person}
            </label>
          ))}
          {people.data?.pages
            .flatMap((page) => page.data)
            .filter((person) => !entry.givers.people?.includes(person.user_id))
            .map((person) => (
              <label key={person.user_id} className="block">
                <input
                  type="checkbox"
                  disabled={(entry.givers.people?.length ?? 0) >= 20}
                  checked={false}
                  onChange={() =>
                    change(index, {
                      givers: {
                        ...entry.givers,
                        people: [...(entry.givers.people ?? []), person.user_id],
                      },
                    })
                  }
                />{" "}
                {person.user_id}
              </label>
            ))}
          <label className="block">
            Required while ticket has label
            <Input
              value={entry.required_when_label ?? ""}
              maxLength={64}
              onChange={(event) =>
                change(index, { required_when_label: event.target.value || null })
              }
            />
          </label>
          <label className="block">
            <input
              type="checkbox"
              checked={entry.required_for_outside_requesters}
              onChange={(event) =>
                change(index, { required_for_outside_requesters: event.target.checked })
              }
            />{" "}
            Required for outside requesters
          </label>
          <label className="block">
            <input
              type="checkbox"
              checked={entry.commit_bound}
              onChange={(event) => change(index, { commit_bound: event.target.checked })}
            />{" "}
            Must name the commit that lands
          </label>
          <Button
            variant="outline"
            size="sm"
            onClick={() => setEntries(entries.filter((_, position) => position !== index))}
          >
            Remove sign-off
          </Button>
        </fieldset>
      ))}
      {people.isError && (
        <p role="alert">Could not load members. {writeErrorMessage(people.error)}</p>
      )}
      {people.hasNextPage && (
        <Button
          variant="outline"
          disabled={people.isFetchingNextPage}
          onClick={() => void people.fetchNextPage()}
        >
          Load more members
        </Button>
      )}
      <Button
        variant="outline"
        disabled={entries.length >= 8 || save.isPending}
        onClick={() =>
          setEntries([
            ...entries,
            {
              draftId: randomUUID(),
              id: "",
              name: "",
              givers: { managers: true, people: [] },
              commit_bound: false,
              required_for_outside_requesters: false,
            },
          ])
        }
      >
        Add sign-off
      </Button>
      {owner && work && (
        <details>
          <summary>Required sign-offs by ticket kind (owner only)</summary>
          <p>
            Update a kind's requirements before removing an entry it uses. Technical review remains
            required.
          </p>
          {work.kinds.map((kind, index) => (
            <fieldset key={kind.id} disabled={save.isPending} className="space-y-2 border-t py-2">
              <legend>{kind.name}</legend>
              {(["owner", "non_owner"] as const).map((requester) => {
                const profile = kind.land?.[requester];
                if (!profile) return null;
                return (
                  <div key={requester}>
                    {requester === "owner" ? "Owner requested" : "Other requester"}:{" "}
                    {entries.map((entry) => (
                      <label key={entry.draftId} className="ml-2 inline-block">
                        <input
                          type="checkbox"
                          checked={profile.requires.includes(entry.id)}
                          onChange={(event) =>
                            setWork({
                              ...work,
                              kinds: work.kinds.map((value, position) =>
                                position === index
                                  ? {
                                      ...value,
                                      land: {
                                        ...value.land,
                                        [requester]: {
                                          ...profile,
                                          requires: event.target.checked
                                            ? [...profile.requires, entry.id]
                                            : profile.requires.filter((id) => id !== entry.id),
                                        },
                                      },
                                    }
                                  : value,
                              ),
                            })
                          }
                        />{" "}
                        {entry.name || entry.id}
                      </label>
                    ))}
                  </div>
                );
              })}
            </fieldset>
          ))}
        </details>
      )}
      {!owner && (
        <p>
          Only the owner changes ticket-kind requirements. Entries still required by a kind cannot
          be removed.
        </p>
      )}
      {save.isError && <p role="alert">Not saved: {writeErrorMessage(save.error)}</p>}
      <div className="flex gap-2">
        <Button disabled={save.isPending} onClick={() => save.mutate()}>
          Save sign-offs
        </Button>
        <Button variant="outline" disabled={save.isPending} onClick={() => setEditing(false)}>
          Cancel
        </Button>
      </div>
    </div>
  );
}
