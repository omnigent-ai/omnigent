import type { Host } from "@/hooks/useHosts";

export function hostDiskWarning(host: Host | undefined): string | null {
  if (host?.status !== "online") return null;
  const level = host.disk_status?.level;
  return level === "critical" ? "Disk almost full" : level === "low" ? "Disk space is low" : null;
}
