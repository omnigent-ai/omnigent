import { useEffect, useRef } from "react";
import { XIcon } from "lucide-react";
import {
  MemoryManager,
  type MemoryOperations,
  type MemoryPage,
} from "@/components/memory/MemoryManager";
import { Button } from "@/components/ui/button";
import { useViewerId } from "@/hooks/useViewerId";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import {
  factoryKeys,
  getFactoryMemoryEntry,
  listFactoryMemoryEntries,
  searchFactoryMemoryEntries,
  saveFactoryMemoryEntry,
  deleteFactoryMemoryEntry,
  type FactoryMemoryPage,
} from "@/lib/factoryApi";

function memoryPage(
  entries: FactoryMemoryPage["entries"],
  next_page_token: string | null,
): MemoryPage {
  return {
    entries: entries.map(({ path, snippet }) => ({ path, description: snippet })),
    next_page_token,
  };
}

function projectMemoryOperations(projectId: string): MemoryOperations {
  return {
    list: async ({ prefix, pageToken, signal }) => {
      const page = await listFactoryMemoryEntries(
        projectId,
        pageToken,
        signal,
        prefix.replace(/\/+$/, "") || "/",
      );
      return memoryPage(page.entries, page.next_page_token);
    },
    read: async (path, signal) => {
      const entry = await getFactoryMemoryEntry(projectId, path, signal);
      return { path: entry.path, content: entry.text };
    },
    search: async ({ query, pageToken, signal }) => {
      const page = await searchFactoryMemoryEntries(projectId, query, pageToken, signal);
      return memoryPage(page.hits, page.next_page_token);
    },
    save: (path, text) => saveFactoryMemoryEntry(projectId, path, text),
    delete: async (selected, isActive) => {
      const failed: string[] = [];
      let succeeded = 0;
      for (const path of selected.keys()) {
        if (!isActive()) {
          failed.push(path);
          continue;
        }
        try {
          // oxlint-disable-next-line no-await-in-loop -- only one delete runs at a time.
          await deleteFactoryMemoryEntry(projectId, path);
          succeeded++;
        } catch {
          failed.push(path);
        }
      }
      return { failed, succeeded };
    },
  };
}

export function FactoryProjectMemory({
  projectId,
  canEdit,
  selectedPath,
  onSelectPath,
  focusOnOpen,
  onClose,
}: {
  projectId: string;
  canEdit: boolean;
  selectedPath: string | null;
  onSelectPath: (path: string | null) => void;
  focusOnOpen: boolean;
  onClose: () => void;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  const focusHeading = useRef(focusOnOpen && selectedPath === null);
  useEffect(() => {
    if (focusHeading.current) heading.current?.focus();
  }, []);
  const viewer = useViewerId();
  const server = getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`;
  const scopeKey = [...factoryKeys.memory(projectId), server, viewer];
  return (
    <section aria-label="Project memory" className="flex min-h-0 min-w-0 flex-1 flex-col">
      <header className="flex min-h-16 shrink-0 items-center gap-2 border-b px-4 py-3">
        <h2 ref={heading} tabIndex={-1} className="mr-auto text-base font-medium outline-none">
          Memory
        </h2>
        <Button size="icon-sm" variant="ghost" aria-label="Close memory" onClick={onClose}>
          <XIcon className="size-4" />
        </Button>
      </header>
      <div className="min-h-0 flex-1 overflow-y-auto p-4">
        <MemoryManager
          key={JSON.stringify(scopeKey)}
          scopeKey={scopeKey}
          operations={projectMemoryOperations(projectId)}
          canEdit={canEdit}
          selectedPath={selectedPath}
          onSelectPath={onSelectPath}
          focusViewed
          sortByPath
          paginateSearch
          searchMaxLength={512}
          keepDeleteDialogOnError
        />
      </div>
    </section>
  );
}
