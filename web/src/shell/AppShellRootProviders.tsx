import type { ComponentProps, ReactNode } from "react";

import { CommandContextProvider } from "./commandContext";
import { LEVEL_READ } from "@/lib/permissionsApi";
import { GoogleDocsSessionProvider } from "./GoogleDocsSessionContext";
import { FileViewerContext } from "./FileViewerContext";
import { type OpenSessionPage, OpenSessionPageProvider } from "./OpenSessionPageContext";

type CommandContextInputs = Omit<ComponentProps<typeof CommandContextProvider>, "children">;

/**
 * The shell's root providers: the ⌘K command context around the file viewer context and the
 * way to open a session's own page.
 */
export function AppShellRootProviders({
  command,
  fileViewer,
  openSessionPage,
  revealGoogleDocs,
  children,
}: {
  command: CommandContextInputs;
  fileViewer: ComponentProps<typeof FileViewerContext.Provider>["value"];
  openSessionPage: OpenSessionPage;
  /** Shows the Docs pane; absent where the layout has none, which turns Docs off. */
  revealGoogleDocs?: (isCurrent: () => boolean) => void;
  children: ReactNode;
}) {
  return (
    <CommandContextProvider
      session={command.session}
      view={command.view}
      workspaceTab={command.workspaceTab}
      filePath={command.filePath}
    >
      <FileViewerContext.Provider value={fileViewer}>
        <OpenSessionPageProvider value={openSessionPage}>
          <GoogleDocsSessionProvider
            sessionId={revealGoogleDocs ? command.session?.id : undefined}
            onReveal={revealGoogleDocs}
            permissionLevel={
              command.session?.permissionResolved ? command.session.permissionLevel : LEVEL_READ
            }
          >
            {children}
          </GoogleDocsSessionProvider>
        </OpenSessionPageProvider>
      </FileViewerContext.Provider>
    </CommandContextProvider>
  );
}
