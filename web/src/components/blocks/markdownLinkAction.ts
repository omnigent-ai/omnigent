import { createContext, type ReactNode } from "react";

/** What to show after an external link in markdown, such as a ticket's "Add to Attachments". */
export type MarkdownLinkAction = (href: string, text: ReactNode) => ReactNode;

/** Null, the default, shows links alone. */
export const MarkdownLinkActionContext = createContext<MarkdownLinkAction | null>(null);
