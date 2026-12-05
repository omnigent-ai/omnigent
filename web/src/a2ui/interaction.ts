import { createContext, useContext } from "react";

/** What a viewer can do with a surface right now. */
export type SurfaceInteractionState =
  "live" | "submitting" | "closed" | "historical" | "readOnly" | "error";

export interface SurfaceInteraction {
  state: SurfaceInteractionState;
  /** One-shot components whose action was already accepted. */
  consumedComponentIds: readonly string[];
}

// Inert by default: a control rendered outside a provider never acts.
const INERT: SurfaceInteraction = { state: "readOnly", consumedComponentIds: [] };

export const SurfaceInteractionContext = createContext<SurfaceInteraction>(INERT);

/** Whether the control with this component id accepts input. */
export function useControlEnabled(componentId: string): boolean {
  const { state, consumedComponentIds } = useContext(SurfaceInteractionContext);
  return state === "live" && !consumedComponentIds.includes(componentId);
}

export interface SurfaceInteractionInput {
  /** The surface failed to render; nothing on it acts. */
  failed: boolean;
  closed: boolean;
  /** Listed in the session's `open_surfaces`; anything else is a historical copy. */
  open: boolean;
  /** False for display-only producers such as MCP. */
  interactive: boolean;
  canEdit: boolean;
  submitting: boolean;
  consumedComponentIds: readonly string[];
}

export function deriveSurfaceInteraction(input: SurfaceInteractionInput): SurfaceInteraction {
  let state: SurfaceInteractionState = "live";
  if (input.failed) state = "error";
  else if (input.closed) state = "closed";
  else if (!input.open) state = "historical";
  else if (!input.interactive || !input.canEdit) state = "readOnly";
  else if (input.submitting) state = "submitting";
  return { state, consumedComponentIds: input.consumedComponentIds };
}
