import { createContext } from "react";

/** Session ids admitted to the shared watch budget before sending to the socket. */
export const WatchedSessionIdsContext = createContext<ReadonlySet<string>>(new Set());
