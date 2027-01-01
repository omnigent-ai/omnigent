import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
// A Factory project's Team: its Lead and its roles with their instructions for this
// project, and the owner's way into each role's session.
// Controls follow the caller's level; anything the server refuses shows inline.

import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import {
  useInfiniteQuery,
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { ChevronRightIcon, PlusIcon, UserIcon } from "lucide-react";
import { ComposerHarnessTrigger } from "@/components/composer/ComposerControls";
import { Select, SelectContent, SelectItem, SelectTrigger } from "@/components/ui/select";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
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
  stopIdentitySession,
  updateIdentity,
  setFactoryRouter,
  setFactoryReviewer,
  setFactoryReviewers,
  writeErrorMessage,
  type IdentityEdit,
  type IdentityPage,
  type ProjectIdentity,
} from "@/lib/factoryApi";
import { grantCovers, LEVEL_MANAGE } from "@/lib/permissionsApi";
import { Link, useNavigate } from "@/lib/routing";
import { ApiError } from "@/lib/sessionsApi";
import { getCliServerUrl } from "@/lib/host";
import { ConnectHostInstructions } from "@/shell/NewChatDialog";
import { cn } from "@/lib/utils";
import { FactoryAvatar } from "./FactoryAvatar";
import { personName } from "./factoryTicketLabels";
import {
  APPROVAL_SKIPPING_MODES,
  OWNER_ONLY_OVERRIDE_KEYS,
  IdentitySessionSettings,
  sameOverrides,
  normalizedOverrides,
  type SessionOverrides,
} from "./FactoryIdentitySettings";
import { FactoryIdentityPlacement } from "./FactoryIdentityPlacement";

/** Character caps; the server also validates UTF-8 byte and storage limits. */
const NAME_MAX_CHARS = 60;
const RETIRE_REASON_MAX_CHARS = 200;
/** The server's cap on a role's instructions, in UTF-8 bytes once trimmed. */
const INSTRUCTIONS_MAX_BYTES = 8_000;
/** The identity routes also cap the untrimmed text at this many characters. */
const INSTRUCTIONS_MAX_CHARS = 8_000;
// Show the size once the instructions near their limit.
const INSTRUCTIONS_BYTES_SHOWN_FROM = Math.floor(INSTRUCTIONS_MAX_BYTES * 0.8);

const encoder = new TextEncoder();

// The whitespace Python's str.strip() removes, which the server strips before counting.
// It differs from String.trim(): it includes U+001C–U+001F and U+0085 but not U+FEFF.
const SERVER_WHITESPACE =
  "[\\t\\n\\v\\f\\r\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000]";
const SERVER_TRIM = new RegExp(`^${SERVER_WHITESPACE}+|${SERVER_WHITESPACE}+$`, "g");

function instructionBytes(text: string): number {
  return encoder.encode(text.replace(SERVER_TRIM, "")).length;
}

/** Whether the server refuses *text* as a role's instructions: too many trimmed bytes or characters. */
function instructionsTooLong(text: string): boolean {
  return instructionBytes(text) > INSTRUCTIONS_MAX_BYTES || text.length > INSTRUCTIONS_MAX_CHARS;
}

interface RoleTemplate {
  name: string;
  instructions: string;
}

/** Starting points for a new team member; each prefills its name and instructions. */
export const ROLE_TEMPLATES: readonly RoleTemplate[] = [
  {
    name: "Reviewer",
    instructions:
      "You are the code reviewer. Review each change for correctness, regressions and missing tests before it lands. Lead every comment with the exact commit you reviewed, separate blocking findings from suggestions, and approve only what you checked yourself.",
  },
  {
    name: "Designer",
    instructions:
      "You are the product designer. Own how the product looks and feels: layouts, wording, states and accessibility. Turn requests into clear UI decisions, show before and after, and keep new screens consistent with the existing ones.",
  },
  {
    name: "PM",
    instructions:
      "You are the product manager. Own scope, priorities and acceptance criteria. Turn requests into small, well-defined tickets with a clear done-when, keep the board ordered, and ask people for decisions only when they're really theirs to make. Write tickets, not code.",
  },
  {
    name: "Engineer",
    instructions:
      "You are a software engineer. Take assigned tickets from plan to a tested, reviewable commit. Keep changes focused, run the relevant tests, and explain what changed and how you checked it when you hand off for review.",
  },
];

/** Clears whatever a role template filled in, keeping the agent and session settings. */
const BLANK_TEMPLATE: RoleTemplate = { name: "", instructions: "" };

/** Shown once a role's instructions are saved. */
export const SNAPSHOT_NOTE =
  "Saved. Running sessions keep their current instructions until they’re restarted.";
/** Shown once only a role's session settings are saved. */
export const SETTINGS_NOTE =
  "Saved. Running sessions keep their current settings until they’re restarted.";

const NEW_ROLE = "new";
/** As `initialSelection`, opens the dialog on Routing, where the router and reviewers are set. */
export const TEAM_ROUTING = "routing";

/** Ownership comes from the caller's own project listing, never their share level. */
export interface TeamAccess {
  owner: boolean;
  canManage: boolean;
}

export function teamAccess(owner: boolean, level: number): TeamAccess {
  // Ranked, so a Comment grant (raw value 5) does not count as manage.
  return { owner, canManage: owner || grantCovers(level, LEVEL_MANAGE) };
}

export function FactoryTeamDialog({
  projectId,
  reviewStageName,
  projectName,
  access,
  creatorControls,
  initialSelection = LEAD_IDENTITY_ID,
  onClose,
}: {
  projectId: string;
  reviewStageName?: string | null;
  projectName: string;
  access: TeamAccess;
  creatorControls: boolean;
  /** The member the dialog opens on, or `TEAM_ROUTING`; the Lead unless one was chosen. */
  initialSelection?: string;
  onClose: () => void;
}) {
  return (
    <Dialog open onOpenChange={(next) => !next && onClose()}>
      <DialogContent
        className="max-h-[85dvh] overflow-y-auto sm:max-w-3xl"
        data-testid="factory-team-dialog"
        // Opened on Routing to choose a reviewer, the dialog starts at the reviewer picker.
        onOpenAutoFocus={(event) => {
          if (initialSelection !== TEAM_ROUTING) return;
          const picker = (event.currentTarget as HTMLElement).querySelector<HTMLSelectElement>(
            "[data-reviewer-picker]:not(:disabled)",
          );
          if (!picker) return;
          event.preventDefault();
          picker.focus();
        }}
      >
        <DialogHeader>
          <DialogTitle>Team</DialogTitle>
          <DialogDescription>
            Add specialists to <span className="font-medium">{projectName}</span> and assign them
            tickets from a ticket’s Assignee picker.
          </DialogDescription>
        </DialogHeader>
        <FactoryTeamEditor
          reviewStageName={reviewStageName}
          projectId={projectId}
          access={access}
          creatorControls={creatorControls}
          focusOnEntry={initialSelection === TEAM_ROUTING}
          initialSelection={initialSelection}
        />
      </DialogContent>
    </Dialog>
  );
}

/** Shared Team editor used by the Rules page and the legacy-server dialog shell. */
export function FactoryTeamEditor({
  projectId,
  reviewStageName,
  access,
  creatorControls,
  active = true,
  focusOnEntry = false,
  initialSelection = LEAD_IDENTITY_ID,
  rulesRefusal = false,
  onSelectionChange,
}: {
  projectId: string;
  reviewStageName?: string | null;
  access: TeamAccess;
  creatorControls: boolean;
  /** Keeps the page shell mounted without running its editor or reads while it is hidden. */
  active?: boolean;
  /** Moves focus only when an action has just entered this editor. */
  focusOnEntry?: boolean;
  initialSelection?: string;
  /** Turns identity-route denials into the durable Rules refusal state. */
  rulesRefusal?: boolean;
  onSelectionChange?: (selection: string, replace?: boolean) => void;
}) {
  const root = useRef<HTMLDivElement>(null);
  const routingHeading = useRef<HTMLHeadingElement>(null);
  const focusedRouting = useRef(false);
  const mounted = useRef(true);
  const activeRef = useRef(active);
  const queryClient = useQueryClient();
  const identities = useQuery({
    ...factoryIdentitiesOptions(projectId),
    enabled: active,
  });
  const accessDenied =
    rulesRefusal &&
    identities.error instanceof ApiError &&
    [401, 403, 404].includes(identities.error.status);
  useEffect(() => {
    if (accessDenied) queryClient.setQueryData(["factory", projectId, "rules-refused"], true);
  }, [accessDenied, projectId, queryClient]);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  activeRef.current = active;
  // The new-member form or an identity's id; Routing opens over it without closing it.
  const [selected, setSelected] = useState<string>(initialSelection);
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const [routingOpen, setRoutingOpen] = useState(initialSelection === TEAM_ROUTING);
  const routingOpenRef = useRef(routingOpen);
  useEffect(() => {
    if (initialSelection === TEAM_ROUTING) {
      routingOpenRef.current = true;
      setRoutingOpen(true);
    } else {
      setSelected(initialSelection);
      routingOpenRef.current = false;
      setRoutingOpen(false);
    }
  }, [initialSelection]);
  useEffect(() => {
    if (!active || !focusOnEntry || initialSelection !== TEAM_ROUTING) {
      focusedRouting.current = false;
      return;
    }
    if (focusedRouting.current || identities.data === undefined) return;
    const target =
      root.current?.querySelector<HTMLElement>("[data-reviewer-picker]:not(:disabled)") ??
      routingHeading.current;
    if (!target) return;
    focusedRouting.current = true;
    target.focus();
  }, [active, focusOnEntry, identities.data, initialSelection]);
  const select = (id: string, replace = false) => {
    setSelected(id);
    routingOpenRef.current = false;
    setRoutingOpen(false);
    onSelectionChange?.(id, replace);
  };
  const selectAfterWrite = (id: string, expected: string) => {
    if (!mounted.current || !activeRef.current || selectedRef.current !== expected) return;
    if (routingOpenRef.current) {
      selectedRef.current = id;
      setSelected(id);
      return;
    }
    select(id, true);
  };
  const openRouting = () => {
    // Clicking the nav item keeps focus there; entry-point actions focus the picker.
    focusedRouting.current = true;
    routingOpenRef.current = true;
    setRoutingOpen(true);
    onSelectionChange?.(TEAM_ROUTING);
  };
  const retiredLabel = useId();
  const routingLabel = useId();
  const all = identities.data?.data ?? [];
  const lead = all.find((identity) => identity.is_lead);
  const agentSelectionSupported =
    all.length > 0 &&
    all.every((identity) => identity.agent_id === null || typeof identity.agent_id === "string");
  const reviewerSupported = reviewerAssignmentSupported(identities.data);
  const roles = all.filter((identity) => !identity.is_lead && !identity.retired);
  const retired = all.filter((identity) => !identity.is_lead && identity.retired);
  // A missing selection, such as a deleted role, falls back to the Lead.
  const current = all.find((identity) => identity.id === selected) ?? lead;
  const editorPane = selected === NEW_ROLE && access.canManage ? NEW_ROLE : current?.id;
  const pane = routingOpen ? TEAM_ROUTING : editorPane;
  return (
    <div
      ref={root}
      className="@container/team flex flex-col gap-4"
      data-testid="factory-team-editor"
    >
      {active && accessDenied && (
        <p role="status">Config is unavailable. Reload the page to check access again.</p>
      )}
      {active && !accessDenied && identities.isError && identities.data !== undefined && (
        <div role="alert" className="text-sm text-destructive">
          Couldn't refresh the team. Your changes are kept.
          <Button variant="outline" size="sm" onClick={() => void identities.refetch()}>
            Try again
          </Button>
        </div>
      )}
      {active && !accessDenied && identities.isPending && (
        <Spinner className="size-5 text-muted-foreground" aria-label="Loading team" />
      )}
      {active && !accessDenied && identities.isError && identities.data === undefined && (
        <div role="alert" className="flex flex-col items-start gap-2 text-sm">
          <span className="text-muted-foreground">Couldn’t load this project’s team.</span>
          <Button variant="outline" size="sm" onClick={() => void identities.refetch()}>
            Try again
          </Button>
        </div>
      )}
      {active && rulesRefusal && identities.isSuccess && (
        <TeamRoutingSummary
          projectId={projectId}
          page={identities.data}
          updatedAt={identities.dataUpdatedAt}
        />
      )}
      {active && !accessDenied && identities.data !== undefined && (
        <div className="flex flex-col gap-4 @min-[36rem]/team:flex-row">
          <nav aria-label="Team" className="flex shrink-0 flex-col gap-1 @min-[36rem]/team:w-48">
            {access.canManage && (
              <TeamNavItem active={pane === NEW_ROLE} onClick={() => select(NEW_ROLE)}>
                <PlusIcon /> New team member
              </TeamNavItem>
            )}
            {lead && (
              <TeamNavItem active={pane === lead.id} onClick={() => select(lead.id)}>
                <FactoryAvatar name={lead.name} colorKey={lead.id} />
                <span className="truncate">{lead.name}</span>
              </TeamNavItem>
            )}
            {roles.map((identity) => (
              <TeamNavItem
                key={identity.id}
                active={pane === identity.id}
                onClick={() => select(identity.id)}
              >
                <FactoryAvatar name={identity.name} colorKey={identity.id} />
                <span className="truncate">{identity.name}</span>
              </TeamNavItem>
            ))}
            {retired.length > 0 && (
              <div
                role="group"
                aria-labelledby={retiredLabel}
                className="mt-2 flex flex-col gap-1 border-t border-border/60 pt-2"
              >
                <span id={retiredLabel} className="px-2 text-xs font-medium text-muted-foreground">
                  Retired
                </span>
                {retired.map((identity) => (
                  <RetiredNavItem
                    key={identity.id}
                    projectId={projectId}
                    identity={identity}
                    active={pane === identity.id}
                    canRestore={access.canManage}
                    onSelect={() => select(identity.id)}
                  />
                ))}
              </div>
            )}
            <div className="mt-2 flex flex-col border-t border-border/60 pt-2">
              <TeamNavItem active={pane === TEAM_ROUTING} onClick={openRouting}>
                Routing
                <ChevronRightIcon className="ml-auto" />
              </TeamNavItem>
            </div>
          </nav>
          <div className="flex min-w-0 flex-1 flex-col gap-3">
            {/* Kept mounted while hidden, so a write's error outlives a visit elsewhere. */}
            <section
              aria-labelledby={routingLabel}
              hidden={pane !== TEAM_ROUTING}
              className={cn("flex flex-col gap-2", pane !== TEAM_ROUTING && "hidden")}
            >
              <h3
                ref={routingHeading}
                id={routingLabel}
                tabIndex={-1}
                className="text-base font-medium outline-none"
              >
                Routing
              </h3>
              <p className="text-sm text-muted-foreground">
                Who receives the board’s routed events, and who reviews changes.
              </p>
              <RoutingChoices
                reviewStageName={reviewStageName}
                projectId={projectId}
                identities={all}
                access={access}
                reviewerSupported={reviewerSupported}
                reviewerIdentityId={identities.data?.reviewer_identity_id ?? null}
                reviewerIdentityIds={identities.data.reviewer_identity_ids}
              />
            </section>
            {/* Kept mounted under Routing, so an unsaved draft survives a look at it. */}
            <div
              hidden={routingOpen}
              className={cn("flex flex-col gap-3", routingOpen && "hidden")}
            >
              {editorPane === NEW_ROLE && (
                <NewMemberForm
                  projectId={projectId}
                  creatorControls={creatorControls}
                  agentSelectionSupported={agentSelectionSupported}
                  onCreated={(id) => selectAfterWrite(id, NEW_ROLE)}
                />
              )}
              {editorPane !== NEW_ROLE && current && (
                <IdentityPane
                  key={current.id}
                  projectId={projectId}
                  identity={current}
                  access={access}
                  creatorControls={creatorControls}
                  leadSessionControls={identities.data.lead_session_controls === true}
                  onDeleted={() => selectAfterWrite(LEAD_IDENTITY_ID, current.id)}
                />
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function TeamNavItem({
  active,
  onClick,
  className,
  title,
  children,
}: {
  active: boolean;
  onClick: () => void;
  className?: string;
  title?: string;
  children: ReactNode;
}) {
  return (
    <Button
      type="button"
      variant={active ? "secondary" : "ghost"}
      size="sm"
      className={cn("justify-start", className)}
      aria-current={active ? "true" : undefined}
      title={title}
      onClick={onClick}
    >
      {children}
    </Button>
  );
}

/** A retired role in the nav: it still opens, and a Manager restores it in place. */
function RetiredNavItem({
  projectId,
  identity,
  active,
  canRestore,
  onSelect,
}: {
  projectId: string;
  identity: ProjectIdentity;
  active: boolean;
  canRestore: boolean;
  onSelect: () => void;
}) {
  const { refresh, cacheIdentity } = useTeamCache(projectId);
  const { mutationKey, busy, canStartWrite } = useIdentityWriteState(projectId, identity.id);
  const restore = useMutation({
    mutationKey,
    mutationFn: () => restoreIdentity(projectId, identity.id),
    onSuccess: async (next) => {
      cacheIdentity(next);
      await refresh();
    },
  });
  return (
    <div className="flex flex-col gap-1">
      <div className="flex items-center gap-1">
        <TeamNavItem
          active={active}
          onClick={onSelect}
          className="min-w-0 flex-1"
          title={identity.retired?.reason}
        >
          <FactoryAvatar name={identity.name} colorKey={identity.id} className="opacity-60" />
          <span className="truncate text-muted-foreground">{identity.name}</span>
          <span className="sr-only"> (retired)</span>
        </TeamNavItem>
        {canRestore && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 shrink-0 px-2"
            aria-label={`Restore ${identity.name}`}
            loading={restore.isPending}
            disabled={busy}
            onClick={() => {
              if (canStartWrite()) restore.mutate();
            }}
          >
            Restore
          </Button>
        )}
      </div>
      <InlineError error={restore.error} />
    </div>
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

function ReviewerDescription({ reviewStageName }: { reviewStageName?: string | null }) {
  return (
    <p className="text-muted-foreground">
      {reviewStageName === null
        ? "This project has no review stage, so the reviewer doesn't get tickets yet."
        : `The reviewer gets each ticket when it moves to ${reviewStageName ?? "the review stage"}.`}
    </p>
  );
}
const REVIEWER_EDIT_ACCESS_MESSAGE = "Only project owners and Managers can edit reviewers.";

function TeamRoutingSummary({
  projectId,
  page,
  updatedAt,
}: {
  projectId: string;
  page: IdentityPage;
  updatedAt: number;
}) {
  const client = useQueryClient();
  const more = useInfiniteQuery({
    // Extra pages belong to one roster snapshot, even when the cursor is unchanged.
    queryKey: [
      ...factoryKeys.identities(projectId),
      "routing-summary",
      page.next_cursor,
      updatedAt,
    ],
    gcTime: 0,
    enabled: false,
    initialPageParam: page.next_cursor,
    queryFn: ({ pageParam, signal }) => listIdentities(projectId, { after: pageParam, signal }),
    getNextPageParam: (last, _pages, _last, cursors) =>
      last.next_cursor && !cursors.includes(last.next_cursor) ? last.next_cursor : undefined,
  });
  const refused = more.error instanceof ApiError && [401, 403, 404].includes(more.error.status);
  useEffect(() => {
    if (refused) client.setQueryData(["factory", projectId, "rules-refused"], true);
  }, [refused, client, projectId]);
  if (refused) return null;
  const extra = more.data?.pages.flatMap((item) => item.data) ?? [];
  const name = (id: string) => [...page.data, ...extra].find((role) => role.id === id)?.name ?? id;
  const reviewers =
    page.reviewer_identity_ids ??
    (page.reviewer_identity_id ? [page.reviewer_identity_id] : undefined);
  return (
    <div className="space-y-1 rounded-lg border p-3 text-sm">
      <p>
        Router:{" "}
        {page.router_identity_id === undefined
          ? "Not available yet"
          : page.router_identity_id === null
            ? "Not configured"
            : name(page.router_identity_id)}
      </p>
      <p>
        Ordered reviewers:{" "}
        {reviewers
          ? reviewers.map(name).join(" → ") || "None configured"
          : page.reviewer_identity_id === null
            ? "None configured"
            : "Not available yet"}
      </p>
      {extra.length > 0 && <p>Additional roles: {extra.map((role) => role.name).join(", ")}</p>}
      {page.next_cursor && (!more.data || more.hasNextPage) && (
        <Button
          variant="outline"
          size="sm"
          disabled={more.isFetching}
          onClick={() => void more.fetchNextPage()}
        >
          {more.isError ? "Retry roles" : "Load more roles"}
        </Button>
      )}
    </div>
  );
}

export function reviewerAssignmentSupported(page: IdentityPage | undefined): boolean {
  return (
    Array.isArray(page?.reviewer_identity_ids) ||
    page?.reviewer_identity_id === null ||
    typeof page?.reviewer_identity_id === "string"
  );
}

export function reviewerEmptyStateText(owner: boolean): string {
  return owner
    ? "No reviewer: you review changes yourself."
    : "No reviewer: the project owner reviews changes.";
}

export function useTeamCache(projectId: string) {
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

function NewMemberForm({
  projectId,
  creatorControls,
  agentSelectionSupported,
  onCreated,
}: {
  projectId: string;
  creatorControls: boolean;
  agentSelectionSupported: boolean;
  onCreated: (identityId: string) => void;
}) {
  const { refresh, cacheIdentity } = useTeamCache(projectId);
  const [name, setName] = useState("");
  const [instructions, setInstructions] = useState("");
  const [overrides, setOverrides] = useState<SessionOverrides>({});
  const [agentId, setAgentId] = useState<string | null>(null);
  const submittedOverrides = normalizedOverrides(overrides);
  const tooLarge = instructionsTooLong(instructions);
  const create = useMutation({
    mutationFn: () =>
      createIdentity(projectId, {
        name: name.trim(),
        instructions,
        ...(creatorControls &&
          agentSelectionSupported &&
          agentId !== null && { agent_id: agentId }),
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
    if (!create.isPending && name.trim() && !tooLarge) create.mutate();
  }
  return (
    <form onSubmit={submit} className="flex flex-col gap-3">
      <MemberHeader name={name} editable readOnly={create.isPending} onNameChange={setName} />
      <TemplateChoices
        name={name}
        instructions={instructions}
        disabled={create.isPending}
        onChoose={(template) => {
          setName(template.name);
          setInstructions(template.instructions);
        }}
      />
      <AgentAndModel custom={agentId !== null || Object.keys(submittedOverrides).length > 0}>
        <IdentitySessionSettings
          projectId={projectId}
          overrides={overrides}
          agentId={agentId}
          onAgentChange={setAgentId}
          agentSelectionSupported={agentSelectionSupported}
          onChange={setOverrides}
          creatorControls={creatorControls}
          canEdit={!create.isPending}
          className="border-0 p-0"
        />
      </AgentAndModel>
      <InstructionsField
        label="Instructions"
        placeholder="e.g. You are the product manager. Own scope, priorities and acceptance criteria; write tickets, don’t write code."
        value={instructions}
        onChange={setInstructions}
        readOnly={create.isPending}
      />
      <InlineError error={create.error} />
      <p className="text-sm text-muted-foreground">All team members follow the project mandate.</p>
      <div>
        <Button
          type="submit"
          size="sm"
          loading={create.isPending}
          disabled={!name.trim() || tooLarge}
        >
          Add member
        </Button>
      </div>
    </form>
  );
}

/** "Start from a role": each template fills in the name and instructions. */
function TemplateChoices({
  name,
  instructions,
  disabled,
  onChoose,
}: {
  name: string;
  instructions: string;
  disabled: boolean;
  onChoose: (template: RoleTemplate) => void;
}) {
  const labelId = useId();
  return (
    <div role="group" aria-labelledby={labelId} className="flex flex-col gap-1.5 text-sm">
      <span id={labelId}>
        Start from a role <span className="text-muted-foreground">(optional)</span>
      </span>
      <div className="flex flex-wrap gap-1.5">
        {[BLANK_TEMPLATE, ...ROLE_TEMPLATES].map((template) => (
          <Button
            key={template.name || "blank"}
            type="button"
            variant="outline"
            size="xs"
            aria-pressed={name === template.name && instructions === template.instructions}
            className="aria-pressed:border-brand-accent/40 aria-pressed:bg-brand-accent/10 aria-pressed:text-brand-accent dark:aria-pressed:border-brand-accent/40 dark:aria-pressed:bg-brand-accent/15"
            disabled={disabled}
            onClick={() => onChoose(template)}
          >
            {template.name || "Blank"}
          </Button>
        ))}
      </div>
    </div>
  );
}

/** A team member's avatar and name; roles other than the Lead rename it in place. */
function MemberHeader({
  name,
  colorKey,
  caption,
  editable,
  readOnly = false,
  formId,
  onNameChange,
  children,
}: {
  name: string;
  colorKey?: string;
  caption?: string;
  editable: boolean;
  readOnly?: boolean;
  /** The form the name saves with, when the header sits outside it. */
  formId?: string;
  onNameChange?: (value: string) => void;
  children?: ReactNode;
}) {
  return (
    <div className="flex flex-wrap items-center gap-3">
      {name.trim() ? (
        <FactoryAvatar
          name={name}
          colorKey={colorKey}
          className="size-6 [&_[data-slot=avatar-fallback]]:text-xs"
        />
      ) : (
        <span
          aria-hidden
          className="inline-flex size-6 shrink-0 items-center justify-center rounded-full border border-dashed border-muted-foreground/50 text-muted-foreground"
        >
          <UserIcon className="size-3.5" />
        </span>
      )}
      <div className="flex min-w-0 flex-1 flex-col">
        {editable ? (
          <Input
            aria-label="Name"
            form={formId}
            value={name}
            maxLength={NAME_MAX_CHARS}
            readOnly={readOnly}
            placeholder="Name, e.g. Designer"
            onChange={(event) => onNameChange?.(event.target.value)}
            className="-ml-2 h-8 border-transparent px-2 text-base font-medium hover:border-input md:text-base"
          />
        ) : (
          <h3 className="truncate text-base font-medium">{name}</h3>
        )}
        {caption && <span className="text-xs text-muted-foreground">{caption}</span>}
      </div>
      {children}
    </div>
  );
}

function InstructionsField({
  label,
  helper,
  note,
  placeholder,
  value,
  onChange,
  readOnly,
}: {
  label: string;
  helper?: string;
  note?: string;
  placeholder?: string;
  value: string;
  onChange: (value: string) => void;
  readOnly: boolean;
}) {
  const bytes = instructionBytes(value);
  const tooLarge = instructionsTooLong(value);
  return (
    <label className="flex flex-col gap-1 text-sm">
      <span className="font-medium">{label}</span>
      {helper && <span className="text-muted-foreground">{helper}</span>}
      <Textarea
        aria-label={label}
        value={value}
        rows={8}
        maxLength={INSTRUCTIONS_MAX_CHARS}
        readOnly={readOnly}
        placeholder={placeholder}
        aria-invalid={tooLarge || undefined}
        onChange={(event) => onChange(event.target.value)}
      />
      {bytes >= INSTRUCTIONS_BYTES_SHOWN_FROM && (
        <span
          data-testid="factory-team-instructions-size"
          className={tooLarge ? "text-xs text-destructive" : "text-xs text-muted-foreground"}
        >
          {bytes.toLocaleString()} / {INSTRUCTIONS_MAX_BYTES.toLocaleString()} bytes
          {tooLarge ? ". Shorten it to save." : ""}
        </span>
      )}
      {note && <span className="text-xs text-muted-foreground">{note}</span>}
    </label>
  );
}

/** The folded agent and session settings, saying at a glance whether any differ. */
function AgentAndModel({
  custom,
  open,
  keepMounted = false,
  onOpenChange,
  children,
}: {
  custom: boolean;
  open?: boolean;
  keepMounted?: boolean;
  onOpenChange?: (open: boolean) => void;
  children: ReactNode;
}) {
  return (
    <Collapsible
      className="rounded-lg border border-border/60"
      open={open}
      onOpenChange={onOpenChange}
    >
      <CollapsibleTrigger className="group flex w-full cursor-pointer items-center gap-2 rounded-lg px-3 py-2 text-left text-sm outline-none focus-visible:ring-3 focus-visible:ring-ring/50">
        <span>
          Agent &amp; model{" "}
          <span className="text-muted-foreground">· {custom ? "Custom" : "Project defaults"}</span>
        </span>
        <ChevronRightIcon className="ml-auto size-4 shrink-0 text-muted-foreground transition-transform duration-200 ease-out group-data-[state=open]:rotate-90" />
      </CollapsibleTrigger>
      <CollapsibleContent
        className="px-3 pb-3"
        forceMount={keepMounted || undefined}
        {...(keepMounted ? { hidden: !open } : {})}
      >
        {children}
      </CollapsibleContent>
    </Collapsible>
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
  creatorControls,
  leadSessionControls,
  onDeleted,
}: {
  projectId: string;
  identity: ProjectIdentity;
  access: TeamAccess;
  creatorControls: boolean;
  leadSessionControls: boolean;
  onDeleted: () => void;
}) {
  const { refresh, cacheIdentity } = useTeamCache(projectId);
  const { mutationKey, busy, canStartWrite } = useIdentityWriteState(projectId, identity.id);
  const canEdit = access.canManage;
  const formId = useId();
  const [connectOpen, setConnectOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsOpened, setSettingsOpened] = useState(false);
  const [placementUnsaved, setPlacementUnsaved] = useState(false);
  const [name, setName] = useState(identity.name);
  const [instructions, setInstructions] = useState(identity.instructions);
  const [overrides, setOverrides] = useState<SessionOverrides>(identity.session_overrides);
  const [agentId, setAgentId] = useState(identityAgentId(identity));
  const [baseline, setBaseline] = useState(identity);
  const [submitted, setSubmitted] = useState<IdentityEdit | null>(null);
  if (identity !== baseline) {
    const previous = { ...baseline, ...submitted };
    if (name.trim() === previous.name) setName(identity.name);
    if (instructions === previous.instructions) setInstructions(identity.instructions);
    const previousAgent =
      submitted?.agent_id !== undefined ? submitted.agent_id : identityAgentId(baseline);
    if (agentId === previousAgent) setAgentId(identityAgentId(identity));
    setOverrides(
      refreshedOverrides(overrides, previous.session_overrides, identity.session_overrides),
    );
    setBaseline(identity);
    setSubmitted(null);
  }
  const agentSelectionSupported =
    identity.agent_id === null || typeof identity.agent_id === "string";
  const [saved, setSaved] = useState<string | null>(null);
  const edit: IdentityEdit = {};
  if (creatorControls && agentSelectionSupported && agentId !== identity.agent_id)
    edit.agent_id = agentId;
  if (!identity.is_lead && name.trim() !== identity.name) edit.name = name.trim();
  if (instructions !== identity.instructions) edit.instructions = instructions;
  // Send only changed overlays; non-owner restricted clears must be explicit.
  const submittedOverrides = normalizedOverrides(overrides);
  if (!sameOverrides(submittedOverrides, normalizedOverrides(identity.session_overrides)))
    edit.session_overrides = { ...submittedOverrides };
  if (edit.session_overrides && creatorControls && !access.owner) {
    for (const key of OWNER_ONLY_OVERRIDE_KEYS) {
      if (key in identity.session_overrides && !(key in submittedOverrides))
        edit.session_overrides[key] = null;
    }
  }
  const blockedSettings =
    edit.session_overrides !== undefined &&
    typeof overrides.permission_mode === "string" &&
    APPROVAL_SKIPPING_MODES.has(overrides.permission_mode);
  const tooLarge = instructionsTooLong(instructions);
  // The agent the role itself was given — the copy of the project's default,
  // whose id the role derives — is no choice at all, so it reads as the
  // project's default; an explicitly chosen agent — the stored one when it
  // isn't the role's copy, or a new pick in this form — is custom.
  const fromProjectDefault =
    identity.agent_is_role_copy === true && agentId === identityAgentId(identity);
  const ownerSetKeys =
    identity.owner_set?.filter(
      (key) => !(key === "agent_id" && identity.agent_is_role_copy === true),
    ) ?? [];
  const customSettings =
    (agentId !== null && !fromProjectDefault) ||
    Object.keys(submittedOverrides).length > 0 ||
    // Hidden settings count for others; a creator-controls caller's draft speaks for itself.
    (!creatorControls && ownerSetKeys.length > 0);
  const save = useMutation({
    mutationKey,
    mutationFn: (change: IdentityEdit) => updateIdentity(projectId, identity.id, change),
    onSuccess: async (next, change) => {
      if (creatorControls && !access.owner) {
        // Compare submitted values only when the authoritative refetch arrives.
        setSubmitted({
          ...change,
          ...(change.session_overrides && {
            session_overrides: Object.fromEntries(
              Object.entries(change.session_overrides).filter(
                ([key, value]) => value !== null || !OWNER_ONLY_OVERRIDE_KEYS.includes(key),
              ),
            ),
          }),
        });
        await refresh();
        setSaved(
          change.name !== undefined || change.instructions !== undefined
            ? SNAPSHOT_NOTE
            : SETTINGS_NOTE,
        );
        return;
      }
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
    if (
      canStartWrite() &&
      !blockedSettings &&
      !placementUnsaved &&
      !tooLarge &&
      Object.keys(edit).length > 0 &&
      name.trim()
    )
      save.mutate(edit);
  }
  return (
    <>
      <MemberHeader
        name={!identity.is_lead && canEdit ? name : identity.name}
        colorKey={identity.id}
        caption={identity.is_lead ? "Built-in coordinator · can’t be renamed" : "Team member"}
        editable={!identity.is_lead && canEdit}
        readOnly={busy}
        formId={formId}
        onNameChange={(value) => {
          setName(value);
          setSaved(null);
        }}
      >
        <div className="flex flex-wrap gap-2">
          {identity.router && !identity.is_lead && <Badge variant="outline">Routes events</Badge>}
          {identity.reviewer && <Badge variant="outline">Reviewer</Badge>}
          {identity.retired && <Badge variant="outline">Retired</Badge>}
        </div>
      </MemberHeader>
      <form id={formId} onSubmit={submit} className="flex flex-col gap-3">
        <AgentAndModel
          custom={customSettings}
          open={settingsOpen}
          keepMounted={settingsOpened}
          onOpenChange={(open) => {
            setSettingsOpen(open);
            if (open) setSettingsOpened(true);
          }}
        >
          {settingsOpened && access.canManage && !access.owner && (
            <FactoryIdentityPlacement
              projectId={projectId}
              identityId={identity.id}
              onSaved={refresh}
              onUnsavedChange={setPlacementUnsaved}
            />
          )}
          <IdentitySessionSettings
            projectId={projectId}
            overrides={overrides}
            agentId={fromProjectDefault ? null : agentId}
            agentChanged={agentId !== identityAgentId(identity)}
            agentSelectionSupported={agentSelectionSupported}
            ownerSet={identity.owner_set ? ownerSetKeys : undefined}
            permission={
              !creatorControls ||
              (overrides.harness === identity.session_overrides.harness &&
                overrides.host_id === identity.session_overrides.host_id &&
                overrides.model === identity.session_overrides.model &&
                overrides.cost_control === identity.session_overrides.cost_control)
                ? identity
                : undefined
            }
            onAgentChange={(next) => {
              setAgentId(next);
              setSaved(null);
            }}
            onChange={(next) => {
              setOverrides(next);
              setSaved(null);
            }}
            creatorControls={creatorControls}
            canEdit={canEdit && !busy}
            className="border-0 p-0"
          />
        </AgentAndModel>
        {identity.retired && (
          <p className="text-sm text-muted-foreground">Retired: {identity.retired.reason}</p>
        )}
        <IdentitySessionAction
          projectId={projectId}
          identity={identity}
          creatorControls={creatorControls}
          owner={access.owner}
          manager={access.canManage}
          leadSessionControls={leadSessionControls}
          onConnectRequested={() => setConnectOpen(true)}
          hasUnsavedChanges={Object.keys(edit).length > 0 || busy || placementUnsaved}
        />
        <InstructionsField
          label={identity.is_lead ? "Charter" : "Instructions"}
          helper={
            identity.is_lead
              ? "How the Lead coordinates this project."
              : `What ${identity.name} is responsible for and how it works.`
          }
          note={
            identity.is_lead
              ? "The project mandate also applies. Changes apply from the Lead’s next session; agents can’t edit the charter."
              : `The project mandate also applies. Changes apply from ${identity.name}’s next session.`
          }
          placeholder={
            identity.is_lead
              ? "e.g. Batch reviews into one daily summary. Prefer fewer, larger tickets."
              : undefined
          }
          value={instructions}
          onChange={(value) => {
            setInstructions(value);
            setSaved(null);
          }}
          readOnly={!canEdit || busy}
        />
        {identity.created_by_session_id && (
          <p className="text-sm text-muted-foreground">
            An agent created this role, so agents can edit it too.
          </p>
        )}
        {blockedSettings && !settingsOpen && (
          <p className="text-sm text-muted-foreground">
            {creatorControls
              ? "Choose a supported permission mode under Agent & model to save these settings."
              : "Ask the project owner to choose a supported permission mode before saving these settings."}
          </p>
        )}
        {canEdit ? (
          <div>
            <Button
              type="submit"
              size="sm"
              loading={save.isPending}
              disabled={
                busy ||
                blockedSettings ||
                placementUnsaved ||
                tooLarge ||
                Object.keys(edit).length === 0 ||
                !name.trim()
              }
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
      <Dialog open={connectOpen} onOpenChange={setConnectOpen}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>Connect a host</DialogTitle>
          </DialogHeader>
          <ConnectHostInstructions serverUrl={getCliServerUrl()} />
        </DialogContent>
      </Dialog>
      {access.canManage && !identity.is_lead && (
        <ManagerIdentityActions projectId={projectId} identity={identity} onDeleted={onDeleted} />
      )}
    </>
  );
}

/** Creator controls permit Start; Stop retains the Lead session permission. */
function IdentitySessionAction({
  projectId,
  identity,
  creatorControls,
  owner,
  manager,
  leadSessionControls,
  hasUnsavedChanges,
  onConnectRequested,
}: {
  projectId: string;
  identity: ProjectIdentity;
  creatorControls: boolean;
  owner: boolean;
  manager: boolean;
  leadSessionControls: boolean;
  hasUnsavedChanges: boolean;
  onConnectRequested: () => void;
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
  const canStart = creatorControls || (leadSessionControls && manager && identity.is_lead);
  const canStop = owner || (leadSessionControls && manager && identity.is_lead);
  const stop = useMutation({
    mutationFn: () => stopIdentitySession(projectId, identity.id),
    onSuccess: () => {
      void refresh();
    },
  });
  const needsHost =
    start.error instanceof ApiError &&
    start.error.code === "factory_role_agent_required" &&
    start.error.message.startsWith("Connect a host");
  if (identity.retired) {
    return (
      <p className="text-sm text-muted-foreground">
        {creatorControls
          ? "Restore this role to start its sessions."
          : "A retired role starts no sessions."}
      </p>
    );
  }
  if (!canStart) {
    return live ? (
      <div>
        <Button asChild size="sm" variant="outline">
          <Link to={`/c/${encodeURIComponent(live)}`}>Open session</Link>
        </Button>
      </div>
    ) : (
      <p className="text-sm text-muted-foreground">
        {identity.is_lead && leadSessionControls
          ? "Only the project owner or a Manager starts the Lead’s sessions."
          : `Only the project owner or a team project Manager starts ${identity.name}’s sessions.`}
      </p>
    );
  }
  return (
    <div className="flex flex-col items-start gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <Button
          type="button"
          size="sm"
          loading={start.isPending}
          disabled={hasUnsavedChanges || stop.isPending}
          onClick={() => start.mutate()}
        >
          {live ? "Open session" : "Start session"}
        </Button>
        {live && canStop && identity.is_lead && leadSessionControls && (
          <Button
            type="button"
            size="sm"
            variant="outline"
            loading={stop.isPending}
            disabled={start.isPending}
            onClick={() => stop.mutate()}
          >
            Stop session
          </Button>
        )}
      </div>
      {identity.session_started_by && live && (
        <p className="text-sm text-muted-foreground">
          Started by {personName(identity.session_started_by)}
        </p>
      )}
      {identity.session_stopped_by && !live && (
        <p className="text-sm text-muted-foreground">
          Stopped by {personName(identity.session_stopped_by)}
        </p>
      )}
      {hasUnsavedChanges && (
        <p className="text-sm text-muted-foreground">
          Save changes before opening or starting this session.
        </p>
      )}
      {needsHost && (
        <Button type="button" variant="link" className="h-auto p-0" onClick={onConnectRequested}>
          {`Connect a host to start the ${identity.name}`}
        </Button>
      )}
      <InlineError error={needsHost ? null : start.error} />
      <InlineError error={stop.error} />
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
      <div className="flex flex-wrap items-center gap-2">
        {/* A retired role is restored from the Retired group in the team list. */}
        {!identity.retired && (
          <Button
            size="sm"
            variant="outline"
            disabled={busy}
            onClick={() => setConfirming("retire")}
          >
            Retire
          </Button>
        )}
        <Button
          size="sm"
          variant="outline"
          className="text-destructive"
          disabled={busy}
          onClick={() => setConfirming("delete")}
        >
          Delete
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
      <InlineError error={retire.error ?? remove.error} />
    </section>
  );
}

// Radix reserves the empty string; the HTTP boundary still receives the original empty value.
const PROJECT_DEFAULT_ROLE = "project-default-role";

function TeamRoleSelect({
  label,
  value,
  emptyLabel,
  identities,
  disabled,
  onValueChange,
  reviewerPicker,
}: {
  label: string;
  value: string;
  emptyLabel: string;
  identities: ProjectIdentity[];
  disabled: boolean;
  onValueChange: (value: string) => void;
  reviewerPicker?: boolean;
}) {
  return (
    <div className="flex min-w-0 flex-col gap-1">
      <span>{label}</span>
      <Select
        value={value || PROJECT_DEFAULT_ROLE}
        disabled={disabled}
        onValueChange={(next) => onValueChange(next === PROJECT_DEFAULT_ROLE ? "" : next)}
      >
        <SelectTrigger asChild hideIcon>
          <ComposerHarnessTrigger
            label={label}
            model={identities.find((identity) => identity.id === value)?.name ?? emptyLabel}
            className="w-full justify-between border border-input px-2.5 py-2"
            data-reviewer-picker={reviewerPicker ? "" : undefined}
          />
        </SelectTrigger>
        <SelectContent
          position="popper"
          align="end"
          className="max-w-[min(var(--radix-select-content-available-width),calc(100vw-2rem))]"
        >
          <SelectItem value={PROJECT_DEFAULT_ROLE}>{emptyLabel}</SelectItem>
          {identities.map((identity) => (
            <SelectItem
              key={identity.id}
              value={identity.id}
              className="break-words whitespace-normal"
            >
              {identity.name}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
}

function RoutingChoices({
  projectId,
  reviewStageName,
  identities,
  access,
  reviewerSupported,
  reviewerIdentityId,
  reviewerIdentityIds,
}: {
  projectId: string;
  reviewStageName?: string | null;
  identities: ProjectIdentity[];
  access: TeamAccess;
  reviewerSupported: boolean;
  reviewerIdentityId: string | null;
  reviewerIdentityIds?: string[];
}) {
  const { refresh, cacheAssignment } = useTeamCache(projectId);
  const queryClient = useQueryClient();
  // Project-scoped keys keep a write locked when the pane closes and reopens mid-request.
  const routerFilter = { mutationKey: ["factory", projectId, "router-write"], exact: true };
  const reviewerFilter = { mutationKey: ["factory", projectId, "reviewer-write"], exact: true };
  const routerBusy = useIsMutating(routerFilter) > 0;
  const reviewerBusy = useIsMutating(reviewerFilter) > 0;
  const router = useMutation({
    mutationKey: routerFilter.mutationKey,
    mutationFn: (id: string) => setFactoryRouter(projectId, id || null),
    onSuccess: async (assigned) => {
      cacheAssignment("router", assigned.identity_id);
      await refresh();
    },
  });
  const reviewer = useMutation({
    mutationKey: reviewerFilter.mutationKey,
    mutationFn: (id: string) => setFactoryReviewer(projectId, id || null),
    onSuccess: async (assigned) => {
      cacheAssignment("reviewer", assigned.identity_id);
      await refresh();
    },
  });
  const available = identities.filter((identity) => !identity.retired);
  return (
    <div className="flex flex-col gap-2 text-sm">
      <TeamRoleSelect
        label="Receives routed events"
        value={identities.find((identity) => identity.router)?.id ?? ""}
        emptyLabel="Use project default routing"
        identities={available}
        disabled={!access.canManage || routerBusy}
        onValueChange={(value) => {
          if (queryClient.isMutating(routerFilter) === 0) router.mutate(value);
        }}
      />
      {reviewerSupported && reviewerIdentityIds !== undefined ? (
        <ReviewerChoices
          reviewStageName={reviewStageName}
          projectId={projectId}
          identities={identities}
          identityIds={reviewerIdentityIds}
          canManage={access.canManage}
          owner={access.owner}
        />
      ) : (
        reviewerSupported && (
          <fieldset className="flex flex-col gap-2">
            <legend className="mb-1">Reviewer</legend>
            <ReviewerDescription reviewStageName={reviewStageName} />
            {reviewerIdentityId === null && <ReviewerEmptyState owner={access.owner} />}
            <TeamRoleSelect
              label="Reviewer"
              value={reviewerIdentityId ?? ""}
              emptyLabel="Project owner"
              identities={available}
              disabled={!access.canManage || reviewerBusy}
              reviewerPicker
              onValueChange={(value) => {
                if (queryClient.isMutating(reviewerFilter) === 0) reviewer.mutate(value);
              }}
            />
            {!access.canManage && <p role="status">{REVIEWER_EDIT_ACCESS_MESSAGE}</p>}
            {access.canManage && reviewerBusy && <p role="status">Saving reviewer…</p>}
          </fieldset>
        )
      )}
      <InlineError error={router.error ?? reviewer.error} />
    </div>
  );
}

function ReviewerChoices({
  projectId,
  reviewStageName,
  identities,
  identityIds,
  canManage,
  owner,
}: {
  projectId: string;
  reviewStageName?: string | null;
  identities: ProjectIdentity[];
  identityIds: string[];
  canManage: boolean;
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
      canManage &&
      ids.length <= FACTORY_REVIEWERS_MAX &&
      queryClient.isMutating(mutationFilter) === 0
    ) {
      reviewer.mutate(ids);
    }
  }
  const available = identities.filter(
    (identity) => !identity.retired && !identityIds.includes(identity.id),
  );
  const unavailableReason = !canManage
    ? REVIEWER_EDIT_ACCESS_MESSAGE
    : busy
      ? "Saving reviewers…"
      : identityIds.length >= FACTORY_REVIEWERS_MAX
        ? "Reviewer limit reached. Remove a reviewer before adding another."
        : available.length === 0
          ? "No eligible roles are available to add."
          : null;
  return (
    <fieldset className="flex flex-col gap-2" disabled={!canManage || busy}>
      <legend className="mb-1">Reviewer</legend>
      <ReviewerDescription reviewStageName={reviewStageName} />
      <p className="text-muted-foreground">
        Any selected role may approve changes. Tickets entering review go to every selected role.
        Choose up to {FACTORY_REVIEWERS_MAX} roles, including roles created by the Lead.
      </p>
      {identityIds.length === 0 ? (
        <ReviewerEmptyState owner={owner} />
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
      <TeamRoleSelect
        label="Add reviewer"
        value=""
        emptyLabel="Choose a role…"
        identities={available}
        disabled={
          !canManage ||
          busy ||
          identityIds.length >= FACTORY_REVIEWERS_MAX ||
          available.length === 0
        }
        reviewerPicker
        onValueChange={(value) => {
          if (available.some((identity) => identity.id === value)) {
            choose([...identityIds, value]);
          }
        }}
      />
      {unavailableReason && <p role="status">{unavailableReason}</p>}
      <InlineError error={reviewer.error} />
    </fieldset>
  );
}

function ReviewerEmptyState({ owner }: { owner: boolean }) {
  return <p className="text-muted-foreground">{reviewerEmptyStateText(owner)}</p>;
}
