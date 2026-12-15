// The workspace rail's drag edge: a labeled separator on its left border, inside the rail.

import type { HTMLAttributes } from "react";

import { cn } from "@/lib/utils";

type ResizeHandleProps = HTMLAttributes<HTMLDivElement> & { tabIndex: number };

/** A pending rail keeps its handle on screen but doesn't resize or take focus. */
export function workspaceRailHandleProps(
  handleProps: ResizeHandleProps,
  pending: boolean,
): ResizeHandleProps {
  if (!pending) return handleProps;
  return {
    ...handleProps,
    onMouseDown: undefined,
    onPointerDown: undefined,
    onPointerMove: undefined,
    onPointerUp: undefined,
    onPointerCancel: undefined,
    onLostPointerCapture: undefined,
    onKeyDown: undefined,
    "aria-disabled": true,
    tabIndex: -1,
  };
}

/** The rail's separator, on its left border, for the pointer, the keyboard and assistive tech. */
export function WorkspaceRailEdgeHandle({
  handleProps,
  pending,
}: {
  handleProps: ResizeHandleProps;
  pending: boolean;
}) {
  return (
    <div
      {...workspaceRailHandleProps(handleProps, pending)}
      className={cn(
        "absolute inset-y-0 left-0 z-10 w-1 cursor-col-resize hover:bg-primary/30 active:bg-primary/50 transition-colors",
        pending && "cursor-default hover:bg-transparent active:bg-transparent",
      )}
    />
  );
}
