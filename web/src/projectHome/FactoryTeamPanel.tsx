// A Factory project's team beside its board: the Lead and the active roles, each opening
// its session. Editing the team opens the Team dialog, which keeps its own permissions.

import { useEffect, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronRightIcon, UserPlusIcon, XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { factoryKeys, listIdentities, type ProjectIdentity } from "@/lib/factoryApi";
import { Link, useNavigate, useSearchParams } from "@/lib/routing";
import { AttentionDot } from "./FactoryAttentionBadges";
import { FactoryAvatar } from "./FactoryAvatar";
import { reviewerEmptyStateText, TEAM_ROUTING } from "./FactoryTeamDialog";
import { projectLeadPanelSearch } from "./projectHomeNavigation";

const ROW_CLASS = "flex items-center gap-2 rounded-md px-2 py-2 text-sm";
const ROW_ACTION_CLASS =
  "cursor-pointer hover:bg-muted/50 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none";

export function FactoryTeamPanel({
  projectId,
  reviewerSetupNeeded,
  focusOnOpen,
  onClose,
  onEditTeam,
}: {
  projectId: string;
  /** Whether tickets enter review with no reviewer set, which the panel points to fixing. */
  reviewerSetupNeeded: boolean;
  /** Whether the person just opened the panel, so its heading takes focus. */
  focusOnOpen: boolean;
  onClose: () => void;
  /** Opens the Team dialog, on *memberId* or `TEAM_ROUTING` when given. */
  onEditTeam: (memberId?: string) => void;
}) {
  const identities = useQuery({
    queryKey: factoryKeys.identities(projectId),
    queryFn: () => listIdentities(projectId),
  });
  const heading = useRef<HTMLHeadingElement>(null);
  const focusHeading = useRef(focusOnOpen);
  useEffect(() => {
    if (focusHeading.current) heading.current?.focus();
  }, []);
  const all = identities.data?.data ?? [];
  // Retired roles start no sessions, so they stay in the Team dialog only.
  const members = [
    ...all.filter((identity) => identity.is_lead),
    ...all.filter((identity) => !identity.is_lead && !identity.retired),
  ];
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <header className="flex min-h-16 shrink-0 items-center gap-2 border-b px-4 py-3">
        <h2 ref={heading} tabIndex={-1} className="mr-auto text-base font-medium outline-none">
          Team
        </h2>
        <Button variant="outline" size="sm" onClick={() => onEditTeam()}>
          <UserPlusIcon />
          Edit team
        </Button>
        <Button size="icon-sm" variant="ghost" aria-label="Close team" onClick={onClose}>
          <XIcon className="size-4" />
        </Button>
      </header>
      <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-auto p-4">
        {identities.isError && (
          <div role="alert" className="flex flex-col items-start gap-2 text-sm">
            <span className="text-muted-foreground">Couldn’t load this project’s team.</span>
            <Button variant="outline" size="sm" onClick={() => void identities.refetch()}>
              Try again
            </Button>
          </div>
        )}
        {identities.isPending && (
          <Spinner className="size-5 text-muted-foreground" aria-label="Loading team" />
        )}
        {reviewerSetupNeeded && (
          <section
            aria-label="Needs attention"
            className="flex items-start gap-2 rounded-md border p-3 text-sm"
          >
            <AttentionDot className="mt-1.5" />
            <div className="flex min-w-0 flex-col items-start gap-2">
              <p>
                <span className="font-medium">{reviewerEmptyStateText(true)}.</span>{" "}
                <span className="text-muted-foreground">
                  Reviews won’t be handed off until you pick a reviewer.
                </span>
              </p>
              <Button variant="outline" size="sm" onClick={() => onEditTeam(TEAM_ROUTING)}>
                Choose reviewer
              </Button>
            </div>
          </section>
        )}
        {identities.data !== undefined && (
          <ul aria-label="Team members" className="flex flex-col gap-1">
            {members.map((identity) => (
              <li key={identity.id}>
                <TeamMemberRow identity={identity} onOpenInTeam={() => onEditTeam(identity.id)} />
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

function TeamMemberRow({
  identity,
  onOpenInTeam,
}: {
  identity: ProjectIdentity;
  onOpenInTeam: () => void;
}) {
  const [search] = useSearchParams();
  const navigate = useNavigate();
  const sessionId = identity.active_session_id;
  const name = (
    <>
      <FactoryAvatar name={identity.name} colorKey={identity.id} />
      <span className="min-w-0 flex-1 truncate">{identity.name}</span>
    </>
  );
  // With no session to open, the row opens the member in the Team dialog, where it starts.
  if (!sessionId) {
    return (
      <button
        type="button"
        className={`${ROW_CLASS} ${ROW_ACTION_CLASS} w-full text-left`}
        onClick={onOpenInTeam}
      >
        {name}
        <span className="shrink-0 text-xs text-muted-foreground">No session</span>
      </button>
    );
  }
  return (
    <Link
      to={`/c/${encodeURIComponent(sessionId)}`}
      className={`${ROW_CLASS} ${ROW_ACTION_CLASS}`}
      onClick={(event) => {
        if (
          !identity.is_lead ||
          event.defaultPrevented ||
          event.button !== 0 ||
          event.ctrlKey ||
          event.metaKey ||
          event.shiftKey ||
          event.altKey
        )
          return;
        event.preventDefault();
        void navigate({ search: `?${projectLeadPanelSearch(search, sessionId)}` });
      }}
    >
      {name}
      <ChevronRightIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
    </Link>
  );
}
