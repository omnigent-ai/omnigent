import type { ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useProjects } from "@/hooks/useConversations";
import { projectByIdKey, type Project } from "@/lib/projectsApi";
import { Link } from "@/lib/routing";
import { projectConnectionPath } from "@/projectHome/projectHomeNavigation";
import { DisabledActionTooltip } from "@/components/DisabledActionTooltip";
import { useFactoryWatcher } from "@/hooks/useFactoryWatcher";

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
      reason={restricted ? (reason ?? watcher.message) : reason}
      label={label}
      openOnClick={restricted}
    >
      {children}
    </DisabledActionTooltip>
  );
}

export const MANAGE_IN_CONNECTIONS = "Manage in Connections";

export function FactoryWatcherLink({ render }: { render?: (path: string) => ReactNode }) {
  const { managedBy } = useFactoryWatcher();
  if (
    !managedBy ||
    managedBy.kind === "unverified" ||
    !managedBy.project_id ||
    !managedBy.connection_id
  )
    return null;
  return (
    <ManagedConnectionLink
      projectId={managedBy.project_id}
      provider={managedBy.provider}
      connectionId={managedBy.connection_id}
      render={render}
    />
  );
}

/** Reads cached project names only once a verified link is shown. */
function ManagedConnectionLink({
  projectId,
  provider,
  connectionId,
  render,
}: {
  projectId: string;
  provider: string;
  connectionId: string;
  render?: (path: string) => ReactNode;
}) {
  const client = useQueryClient();
  const { data: projects } = useProjects({ enabled: false });
  const name =
    client.getQueryData<Project>(projectByIdKey(projectId))?.name ??
    projects?.find((project) => project.id === projectId)?.name ??
    projectId;
  const path = projectConnectionPath(name, projectId, provider, connectionId);
  return render ? (
    render(path)
  ) : (
    <Link to={path} className="text-sm underline">
      {MANAGE_IN_CONNECTIONS}
    </Link>
  );
}
