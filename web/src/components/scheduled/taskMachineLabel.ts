// How the task detail page and an automation update's approval card name where a task runs.

import type { Host } from "@/hooks/useHosts";
import type { ScheduledTask } from "@/lib/scheduledTasksApi";
import { isSharedWithViewer } from "./ownerOnlyActions";

/** The sandbox, the pinned host's name, or a stand-in for a host the viewer can't name. */
export function taskMachineLabel(
  task: Pick<ScheduledTask, "executionTarget" | "hostId" | "viewerRole">,
  hosts: readonly Host[] | undefined,
  sandboxLabel: string,
): string {
  if (task.executionTarget === "managed_sandbox") return sandboxLabel;
  // Null hostId = the server picks the owner's live host when the task fires.
  // Same wording as the edit dialog's host picker.
  if (task.hostId == null) return "Most recently active host";
  const name = hosts?.find((host) => host.host_id === task.hostId)?.name;
  // A viewer can't see the owner's hosts.
  return name ?? (isSharedWithViewer(task) ? "The owner's host" : task.hostId);
}
