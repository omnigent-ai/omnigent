import { FactoryRulesOverview, type RulesSectionKey } from "./FactoryRulesOverview";
import { LEAD_IDENTITY_ID, type FactorySettings } from "@/lib/factoryApi";
import { useEffect, useRef, useState } from "react";
import { skipToken, useQuery } from "@tanstack/react-query";
import {
  ArrowLeftIcon,
  BadgeCheckIcon,
  BotIcon,
  FileTextIcon,
  ListOrderedIcon,
  Settings2Icon,
  TagsIcon,
  UsersIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { Link, useLocation, useNavigate, useSearchParams } from "@/lib/routing";
import { useScrollRestore } from "@/shell/useScrollRestore";
import { FactoryTeamEditor, TEAM_ROUTING, teamAccess } from "./FactoryTeamDialog";
import { FactoryReviewerStatus } from "./FactoryReviewerStatus";
import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
import {
  type TeamEditorReturn,
  liveRoleForSession,
  teamEditorReturn,
  teamEditorReturnState,
} from "./projectHomeNavigation";

const sections = [
  { key: "mandate", label: "Mandate", icon: FileTextIcon },
  { key: "stages", label: "Stages", icon: ListOrderedIcon },
  { key: "kinds", label: "Ticket kinds", icon: TagsIcon },
  { key: "approvals", label: "Approvals", icon: BadgeCheckIcon },
  { key: "team", label: "Agent teams", icon: BotIcon },
  { key: "people", label: "Ownership & access", icon: UsersIcon },
  { key: "advanced", label: "Advanced", icon: Settings2Icon },
] as const;

/** *back* for the next Config entry, which a push puts one entry further from the chat. */
function nextChatReturnState(back: TeamEditorReturn | null, replace: boolean) {
  return back && teamEditorReturnState(back.sessionId, back.steps + (replace ? 0 : 1));
}

/** Preserve project and panel state while selecting a member in Config → Agent teams. */
export function agentTeamsSearch(
  search: URLSearchParams,
  selection = LEAD_IDENTITY_ID,
): URLSearchParams {
  const next = new URLSearchParams(search);
  next.set("tab", "rules");
  next.set("rules_section", "team");
  if (selection === LEAD_IDENTITY_ID) next.delete("team_member");
  else next.set("team_member", selection);
  return next;
}

/** Navigation shell only; policy contents and edits remain in their existing owners. */
export function FactoryProjectRules({
  projectId,
  projectName,
  active,
  viewActive,
  reviewWorkflow,
  onStages,
  onSettings,
  settings,
  owner,
  onMandate,
  onShare,
  onBackToChat,
}: {
  settings: FactorySettings;
  owner: boolean;
  onMandate: () => void;
  onShare: () => void;
  projectId: string;
  projectName: string;
  /** Config is the selected view, even while a phone panel temporarily covers it. */
  viewActive: boolean;
  active: boolean;
  reviewWorkflow: boolean;
  onStages?: () => void;
  onSettings?: () => void;
  /** Called as Back leaves the team editor for the chat whose team card opened it. */
  onBackToChat?: () => void;
}) {
  const [search] = useSearchParams();
  const navigate = useNavigate();
  const location = useLocation();
  const chatReturn = teamEditorReturn(location.state);
  const latestChatReturn = useRef(chatReturn);
  latestChatReturn.current = chatReturn;
  // Back names the chat while the project roster has its role live on that session.
  const roster = useQuery({
    ...factoryIdentitiesOptions(projectId),
    enabled: chatReturn !== null,
  });
  const chatRole = liveRoleForSession(roster.data?.data, chatReturn?.sessionId ?? null);
  const latestSearch = useRef(search);
  const visible = useRef(viewActive);
  latestSearch.current = search;
  visible.current = viewActive;
  const [opened, setOpened] = useState(active);
  if (active && !opened) setOpened(true);
  const requested = search.get("rules_section");
  const selected: RulesSectionKey =
    sections.find(({ key }) => key === requested)?.key ??
    (requested === "tools" ? "advanced" : "mandate");
  const scroll = useRef<HTMLDivElement>(null);
  const onScroll = useScrollRestore(
    scroll,
    active ? JSON.stringify(["factory-rules", projectId, selected]) : null,
    true,
  );
  const teamSelection = search.get("team_member") ?? LEAD_IDENTITY_ID;
  const rulesRefused = useQuery({
    queryKey: ["factory", projectId, "rules-refused"],
    queryFn: skipToken,
    initialData: false,
    gcTime: Infinity,
  });
  const teamHeading = useRef<HTMLHeadingElement>(null);
  const teamWasActive = useRef(viewActive && selected === "team");
  const teamActive = viewActive && selected === "team";
  const focusTeamEntry = teamActive && !teamWasActive.current;
  useEffect(() => {
    if (focusTeamEntry && teamSelection !== TEAM_ROUTING) teamHeading.current?.focus();
    teamWasActive.current = teamActive;
  }, [focusTeamEntry, teamActive, teamSelection]);
  const openTeam = (selection = LEAD_IDENTITY_ID, replace = false) => {
    const current = latestSearch.current;
    if (
      replace &&
      (!visible.current ||
        current.get("tab") !== "rules" ||
        current.get("rules_section") !== "team")
    )
      return;
    const next = agentTeamsSearch(current, selection);
    // Another role picked here keeps Back to the chat.
    const state = nextChatReturnState(latestChatReturn.current, replace);
    void navigate({ search: `?${next}` }, { replace, state });
  };
  return (
    <div className="@container/rules mx-auto flex min-h-0 w-full max-w-6xl flex-1 flex-col overflow-hidden px-4 pt-6">
      <div className="flex min-h-0 flex-1 flex-col @min-[48rem]/rules:grid @min-[48rem]/rules:grid-cols-[12rem_minmax(0,1fr)] @min-[48rem]/rules:gap-10">
        <h2 className="sr-only">Config</h2>
        <nav
          aria-label="Config sections"
          className="flex shrink-0 gap-1 overflow-x-auto pb-3 @min-[48rem]/rules:flex-col @min-[48rem]/rules:self-start @min-[48rem]/rules:overflow-visible"
        >
          {sections.map(({ key, label, icon: Icon }) => {
            const next = new URLSearchParams(search);
            if (key === "mandate") next.delete("rules_section");
            else next.set("rules_section", key);
            const same = next.toString() === search.toString();
            return (
              <Link
                key={key}
                to={`?${next}`}
                replace={same}
                // Another section keeps Back to the chat.
                state={nextChatReturnState(chatReturn, same)}
                aria-current={selected === key ? "page" : undefined}
                className={`flex h-8 shrink-0 items-center gap-2 rounded-md px-2 py-1.5 text-sm leading-5 whitespace-nowrap text-muted-foreground hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring aria-[current=page]:bg-brand-accent/10 aria-[current=page]:font-medium aria-[current=page]:text-brand-accent ${key === "people" ? "@min-[48rem]/rules:relative @min-[48rem]/rules:mt-5 @min-[48rem]/rules:before:absolute @min-[48rem]/rules:before:inset-x-0 @min-[48rem]/rules:before:-top-3 @min-[48rem]/rules:before:border-t @min-[48rem]/rules:before:border-border/60" : ""}`}
              >
                <Icon aria-hidden className="size-4 shrink-0" />
                {label}
              </Link>
            );
          })}
        </nav>
        <div
          ref={scroll}
          onScroll={onScroll}
          data-testid="factory-rules-content"
          className="min-h-0 min-w-0 flex-1 overflow-y-auto pb-4 [scrollbar-gutter:stable]"
        >
          <section aria-label="Config content">
            {opened && chatReturn && chatRole && (
              <div className="mb-4 flex">
                {/* A short label for any chat name; the tooltip and accessible name say where. */}
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      className="-ml-2"
                      aria-label={`Back to ${chatRole.name}`}
                      onClick={() => {
                        onBackToChat?.();
                        void navigate(-chatReturn.steps);
                      }}
                    >
                      <ArrowLeftIcon aria-hidden className="size-3.5" />
                      Back
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent side="bottom">Back to {chatRole.name}</TooltipContent>
                </Tooltip>
              </div>
            )}
            {opened && selected === "team" && (
              <div className="space-y-4 text-sm">
                <div className="space-y-1">
                  <h3 ref={teamHeading} tabIndex={-1} className="text-lg font-medium outline-none">
                    Agent teams
                  </h3>
                  <p className="text-muted-foreground">
                    Add specialists to <span className="font-medium">{projectName}</span> and assign
                    them tickets from a ticket’s Assignee picker.
                  </p>
                </div>
                {rulesRefused.data ? (
                  <p role="status">Config is unavailable. Reload the page to check access again.</p>
                ) : (
                  <FactoryTeamEditor
                    projectId={projectId}
                    access={teamAccess(owner, settings.permission_level)}
                    active={viewActive}
                    focusOnEntry={focusTeamEntry}
                    initialSelection={teamSelection}
                    reviewWorkflow={reviewWorkflow}
                    rulesRefusal
                    routingStatus={
                      <FactoryReviewerStatus
                        projectId={projectId}
                        owner={owner}
                        repair
                        reviewWorkflow={reviewWorkflow}
                        label="Reviewer setup"
                      />
                    }
                    onSelectionChange={openTeam}
                  />
                )}
              </div>
            )}
            {opened && (
              <div hidden={selected === "team"}>
                <FactoryRulesOverview
                  projectId={projectId}
                  settings={settings}
                  owner={owner}
                  active={active && selected !== "team"}
                  onMandate={onMandate}
                  onStages={onStages}
                  onShare={onShare}
                  onSettings={onSettings}
                  selected={selected}
                />
              </div>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}
