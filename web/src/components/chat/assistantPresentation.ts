import { createContext, type ReactNode } from "react";
import type { AnyBlock } from "@/lib/blocks";
import type { Bubble } from "@/lib/renderItems";

export interface ChatPresentation {
  header?: (empty: boolean) => ReactNode;
  assistant?: { name: string; icon?: ReactNode };
  /** Supplements are keyed by the existing bubble's stable ID; grouping stays unchanged. */
  responseExtras?: (bubbles: Bubble[]) => ReadonlyMap<string, ReactNode>;
  /** Transcript items the view leaves out, such as an assistant's background work. */
  hiddenItemIds?: ReadonlySet<string>;
  /** Tool calls the view leaves out, by call id: streamed rows carry it before a saved id. */
  hiddenCallIds?: ReadonlySet<string>;
  /** Other blocks the view leaves out, such as an assistant's background work as it streams. */
  hidesBlock?: (block: AnyBlock) => boolean;
  /** The composer's permission picker in place of the session's own, such as an assistant's. */
  permissionPicker?: ReactNode;
}

export const AssistantPresentationContext = createContext<{
  identity?: ChatPresentation["assistant"];
  extras?: ReadonlyMap<string, ReactNode>;
}>({});
