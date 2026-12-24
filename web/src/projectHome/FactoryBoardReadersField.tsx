import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Select, SelectContent, SelectItem, SelectTrigger } from "@/components/ui/select";
import { useProjects } from "@/hooks/useConversations";
import { factoryKeys, setBoardReaders, writeErrorMessage } from "@/lib/factoryApi";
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
}: {
  projectId: string;
  readers: string[];
}) {
  const client = useQueryClient();
  const { data: projects = [] } = useProjects({ enabled: false });
  const [draft, setDraft] = useState<{ original: string[]; ids: string[] } | null>(null);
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

  const name = (id: string) => projects.find((project) => project.id === id)?.name ?? id;
  if (!draft) {
    return (
      <div className="space-y-2">
        {readers.length ? (
          <ul aria-label="Board readers" className="space-y-2">
            {readers.map((id) => (
              <li key={id}>
                <FactoryAccessRow id={id} name={name(id)} />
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
  const pickerLabel = atLimit
    ? "Remove a reader to add another"
    : choices.length
      ? "Add a project"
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
      <ul>
        {ids.map((id) => (
          <li key={id}>
            <FactoryAccessRow
              id={id}
              name={name(id)}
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
                    aria-label={`Remove ${name(id)}`}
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
        disabled={save.isPending || atLimit || !choices.length}
        onValueChange={(id) => edit("add", id)}
      >
        <SelectTrigger aria-label={pickerLabel} className="w-full">
          {pickerLabel}
        </SelectTrigger>
        <SelectContent position="popper">
          {choices.map((project) => (
            <SelectItem key={project.id} value={project.id!} title={project.name}>
              <span className="block max-w-[min(24rem,70vw)] truncate">{project.name}</span>
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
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
