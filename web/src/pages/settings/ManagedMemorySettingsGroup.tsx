import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  MemoryManager,
  type MemoryEntry,
  type MemoryPage,
  type MemoryOperations,
  type MemoryDeleteResult,
} from "@/components/memory/MemoryManager";
import { SettingsGroup } from "@/components/SettingsGroup";
import { SettingsLabel } from "@/components/SettingsLabel";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { useViewerId } from "@/hooks/useViewerId";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import { MANAGED_MEMORY_ENTRY } from "@/pages/settings/search/catalog/general";
import { SettingsItem } from "@/pages/settings/search/SettingsItem";
import {
  settingsControlProps,
  settingsDescriptionId,
  settingsLabelId,
} from "@/pages/settings/search/settingsControl";
import { settingsOverlayProps } from "@/pages/settings/search/settingsOwnership";

async function readResponse<T>(response: Response): Promise<T> {
  if (!response.ok) throw new Error(`Request failed (${response.status})`);
  return (await response.json()) as T;
}

async function deleteMemory(path: string): Promise<void> {
  const response = await authenticatedFetch(`/v1/memory/entry?${new URLSearchParams({ path })}`, {
    method: "DELETE",
    retryRateLimited: false,
  });
  await readResponse<{ deleted: boolean }>(response);
}

async function deleteSelectedMemories(
  selected: ReadonlyMap<string, string | null>,
  isActive: () => boolean,
): Promise<MemoryDeleteResult> {
  const paths = [...selected.keys()];
  const batches: { paths: string[]; byId: boolean }[] = [];
  for (const byId of [true, false]) {
    const group = paths.filter((path) => (selected.get(path) !== null) === byId);
    for (let offset = 0; offset < group.length; offset += 100) {
      batches.push({ paths: group.slice(offset, offset + 100), byId });
    }
  }
  const failed: string[] = [];
  let succeeded = 0;
  for (const { paths: chunk, byId } of batches) {
    if (!isActive()) break;
    const ids = chunk.map((path) => selected.get(path));
    try {
      // oxlint-disable-next-line no-await-in-loop -- each batch is bounded.
      const response = await authenticatedFetch("/v1/memory/entries:batchDelete", {
        method: "POST",
        retryRateLimited: false,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(byId ? { entry_ids: ids } : { paths: chunk }),
      });
      let missingRoute = false;
      if (response.status === 404 || response.status === 405) {
        // oxlint-disable-next-line no-await-in-loop -- only an explicit missing route allows fallback.
        const error = (await response
          .clone()
          .json()
          .catch(() => null)) as {
          detail?: unknown;
          error?: { code?: unknown; message?: unknown };
        } | null;
        missingRoute =
          (response.status === 404 && error?.detail === "Not Found") ||
          (response.status === 404 &&
            error?.error?.code === "not_found" &&
            error.error.message === "Not found") ||
          (response.status === 405 && error?.detail === "Method Not Allowed");
      }
      // A replacement may now occupy the selected entry's path.
      if (missingRoute && !byId) {
        let cursor = 0;
        const worker = async () => {
          while (isActive() && cursor < chunk.length) {
            const path = chunk[cursor++];
            try {
              // oxlint-disable-next-line no-await-in-loop -- workers bound concurrent deletes.
              await deleteMemory(path);
              succeeded++;
            } catch {
              failed.push(path);
            }
          }
        };
        // oxlint-disable-next-line no-await-in-loop -- finish this chunk before the next.
        await Promise.all(Array.from({ length: Math.min(4, chunk.length) }, worker));
      } else {
        // oxlint-disable-next-line no-await-in-loop -- finish this chunk before the next.
        const body = await readResponse<{
          results: {
            path?: string;
            entry_id?: string;
            status: "deleted" | "missing" | "failed";
          }[];
        }>(response);
        if (
          !Array.isArray(body.results) ||
          body.results.length !== chunk.length ||
          body.results.some(
            (result, index) =>
              (byId ? result.entry_id !== ids[index] : result.path !== chunk[index]) ||
              !["deleted", "missing", "failed"].includes(result.status),
          )
        ) {
          throw new Error("Invalid batch delete response");
        }
        for (const [index, result] of body.results.entries()) {
          if (result.status === "failed") failed.push(chunk[index]);
          else succeeded++;
        }
      }
    } catch {
      failed.push(...chunk);
    }
  }
  return { failed, succeeded };
}

const personalMemoryOperations: MemoryOperations = {
  list: async ({ prefix, pageToken, signal }) => {
    const params = new URLSearchParams({ page_size: "25" });
    if (prefix) params.set("prefix", prefix);
    if (pageToken) params.set("page_token", pageToken);
    return readResponse<MemoryPage>(
      await authenticatedFetch(`/v1/memory/entries?${params}`, { signal }),
    );
  },
  read: async (path, signal) =>
    readResponse<MemoryEntry & { content: string }>(
      await authenticatedFetch(`/v1/memory/entry?${new URLSearchParams({ path })}`, { signal }),
    ),
  delete: deleteSelectedMemories,
};

const searchPersonalMemories: MemoryOperations["search"] = async ({ query, signal }) => {
  const result = await readResponse<{ hits: { entry: MemoryEntry; score: number }[] }>(
    await authenticatedFetch("/v1/memory/search", {
      method: "POST",
      retryRateLimited: true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query, limit: 25 }),
      signal,
    }),
  );
  return { entries: result.hits.map((hit) => hit.entry), next_page_token: null };
};

export function ManagedMemorySettingsGroup() {
  const info = useServerInfo();
  const viewer = useViewerId();
  const server = getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`;
  if (info === "loading" || info.memory !== true || !viewer) return null;
  return (
    <MemorySettings
      key={`${server}:${viewer}`}
      server={server}
      viewer={viewer}
      searchAvailable={info.memory_search === true}
    />
  );
}

export interface MemorySettingsProps {
  server: string;
  viewer: string;
  searchAvailable: boolean;
}

function MemorySettings({ server, viewer, searchAvailable }: MemorySettingsProps) {
  const client = useQueryClient();
  const [preferenceUnknown, setPreferenceUnknown] = useState(false);
  const baseKey = ["managed-memory", server, viewer];
  const preferenceKey = [...baseKey, "preference"];
  const preference = useQuery({
    queryKey: preferenceKey,
    queryFn: async ({ signal }) => {
      const response = await authenticatedFetch("/v1/settings/managed-memory", { signal });
      if (response.status === 404) return null;
      return readResponse<{ enabled: boolean }>(response);
    },
  });
  const savePreference = useMutation({
    mutationFn: async (enabled: boolean) =>
      readResponse<{ enabled: boolean }>(
        await authenticatedFetch("/v1/settings/managed-memory", {
          method: "PUT",
          retryRateLimited: false,
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled }),
        }),
      ),
    onSuccess: async (saved) => {
      await client.cancelQueries({ queryKey: preferenceKey, exact: true });
      client.setQueryData(preferenceKey, saved);
    },
    onError: async () => {
      setPreferenceUnknown(true);
      await client.cancelQueries({ queryKey: preferenceKey, exact: true });
      await client.resetQueries({ queryKey: preferenceKey, exact: true });
      if (client.getQueryState(preferenceKey)?.status === "success") {
        setPreferenceUnknown(false);
      }
    },
  });
  return (
    <SettingsGroup title="Managed memory" testId="settings-group-managed-memory">
      <SettingsItem entry={MANAGED_MEMORY_ENTRY}>
        {!preferenceUnknown && preference.isSuccess && preference.data != null && (
          <div className="mb-4 flex items-start justify-between gap-6 border-b border-border pb-4">
            <div className="min-w-0 text-sm">
              <p className="font-medium">Use managed memory</p>
              <p className="mt-1 text-muted-foreground">
                Turning this off stops managed-memory reads and writes in new and ongoing sessions.
                New sessions use the harness's own memory settings. Saved memories remain available
                below to view and delete. Existing chat context is unchanged.
              </p>
            </div>
            <Switch
              {...settingsControlProps(MANAGED_MEMORY_ENTRY, "toggle")}
              checked={preference.data?.enabled === true}
              disabled={!preference.data || preference.isFetching || savePreference.isPending}
              onCheckedChange={(enabled) => savePreference.mutate(enabled)}
              className="mt-0.5 shrink-0"
            />
          </div>
        )}
        {(preference.isError || (preferenceUnknown && !preference.isFetching)) && (
          <p role="alert" className="mb-3 text-sm">
            Could not load memory setting.{" "}
            <Button
              variant="ghost"
              size="sm"
              {...settingsControlProps(MANAGED_MEMORY_ENTRY, "retryPreference")}
              onClick={() =>
                void preference.refetch().then((result) => {
                  if (result.isSuccess) setPreferenceUnknown(false);
                })
              }
            >
              Retry
            </Button>
          </p>
        )}
        {savePreference.isError && (
          <p role="alert" className="mb-3 text-sm">
            Could not confirm the memory setting change. Check the current setting and try again.
          </p>
        )}
        <SettingsLabel
          label={MANAGED_MEMORY_ENTRY.label}
          labelId={settingsLabelId(MANAGED_MEMORY_ENTRY)}
          descriptionId={settingsDescriptionId(MANAGED_MEMORY_ENTRY)}
          description={MANAGED_MEMORY_ENTRY.description}
        />
        <p className="mt-2 text-sm text-muted-foreground">
          To import existing memories, use the /import-memory skill or ask Omnigent to import them
          in a session on a connected, running host with your files.
        </p>
        <MemoryManager
          scopeKey={baseKey}
          canEdit
          operations={{
            ...personalMemoryOperations,
            search: searchAvailable ? searchPersonalMemories : undefined,
          }}
          attributes={{
            control: (part) => ({ ...settingsControlProps(MANAGED_MEMORY_ENTRY, part) }),
            entries: { "data-settings-region": `${MANAGED_MEMORY_ENTRY.id}:entries` },
            row: { "data-settings-region-row": true },
            select: { "data-settings-row-action": "select" },
            view: { "data-settings-row-action": "view" },
            folder: { "data-settings-row-action": "folder" },
            retryFolder: { "data-settings-row-action": "retryFolder" },
            moreInFolder: { "data-settings-row-action": "moreInFolder" },
            deleteDialog: settingsOverlayProps(MANAGED_MEMORY_ENTRY, "delete"),
            cancelDelete: { "data-settings-dialog-action": "Cancel" },
          }}
        />
      </SettingsItem>
    </SettingsGroup>
  );
}
