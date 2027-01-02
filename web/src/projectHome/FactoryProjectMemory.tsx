import { useRef } from "react";
import {
  MemoryManager,
  type MemoryOperations,
  type MemoryPage,
} from "@/components/memory/MemoryManager";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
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

/** Project memory as a dialog over the board, with folders beside the entry being read. */
export function FactoryProjectMemory({
  projectId,
  canEdit,
  canManage,
  selectedPath,
  onSelectPath,
  onClose,
  returnFocusTo,
}: {
  projectId: string;
  canEdit: boolean;
  /** Manager access, which a role's own memory needs; the server is the gate. */
  canManage: boolean;
  selectedPath: string | null;
  onSelectPath: (path: string | null) => void;
  onClose: () => void;
  /** The control that opened Memory, which takes focus back once it closes. */
  returnFocusTo: () => HTMLElement | null | undefined;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  const viewer = useViewerId();
  const server = getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`;
  const scopeKey = [...factoryKeys.memory(projectId), server, viewer];
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent
        aria-describedby={undefined}
        className="flex h-[85dvh] flex-col gap-0 overflow-hidden p-0 sm:max-w-5xl"
        // A reopened entry's heading takes focus first; otherwise the title does.
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          heading.current?.focus();
        }}
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          returnFocusTo()?.focus();
        }}
      >
        <DialogHeader className="shrink-0 border-b px-6 py-4">
          <DialogTitle asChild>
            <h2 ref={heading} tabIndex={-1} className="outline-none">
              Memory
            </h2>
          </DialogTitle>
        </DialogHeader>
        <div className="flex min-h-0 flex-1 flex-col px-6 pb-6">
          <MemoryManager
            key={JSON.stringify(scopeKey)}
            scopeKey={scopeKey}
            operations={projectMemoryOperations(projectId)}
            canEdit={canEdit}
            // This only hides controls; the server is the gate, and answers 400 for a path
            // spelled other than canonically.
            canEditPath={(path) =>
              canManage || (path !== "/identities" && !path.startsWith("/identities/"))
            }
            selectedPath={selectedPath}
            onSelectPath={onSelectPath}
            focusViewed
            sortByPath
            paginateSearch
            searchMaxLength={512}
            keepDeleteDialogOnError
          />
        </div>
      </DialogContent>
    </Dialog>
  );
}
