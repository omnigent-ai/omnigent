import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Select, SelectContent, SelectItem, SelectTrigger } from "@/components/ui/select";
import { useProjects } from "@/hooks/useConversations";
import {
  factoryKeys,
  listBoardReaderSharedProjects,
  setBoardReaders,
  writeErrorMessage,
} from "@/lib/factoryApi";
import { FactoryAccessRow } from "./FactoryAccessRow";

const MAX_BOARD_READERS = 20;

/** Edit the stored IDs directly so projects missing from the picker keep their access. */
export function editBoardReaders(
  readers: string[],
  projectId: string,
  action: "add" | "remove",
  readerId: string,
): string[] {
  if (action === "remove") return readers.filter((id) => id !== readerId);
  if (readerId === projectId || readers.includes(readerId) || readers.length >= MAX_BOARD_READERS)
    return readers;
  return [...readers, readerId];
}

export function FactoryBoardReadersField({
  projectId,
  readers,
  active,
}: {
  projectId: string;
  readers: string[];
  active: boolean;
}) {
  const client = useQueryClient();
  const { data: ownedProjects = [] } = useProjects({ enabled: false });
  const [draft, setDraft] = useState<{ original: string[]; ids: string[] } | null>(null);
  const [retryingProjects, setRetryingProjects] = useState(false);
  const hasUnresolvedReaders = readers.some(
    (id) => !ownedProjects.some((project) => project.id === id),
  );
  const shared = useQuery({
    queryKey: ["factory-board-reader-projects", "shared"],
    queryFn: ({ signal }) => listBoardReaderSharedProjects(signal),
    enabled: active && (draft !== null || hasUnresolvedReaders),
    staleTime: 30_000,
    // custom-lint: disable-next=web-transient-retry -- Automatic retries would repeat the entire paged scan.
    retry: false,
  });
  const projects = [
    ...ownedProjects.map((project) => ({ ...project, shared: false })),
    ...(shared.isError ? [] : (shared.data?.projects ?? []))
      .filter((project) => !ownedProjects.some((owned) => owned.id === project.id))
      .map((project) => ({ ...project, factory_enabled: true, shared: true })),
  ];
  const save = useMutation({
    mutationFn: (ids: string[]) => setBoardReaders(projectId, ids),
    onSuccess: async (settings) => {
      const queryKey = factoryKeys.settings(projectId);
      if (settings) {
        await client.cancelQueries({ queryKey, exact: true });
        client.setQueryData(queryKey, settings);
      } else {
        await client.invalidateQueries({ queryKey, exact: true });
      }
      setDraft(null);
    },
  });

  const name = (id: string) =>
    projects.find((project) => project.id === id)?.name ??
    (shared.isSuccess && !shared.data.truncated && !retryingProjects
      ? "Unavailable project"
      : shared.isFetching || retryingProjects
        ? "Loading project name…"
        : `${id} (name not loaded)`);
  const unavailable = (id: string) => !projects.some((project) => project.id === id);
  const description = (id: string) =>
    unavailable(id) && (
      <details>
        <summary>Project ID</summary>
        <code className="break-all">{id}</code>
      </details>
    );
  if (!draft) {
    return (
      <div className="space-y-2">
        {readers.length ? (
          <ul aria-label="Board readers" className="space-y-2">
            {readers.map((id) => (
              <li key={id}>
                <FactoryAccessRow
                  id={id}
                  name={name(id)}
                  showIdTitle={false}
                  description={description(id)}
                />
              </li>
            ))}
          </ul>
        ) : (
          <p>Board readers: None configured</p>
        )}
        <Button
          size="sm"
          variant="outline"
          onClick={() => setDraft({ original: readers, ids: readers })}
        >
          Edit board readers
        </Button>
      </div>
    );
  }

  const { original, ids } = draft;
  const changedElsewhere = original.join() !== readers.join();
  const atLimit = ids.length >= MAX_BOARD_READERS;
  // A server that doesn't report Factory status leaves every project offered, as before.
  const choices = projects.filter(
    ({ id, factory_enabled }) =>
      factory_enabled !== false && id && id !== projectId && !ids.includes(id),
  );
  const sharedChoices = choices.filter((project) => project.shared).length;
  const sharedLimitNote = !shared.isFetching && !shared.isError && shared.data?.truncated && (
    <p role="status">
      {sharedChoices
        ? `Showing the first ${sharedChoices.toLocaleString()} shared ${sharedChoices === 1 ? "project" : "projects"}.`
        : "Some shared projects may not be listed."}
    </p>
  );
  const loadingProjects = shared.isFetching && (!shared.data || shared.isError || retryingProjects);
  const pickerLabel = loadingProjects
    ? "Loading projects…"
    : atLimit
      ? "Remove a reader to add another"
      : choices.length
        ? "Add a project"
        : shared.isError
          ? "Could not load more projects"
          : "No more projects available";
  function edit(action: "add" | "remove", readerId: string) {
    save.reset();
    setDraft({ original, ids: editBoardReaders(ids, projectId, action, readerId) });
  }

  return (
    <div className="space-y-2">
      <p>
        Board readers: {ids.length} of {MAX_BOARD_READERS}
      </p>
      <ul aria-label="Board readers">
        {ids.map((id) => (
          <li key={id}>
            <FactoryAccessRow
              id={id}
              name={name(id)}
              showIdTitle={false}
              description={description(id)}
              trailing={
                <>
                  {projects.find((project) => project.id === id)?.factory_enabled === false && (
                    <span className="shrink-0 text-muted-foreground">
                      Not a Factory project, has no Lead
                    </span>
                  )}
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Remove ${name(id)}${unavailable(id) && name(id) !== `${id} (name not loaded)` ? ` (${id})` : ""}`}
                    disabled={save.isPending}
                    onClick={() => edit("remove", id)}
                  >
                    Remove
                  </Button>
                </>
              }
            />
          </li>
        ))}
      </ul>
      <Select
        value=""
        disabled={save.isPending || loadingProjects || atLimit || !choices.length}
        onValueChange={(id) => edit("add", id)}
      >
        <SelectTrigger aria-label={pickerLabel} className="w-full">
          {pickerLabel}
        </SelectTrigger>
        <SelectContent position="popper">
          {choices.map((project) => (
            <SelectItem key={project.id} value={project.id!}>
              <span className="block max-w-[min(24rem,70vw)] break-words whitespace-normal">
                {project.shared ? `${project.name} (Shared)` : project.name}
              </span>
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {sharedLimitNote}
      {(shared.isError || retryingProjects) && (
        <p role="alert">
          {shared.isError && !shared.isFetching
            ? `Could not load shared projects. ${writeErrorMessage(shared.error)}`
            : "Loading shared projects…"}{" "}
          <Button
            size="sm"
            variant="outline"
            aria-disabled={shared.isFetching || retryingProjects}
            className="aria-disabled:cursor-default aria-disabled:opacity-50"
            onClick={() => {
              if (shared.isFetching || retryingProjects) return;
              setRetryingProjects(true);
              void shared.refetch().finally(() => setRetryingProjects(false));
            }}
          >
            Retry loading projects
          </Button>
        </p>
      )}
      {changedElsewhere && (
        <p role="status">
          Board readers changed elsewhere. Cancel and reopen to see the latest list.
        </p>
      )}
      {save.isError && (
        <p role="alert" className="text-destructive">
          {writeErrorMessage(save.error)}
        </p>
      )}
      <div className="flex gap-2">
        <Button
          size="sm"
          disabled={save.isPending || changedElsewhere || ids.join() === readers.join()}
          onClick={() => save.mutate(ids)}
        >
          Save board readers
        </Button>
        <Button
          size="sm"
          variant="outline"
          disabled={save.isPending}
          onClick={() => {
            save.reset();
            setDraft(null);
          }}
        >
          Cancel
        </Button>
      </div>
    </div>
  );
}
