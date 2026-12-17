import { useEffect, useState, type Dispatch, type FormEvent, type SetStateAction } from "react";
import {
  skipToken,
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  FACTORY_KPI_METRICS,
  factoryKeys,
  getFactoryKpis,
  setFactoryKpis,
  writeErrorMessage,
  type FactoryKpi,
  type FactoryKpis,
} from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import { randomUUID } from "@/lib/randomUUID";
import type { TeamAccess } from "./FactoryTeamDialog";

const MAX_KPIS = 6;
type Draft = Omit<FactoryKpi, "target"> & { key: string; target: string };
type EditableKpis = FactoryKpis & { revision: number };

function draft(kpi?: FactoryKpi): Draft {
  return {
    name: "",
    why: "",
    metric: "merged_prs",
    direction: "at_least",
    not_measured_reason: null,
    ...kpi,
    key: randomUUID(),
    target: kpi?.target?.toString() ?? "",
  };
}

/** Definitions load only when opened from the visible Summary KPI section. */
export function FactoryProjectKpis({
  projectId,
  access,
  active,
}: {
  projectId: string;
  access: TeamAccess;
  active: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<EditableKpis | null>(null);
  const [rows, setRows] = useState<Draft[]>([]);
  const [saveError, setSaveError] = useState<Error | null>(null);
  const client = useQueryClient();
  const refusal = useQuery({
    queryKey: factoryKeys.kpisRefusal(projectId),
    queryFn: skipToken,
    initialData: false,
    gcTime: Infinity,
  });
  function refuseDefinitions(error: unknown) {
    if (error instanceof ApiError && [401, 403, 404].includes(error.status))
      client.setQueryData(factoryKeys.kpisRefusal(projectId), true);
  }
  const busy = useIsMutating({ mutationKey: [...factoryKeys.kpis(projectId), "edit"] }) > 0;
  const kpis = useQuery({
    queryKey: factoryKeys.kpis(projectId),
    queryFn: async () => {
      try {
        return await getFactoryKpis(projectId);
      } catch (error) {
        refuseDefinitions(error);
        throw error;
      }
    },
    enabled: open && active && !refusal.data,
    retry: false,
    staleTime: 30_000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const denied = refusal.data;
  useEffect(() => {
    if (!active) setOpen(false);
  }, [active]);
  useEffect(() => {
    if (denied) {
      setOpen(false);
      setEditing(null);
      setSaveError(null);
    }
  }, [denied]);
  if (denied) return null;
  const current = kpis.data;
  const revision = current?.revision;
  function renderBody() {
    if (editing && access.owner)
      return (
        <KpiEditor
          projectId={projectId}
          pending={busy}
          current={editing}
          rows={rows}
          setRows={setRows}
          saveError={saveError}
          setSaveError={setSaveError}
          onReloadError={refuseDefinitions}
          onClose={() => {
            setEditing(null);
            setSaveError(null);
          }}
        />
      );
    if (kpis.isPending) return <p role="status">Loading KPIs…</p>;
    if (kpis.isError)
      return (
        <div className="space-y-2">
          <p role="alert">KPI definitions unavailable.</p>
          <Button variant="outline" onClick={() => void kpis.refetch()}>
            Retry KPIs
          </Button>
        </div>
      );
    if (current?.readable === false)
      return (
        <p role="alert">These saved KPI definitions cannot be read. They have been preserved.</p>
      );
    if (current)
      return (
        <>
          {current.kpis.length === 0 ? (
            <p className="text-sm text-muted-foreground">No KPI definitions yet.</p>
          ) : (
            <ul className="grid gap-4 @lg/kpis:grid-cols-2">
              {current.kpis.map((kpi) => (
                <li
                  key={kpi.name}
                  className="space-y-2 rounded-[16px] border border-border/60 bg-background p-4 shadow-sm"
                >
                  <h3 className="font-medium wrap-break-word">{kpi.name}</h3>
                  <p className="text-sm text-muted-foreground">{kpi.why}</p>
                  <p className="text-sm">{FACTORY_KPI_METRICS[kpi.metric]?.label ?? kpi.metric}</p>
                  {kpi.target !== null && (
                    <p className="text-sm">
                      Target: {kpi.direction === "at_most" ? "At most" : "At least"}{" "}
                      {kpi.target.toLocaleString()} {FACTORY_KPI_METRICS[kpi.metric]?.unit ?? ""}
                    </p>
                  )}
                  {kpi.not_measured_reason && (
                    <p className="text-sm text-muted-foreground">{kpi.not_measured_reason}</p>
                  )}
                </li>
              ))}
            </ul>
          )}
          <p className="text-xs text-muted-foreground">
            Definitions only. Measured values and trends are not shown here.
          </p>
          {access.owner && typeof revision === "number" && Number.isSafeInteger(revision) && (
            <Button
              variant="outline"
              onClick={() => {
                setRows(current.kpis.length ? current.kpis.map(draft) : [draft()]);
                setEditing({ ...current, revision });
              }}
            >
              {current.kpis.length ? "Edit KPIs" : "Add KPIs"}
            </Button>
          )}
        </>
      );
    return null;
  }
  return (
    <Dialog
      open={open && active}
      onOpenChange={(next) => {
        if (busy && !next) return;
        setOpen(next);
      }}
    >
      <DialogTrigger asChild>
        <Button variant="outline" size="sm">
          KPI definitions
        </Button>
      </DialogTrigger>
      <DialogContent
        showCloseButton={!busy}
        className="@container/kpis max-h-[85dvh] overflow-y-auto sm:max-w-2xl"
      >
        <DialogHeader>
          <DialogTitle>Project KPI definitions · Beta</DialogTitle>
          <DialogDescription>
            Targets for this project. Only the project owner or its Lead can change them.
          </DialogDescription>
        </DialogHeader>
        {renderBody()}
      </DialogContent>
    </Dialog>
  );
}

function KpiEditor({
  projectId,
  pending,
  current,
  rows,
  setRows,
  saveError,
  setSaveError,
  onReloadError,
  onClose,
}: {
  projectId: string;
  pending: boolean;
  current: EditableKpis;
  rows: Draft[];
  setRows: Dispatch<SetStateAction<Draft[]>>;
  saveError: Error | null;
  setSaveError: (error: Error | null) => void;
  onReloadError: (error: Error) => void;
  onClose: () => void;
}) {
  const client = useQueryClient();
  async function acceptDefinitions(next: FactoryKpis) {
    if (client.getQueryData(factoryKeys.kpisRefusal(projectId)) === true) return;
    await client.cancelQueries({ queryKey: factoryKeys.kpis(projectId), exact: true });
    if (client.getQueryData(factoryKeys.kpisRefusal(projectId)) === true) return;
    client.setQueryData(factoryKeys.kpis(projectId), next);
    await client.cancelQueries({ queryKey: factoryKeys.kpiValuesAll(projectId) });
    void client.invalidateQueries({ queryKey: factoryKeys.kpiValuesAll(projectId) });
    onClose();
  }
  const save = useMutation({
    mutationKey: [...factoryKeys.kpis(projectId), "edit"],
    mutationFn: (definitions: FactoryKpi[]) =>
      setFactoryKpis(projectId, definitions, current.revision),
    onMutate: () => setSaveError(null),
    onError: setSaveError,
    onSuccess: acceptDefinitions,
  });
  const reload = useMutation({
    mutationKey: [...factoryKeys.kpis(projectId), "edit"],
    mutationFn: () => getFactoryKpis(projectId),
    onError: onReloadError,
    onSuccess: acceptDefinitions,
  });
  const refused = saveError instanceof ApiError && saveError.status === 409;
  const unreadable =
    saveError instanceof ApiError &&
    saveError.status === 409 &&
    saveError.code === "kpi_definitions_unreadable";
  const conflict = refused && saveError.code === "conflict";
  const busy = pending || save.isPending || reload.isPending;
  function conflictHint() {
    if (unreadable)
      return " Saved definitions are preserved, and your draft is kept. Copy any changes you want to keep before choosing Discard draft and reload.";
    if (refused)
      return " Your draft is kept. Copy any changes you want to keep before choosing Discard draft and reload. If a storage limit was reached, retry after it is resolved.";
    return null;
  }
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !event.currentTarget.reportValidity()) return;
    reload.reset();
    save.mutate(
      rows.map(({ key: _key, target, ...row }) => ({
        ...row,
        name: row.name.trim(),
        why: row.why.trim(),
        target: target.trim() === "" ? null : Number(target),
        direction: target.trim() === "" ? null : (row.direction ?? "at_least"),
        not_measured_reason: row.metric === "none" ? row.not_measured_reason?.trim() || null : null,
      })),
    );
  }
  return (
    <form onSubmit={submit} className="space-y-4">
      {rows.map((row, index) => (
        <KpiFields
          key={row.key}
          row={row}
          index={index}
          disabled={busy}
          onChange={(change) =>
            setRows((all) =>
              all.map((item) => (item.key === row.key ? { ...item, ...change } : item)),
            )
          }
          onRemove={() => setRows((all) => all.filter((item) => item.key !== row.key))}
        />
      ))}
      <Button
        type="button"
        variant="ghost"
        disabled={busy || rows.length >= MAX_KPIS}
        onClick={() => setRows((all) => [...all, draft()])}
      >
        Add a KPI
      </Button>
      {rows.length === 0 && (
        <p className="text-sm">Saving will clear the current KPI definitions.</p>
      )}
      <p className="text-xs text-muted-foreground">
        Saving keeps earlier definitions in the revision history. Closing this dialog keeps your
        draft. Cancel discards it.
      </p>
      {saveError && (
        <p role="alert" className="text-sm text-destructive">
          {unreadable
            ? "Saved KPI definitions cannot be read."
            : conflict
              ? "KPI definitions could not be saved. The saved definitions may have changed, be unreadable, or have reached a storage limit."
              : writeErrorMessage(saveError)}
          {conflictHint()}
        </p>
      )}
      {reload.error && (
        <p role="alert" className="text-sm text-destructive">
          {writeErrorMessage(reload.error)}
        </p>
      )}
      <div className="flex flex-wrap justify-end gap-2">
        <Button type="button" variant="outline" disabled={busy} onClick={() => reload.mutate()}>
          Discard draft and reload
        </Button>
        <Button
          type="button"
          variant="ghost"
          disabled={busy}
          onClick={() => {
            if (refused)
              void client.resetQueries({ queryKey: factoryKeys.kpis(projectId), exact: true });
            onClose();
          }}
        >
          Cancel
        </Button>
        <Button type="submit" disabled={busy} loading={save.isPending}>
          Save KPIs
        </Button>
      </div>
    </form>
  );
}

function KpiFields({
  row,
  index,
  disabled,
  onChange,
  onRemove,
}: {
  row: Draft;
  index: number;
  disabled: boolean;
  onChange: (change: Partial<Draft>) => void;
  onRemove: () => void;
}) {
  const label = (name: string) => `KPI ${index + 1} ${name}`;
  const metricInfo = FACTORY_KPI_METRICS[row.metric];
  let targetLabel = "Target";
  if (row.metric === "none") targetLabel = "Target (optional)";
  else if (metricInfo?.unit) targetLabel = `Target (${metricInfo.unit})`;

  return (
    <fieldset disabled={disabled} className="grid gap-3 rounded-lg border p-3 @lg/kpis:grid-cols-2">
      <legend className="px-1 text-sm font-medium">KPI {index + 1}</legend>
      <label className="space-y-1 text-sm">
        Name
        <Input
          aria-label={label("name")}
          required
          maxLength={80}
          value={row.name}
          onChange={(event) => onChange({ name: event.target.value })}
        />
      </label>
      <div className="space-y-1 text-sm">
        <span>Metric</span>
        <Select
          disabled={disabled}
          value={row.metric}
          onValueChange={(metric) => onChange({ metric: metric as FactoryKpi["metric"] })}
        >
          <SelectTrigger className="w-full" aria-label={label("metric")}>
            <SelectValue>{metricInfo?.label ?? row.metric}</SelectValue>
          </SelectTrigger>
          <SelectContent>
            {Object.entries(FACTORY_KPI_METRICS).map(([id, metric]) => (
              <SelectItem key={id} value={id}>
                {metric.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <label className="space-y-1 text-sm @lg/kpis:col-span-2">
        Why it matters
        <Input
          aria-label={label("why it matters")}
          required
          maxLength={500}
          value={row.why}
          onChange={(event) => onChange({ why: event.target.value })}
        />
      </label>
      {row.metric === "none" && (
        <label className="space-y-1 text-sm @lg/kpis:col-span-2">
          Why it is not measured yet
          <Input
            aria-label={label("reason it is not measured")}
            required
            maxLength={300}
            value={row.not_measured_reason ?? ""}
            onChange={(event) => onChange({ not_measured_reason: event.target.value })}
          />
        </label>
      )}
      <div className="space-y-1 text-sm">
        <span>Direction</span>
        <Select
          disabled={disabled}
          value={row.direction ?? "at_least"}
          onValueChange={(direction) =>
            onChange({ direction: direction as FactoryKpi["direction"] })
          }
        >
          <SelectTrigger className="w-full" aria-label={label("direction")}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="at_least">At least</SelectItem>
            <SelectItem value="at_most">At most</SelectItem>
          </SelectContent>
        </Select>
      </div>
      <label className="space-y-1 text-sm">
        {targetLabel}
        <Input
          aria-label={label("target")}
          type="number"
          required={row.metric !== "none"}
          min={0}
          step="any"
          value={row.target}
          onChange={(event) => onChange({ target: event.target.value })}
        />
      </label>
      <Button type="button" variant="ghost" className="justify-self-start" onClick={onRemove}>
        Remove KPI {index + 1}
      </Button>
    </fieldset>
  );
}
