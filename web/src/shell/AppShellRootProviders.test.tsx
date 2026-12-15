import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ContextType } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AppShellRootProviders } from "./AppShellRootProviders";
import { commandSessionFromSnapshot, useCommandContext } from "./commandContext";
import { type FileViewerContext, useFileViewer } from "./FileViewerContext";
import { useOpenSessionPage } from "./OpenSessionPageContext";

afterEach(cleanup);

function Reader() {
  const context = useCommandContext();
  const openFile = useFileViewer();
  const openSessionPage = useOpenSessionPage();
  return (
    <>
      <p>
        {[context.session?.id, context.view, context.workspaceTab, context.selection.filePath].join(
          " ",
        )}
        {openFile ? " can open files" : ""}
      </p>
      <button type="button" onClick={() => openSessionPage("conv_child")}>
        Open the sub-agent
      </button>
    </>
  );
}

describe("AppShellRootProviders", () => {
  it("gives ⌘K commands the shell's session, view, tab and file, the file viewer, and a way to open a session", () => {
    const fileViewer = { openFile: vi.fn() } as unknown as NonNullable<
      ContextType<typeof FileViewerContext>
    >;
    const openSessionPage = vi.fn();
    render(
      <AppShellRootProviders
        command={{
          session: commandSessionFromSnapshot("s1", null),
          view: "session",
          workspaceTab: "files",
          filePath: "src/app.ts",
        }}
        fileViewer={fileViewer}
        openSessionPage={openSessionPage}
      >
        <Reader />
      </AppShellRootProviders>,
    );
    expect(screen.getByText("s1 session files src/app.ts can open files")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Open the sub-agent" }));
    expect(openSessionPage).toHaveBeenCalledWith("conv_child");
  });
});
