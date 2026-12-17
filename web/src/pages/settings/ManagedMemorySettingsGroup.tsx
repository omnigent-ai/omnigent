import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { SettingsGroup } from "@/components/SettingsGroup";
import { SettingsLabel } from "@/components/SettingsLabel";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Switch } from "@/components/ui/switch";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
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
import {
  SettingsDataRegion,
  settingsOverlayProps,
} from "@/pages/settings/search/settingsOwnership";

interface MemoryEntry {
  entry_id?: string | null;
  path: string;
  description: string | null;
  content: string;
}

interface MemoryPage {
  entries: MemoryEntry[];
  next_page_token: string | null;
}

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
  const [tokens, setTokens] = useState<(string | null)[]>([null]);
  const [pageIndex, setPageIndex] = useState(0);
  const [prefixInput, setPrefixInput] = useState("");
  const [prefix, setPrefix] = useState("");
  const [selected, setSelected] = useState<Map<string, string | null>>(() => new Map());
  const [viewed, setViewed] = useState<string | null>(null);
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [preferenceUnknown, setPreferenceUnknown] = useState(false);
  const active = useRef(true);
  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
    };
  }, []);
  useEffect(() => {
    if (!searchAvailable) return;
    const next = prefixInput.trim();
    if (!next) {
      setPrefix("");
      return;
    }
    const timer = setTimeout(() => setPrefix(next), 400);
    return () => clearTimeout(timer);
  }, [prefixInput, searchAvailable]);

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
  const searching = searchAvailable && prefix !== "" && !prefix.startsWith("/");
  const settled = !searchAvailable || prefixInput.trim() === prefix;
  const page = useQuery({
    queryKey: [...baseKey, "page", searching ? "search" : "list", prefix, tokens[pageIndex]],
    enabled: settled,
    queryFn: async ({ signal }) => {
      if (searching) {
        const result = await readResponse<{ hits: { entry: MemoryEntry; score: number }[] }>(
          await authenticatedFetch("/v1/memory/search", {
            method: "POST",
            retryRateLimited: true,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ query: prefix, limit: 25 }),
            signal,
          }),
        );
        return { entries: result.hits.map((hit) => hit.entry), next_page_token: null };
      }
      const params = new URLSearchParams({ page_size: "25" });
      if (prefix) params.set("prefix", prefix);
      const token = tokens[pageIndex];
      if (token) params.set("page_token", token);
      return readResponse<MemoryPage>(
        await authenticatedFetch(`/v1/memory/entries?${params}`, { signal }),
      );
    },
  });
  const detail = useQuery({
    queryKey: [...baseKey, "entry", viewed],
    enabled: viewed !== null,
    queryFn: async ({ signal }) =>
      readResponse<MemoryEntry>(
        await authenticatedFetch(`/v1/memory/entry?${new URLSearchParams({ path: viewed! })}`, {
          signal,
        }),
      ),
  });
  const entries = page.data?.entries ?? [];
  const isSelected = (entry: MemoryEntry) => selected.get(entry.path) === (entry.entry_id ?? null);
  const allOnPage = entries.length > 0 && entries.every(isSelected);

  function selectPage() {
    setSelected((previous) => {
      const next = new Map(previous);
      for (const entry of entries) {
        if (allOnPage) next.delete(entry.path);
        else next.set(entry.path, entry.entry_id ?? null);
      }
      return next;
    });
  }

  async function removeSelected() {
    if (busy) return;
    setBusy(true);
    setMessage(null);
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
      if (!active.current) return;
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
            while (active.current && cursor < chunk.length) {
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
    if (!active.current) return;
    setSelected(new Map(failed.map((path) => [path, selected.get(path)!])));
    setViewed(null);
    setTokens([null]);
    setPageIndex(0);
    await Promise.all([
      client.invalidateQueries({ queryKey: [...baseKey, "page"] }),
      client.invalidateQueries({ queryKey: [...baseKey, "entry"] }),
    ]);
    if (!active.current) return;
    setMessage(
      failed.length
        ? `${succeeded} removed or already absent. ${failed.length} could not be deleted; they remain selected for retry.`
        : `${succeeded} removed or already absent.`,
    );
    setConfirm(false);
    setBusy(false);
  }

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
        <form
          className="mt-4 flex flex-wrap items-end gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            setTokens([null]);
            setPageIndex(0);
            setViewed(null);
            if (!searchAvailable) setPrefix(prefixInput.trim());
          }}
        >
          <label className="flex flex-col gap-1 text-sm">
            {searchAvailable ? "Search memories" : "Path prefix"}
            <input
              {...settingsControlProps(
                MANAGED_MEMORY_ENTRY,
                searchAvailable ? "search" : "pathPrefix",
              )}
              className="rounded border border-input bg-background px-2 py-1"
              value={prefixInput}
              onChange={(event) => {
                const value = event.target.value;
                setPrefixInput(value);
                if (searchAvailable || !value.trim()) {
                  setTokens([null]);
                  setPageIndex(0);
                  setViewed(null);
                }
                if (!value.trim()) setPrefix("");
              }}
              placeholder={searchAvailable ? "Search or enter /path" : "/projects"}
              maxLength={searchAvailable ? 1000 : undefined}
              disabled={busy}
            />
          </label>
          {!searchAvailable && (
            <Button
              {...settingsControlProps(MANAGED_MEMORY_ENTRY, "filter")}
              type="submit"
              variant="outline"
              size="sm"
              disabled={busy}
            >
              Filter
            </Button>
          )}
        </form>
        {(!settled || page.isPending) && <p className="mt-4 text-sm">Loading memories...</p>}
        {settled && page.isError && (
          <div className="mt-4 text-sm" role="alert">
            Could not load memories.{" "}
            <Button
              variant="ghost"
              size="sm"
              {...settingsControlProps(MANAGED_MEMORY_ENTRY, "retryList")}
              onClick={() => void page.refetch()}
            >
              Retry
            </Button>
          </div>
        )}
        {settled && page.data && (
          <div className="mt-4">
            {searching && <p className="mb-2 text-sm text-muted-foreground">Top matches</p>}
            <div className="flex flex-wrap items-center gap-3">
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  {...settingsControlProps(MANAGED_MEMORY_ENTRY, "selectPage")}
                  checked={allOnPage}
                  disabled={!entries.length || busy}
                  onChange={selectPage}
                />
                Select all on this page
              </label>
              <span className="text-sm text-muted-foreground">
                {selected.size} selected across pages
              </span>
              <Button
                variant="destructive"
                size="sm"
                {...settingsControlProps(MANAGED_MEMORY_ENTRY, "delete")}
                disabled={!selected.size || busy}
                onClick={() => setConfirm(true)}
              >
                Delete selected
              </Button>
            </div>
            {entries.length === 0 && (
              <p className="mt-3 text-sm text-muted-foreground">No memories on this page.</p>
            )}
            <SettingsDataRegion
              entry={MANAGED_MEMORY_ENTRY}
              region="entries"
              className="mt-3 divide-y divide-border"
            >
              {entries.map((entry) => (
                <div
                  key={entry.path}
                  data-settings-region-row
                  className="flex items-start gap-3 py-3"
                >
                  <Checkbox
                    data-settings-row-action="select"
                    aria-label={`Select ${entry.path}`}
                    checked={isSelected(entry)}
                    disabled={busy}
                    onCheckedChange={(checked) =>
                      setSelected((previous) => {
                        const next = new Map(previous);
                        if (checked === true) next.set(entry.path, entry.entry_id ?? null);
                        else next.delete(entry.path);
                        return next;
                      })
                    }
                  />
                  <div className="min-w-0 flex-1">
                    <p className="break-all text-sm font-medium">{entry.path}</p>
                    {entry.description && (
                      <p className="mt-1 break-words text-sm text-muted-foreground">
                        {entry.description}
                      </p>
                    )}
                    {viewed === entry.path && (
                      <div className="mt-2 text-sm">
                        {detail.isPending && <p>Loading memory...</p>}
                        {detail.isError && (
                          <p role="alert">
                            Could not load memory.{" "}
                            <Button
                              variant="ghost"
                              size="sm"
                              {...settingsControlProps(MANAGED_MEMORY_ENTRY, "retryDetail")}
                              onClick={() => void detail.refetch()}
                            >
                              Retry
                            </Button>
                          </p>
                        )}
                        {detail.data && (
                          <pre className="whitespace-pre-wrap break-words font-sans">
                            {detail.data.content}
                          </pre>
                        )}
                      </div>
                    )}
                  </div>
                  <Button
                    variant="ghost"
                    size="sm"
                    data-settings-row-action="view"
                    aria-label="View memory"
                    onClick={() => setViewed(viewed === entry.path ? null : entry.path)}
                  >
                    {viewed === entry.path ? "Hide" : "View"}
                  </Button>
                </div>
              ))}
            </SettingsDataRegion>
            {!searching && (
              <div className="mt-3 flex flex-wrap gap-2">
                <Button
                  variant="outline"
                  size="sm"
                  {...settingsControlProps(MANAGED_MEMORY_ENTRY, "previous")}
                  disabled={pageIndex === 0 || busy}
                  onClick={() => {
                    setViewed(null);
                    setPageIndex(pageIndex - 1);
                  }}
                >
                  Previous
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  {...settingsControlProps(MANAGED_MEMORY_ENTRY, "next")}
                  disabled={!page.data.next_page_token || busy}
                  onClick={() => {
                    setViewed(null);
                    setTokens([...tokens.slice(0, pageIndex + 1), page.data.next_page_token]);
                    setPageIndex(pageIndex + 1);
                  }}
                >
                  Next
                </Button>
              </div>
            )}
          </div>
        )}
        {message && (
          <p role="status" className="mt-3 text-sm">
            {message}
          </p>
        )}
        <Dialog
          open={confirm}
          onOpenChange={(open) => {
            if (!busy) setConfirm(open);
          }}
        >
          <DialogContent
            {...settingsOverlayProps(MANAGED_MEMORY_ENTRY, "delete")}
            showCloseButton={!busy}
          >
            <DialogHeader>
              <DialogTitle>Delete selected memories?</DialogTitle>
              <DialogDescription>
                Delete {selected.size} selected memories across pages? This cannot be undone.
              </DialogDescription>
            </DialogHeader>
            <DialogFooter>
              <Button
                variant="ghost"
                data-settings-dialog-action="Cancel"
                disabled={busy}
                onClick={() => setConfirm(false)}
              >
                Cancel
              </Button>
              <Button
                variant="destructive"
                {...settingsControlProps(MANAGED_MEMORY_ENTRY, "confirmDelete")}
                loading={busy}
                onClick={() => void removeSelected()}
              >
                Delete memories
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      </SettingsItem>
    </SettingsGroup>
  );
}
