import type { ReactNode } from "react";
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
