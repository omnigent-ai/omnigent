/**
 * Admin default-policies management page (``/settings/policies``; the legacy
 * ``/policies`` path redirects here). Rendered as a Settings sub-category.
 *
 * Lists every global default policy and lets admins add, toggle,
 * and remove them. The add-policy dialog reuses the same registry-
 * driven picker as the per-session policy UI in AgentInfo.
 *
 * Gated on the client by an early admin check (non-admins see a
 * "no permission" message) AND on the server by the route handlers
 * themselves — client-side gating is just UX.
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import { PlusIcon, RefreshCwIcon, ShieldCheckIcon, TrashIcon, XIcon } from "lucide-react";
import { PageScroll } from "@/components/PageScroll";
import { ModelValueCombobox } from "@/components/ModelValueCombobox";
import { SettingsLabel } from "@/components/SettingsLabel";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Switch } from "@/components/ui/switch";
import {
  useDefaultPolicies,
  useAddDefaultPolicy,
  useUpdateDefaultPolicy,
  useDeleteDefaultPolicy,
  PoliciesForbiddenError,
  type DefaultPolicy,
} from "@/hooks/useDefaultPolicies";
import { usePolicyRegistry, type PolicyRegistryEntry } from "@/hooks/usePolicies";
import { CLAUDE_NATIVE_MODELS } from "@/lib/claudeNativeModels";
import {
  getCurrentIsAdmin,
  getCurrentUserId,
  resolveIdentity,
  subscribeIdentity,
} from "@/lib/identity";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isBootFallbackInfo } from "@/lib/bootCapabilities";
import { isSingleUserMode } from "@/lib/capabilities";
import { coercePolicyParams } from "@/lib/policyParams";
import { SettingsItem } from "@/pages/settings/search/SettingsItem";
import { POLICIES_ADD_ENTRY, POLICIES_LIST_ENTRY } from "@/pages/settings/search/catalog/policies";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import {
  SettingsDataRegion,
  settingsOverlayProps,
  settingsRowOverlayProps,
} from "@/pages/settings/search/settingsOwnership";

// ---------------------------------------------------------------------------
// Add-policy dialog (registry-driven, same UX as session policies)
// ---------------------------------------------------------------------------

function AddDefaultPolicyDialog({
  registry,
  open,
  onOpenChange,
}: {
  registry: PolicyRegistryEntry[];
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const [selected, setSelected] = useState<string>("");
  const [filter, setFilter] = useState("");
  const [policyName, setPolicyName] = useState<string>("");
  const [factoryParams, setFactoryParams] = useState<Record<string, string>>({});
  const [paramError, setParamError] = useState<string | null>(null);
  const addPolicy = useAddDefaultPolicy();

  const entry = registry.find((r) => r.handler === selected);
  const rawSchema = entry?.params_schema as
    | {
        properties?: Record<
          string,
          {
            type?: string;
            description?: string;
            default?: unknown;
            enum?: string[];
            items?: { type?: string; enum?: string[]; "x-enum-source"?: string };
            uniqueItems?: boolean;
          }
        >;
        required?: string[];
      }
    | null
    | undefined;
  const modelIds = useMemo(() => CLAUDE_NATIVE_MODELS.map((m) => m.id), []);
  const properties = useMemo(() => {
    const props = rawSchema?.properties ?? {};
    if (!modelIds.length) return props;
    const enriched: typeof props = {};
    for (const [key, prop] of Object.entries(props)) {
      if (prop.items?.["x-enum-source"] === "models" && !prop.items.enum) {
        enriched[key] = { ...prop, items: { ...prop.items, enum: modelIds } };
      } else {
        enriched[key] = prop;
      }
    }
    return enriched;
  }, [rawSchema?.properties, modelIds]);
  const paramKeys = Object.keys(properties);

  function handleSelect(handler: string) {
    const e = registry.find((r) => r.handler === handler);
    setSelected(handler);
    setFilter("");
    setPolicyName(e ? e.name.toLowerCase().replace(/\s+/g, "_") : "");
    setFactoryParams({});
    setParamError(null);
  }

  function handleAdd() {
    if (!entry) return;
    let parsedParams: Record<string, unknown> | undefined;
    if (entry.kind === "factory" && paramKeys.length > 0) {
      const result = coercePolicyParams(paramKeys, properties, factoryParams);
      if (!result.ok) {
        setParamError(result.error);
        return;
      }
      parsedParams = result.params;
    }
    setParamError(null);
    const includeFactoryParams =
      entry.kind === "factory" ? { factory_params: parsedParams ?? {} } : {};
    addPolicy.mutate(
      {
        name: policyName || entry.name.toLowerCase().replace(/\s+/g, "_"),
        type: "python",
        handler: entry.handler,
        ...includeFactoryParams,
      },
      {
        onSuccess: () => {
          setSelected("");
          setPolicyName("");
          setFactoryParams({});
          onOpenChange(false);
        },
      },
    );
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        // Reset to the policy list on close so reopening never lands mid-config.
        if (!next) {
          setSelected("");
          setPolicyName("");
          setFactoryParams({});
          setParamError(null);
        }
        onOpenChange(next);
      }}
    >
      <DialogContent
        className="max-h-[80vh] overflow-y-auto sm:max-w-lg"
        {...settingsOverlayProps(POLICIES_ADD_ENTRY, "add")}
      >
        <DialogHeader>
          <DialogTitle>Add Global Policy</DialogTitle>
          <DialogDescription>Choose a policy to apply globally to all sessions.</DialogDescription>
        </DialogHeader>
        <div className="min-w-0 space-y-3 pt-1">
          {!selected &&
            (() => {
              const lowerFilter = filter.toLowerCase();
              const filtered = lowerFilter
                ? registry.filter(
                    (r) =>
                      r.name.toLowerCase().includes(lowerFilter) ||
                      r.description?.toLowerCase().includes(lowerFilter),
                  )
                : registry;
              return (
                <>
                  <input
                    {...settingsControlProps(POLICIES_ADD_ENTRY, "filter")}
                    type="text"
                    value={filter}
                    onChange={(e) => setFilter(e.target.value)}
                    placeholder="Filter policies..."
                    className="w-full rounded border border-border bg-background px-2 py-1.5 text-ui placeholder:text-muted-foreground/60 focus:outline-none focus:ring-1 focus:ring-ring"
                    autoFocus
                  />
                  <SettingsDataRegion
                    entry={POLICIES_ADD_ENTRY}
                    region="registry"
                    className="flex max-h-52 flex-col divide-y divide-border overflow-y-auto rounded border border-border"
                  >
                    {filtered.map((r) => (
                      <button
                        key={r.handler}
                        data-settings-row-action="choose"
                        data-settings-region-row
                        type="button"
                        onClick={() => handleSelect(r.handler)}
                        className="flex cursor-pointer flex-col gap-0.5 px-2.5 py-2 text-left hover:bg-muted"
                      >
                        <span className="text-ui">{r.name}</span>
                        {r.description && (
                          <span className="line-clamp-2 text-sm text-muted-foreground">
                            {r.description}
                          </span>
                        )}
                      </button>
                    ))}
                    {filtered.length === 0 && (
                      <p className="py-2 text-center text-sm text-muted-foreground">
                        No policies match your filter.
                      </p>
                    )}
                  </SettingsDataRegion>
                </>
              );
            })()}
          {entry && (
            <div className="flex flex-col gap-1 rounded border border-border bg-muted/50 px-2.5 py-2">
              <div className="flex items-center justify-between">
                <span className="text-ui font-medium">{entry.name}</span>
                <button
                  {...settingsControlProps(POLICIES_ADD_ENTRY, "change")}
                  type="button"
                  onClick={() => {
                    setSelected("");
                    setPolicyName("");
                    setFactoryParams({});
                    setParamError(null);
                  }}
                  className="cursor-pointer text-sm text-muted-foreground hover:text-foreground"
                >
                  Change
                </button>
              </div>
              {entry.description && (
                <p className="text-sm text-muted-foreground">{entry.description}</p>
              )}
            </div>
          )}
          {entry && (
            <div>
              <label className="flex items-center gap-1 text-sm text-muted-foreground">
                <span className="font-medium text-foreground">name</span>
              </label>
              <input
                {...settingsControlProps(POLICIES_ADD_ENTRY, "name")}
                type="text"
                value={policyName}
                onChange={(e) => setPolicyName(e.target.value)}
                className="mt-0.5 w-full rounded border border-border bg-background px-2 py-1.5 text-ui"
              />
            </div>
          )}
          {entry?.kind === "factory" && paramKeys.length > 0 && (
            <SettingsDataRegion
              entry={POLICIES_ADD_ENTRY}
              region="parameters"
              className="space-y-2"
            >
              {paramKeys.map((key) => {
                const prop = properties[key];
                const typeLabel =
                  prop?.type === "array" && prop.items?.enum
                    ? "multi-select"
                    : prop?.type === "array"
                      ? "comma-separated"
                      : prop?.type;
                const fieldLabel = typeLabel ? `${key} (${typeLabel})` : key;
                return (
                  <div key={key}>
                    {prop?.description ? (
                      <SettingsLabel
                        label={fieldLabel}
                        labelClassName="text-sm text-foreground"
                        description={prop.description}
                        descriptionClassName="break-words"
                      />
                    ) : (
                      <label className="flex items-center gap-1 text-sm text-muted-foreground">
                        <span className="font-medium text-foreground">{fieldLabel}</span>
                      </label>
                    )}
                    {prop?.type === "boolean" ? (
                      <select
                        data-settings-row-field="value"
                        aria-label={`Parameter ${key}`}
                        value={
                          factoryParams[key] ??
                          (prop?.default !== undefined ? String(prop.default) : "")
                        }
                        onChange={(e) =>
                          setFactoryParams((prev) => ({
                            ...prev,
                            [key]: e.target.value,
                          }))
                        }
                        className="mt-0.5 w-full rounded border border-border bg-background px-2 py-1.5 text-ui"
                      >
                        <option value="true">true</option>
                        <option value="false">false</option>
                      </select>
                    ) : prop?.type === "string" && prop.enum ? (
                      <select
                        data-settings-row-field="value"
                        aria-label={`Parameter ${key}`}
                        value={
                          factoryParams[key] ??
                          (prop?.default !== undefined
                            ? String(prop.default)
                            : (prop.enum[0] ?? ""))
                        }
                        onChange={(e) =>
                          setFactoryParams((prev) => ({
                            ...prev,
                            [key]: e.target.value,
                          }))
                        }
                        className="mt-0.5 w-full rounded border border-border bg-background px-2 py-1.5 text-ui"
                      >
                        {prop.enum.map((v) => (
                          <option key={v} value={v}>
                            {v}
                          </option>
                        ))}
                      </select>
                    ) : prop?.type === "array" && prop.items?.enum ? (
                      (() => {
                        const current = factoryParams[key]
                          ? factoryParams[key].split(",").filter(Boolean)
                          : Array.isArray(prop?.default)
                            ? (prop.default as string[])
                            : [];
                        return (
                          <div className="mt-0.5 space-y-1.5">
                            {current.length > 0 && (
                              <SettingsDataRegion
                                entry={POLICIES_ADD_ENTRY}
                                region="values"
                                className="flex flex-wrap gap-1"
                              >
                                {current.map((v) => (
                                  <span
                                    key={v}
                                    data-settings-region-row
                                    className="inline-flex items-center gap-0.5 rounded-md bg-muted px-1.5 py-0.5 text-sm"
                                  >
                                    {v}
                                    <button
                                      data-settings-row-action="remove"
                                      aria-label={`Remove ${v}`}
                                      type="button"
                                      onClick={() => {
                                        const next = current.filter((x) => x !== v);
                                        setFactoryParams((prev) => ({
                                          ...prev,
                                          [key]: next.join(","),
                                        }));
                                      }}
                                      className="ml-0.5 cursor-pointer text-muted-foreground hover:text-foreground"
                                    >
                                      <XIcon className="size-3" />
                                    </button>
                                  </span>
                                ))}
                              </SettingsDataRegion>
                            )}
                            <ModelValueCombobox
                              inputProps={{
                                ...settingsControlProps(POLICIES_ADD_ENTRY, "parameterValues", {
                                  runtime: key,
                                }),
                              }}
                              options={prop.items.enum}
                              selected={current}
                              onToggle={(v) => {
                                const next = current.includes(v)
                                  ? current.filter((x) => x !== v)
                                  : [...current, v];
                                setFactoryParams((prev) => ({
                                  ...prev,
                                  [key]: next.join(","),
                                }));
                              }}
                            />
                          </div>
                        );
                      })()
                    ) : (
                      <input
                        data-settings-row-field="value"
                        aria-label={`Parameter ${key}`}
                        type={
                          prop?.type === "integer" || prop?.type === "number" ? "number" : "text"
                        }
                        placeholder={
                          prop?.type === "array"
                            ? prop?.default !== undefined
                              ? (prop.default as string[]).join(", ")
                              : "comma-separated values"
                            : prop?.default !== undefined
                              ? String(prop.default)
                              : ""
                        }
                        value={factoryParams[key] ?? ""}
                        onChange={(e) =>
                          setFactoryParams((prev) => ({
                            ...prev,
                            [key]: e.target.value,
                          }))
                        }
                        className="mt-0.5 w-full rounded border border-border bg-background px-2 py-1.5 text-ui"
                      />
                    )}
                  </div>
                );
              })}
            </SettingsDataRegion>
          )}
          {(paramError || addPolicy.isError) && (
            <div
              role="alert"
              className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-ui text-destructive"
            >
              {paramError ?? addPolicy.error?.message}
            </div>
          )}
          <div className="flex justify-end gap-2 pt-1">
            <Button
              data-settings-dialog-action="Cancel"
              type="button"
              variant="outline"
              onClick={() => {
                // With a policy selected, Cancel steps back to the list so the
                // user can pick another; only close the dialog from the list.
                if (selected) {
                  setSelected("");
                  setFactoryParams({});
                  setParamError(null);
                } else {
                  onOpenChange(false);
                }
              }}
            >
              Cancel
            </Button>
            <Button
              {...settingsControlProps(POLICIES_ADD_ENTRY, "submit")}
              type="button"
              onClick={handleAdd}
              loading={addPolicy.isPending}
              disabled={!selected}
            >
              Add
            </Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

// ---------------------------------------------------------------------------
// Main page
// ---------------------------------------------------------------------------

export function PoliciesPage() {
  const info = useServerInfo();
  const capabilitiesLoading = info === "loading" || isBootFallbackInfo(info);
  // Explicit single-user local runtime: no auth endpoints exist, so skip the
  // admin probe. A multi-user header-auth deploy (same accounts_enabled:false
  // / login_url:null shape) is NOT single-user and keeps its admin gate.
  const isSingleUser = isSingleUserMode(info);
  const [meIsAdmin, setMeIsAdmin] = useState<boolean | null>(null);
  const {
    data: policies = [],
    refetch,
    error,
    isFetching,
  } = useDefaultPolicies(isSingleUser || meIsAdmin === true);
  // The backend may restrict listing global policies (HTTP 403). Treat that
  // like the non-admin case and hide the section rather than surfacing a raw
  // fetch error.
  const policiesForbidden = error instanceof PoliciesForbiddenError && !isFetching;
  const { data: registry = [] } = usePolicyRegistry();
  const updatePolicy = useUpdateDefaultPolicy();
  const deletePolicy = useDeleteDefaultPolicy();
  const [addOpen, setAddOpen] = useState(false);
  const [deleteCandidate, setDeleteCandidate] = useState<DefaultPolicy | null>(null);
  const [pendingAction, setPendingAction] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const registryByHandler = new Map(registry.map((r) => [r.handler, r]));

  const refresh = useCallback(() => {
    void refetch();
  }, [refetch]);

  // Admin probe via the mode-agnostic `/v1/me` identity (works under OIDC
  // too, unlike the accounts-only `/auth/me`). Skipped in single-user mode
  // because no auth endpoints exist and the backend skips admin enforcement.
  useEffect(() => {
    if (isSingleUser || capabilitiesLoading) return;
    let active = true;
    const update = (userId: string | null) => {
      if (!active || userId === null) return;
      setMeIsAdmin(getCurrentIsAdmin());
    };
    const unsubscribe = subscribeIdentity(() => update(getCurrentUserId()));
    void resolveIdentity().then(update);
    return () => {
      active = false;
      unsubscribe();
    };
  }, [isSingleUser, capabilitiesLoading]);

  if (!isSingleUser && meIsAdmin === null) {
    return (
      <div className="flex min-h-full items-center justify-center text-ui text-muted-foreground">
        Loading...
      </div>
    );
  }

  if (policiesForbidden || (!isSingleUser && meIsAdmin === false)) {
    return (
      <PageScroll
        maxWidthClassName="max-w-4xl"
        contentClassName="px-4 md:px-8"
        extraBottom="2.5rem"
        className="settings-page-scroll"
      >
        <h1 className="mb-2 text-2xl font-medium">Global Policies</h1>
        <p className="text-ui text-muted-foreground">
          You don't have permission to manage global policies.
        </p>
      </PageScroll>
    );
  }

  async function onConfirmDelete() {
    if (deleteCandidate === null || deleteCandidate.id === null) return;
    setPendingAction(true);
    setActionError(null);
    deletePolicy.mutate(deleteCandidate.id, {
      onSuccess: () => {
        setPendingAction(false);
        setDeleteCandidate(null);
      },
      onError: (err) => {
        setPendingAction(false);
        setActionError(err.message);
      },
    });
  }

  return (
    <PageScroll
      maxWidthClassName="max-w-4xl"
      contentClassName="px-4 md:px-8"
      extraBottom="2.5rem"
      className="settings-page-scroll"
    >
      <div className="mb-6 flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-medium">Global Policies</h1>
          <p className="mt-1 text-sm text-muted-foreground max-md:hidden">
            Policies applied to all sessions.
          </p>
        </div>
        <SettingsItem entry={POLICIES_ADD_ENTRY}>
          <Button
            {...settingsControlProps(POLICIES_ADD_ENTRY, "add")}
            onClick={() => setAddOpen(true)}
          >
            <PlusIcon /> Add policy
          </Button>
        </SettingsItem>
      </div>

      <SettingsItem entry={POLICIES_LIST_ENTRY}>
        {policies.length > 0 && (
          <SettingsDataRegion
            entry={POLICIES_LIST_ENTRY}
            region="policies"
            className="flex flex-col gap-3"
          >
            {policies.map((p) => {
              const registryEntry = registryByHandler.get(p.handler);
              const params = p.factory_params;
              const hasParams = params != null && Object.keys(params).length > 0;
              return (
                <div
                  key={p.id ?? p.name}
                  data-settings-region-row
                  className="rounded-lg border border-border bg-background p-4"
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="flex items-start gap-2.5 min-w-0">
                      <ShieldCheckIcon className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="text-ui font-medium">{p.name}</span>
                          {p.source === "config" && (
                            <span className="rounded-full bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">
                              Config
                            </span>
                          )}
                          {!p.enabled && p.source !== "config" && (
                            <span className="rounded-full bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">
                              Disabled
                            </span>
                          )}
                        </div>
                        {registryEntry?.description && (
                          <p className="mt-0.5 text-sm text-muted-foreground">
                            {registryEntry.description}
                          </p>
                        )}
                        <code className="mt-1 block text-sm text-muted-foreground/70">
                          {p.handler}
                        </code>
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      {p.source !== "config" ? (
                        <>
                          <Switch
                            data-settings-row-action="toggle"
                            checked={p.enabled}
                            onCheckedChange={(checked) =>
                              updatePolicy.mutate({
                                policyId: p.id!,
                                enabled: checked,
                              })
                            }
                            aria-label={`Toggle ${p.name}`}
                            componentId="settings.policies.toggle_enabled"
                          />
                          <Button
                            data-settings-row-action="remove"
                            variant="ghost"
                            size="icon"
                            className="size-8 text-muted-foreground hover:text-destructive"
                            title="Remove policy"
                            onClick={() => setDeleteCandidate(p)}
                            disabled={pendingAction}
                          >
                            <TrashIcon className="size-3.5" />
                          </Button>
                        </>
                      ) : null}
                    </div>
                  </div>
                  {hasParams && (
                    <div className="ml-6.5 mt-2 rounded-md border border-border/60 bg-muted/40 px-3 py-2">
                      <span className="text-[10px] font-medium uppercase tracking-wider text-muted-foreground/70">
                        Parameters
                      </span>
                      <div className="mt-1 flex flex-col gap-0.5">
                        {Object.entries(params).map(([key, value]) => (
                          <div key={key} className="flex items-baseline gap-1.5 text-sm">
                            <span className="font-medium text-foreground/80">{key}:</span>
                            <span className="text-muted-foreground">
                              {Array.isArray(value) ? value.join(", ") : String(value)}
                            </span>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              );
            })}
          </SettingsDataRegion>
        )}

        {policies.length === 0 && (
          <p className="text-ui text-muted-foreground">
            No global policies configured. Add one to apply it to all sessions.
          </p>
        )}

        <div className="mt-3 flex items-center justify-end">
          <Button
            {...settingsControlProps(POLICIES_LIST_ENTRY, "refresh")}
            variant="ghost"
            size="sm"
            onClick={refresh}
          >
            <RefreshCwIcon /> Refresh
          </Button>
        </div>
      </SettingsItem>

      <AddDefaultPolicyDialog registry={registry} open={addOpen} onOpenChange={setAddOpen} />

      {/* Delete confirmation */}
      <Dialog
        open={deleteCandidate !== null}
        onOpenChange={(open) => {
          if (pendingAction) return;
          if (!open) {
            setDeleteCandidate(null);
            setActionError(null);
          }
        }}
      >
        <DialogContent {...settingsRowOverlayProps(POLICIES_LIST_ENTRY, "policies", "remove")}>
          <DialogHeader>
            <DialogTitle>Remove {deleteCandidate?.name}?</DialogTitle>
            <DialogDescription>
              This removes the global policy from all sessions. Existing session-level policies with
              the same handler are unaffected.
            </DialogDescription>
          </DialogHeader>
          {actionError !== null && (
            <div
              role="alert"
              className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-ui text-destructive"
            >
              {actionError}
            </div>
          )}
          <DialogFooter>
            <Button
              data-settings-row-action="cancel"
              variant="ghost"
              onClick={() => setDeleteCandidate(null)}
              disabled={pendingAction}
            >
              Cancel
            </Button>
            <Button
              data-settings-row-action="remove"
              variant="destructive"
              onClick={() => void onConfirmDelete()}
              loading={pendingAction}
            >
              Remove
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </PageScroll>
  );
}
