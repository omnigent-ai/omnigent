// Project settings section that disables MCP servers for every Claude or Codex
// session filed in the project, on top of each host's own toggles. It saves each
// change on its own, apart from the project settings form, and is hidden while
// the server applies no MCP enablement.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type KeyboardEvent, useMemo, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useHostMcpServers } from "@/hooks/useHarnessInventory";
import {
  getProjectMcpDisabled,
  type ProjectMcpDisabled,
  type ProjectMcpHarness,
  projectMcpDisabledKey,
  type ProjectMcpServerKey,
  setProjectMcpDisabled,
} from "@/lib/projectMcpDisabledApi";
import { isSupersededWrite } from "@/lib/supersededWrite";

const HARNESS_LABELS: Record<string, string> = {
  claude: "Claude",
  codex: "Codex",
  cursor: "Cursor",
  pi: "Pi",
};

interface McpRow {
  id: string;
  harness: string;
  server: string;
  plugin: string | null;
  /** The project disables it now. */
  saved: boolean;
  /** Its harness family applies project disables. */
  supported: boolean;
  /** The host pins it, so the host's own toggle can't change it. */
  managed: boolean;
}

function rowId(harness: string, server: string, plugin: string | null | undefined): string {
  return JSON.stringify([harness, plugin ?? null, server]);
}

/** Saved disables first, then the host's other servers, each listed once. */
export function projectMcpRows(
  state: ProjectMcpDisabled,
  hostServers: readonly {
    harness: string;
    name: string;
    plugin?: string | null;
    managed?: boolean;
  }[],
): McpRow[] {
  const active = new Set<string>(state.active_harnesses);
  const managed = new Set(
    hostServers.filter((row) => row.managed).map((row) => rowId(row.harness, row.name, row.plugin)),
  );
  const rows = new Map<string, McpRow>();
  const add = (harness: string, server: string, plugin: string | null, saved: boolean) => {
    const id = rowId(harness, server, plugin);
    if (rows.has(id)) return;
    rows.set(id, {
      id,
      harness,
      server,
      plugin,
      saved,
      // Only Claude rows carry a plugin, so another family's plugin row can't be keyed.
      supported: active.has(harness) && (plugin === null || harness === "claude"),
      managed: managed.has(id),
    });
  };
  for (const key of state.disabled) add(key.harness, key.server, key.plugin ?? null, true);
  for (const row of hostServers) add(row.harness, row.name, row.plugin ?? null, false);
  return [...rows.values()];
}

function rowLabel(row: { server: string; plugin: string | null }): string {
  return row.plugin ? `${row.server} (${row.plugin} plugin)` : row.server;
}

export function ProjectMcpDisabledField({
  projectId,
  hostId,
  onDropdownOpenChange,
}: {
  projectId: string;
  /** A connected host whose MCP servers to suggest; `null` lists only saved and typed ones. */
  hostId: string | null;
  onDropdownOpenChange?: (open: boolean) => void;
}) {
  const client = useQueryClient();
  const queryKey = projectMcpDisabledKey(projectId);
  const state = useQuery({
    queryKey,
    queryFn: ({ signal }) => getProjectMcpDisabled(projectId, signal),
  });
  const enabled = state.data != null;
  const host = useHostMcpServers(hostId, enabled);
  const update = useMutation({
    mutationFn: ({ key, disabled }: { key: ProjectMcpServerKey; disabled: boolean }) =>
      setProjectMcpDisabled(projectId, key, disabled),
    onSuccess: (next) => {
      client.setQueryData(queryKey, next);
      toast.success("Applies the next time a session in this project starts");
    },
    onError: (error) => {
      // A newer change to the same server replaced this one and reports for itself.
      if (isSupersededWrite(error)) return;
      toast.error(error.message || "Couldn't update this project's MCP servers. Try again.");
    },
  });
  const [harness, setHarness] = useState<ProjectMcpHarness | null>(null);
  const [server, setServer] = useState("");
  const [plugin, setPlugin] = useState("");

  const rows = useMemo(
    () => (state.data ? projectMcpRows(state.data, host.data ?? []) : []),
    [state.data, host.data],
  );

  if (state.isError) {
    return (
      <p className="text-muted-foreground text-sm" data-testid="project-mcp-disabled-error">
        Couldn't load this project's MCP servers.
      </p>
    );
  }
  // Hidden until loaded, and while the server applies no MCP enablement.
  if (!state.data) return null;
  const active = state.data.active_harnesses;
  const manualHarness = harness !== null && active.includes(harness) ? harness : active[0];
  const busy = update.isPending;
  const addManual = () => {
    const name = server.trim();
    if (!name || !manualHarness) return;
    const pluginName = manualHarness === "claude" ? plugin.trim() : "";
    update.mutate(
      {
        key: { harness: manualHarness, server: name, plugin: pluginName || null },
        disabled: true,
      },
      {
        onSuccess: () => {
          setServer("");
          setPlugin("");
        },
      },
    );
  };
  // These inputs sit inside the settings form; Enter adds the server instead of saving.
  const onManualKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    addManual();
  };

  return (
    <section className="flex flex-col gap-2 text-sm" data-testid="project-mcp-disabled">
      <span className="font-medium text-ui">MCP servers</span>
      <p className="text-muted-foreground">
        Servers checked here don't start in Claude or Codex sessions in this project, on top of each
        host's own settings. Unchecking removes only this project's disable; the host's settings
        still apply. Changes save immediately and apply the next time a session starts.
      </p>
      {rows.length > 0 && (
        <ul className="flex flex-col gap-1.5" data-testid="project-mcp-disabled-rows">
          {rows.map((row) => {
            const label = rowLabel(row);
            // A host-pinned server stays locked here, saved or not.
            const editable = row.supported && !row.managed && !busy;
            return (
              <li key={row.id} className="flex items-center justify-between gap-3">
                <span className="flex min-w-0 flex-col">
                  <span className="truncate">{label}</span>
                  <span className="text-muted-foreground">
                    {HARNESS_LABELS[row.harness] ?? row.harness}
                    {!row.supported
                      ? " · Not supported"
                      : row.managed
                        ? " · Controlled on this host"
                        : ""}
                  </span>
                </span>
                {row.supported && (
                  <label className="flex shrink-0 items-center gap-2">
                    <Checkbox
                      aria-label={`Disable ${label} for this project`}
                      checked={row.saved}
                      disabled={!editable}
                      onCheckedChange={(checked) =>
                        update.mutate({
                          key: {
                            harness: row.harness as ProjectMcpHarness,
                            server: row.server,
                            plugin: row.plugin,
                          },
                          disabled: checked === true,
                        })
                      }
                    />
                    <span>Disable for this project</span>
                  </label>
                )}
              </li>
            );
          })}
        </ul>
      )}
      <div className="flex flex-wrap items-center gap-2" data-testid="project-mcp-disabled-add">
        {active.length > 1 && (
          <Select
            value={manualHarness}
            onValueChange={(value) => setHarness(value as ProjectMcpHarness)}
            onOpenChange={onDropdownOpenChange}
          >
            <SelectTrigger className="w-28" aria-label="Harness">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {active.map((family) => (
                <SelectItem key={family} value={family}>
                  {HARNESS_LABELS[family] ?? family}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
        <input
          aria-label="MCP server name"
          className="min-w-0 flex-1 rounded-md border bg-transparent px-3 py-1.5 text-ui outline-none"
          placeholder={`${HARNESS_LABELS[manualHarness] ?? manualHarness} server name`}
          value={server}
          onChange={(event) => setServer(event.target.value)}
          onKeyDown={onManualKeyDown}
        />
        {manualHarness === "claude" && (
          <input
            aria-label="Plugin (optional)"
            className="w-32 rounded-md border bg-transparent px-3 py-1.5 text-ui outline-none"
            placeholder="Plugin (optional)"
            value={plugin}
            onChange={(event) => setPlugin(event.target.value)}
            onKeyDown={onManualKeyDown}
          />
        )}
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={busy || !server.trim()}
          onClick={addManual}
        >
          Disable for this project
        </Button>
      </div>
    </section>
  );
}
