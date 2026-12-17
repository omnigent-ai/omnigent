import { useQueryClient } from "@tanstack/react-query";
import {
  ChevronDownIcon,
  Columns2Icon,
  GavelIcon,
  GitBranchIcon,
  MessagesSquareIcon,
  SendIcon,
} from "lucide-react";
import { useEffect, useMemo, useState, type FormEvent } from "react";
import { useNavigate } from "@/lib/routing";
import { PageScroll } from "@/components/PageScroll";
import { HuddleRosterEditor } from "@/components/huddles/HuddleRosterEditor";
import {
  HostPicker,
  SessionStartWorkspaceBar,
} from "@/components/sessionStart/SessionStartControls";
import { useSessionStart } from "@/components/sessionStart/SessionStartFields";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useProjects, useResolveOrCreateProjectId } from "@/hooks/useConversations";
import {
  type HuddleDraftParticipant,
  type HuddleMode,
  buildDefaultDraftParticipants,
  createHuddle,
  createRegularSessionForSoloForum,
  huddleAgentOptions,
  toParticipantInput,
} from "@/lib/huddlesApi";
import { cn } from "@/lib/utils";
import { ProjectPicker } from "@/shell/ProjectPicker";

interface HuddleModeTile {
  mode: HuddleMode;
  title: string;
  description: string;
  detail: string;
  icon: typeof MessagesSquareIcon;
  testId: string;
}

const HUDDLE_MODE_TILES: readonly HuddleModeTile[] = [
  {
    mode: "forum",
    title: "Collaboration",
    description:
      "Agents collaborate sequentially in a shared workspace until everyone passes or you pause.",
    detail: "2+ agents · shared workspace · round-robin",
    icon: MessagesSquareIcon,
    testId: "huddle-tile-forum",
  },
  {
    mode: "competition",
    title: "Competition",
    description:
      "Agents work in parallel side-by-side, inspect peers' prior-round outputs, and iterate until you pick a winner.",
    detail: "2+ agents · isolated subdirectories · side-by-side",
    icon: Columns2Icon,
    testId: "huddle-tile-competition",
  },
  {
    mode: "debate",
    title: "Debate",
    description:
      "Debaters argue your topic across moderated rounds while a designated Judge steers and delivers a final verdict.",
    detail: "2+ Debaters + 1 Judge · optional stances",
    icon: GavelIcon,
    testId: "huddle-tile-debate",
  },
];

const MIN_AGENTS: Record<HuddleMode, number> = { forum: 1, competition: 2, debate: 3 };

export default function HuddlesPage() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  // The host and working-directory choices of New session, remembered per page.
  const start = useSessionStart("huddles");
  const { hostId, hostOnline, sandboxSelected, workspacePath, workspaceInvalid } = start;
  const host = useMemo(
    () => start.hosts?.find((entry) => entry.host_id === hostId) ?? null,
    [start.hosts, hostId],
  );
  const agentOptions = useMemo(
    () => huddleAgentOptions(start.agentList, host),
    [start.agentList, host],
  );

  const [mode, setMode] = useState<HuddleMode>("forum");
  const [rosterTouched, setRosterTouched] = useState(false);
  const [participants, setParticipants] = useState<HuddleDraftParticipant[]>([]);
  const [useWorktree, setUseWorktree] = useState(false);
  const [branchName, setBranchName] = useState("");
  const { data: projects = [] } = useProjects();
  const resolveProjectId = useResolveOrCreateProjectId();
  const [project, setProject] = useState<{ id: string | null; name: string } | null>(null);
  const [prompt, setPrompt] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // An untouched roster follows the host: it only offers agents set up there.
  useEffect(() => {
    if (!rosterTouched) setParticipants(buildDefaultDraftParticipants(mode, agentOptions));
  }, [rosterTouched, mode, agentOptions]);

  const handleSelectMode = (nextMode: HuddleMode) => {
    if (nextMode === mode) return;
    setMode(nextMode);
    setRosterTouched(false);
    setError(null);
  };

  const names = participants.map((p) => p.displayName.trim().toLowerCase());
  const duplicateNames = new Set(names).size !== names.length;
  const blocker = sandboxSelected
    ? "Huddles run on a connected host. Choose one of your hosts."
    : hostId === null || !hostOnline
      ? "Connect and choose a host to run the agents on."
      : workspacePath === null || workspaceInvalid
        ? "Choose the working directory for the huddle."
        : participants.length < MIN_AGENTS[mode]
          ? agentOptions.length === 0
            ? "No coding agents are set up on this host yet."
            : `${HUDDLE_MODE_TILES.find((t) => t.mode === mode)?.title} needs at least ${MIN_AGENTS[mode]} agents.`
          : duplicateNames
            ? "Each agent needs a different name."
            : useWorktree && !branchName.trim()
              ? "Name the branch for the new worktree."
              : null;
  const solo = mode === "forum" && participants.length === 1;

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    const cleanedPrompt = prompt.trim();
    if (!cleanedPrompt || submitting || blocker !== null || hostId === null) return;

    setSubmitting(true);
    setError(null);
    try {
      const git = useWorktree ? { branch_name: branchName.trim() } : undefined;
      const projectId = project
        ? (project.id ?? (await resolveProjectId(project.name)))
        : undefined;
      const placement = { workspace: workspacePath ?? undefined, git };
      let sessionId: string;
      if (solo) {
        // A Forum of one is a regular session; it never touches /v1/huddles.
        const created = await createRegularSessionForSoloForum({
          prompt: cleanedPrompt,
          participant: participants[0],
          hostId,
          projectId,
          ...placement,
        });
        sessionId = created.id;
      } else {
        const created = await createHuddle({
          mode,
          prompt: cleanedPrompt,
          host_id: hostId,
          project_id: projectId,
          participants: participants.map(toParticipantInput),
          ...placement,
        });
        sessionId = created.session_id || created.id;
      }
      await queryClient.invalidateQueries({ queryKey: ["conversations"] });
      navigate(`/c/${sessionId}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to start huddle");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <PageScroll
      maxWidthClassName="max-w-4xl"
      className="[scrollbar-gutter:stable]"
      contentClassName="px-4 md:px-8"
    >
      <div className="mb-6 flex flex-col gap-1">
        <h1 className="text-2xl font-medium">Huddles</h1>
        <p className="text-sm text-muted-foreground">
          Choose a multi-AI session mode, configure your agents, and launch with a prompt.
        </p>
      </div>

      <section aria-label="Huddle modes" className="mb-6">
        <div className="grid gap-3 md:grid-cols-3">
          {HUDDLE_MODE_TILES.map((tile) => {
            const Icon = tile.icon;
            const selected = mode === tile.mode;
            return (
              <button
                key={tile.mode}
                type="button"
                aria-pressed={selected}
                data-testid={tile.testId}
                onClick={() => handleSelectMode(tile.mode)}
                className={cn(
                  "flex cursor-pointer flex-col items-start gap-3 rounded-[20px] border p-4 text-left transition-colors focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none",
                  selected
                    ? "border-foreground/50 bg-accent/50 ring-1 ring-foreground/20"
                    : "border-border bg-card hover:border-foreground/20 hover:bg-muted/50",
                )}
              >
                <span className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-muted">
                  <Icon className="size-5 text-foreground" />
                </span>
                <span className="flex flex-col gap-1.5">
                  <span className="text-ui font-medium">{tile.title}</span>
                  <span className="text-xs text-muted-foreground">{tile.description}</span>
                  <span className="text-[11px] text-muted-foreground/80">{tile.detail}</span>
                </span>
              </button>
            );
          })}
        </div>
      </section>

      <form onSubmit={handleSubmit} className="flex flex-col gap-6">
        <section
          aria-label="Where the huddle runs"
          className="flex flex-col gap-2 rounded-2xl border border-border bg-card/60 p-3"
        >
          <div className="flex flex-wrap items-center gap-2">
            <HostPicker start={start} testIdPrefix="huddle" />
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="font-normal text-muted-foreground"
                  data-testid="huddle-project"
                >
                  {project?.name ?? "No project"}
                  <ChevronDownIcon className="size-3.5" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="start" className="min-w-56">
                {project !== null && (
                  <DropdownMenuItem onSelect={() => setProject(null)}>No project</DropdownMenuItem>
                )}
                <ProjectPicker
                  currentProject={project?.name ?? null}
                  onSelect={(name) =>
                    setProject(
                      name ? (projects.find((p) => p.name === name) ?? { id: null, name }) : null,
                    )
                  }
                />
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
          <SessionStartWorkspaceBar start={start} testIdPrefix="huddle" />
          <div className="flex flex-wrap items-center gap-2 px-1 text-xs text-muted-foreground">
            <label className="flex items-center gap-1.5">
              <input
                type="checkbox"
                checked={useWorktree}
                disabled={submitting}
                data-testid="huddle-worktree-toggle"
                onChange={(e) => setUseWorktree(e.target.checked)}
              />
              <GitBranchIcon className="size-3.5" />
              Run in a new git worktree
            </label>
            {useWorktree && (
              <input
                type="text"
                value={branchName}
                disabled={submitting}
                aria-label="New branch name"
                data-testid="huddle-worktree-branch"
                onChange={(e) => setBranchName(e.target.value)}
                placeholder="new branch, e.g. huddle/auth-review"
                className="min-w-[220px] flex-1 rounded-md border border-border bg-background px-2 py-1 text-xs text-foreground"
              />
            )}
            {mode === "competition" && (
              <span>
                Each competitor writes in its own folder under .huddles/ in this directory.
              </span>
            )}
          </div>
        </section>

        <section className="rounded-2xl border border-border bg-card/60 p-4">
          <HuddleRosterEditor
            mode={mode}
            participants={participants}
            onChangeParticipants={(next) => {
              setRosterTouched(true);
              setParticipants(next);
            }}
            agentOptions={agentOptions}
            hostId={hostOnline ? hostId : null}
            disabled={submitting}
          />
        </section>

        <section className="flex flex-col gap-2">
          <label className="text-xs font-medium text-muted-foreground" htmlFor="huddle-prompt">
            {mode === "debate"
              ? "Debate topic"
              : mode === "competition"
                ? "Competition challenge"
                : "Opening prompt"}
          </label>
          <textarea
            id="huddle-prompt"
            data-testid="huddle-prompt-input"
            rows={4}
            value={prompt}
            disabled={submitting}
            onChange={(e) => setPrompt(e.target.value)}
            placeholder={
              mode === "debate"
                ? "e.g. Should we migrate our backend from a modular monolith to microservices?"
                : mode === "competition"
                  ? "e.g. Design and implement a zero-allocation ring buffer in Python."
                  : "e.g. Review our API authentication architecture and propose improvements."
            }
            className="w-full resize-y rounded-xl border border-border bg-background px-3.5 py-2.5 text-sm text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
          />
        </section>

        {(error ?? blocker) && (
          <div
            role={error ? "alert" : "status"}
            data-testid={error ? "huddle-create-error" : "huddle-create-blocker"}
            className={cn(
              "rounded-lg border px-3 py-2 text-sm",
              error
                ? "border-destructive/40 bg-destructive/10 text-destructive"
                : "border-border bg-muted/40 text-muted-foreground",
            )}
          >
            {error ?? blocker}
          </div>
        )}

        <div className="flex items-center justify-end gap-3">
          <Button
            type="submit"
            disabled={!prompt.trim() || submitting || blocker !== null}
            data-testid="huddle-start-button"
          >
            <SendIcon className="size-4" />
            {submitting
              ? "Starting…"
              : solo
                ? "Start session"
                : `Start ${HUDDLE_MODE_TILES.find((t) => t.mode === mode)?.title ?? "Huddle"}`}
          </Button>
        </div>
      </form>
    </PageScroll>
  );
}
