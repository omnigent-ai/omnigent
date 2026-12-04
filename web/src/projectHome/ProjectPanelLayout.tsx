import { createPortal } from "react-dom";
import { TicketLoadError } from "./TicketControls";
import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

const PanelActionsContext = createContext<HTMLDivElement | null>(null);

const PanelCountContext = createContext<((count: number | undefined) => void) | null>(null);

export function useProjectPanelCount(count: number | undefined) {
  const setCount = useContext(PanelCountContext);
  useEffect(() => {
    setCount?.(count);
  }, [count, setCount]);
}

export function ProjectPanelLayout({
  title,
  onClose,
  children,
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const [count, setCount] = useState<number>();
  const [actionsElement, setActionsElement] = useState<HTMLDivElement | null>(null);
  return (
    <PanelCountContext.Provider value={setCount}>
      <PanelActionsContext.Provider value={actionsElement}>
        <div className="session-header-glass relative flex h-[76px] shrink-0 items-center justify-between gap-3 border-b border-border px-4 md:h-16">
          <h2
            aria-label={count === undefined ? title : `${title} (${count})`}
            className="flex min-w-0 flex-1 items-center gap-2 text-lg font-medium"
          >
            <span className="truncate">{title}</span>
            {count !== undefined && (
              <span className="shrink-0 text-xs text-muted-foreground tabular-nums">({count})</span>
            )}
          </h2>
          <div ref={setActionsElement} className="flex shrink-0 items-center gap-2" />
          <Button
            variant="ghost"
            size="icon-sm"
            aria-label="Close project sidebar"
            onClick={onClose}
          >
            <XIcon />
          </Button>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto" data-testid="project-sidebar-scroll">
          {children}
        </div>
      </PanelActionsContext.Provider>
    </PanelCountContext.Provider>
  );
}

export function ProjectPanelToolbar({ children, label }: { children: ReactNode; label: string }) {
  const element = useContext(PanelActionsContext);
  const actions = (
    <div
      role="group"
      aria-label={label}
      className={
        element
          ? "flex items-center gap-2"
          : "flex flex-wrap items-center gap-2 border-b border-border/60 px-4 py-3"
      }
    >
      {children}
    </div>
  );
  return element ? createPortal(actions, element) : actions;
}

export function ProjectPanelMessage({
  children,
  error = false,
  onRetry,
}: {
  children: ReactNode;
  error?: boolean;
  onRetry?: () => void;
}) {
  return (
    <div
      role={error ? "alert" : "status"}
      className={cn(
        "flex flex-wrap items-center gap-2 px-4 py-6 text-sm",
        error ? "text-destructive" : "text-muted-foreground",
      )}
    >
      <span className="min-w-0 flex-1">{children}</span>
      {onRetry && (
        <Button variant="outline" size="sm" onClick={onRetry}>
          Retry
        </Button>
      )}
    </div>
  );
}

export const PROJECT_PANEL_ROW = "flex min-w-0 items-start gap-3 px-4 py-3 text-left";
export const PROJECT_PANEL_LIST = "divide-y divide-border/60";

export function ProjectPanelError(props: {
  error: Error | null;
  hasData?: boolean;
  onRetry?: () => void;
  message?: string;
}) {
  return <TicketLoadError {...props} className="m-4" />;
}
