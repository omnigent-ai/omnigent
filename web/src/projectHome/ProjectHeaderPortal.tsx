import type { ReactNode } from "react";
import { createPortal } from "react-dom";
import { create } from "zustand";

const useProjectHeaderHost = create<{
  element: HTMLDivElement | null;
  tabsElement: HTMLDivElement | null;
  setTabsElement: (element: HTMLDivElement | null) => void;
  setElement: (element: HTMLDivElement | null) => void;
}>((set) => ({
  element: null,
  tabsElement: null,
  setTabsElement: (tabsElement) => set({ tabsElement }),
  setElement: (element) => set({ element }),
}));

/** Keeps the shell-owned header inside the project's main column. */
export function ProjectHeaderPortal({
  enabled,
  children,
}: {
  enabled: boolean;
  children: ReactNode;
}) {
  const element = useProjectHeaderHost((state) => state.element);
  return enabled && element ? createPortal(children, element) : children;
}

export function ProjectHeaderHost() {
  const setElement = useProjectHeaderHost((state) => state.setElement);
  return <div ref={setElement} className="contents" data-testid="project-header-host" />;
}

/** Main-view tabs keep their page state while rendering beside the project title. */
export function ProjectViewTabsPortal({ children }: { children: ReactNode }) {
  const element = useProjectHeaderHost((state) => state.tabsElement);
  return element ? createPortal(children, element) : children;
}

export function ProjectViewTabsHost() {
  const setElement = useProjectHeaderHost((state) => state.setTabsElement);
  return (
    <div
      ref={setElement}
      className="flex shrink-0 items-center"
      data-testid="project-view-tabs-host"
    />
  );
}
