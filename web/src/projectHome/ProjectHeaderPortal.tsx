import type { ReactNode } from "react";
import { createPortal } from "react-dom";
import { create } from "zustand";

const useProjectHeaderHost = create<{
  element: HTMLDivElement | null;
  setElement: (element: HTMLDivElement | null) => void;
}>((set) => ({
  element: null,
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
