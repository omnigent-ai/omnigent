import type { ComponentProps, ReactNode } from "react";

import { CommandContextProvider } from "./commandContext";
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
  children,
}: {
  command: CommandContextInputs;
  fileViewer: ComponentProps<typeof FileViewerContext.Provider>["value"];
  openSessionPage: OpenSessionPage;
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
        <OpenSessionPageProvider value={openSessionPage}>{children}</OpenSessionPageProvider>
      </FileViewerContext.Provider>
    </CommandContextProvider>
  );
}
