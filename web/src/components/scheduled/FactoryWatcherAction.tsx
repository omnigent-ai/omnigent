import type { ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { DisabledActionTooltip } from "@/components/DisabledActionTooltip";
import { useFactoryWatcher } from "@/hooks/useFactoryWatcher";
import { projectsQueryOptions, useProjects } from "@/hooks/useConversations";
import { Link, useNavigate } from "@/lib/routing";
import { projectConnectionSearch, projectHomePath } from "@/projectHome/projectHomeNavigation";

export function FactoryWatcherGuidance() {
  const watcher = useFactoryWatcher();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  // Observe the shell's shared project list without starting requests or polling.
  const { data: projects } = useProjects({ enabled: false });
  const managedBy = watcher.managedBy?.kind === "unverified" ? null : watcher.managedBy;
  const project = projects?.find((candidate) => candidate.id === managedBy?.project_id);
  function connectionPath(name: string) {
    if (!managedBy) return "";
    const [path, query] = projectHomePath(name, managedBy.project_id).split("?");
    const search = projectConnectionSearch(
      new URLSearchParams(query),
      managedBy.provider,
      managedBy.connection_id,
    );
    return `${path}?${search}`;
  }
  return (
    <span className="space-y-1">
      <span>{watcher.message}</span>{" "}
      {managedBy && (
        <Link
          to={connectionPath(project?.name ?? managedBy.project_id)}
          className="underline"
          onClick={async (event) => {
            event.stopPropagation();
            if (project) return;
            event.preventDefault();
            let name = managedBy.project_id;
            try {
              const loaded = await queryClient.fetchQuery(projectsQueryOptions());
              name =
                loaded.find((candidate) => candidate.id === managedBy.project_id)?.name ?? name;
            } catch {
              // The project id still opens the project when its name is unavailable.
            }
            navigate(connectionPath(name));
          }}
        >
          Manage in Connections
        </Link>
      )}
    </span>
  );
}

/** Keeps disabled watcher actions explainable by pointer, touch and keyboard. */
export function FactoryWatcherAction({
  restricted,
  reason,
  label,
  children,
}: {
  restricted: boolean;
  reason?: string;
  label?: string;
  children: ReactNode;
}) {
  const watcher = useFactoryWatcher();
  return (
    <DisabledActionTooltip
      reason={
        restricted ? (
          <>
            {reason !== undefined && reason !== watcher.message && <p>{reason}</p>}
            <FactoryWatcherGuidance />
          </>
        ) : (
          reason
        )
      }
      label={label}
      interactive={restricted}
      openOnClick={restricted}
    >
      {children}
    </DisabledActionTooltip>
  );
}
