// A Factory project's Team: its mandate, its Lead and its roles with their
// instructions for this project, and the owner's way into each role's session.
// Controls follow the caller's level; anything the server refuses shows inline.

import { useState, type FormEvent, type ReactNode, type Ref } from "react";
import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { PlusIcon, UsersIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import { Textarea } from "@/components/ui/textarea";
import {
  LEAD_IDENTITY_ID,
  FACTORY_REVIEWERS_MAX,
  createIdentity,
  deleteIdentity,
  factoryKeys,
  listIdentities,
  restoreIdentity,
  retireIdentity,
  startIdentitySession,
  updateIdentity,
  updateMandate,
  setFactoryRouter,
  setFactoryReviewer,
  setFactoryReviewers,
  writeErrorMessage,
  type FactorySettings,
  type IdentityEdit,
  type IdentityPage,
  type ProjectIdentity,
} from "@/lib/factoryApi";
import { LEVEL_MANAGE } from "@/lib/permissionsApi";
import { Link, useNavigate } from "@/lib/routing";
import { cn } from "@/lib/utils";
import {
  APPROVAL_SKIPPING_MODES,
  IdentitySessionSettings,
  sameOverrides,
  normalizedOverrides,
  type SessionOverrides,
} from "./FactoryIdentitySettings";

/** Character caps; the server also validates UTF-8 byte and storage limits. */
const NAME_MAX_CHARS = 60;
const INSTRUCTIONS_MAX_CHARS = 8_000;
const MANDATE_MAX_CHARS = 32_000;
const RETIRE_REASON_MAX_CHARS = 200;

/** Shown once the mandate or a role's instructions are saved. */
export const SNAPSHOT_NOTE =
  "Saved. Running sessions keep their current instructions until they’re restarted.";
/** Shown once only a role's session settings are saved. */
export const SETTINGS_NOTE =
  "Saved. Running sessions keep their current settings until they’re restarted.";

const MANDATE = "mandate";
const NEW_ROLE = "new";

/** Ownership comes from the caller's own project listing, never their share level. */
export interface TeamAccess {
  owner: boolean;
  canManage: boolean;
}

export function teamAccess(owner: boolean, level: number): TeamAccess {
  return { owner, canManage: owner || level >= LEVEL_MANAGE };
}

/** Opens the project's Team. */
export function FactoryTeamButton({
  projectId,
  projectName,
  settings,
  access,
  buttonRef,
  initialSelection,
  onClosed,
}: {
  projectId: string;
  projectName: string;
  settings: FactorySettings;
  access: TeamAccess;
  buttonRef?: Ref<HTMLButtonElement>;
  initialSelection?: string;
  onClosed?: () => void;
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button ref={buttonRef} size="sm" variant="outline" onClick={() => setOpen(true)}>
        <UsersIcon /> Team
      </Button>
      {open && (
        <FactoryTeamDialog
          projectId={projectId}
          projectName={projectName}
          settings={settings}
          access={access}
          initialSelection={initialSelection}
          onClose={() => {
            setOpen(false);
            onClosed?.();
          }}
        />
      )}
    </>
  );
}

export function FactoryTeamDialog({
  projectId,
  projectName,
  settings,
  access,
  onClose,
  initialSelection,
}: {
  projectId: string;
  projectName: string;
  settings: FactorySettings;
  access: TeamAccess;
  onClose: () => void;
  initialSelection?: string;
}) {
  const identities = useQuery({
    queryKey: factoryKeys.identities(projectId),
    queryFn: () => listIdentities(projectId),
  });
  // The mandate, the new-role form, or an identity's id.
  const [selected, setSelected] = useState<string>(initialSelection ?? LEAD_IDENTITY_ID);
  const all = identities.data?.data ?? [];
  const lead = all.find((identity) => identity.is_lead);
  const agentSelectionSupported =
    all.length > 0 &&
    all.every((identity) => identity.agent_id === null || typeof identity.agent_id === "string");
  const reviewerSupported =
    Array.isArray(identities.data?.reviewer_identity_ids) ||
    identities.data?.reviewer_identity_id === null ||
    typeof identities.data?.reviewer_identity_id === "string";
  const roles = all.filter((identity) => !identity.is_lead);
  const current = all.find((identity) => identity.id === selected);
  // A missing selection falls back to the mandate.
  let pane = MANDATE;
  if (selected === NEW_ROLE && access.canManage) pane = NEW_ROLE;
  else if (current !== undefined) pane = current.id;
  return (
    <Dialog open onOpenChange={(next) => !next && onClose()}>
      <DialogContent
        className="max-h-[85dvh] overflow-y-auto sm:max-w-3xl"
        data-testid="factory-team-dialog"
      >
        <DialogHeader>
          <DialogTitle>Team</DialogTitle>
          <DialogDescription>
            The roles that work in <span className="font-medium">{projectName}</span>, and the
            mandate they all follow.
          </DialogDescription>
        </DialogHeader>
        {identities.isError && identities.data !== undefined && (
          <div role="alert" className="text-sm text-destructive">
            Couldn't refresh the team. Your changes are kept.
            <Button variant="outline" size="sm" onClick={() => void identities.refetch()}>
              Try again
            </Button>
          </div>
        )}
        {identities.isPending && (
          <Spinner className="size-5 text-muted-foreground" aria-label="Loading team" />
        )}
        {identities.isError && identities.data === undefined && (
          <div role="alert" className="flex flex-col items-start gap-2 text-sm">
            <span className="text-muted-foreground">Couldn’t load this project’s team.</span>
            <Button variant="outline" size="sm" onClick={() => void identities.refetch()}>
              Try again
            </Button>
          </div>
        )}
        {identities.data !== undefined && (
          <div className="flex flex-col gap-4 sm:flex-row">
            <nav aria-label="Team" className="flex shrink-0 flex-col gap-1 sm:w-48">
              <TeamNavItem active={pane === MANDATE} onClick={() => setSelected(MANDATE)}>
                Mandate
              </TeamNavItem>
              {lead && (
                <TeamNavItem active={pane === lead.id} onClick={() => setSelected(lead.id)}>
                  {lead.name}
                </TeamNavItem>
              )}
              {roles.map((identity) => (
                <TeamNavItem
                  key={identity.id}
                  active={pane === identity.id}
                  onClick={() => setSelected(identity.id)}
                >
                  <span className={cn("truncate", identity.retired && "text-muted-foreground")}>
                    {identity.name}
                  </span>
                  {identity.retired && <span className="sr-only"> (retired)</span>}
                </TeamNavItem>
              ))}
              {access.canManage && (
                <TeamNavItem active={pane === NEW_ROLE} onClick={() => setSelected(NEW_ROLE)}>
                  <PlusIcon /> New role
                </TeamNavItem>
              )}
            </nav>
            <div className="flex min-w-0 flex-1 flex-col gap-3">
              <RoutingChoices
                projectId={projectId}
                identities={all}
                access={access}
                reviewerSupported={reviewerSupported}
                reviewerIdentityId={identities.data?.reviewer_identity_id ?? null}
                reviewerIdentityIds={identities.data.reviewer_identity_ids}
              />
              {pane === MANDATE && (
                <MandateEditor projectId={projectId} settings={settings} access={access} />
              )}
              {pane === NEW_ROLE && (
                <NewRoleForm
                  projectId={projectId}
                  owner={access.owner}
                  agentSelectionSupported={agentSelectionSupported}
                  onCreated={setSelected}
                />
              )}
              {pane !== MANDATE && pane !== NEW_ROLE && current && (
                <IdentityPane
                  key={current.id}
                  projectId={projectId}
                  identity={current}
                  access={access}
                  onDeleted={() => setSelected(MANDATE)}
                />
              )}
            </div>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}

function TeamNavItem({
  active,
  onClick,
  children,
}: {
  active: boolean;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <Button
      type="button"
      variant={active ? "secondary" : "ghost"}
      size="sm"
      className="justify-start"
      aria-current={active ? "true" : undefined}
      onClick={onClick}
    >
      {children}
    </Button>
  );
}

function InlineError({ error }: { error: unknown }) {
  if (!error) return null;
  return (
    <p role="alert" className="text-sm text-destructive">
      {writeErrorMessage(error)}
    </p>
  );
}

function SavedNote({ children }: { children: ReactNode }) {
  return (
    <p role="status" className="text-sm text-muted-foreground" data-testid="factory-team-saved">
      {children}
    </p>
  );
}

function useIdentityWriteState(projectId: string, identityId: string) {
  const queryClient = useQueryClient();
  const mutationKey = ["factory", projectId, "identity-write", identityId];
  const filter = { mutationKey, exact: true };
  return {
    mutationKey,
    busy: useIsMutating(filter) > 0,
    canStartWrite: () => queryClient.isMutating(filter) === 0,
  };
}

function useTeamCache(projectId: string) {
  const queryClient = useQueryClient();
  const queryKey = factoryKeys.identities(projectId);
  return {
    refresh: () => queryClient.invalidateQueries({ queryKey }),
    cacheIdentity: (identity: ProjectIdentity) =>
      queryClient.setQueryData<IdentityPage>(
        queryKey,
        (page) =>
          page && {
            ...page,
            data: page.data.some((item) => item.id === identity.id)
              ? page.data.map((item) => (item.id === identity.id ? identity : item))
              : [...page.data, identity],
          },
      ),
    cacheAssignment: (kind: "router" | "reviewer", identityId: string | null) =>
      queryClient.setQueryData<IdentityPage>(
        queryKey,
        (page) =>
          page && {
            ...page,
            [`${kind}_identity_id`]: identityId,
            data: page.data.map((identity) => ({
              ...identity,
              [kind]: identity.id === identityId,
            })),
          },
      ),
    cacheReviewers: (identityIds: string[]) =>
      queryClient.setQueryData<IdentityPage>(
        queryKey,
        (page) =>
          page && {
            ...page,
            reviewer_identity_id: identityIds[0] ?? null,
            reviewer_identity_ids: identityIds,
            data: page.data.map((identity) => ({
              ...identity,
              reviewer: identityIds.includes(identity.id),
            })),
          },
      ),
    removeCachedIdentity: (identityId: string) =>
      queryClient.setQueryData<IdentityPage>(queryKey, (page) => {
        if (!page) return page;
        const reviewers = page.reviewer_identity_ids?.filter((id) => id !== identityId);
        return {
          ...page,
          ...(reviewers !== undefined
            ? { reviewer_identity_ids: reviewers, reviewer_identity_id: reviewers[0] ?? null }
            : page.reviewer_identity_id === identityId && { reviewer_identity_id: null }),
          data: page.data.filter((item) => item.id !== identityId),
        };
      }),
  };
}

function MandateEditor({
  projectId,
  settings,
  access,
}: {
  projectId: string;
  settings: FactorySettings;
  access: TeamAccess;
}) {
  const queryClient = useQueryClient();
  const mutationKey = ["factory", projectId, "mandate-write"];
  const mutationFilter = { mutationKey, exact: true };
  const busy = useIsMutating(mutationFilter) > 0;
  const [draft, setDraft] = useState(settings.mandate);
  const [baseline, setBaseline] = useState(settings.mandate);
  if (settings.mandate !== baseline) {
    if (draft === baseline) setDraft(settings.mandate);
    setBaseline(settings.mandate);
  }
  const [saved, setSaved] = useState(false);
  const save = useMutation({
    mutationKey,
    mutationFn: () => updateMandate(projectId, draft),
    onSuccess: (next) => {
      queryClient.setQueryData(factoryKeys.settings(projectId), next);
      setDraft(next.mandate);
      setSaved(true);
    },
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    if (access.canManage && queryClient.isMutating(mutationFilter) === 0) save.mutate();
  }
  return (
    <form onSubmit={submit} className="flex flex-col gap-3">
      <label className="flex flex-col gap-1 text-sm">
        <span className="font-medium">Mandate</span>
        <span className="text-muted-foreground">
          What the project is for. Every role, the Lead included, follows it.
        </span>
        <Textarea
          aria-label="Mandate"
          value={draft}
          rows={8}
          maxLength={MANDATE_MAX_CHARS}
          readOnly={!access.canManage || busy}
          placeholder={access.canManage ? "e.g. Keep the payments service fast and safe." : ""}
          onChange={(event) => {
            setDraft(event.target.value);
            setSaved(false);
          }}
        />
      </label>
      {access.canManage ? (
        <div className="flex items-center gap-3">
          <Button
            type="submit"
            size="sm"
            loading={busy}
            disabled={busy || draft === settings.mandate}
          >
            Save mandate
          </Button>
        </div>
      ) : (
        <p className="text-sm text-muted-foreground">
          Only a Manager or the project owner changes the mandate.
        </p>
      )}
      <InlineError error={save.error} />
      {saved && <SavedNote>{SNAPSHOT_NOTE}</SavedNote>}
    </form>
  );
}

function NewRoleForm({
  projectId,
  owner,
  agentSelectionSupported,
  onCreated,
}: {
  projectId: string;
  owner: boolean;
  agentSelectionSupported: boolean;
  onCreated: (identityId: string) => void;
}) {
  const { refresh, cacheIdentity } = useTeamCache(projectId);
  const [name, setName] = useState("");
  const [instructions, setInstructions] = useState("");
  const [overrides, setOverrides] = useState<SessionOverrides>({});
  const [agentId, setAgentId] = useState<string | null>(null);
  const submittedOverrides = normalizedOverrides(overrides);
  const create = useMutation({
    mutationFn: () =>
      createIdentity(projectId, {
        name: name.trim(),
        instructions,
        ...(owner && agentSelectionSupported && agentId !== null && { agent_id: agentId }),
        ...(Object.keys(submittedOverrides).length > 0 && {
          session_overrides: submittedOverrides,
        }),
      }),
    onSuccess: async (identity) => {
      cacheIdentity(identity);
      await refresh();
      onCreated(identity.id);
    },
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!create.isPending && name.trim()) create.mutate();
  }
  return (
    <form onSubmit={submit} className="flex flex-col gap-3">
      <h3 className="text-base font-medium">New role</h3>
      <NameField value={name} onChange={setName} readOnly={create.isPending} />
      <InstructionsField
        value={instructions}
        onChange={setInstructions}
        readOnly={create.isPending}
      />
      <IdentitySessionSettings
        projectId={projectId}
        overrides={overrides}
        agentId={agentId}
        onAgentChange={setAgentId}
        agentSelectionSupported={agentSelectionSupported}
        onChange={setOverrides}
        owner={owner}
        canEdit={!create.isPending}
      />
      <InlineError error={create.error} />
      <div>
        <Button type="submit" size="sm" loading={create.isPending} disabled={!name.trim()}>
          Add role
        </Button>
      </div>
    </form>
  );
}

function NameField({
  value,
  onChange,
  readOnly,
}: {
  value: string;
  onChange: (value: string) => void;
  readOnly: boolean;
}) {
  return (
    <label className="flex flex-col gap-1 text-sm">
      <span className="font-medium">Name</span>
      <Input
        aria-label="Name"
        value={value}
        maxLength={NAME_MAX_CHARS}
        readOnly={readOnly}
        placeholder="e.g. Reviewer"
        onChange={(event) => onChange(event.target.value)}
      />
    </label>
  );
}

function InstructionsField({
  value,
  onChange,
  readOnly,
}: {
  value: string;
  onChange: (value: string) => void;
  readOnly: boolean;
}) {
  return (
    <label className="flex flex-col gap-1 text-sm">
      <span className="font-medium">Instructions for this project</span>
      <span className="text-muted-foreground">
        What this role does here. Guidance for every project belongs in its agent’s own
        instructions.
      </span>
      <Textarea
        aria-label="Instructions"
        value={value}
        rows={8}
        maxLength={INSTRUCTIONS_MAX_CHARS}
        readOnly={readOnly}
        onChange={(event) => onChange(event.target.value)}
      />
    </label>
  );
}

function identityAgentId(identity: ProjectIdentity): string | null {
  return (
    identity.agent_id ??
    (typeof identity.session_overrides.agent_id === "string"
      ? identity.session_overrides.agent_id
      : null)
  );
}

/** Apply only locally changed keys to a refreshed overlay, including explicit removals. */
function refreshedOverrides(
  draft: SessionOverrides,
  baseline: SessionOverrides,
  latest: SessionOverrides,
): SessionOverrides {
  const comparableDraft = normalizedOverrides(draft);
  const comparableBaseline = normalizedOverrides(baseline);
  const keys = new Set([...Object.keys(latest), ...Object.keys(draft), ...Object.keys(baseline)]);
  return Object.fromEntries(
    [...keys].flatMap((key) => {
      const source =
        JSON.stringify(comparableDraft[key]) === JSON.stringify(comparableBaseline[key])
          ? latest
          : draft;
      return key in source ? [[key, source[key]]] : [];
    }),
  );
}

function IdentityPane({
  projectId,
  identity,
  access,
  onDeleted,
}: {
  projectId: string;
  identity: ProjectIdentity;
  access: TeamAccess;
  onDeleted: () => void;
}) {
  const { refresh, cacheIdentity } = useTeamCache(projectId);
  const { mutationKey, busy, canStartWrite } = useIdentityWriteState(projectId, identity.id);
  const canEdit = access.canManage;
  const [name, setName] = useState(identity.name);
  const [instructions, setInstructions] = useState(identity.instructions);
  const [overrides, setOverrides] = useState<SessionOverrides>(identity.session_overrides);
  const [agentId, setAgentId] = useState(identityAgentId(identity));
  const [baseline, setBaseline] = useState(identity);
  if (identity !== baseline) {
    if (name.trim() === baseline.name) setName(identity.name);
    if (instructions === baseline.instructions) setInstructions(identity.instructions);
    if (agentId === identityAgentId(baseline)) setAgentId(identityAgentId(identity));
    setOverrides(
      refreshedOverrides(overrides, baseline.session_overrides, identity.session_overrides),
    );
    setBaseline(identity);
  }
  const agentSelectionSupported =
    identity.agent_id === null || typeof identity.agent_id === "string";
  const [saved, setSaved] = useState<string | null>(null);
  const edit: IdentityEdit = {};
  if (access.owner && agentSelectionSupported && agentId !== identity.agent_id)
    edit.agent_id = agentId;
  if (!identity.is_lead && name.trim() !== identity.name) edit.name = name.trim();
  if (instructions !== identity.instructions) edit.instructions = instructions;
  // The overlay replaces the stored one, so it goes only when it changed.
  const submittedOverrides = normalizedOverrides(overrides);
  if (!sameOverrides(submittedOverrides, normalizedOverrides(identity.session_overrides)))
    edit.session_overrides = submittedOverrides;
  const blockedSettings =
    edit.session_overrides !== undefined &&
    typeof overrides.permission_mode === "string" &&
    APPROVAL_SKIPPING_MODES.has(overrides.permission_mode);
  const save = useMutation({
    mutationKey,
    mutationFn: (change: IdentityEdit) => updateIdentity(projectId, identity.id, change),
    onSuccess: async (next, change) => {
      cacheIdentity(next);
      setName(next.name);
      setInstructions(next.instructions);
      setOverrides(next.session_overrides);
      setAgentId(identityAgentId(next));
      setBaseline(next);
      const textChanged = change.name !== undefined || change.instructions !== undefined;
      setSaved(textChanged ? SNAPSHOT_NOTE : SETTINGS_NOTE);
      await refresh();
    },
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    if (canStartWrite() && !blockedSettings && Object.keys(edit).length > 0 && name.trim())
      save.mutate(edit);
  }
  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-base font-medium">{identity.name}</h3>
        {identity.is_lead && <Badge variant="outline">Lead</Badge>}
        {identity.router && !identity.is_lead && <Badge variant="outline">Routes events</Badge>}
        {identity.reviewer && <Badge variant="outline">Reviewer</Badge>}
        {identity.retired && <Badge variant="outline">Retired</Badge>}
      </div>
      {identity.retired && (
        <p className="text-sm text-muted-foreground">Retired: {identity.retired.reason}</p>
      )}
      <IdentitySessionAction
        projectId={projectId}
        identity={identity}
        owner={access.owner}
        hasUnsavedChanges={Object.keys(edit).length > 0 || busy}
      />
      <form onSubmit={submit} className="flex flex-col gap-3">
        {!identity.is_lead && (
          <NameField
            value={name}
            onChange={(value) => {
              setName(value);
              setSaved(null);
            }}
            readOnly={!canEdit || busy}
          />
        )}
        <InstructionsField
          value={instructions}
          onChange={(value) => {
            setInstructions(value);
            setSaved(null);
          }}
          readOnly={!canEdit || busy}
        />
        <IdentitySessionSettings
          projectId={projectId}
          overrides={overrides}
          agentId={agentId}
          agentSelectionSupported={agentSelectionSupported}
          ownerSet={identity.owner_set}
          onAgentChange={(next) => {
            setAgentId(next);
            setSaved(null);
          }}
          onChange={(next) => {
            setOverrides(next);
            setSaved(null);
          }}
          owner={access.owner}
          canEdit={canEdit && !busy}
        />
        {identity.created_by_session_id && (
          <p className="text-sm text-muted-foreground">
            An agent created this role, so agents can edit it too.
          </p>
        )}
        {canEdit ? (
          <div>
            <Button
              type="submit"
              size="sm"
              loading={save.isPending}
              disabled={busy || blockedSettings || Object.keys(edit).length === 0 || !name.trim()}
            >
              Save
            </Button>
          </div>
        ) : (
          <p className="text-sm text-muted-foreground">
            Only a Manager or the project owner edits roles.
          </p>
        )}
        <InlineError error={save.error} />
        {saved && <SavedNote>{saved}</SavedNote>}
      </form>
      {access.canManage && !identity.is_lead && (
        <ManagerIdentityActions projectId={projectId} identity={identity} onDeleted={onDeleted} />
      )}
    </>
  );
}

/** Owners resume or start via the bodyless start route; others follow existing links. */
function IdentitySessionAction({
  projectId,
  identity,
  owner,
  hasUnsavedChanges,
}: {
  projectId: string;
  identity: ProjectIdentity;
  owner: boolean;
  hasUnsavedChanges: boolean;
}) {
  const navigate = useNavigate();
  const { refresh } = useTeamCache(projectId);
  const start = useMutation({
    mutationFn: () => startIdentitySession(projectId, identity.id),
    onSuccess: (started) => {
      void refresh();
      void navigate(`/c/${encodeURIComponent(started.session_id)}`);
    },
  });
  const live = identity.active_session_id;
  if (identity.retired) {
    return (
      <p className="text-sm text-muted-foreground">
        {owner ? "Restore this role to start its sessions." : "A retired role starts no sessions."}
      </p>
    );
  }
  if (!owner) {
    return live ? (
      <div>
        <Button asChild size="sm" variant="outline">
          <Link to={`/c/${encodeURIComponent(live)}`}>Open session</Link>
        </Button>
      </div>
    ) : (
      <p className="text-sm text-muted-foreground">
        Only the project owner starts {identity.name}’s sessions.
      </p>
    );
  }
  return (
    <div className="flex flex-col items-start gap-2">
      <Button
        size="sm"
        loading={start.isPending}
        disabled={hasUnsavedChanges}
        onClick={() => start.mutate()}
      >
        {live ? "Open session" : "Start session"}
      </Button>
      {hasUnsavedChanges && (
        <p className="text-sm text-muted-foreground">
          Save changes before opening or starting this session.
        </p>
      )}
      <InlineError error={start.error} />
    </div>
  );
}

/** Managers in person retire, restore and delete non-Lead identities. */
function ManagerIdentityActions({
  projectId,
  identity,
  onDeleted,
}: {
  projectId: string;
  identity: ProjectIdentity;
  onDeleted: () => void;
}) {
  const { refresh, cacheIdentity, removeCachedIdentity } = useTeamCache(projectId);
  const { mutationKey, busy, canStartWrite } = useIdentityWriteState(projectId, identity.id);
  const [confirming, setConfirming] = useState<"retire" | "delete" | null>(null);
  const [reason, setReason] = useState("");
  const retire = useMutation({
    mutationKey,
    mutationFn: () => retireIdentity(projectId, identity.id, reason.trim()),
    onSuccess: async (next) => {
      cacheIdentity(next);
      setConfirming(null);
      setReason("");
      await refresh();
    },
  });
  const restore = useMutation({
    mutationKey,
    mutationFn: () => restoreIdentity(projectId, identity.id),
    onSuccess: async (next) => {
      cacheIdentity(next);
      await refresh();
    },
  });
  const remove = useMutation({
    mutationKey,
    mutationFn: () => deleteIdentity(projectId, identity.id),
    onSuccess: async () => {
      removeCachedIdentity(identity.id);
      onDeleted();
      await refresh();
    },
  });
  return (
    <section
      aria-label="Role actions"
      className="flex flex-col gap-2 border-t border-border/60 pt-3"
    >
      <div className="flex flex-wrap gap-2">
        {identity.retired ? (
          <Button
            size="sm"
            variant="outline"
            loading={restore.isPending}
            disabled={busy}
            onClick={() => {
              if (canStartWrite()) restore.mutate();
            }}
          >
            Restore
          </Button>
        ) : (
          <Button
            size="sm"
            variant="outline"
            disabled={busy}
            onClick={() => setConfirming("retire")}
          >
            Retire…
          </Button>
        )}
        <Button
          size="sm"
          variant="ghost"
          className="text-destructive"
          disabled={busy}
          onClick={() => setConfirming("delete")}
        >
          Delete…
        </Button>
      </div>
      {confirming === "retire" && (
        <form
          className="flex flex-col gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            if (canStartWrite() && reason.trim()) retire.mutate();
          }}
        >
          <Input
            aria-label="Why retire this role"
            placeholder="Why retire this role?"
            value={reason}
            readOnly={busy}
            maxLength={RETIRE_REASON_MAX_CHARS}
            onChange={(event) => setReason(event.target.value)}
          />
          <div className="flex gap-2">
            <Button
              type="submit"
              size="sm"
              loading={retire.isPending}
              disabled={busy || !reason.trim()}
            >
              Retire {identity.name}
            </Button>
            <Button type="button" size="sm" variant="ghost" onClick={() => setConfirming(null)}>
              Cancel
            </Button>
          </div>
        </form>
      )}
      {confirming === "delete" && (
        <div className="flex flex-col gap-2">
          <p className="text-sm">Delete {identity.name}? Its sessions stay in the project.</p>
          <div className="flex gap-2">
            <Button
              size="sm"
              variant="destructive"
              loading={remove.isPending}
              disabled={busy}
              onClick={() => {
                if (canStartWrite()) remove.mutate();
              }}
            >
              Delete {identity.name}
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setConfirming(null)}>
              Cancel
            </Button>
          </div>
        </div>
      )}
      <InlineError error={retire.error ?? restore.error ?? remove.error} />
    </section>
  );
}

function RoutingChoices({
  projectId,
  identities,
  access,
  reviewerSupported,
  reviewerIdentityId,
  reviewerIdentityIds,
}: {
  projectId: string;
  identities: ProjectIdentity[];
  access: TeamAccess;
  reviewerSupported: boolean;
  reviewerIdentityId: string | null;
  reviewerIdentityIds?: string[];
}) {
  const { refresh, cacheAssignment } = useTeamCache(projectId);
  const router = useMutation({
    mutationFn: (id: string) => setFactoryRouter(projectId, id || null),
    onSuccess: async (assigned) => {
      cacheAssignment("router", assigned.identity_id);
      await refresh();
    },
  });
  const reviewer = useMutation({
    mutationFn: (id: string) => setFactoryReviewer(projectId, id || null),
    onSuccess: async (assigned) => {
      cacheAssignment("reviewer", assigned.identity_id);
      await refresh();
    },
  });
  const available = identities.filter((identity) => !identity.retired);
  return (
    <section aria-label="Routing" className="flex flex-col gap-2 border-b pb-3 text-sm">
      <label className="flex flex-col gap-1">
        Receives routed events
        <select
          aria-label="Receives routed events"
          className="rounded-md border bg-background p-2"
          value={identities.find((identity) => identity.router)?.id ?? ""}
          disabled={!access.canManage || router.isPending}
          onChange={(event) => router.mutate(event.target.value)}
        >
          <option value="">Use project default routing</option>
          {available.map((identity) => (
            <option key={identity.id} value={identity.id}>
              {identity.name}
            </option>
          ))}
        </select>
      </label>
      {reviewerSupported && reviewerIdentityIds !== undefined ? (
        <ReviewerChoices
          projectId={projectId}
          identities={identities}
          identityIds={reviewerIdentityIds}
          owner={access.owner}
        />
      ) : (
        reviewerSupported && (
          <label className="flex flex-col gap-1">
            Reviews changes
            <select
              aria-label="Reviews changes"
              className="rounded-md border bg-background p-2"
              value={reviewerIdentityId ?? ""}
              disabled={!access.owner || reviewer.isPending}
              onChange={(event) => reviewer.mutate(event.target.value)}
            >
              <option value="">Project owner</option>
              {available.map((identity) => (
                <option key={identity.id} value={identity.id}>
                  {identity.name}
                </option>
              ))}
            </select>
          </label>
        )
      )}
      <InlineError error={router.error ?? reviewer.error} />
    </section>
  );
}

function ReviewerChoices({
  projectId,
  identities,
  identityIds,
  owner,
}: {
  projectId: string;
  identities: ProjectIdentity[];
  identityIds: string[];
  owner: boolean;
}) {
  const { refresh, cacheReviewers } = useTeamCache(projectId);
  const queryClient = useQueryClient();
  const mutationKey = ["factory", projectId, "reviewers-write"];
  const mutationFilter = { mutationKey, exact: true };
  const busy = useIsMutating(mutationFilter) > 0;
  const reviewer = useMutation({
    mutationKey,
    mutationFn: (ids: string[]) => setFactoryReviewers(projectId, ids),
    onSuccess: async (assigned) => {
      cacheReviewers(assigned.identity_ids);
      await refresh();
    },
  });
  function choose(ids: string[]) {
    if (
      owner &&
      ids.length <= FACTORY_REVIEWERS_MAX &&
      queryClient.isMutating(mutationFilter) === 0
    ) {
      reviewer.mutate(ids);
    }
  }
  const available = identities.filter(
    (identity) =>
      !identity.retired &&
      !identityIds.includes(identity.id) &&
      (identityIds.length === 0 || identity.created_by_session_id === null),
  );
  return (
    <fieldset className="flex flex-col gap-2" disabled={!owner || busy}>
      <legend className="mb-1">Reviews changes</legend>
      <p className="text-muted-foreground">
        Any selected role may approve changes. Tickets entering review go to the first role. Choose
        up to {FACTORY_REVIEWERS_MAX}; additional reviewers must be roles created by a person.
      </p>
      {identityIds.length === 0 ? (
        <p>Project owner only</p>
      ) : (
        <ol className="flex flex-col gap-2">
          {identityIds.map((id, index) => {
            const identity = identities.find((item) => item.id === id);
            const name = identity?.name ?? id;
            return (
              <li key={id} className="flex items-center justify-between gap-2">
                <span>
                  {name}
                  {index === 0 && " (first)"}
                  {identity?.retired && " (retired)"}
                </span>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  aria-label={`Remove reviewer ${name}`}
                  onClick={() => choose(identityIds.filter((item) => item !== id))}
                >
                  Remove
                </Button>
              </li>
            );
          })}
        </ol>
      )}
      <label className="flex flex-col gap-1">
        Add reviewer
        <select
          aria-label="Add reviewer"
          className="rounded-md border bg-background p-2"
          value=""
          disabled={identityIds.length >= FACTORY_REVIEWERS_MAX || available.length === 0}
          onChange={(event) => {
            if (available.some((identity) => identity.id === event.target.value)) {
              choose([...identityIds, event.target.value]);
            }
          }}
        >
          <option value="">Choose a role…</option>
          {available.map((identity) => (
            <option key={identity.id} value={identity.id}>
              {identity.name}
            </option>
          ))}
        </select>
      </label>
      {busy && <p role="status">Saving reviewers…</p>}
      <InlineError error={reviewer.error} />
    </fieldset>
  );
}
