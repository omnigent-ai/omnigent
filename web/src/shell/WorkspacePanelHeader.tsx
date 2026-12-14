import { createContext, type Ref, useContext, useEffect, useRef } from "react";

/** The desktop title bar where the selected panel can render its own controls. */
export const WorkspacePanelHeaderContext = createContext<HTMLElement | null>(null);

export function useWorkspacePanelHeader() {
  return useContext(WorkspacePanelHeaderContext);
}

export function WorkspacePanelHeaderSlot({ hostRef }: { hostRef: Ref<HTMLDivElement> }) {
  const viewportRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    // Portaled buttons belong to the panel's React tree. Follow their DOM focus here.
    const revealControl = (event: FocusEvent) => {
      if (!(event.target instanceof HTMLElement) || viewport.scrollWidth <= viewport.clientWidth)
        return;
      const bounds = viewport.getBoundingClientRect();
      const control = event.target.getBoundingClientRect();
      if (control.left < bounds.left) viewport.scrollLeft += control.left - bounds.left;
      else if (control.right > bounds.right) viewport.scrollLeft += control.right - bounds.right;
    };
    viewport.addEventListener("focusin", revealControl);
    return () => viewport.removeEventListener("focusin", revealControl);
  }, []);
  return (
    <div
      ref={viewportRef}
      className="min-w-0 flex-auto overflow-x-auto overscroll-x-contain [scrollbar-width:thin] has-[>:empty]:hidden"
    >
      <div
        ref={hostRef}
        data-workspace-panel-header-actions=""
        className="flex w-full min-w-min items-center gap-1 px-0.5 py-1"
      />
    </div>
  );
}
