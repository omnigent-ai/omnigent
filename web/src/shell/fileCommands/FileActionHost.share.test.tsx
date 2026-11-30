import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import type * as ServerOriginModule from "@/lib/serverOrigin";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import type { Session } from "@/lib/types";
import { isCommandListed, usePaletteCommandsStore } from "@/store/paletteCommands";
import { FileActionHost } from "./FileActionHost";
import { requestFileAction, useFileActionStore } from "./fileActionStore";
import { useFileShareStore } from "./fileShareStore";
import { WORKSPACE_FILES_NOT_SHARED_REASON, WORKSPACE_SHARING_BLOCKED_REASON } from "./model";
import { publishFocusedFile, useFocusedFileStore } from "./focusedFile";
import { FileViewerContext } from "../FileViewerContext";
import { resolveFileCommandTarget } from "./target";
import { useFileCommands } from "./useFileCommands";
import { useFilePaletteCommands } from "./useFilePaletteCommands";

const { serverLocal } = vi.hoisted(() => ({ serverLocal: { value: false } }));
vi.mock("@/lib/serverOrigin", async (importOriginal) => ({
  ...(await importOriginal<typeof ServerOriginModule>()),
  isCurrentServerLocal: () => serverLocal.value,
}));
vi.mock("@/lib/desktopHostId", () => ({ useDesktopHostId: () => "this-mac" }));
vi.mock("@/components/PermissionsModal", () => ({
  PermissionsModal: ({
    sessionId,
    filePath,
    enablesWorkspaceSharing,
    open,
  }: {
    sessionId: string;
    filePath?: string;
    enablesWorkspaceSharing?: boolean;
    open: boolean;
  }) =>
    open ? (
      <div
        role="dialog"
        aria-label={`Share ${filePath} in ${sessionId}`}
        data-enables-workspace-sharing={String(enablesWorkspaceSharing)}
      />
    ) : null,
}));
const { toastSpy } = vi.hoisted(() => ({ toastSpy: vi.fn() }));
vi.mock("sonner", () => ({ toast: toastSpy }));

const OWNER = 4;
const READER = 1;

function session(overrides: Partial<Session> = {}): Session {
  return {
    id: "conv_1",
    permissionLevel: OWNER,
    parentSessionId: null,
    workspace: "/repo",
    shareWorkspaceFiles: true,
    ...overrides,
  } as Session;
}

const VIEWER = {
  openFile: vi.fn(),
  registerNavigationGuard: () => () => {},
  openGithubTab: vi.fn(),
  isChangedPath: () => false,
  conversationId: "conv_1",
  workspaceRoot: "/repo",
  workspaceHome: null,
  sessionHostId: "this-mac",
};

const MULTI_USER = { single_user: false, sharing_mode: "on" } as unknown as ServerInfo;

function renderHost({
  snapshot = session() as Session | null,
  info = MULTI_USER as ServerInfo | "loading",
}: { snapshot?: Session | null; info?: ServerInfo | "loading" } = {}) {
  const client = new QueryClient();
  if (snapshot) client.setQueryData(["session", snapshot.id], snapshot);
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <CapabilitiesContext.Provider value={info}>{children}</CapabilitiesContext.Provider>
    </QueryClientProvider>
  );
  render(<FileActionHost />, { wrapper });
}

const fileTarget = (path: string, directory = false) =>
  resolveFileCommandTarget(path, {
    root: "/repo",
    hostId: "this-mac",
    conversationId: "conv_1",
    directory,
  });

/** ⌘K's Share file row while `path` is the focused Files row. */
function focusedShare(path: string, directory = false) {
  const row = document.createElement("button");
  document.body.append(row);
  act(() => publishFocusedFile(row, fileTarget(path, directory)));
  const group = Object.entries(usePaletteCommandsStore.getState().groups).find(([source]) =>
    source.startsWith("file:focused:"),
  )?.[1];
  row.remove();
  return group?.commands.find((command) => command.id === "file.share");
}

beforeEach(() => {
  serverLocal.value = false;
  toastSpy.mockClear();
});

afterEach(() => {
  cleanup();
  useFileActionStore.setState({ pending: [] });
  useFileShareStore.setState({ target: null, open: false });
  useFocusedFileStore.setState({ target: null, element: null });
});

describe("Share file", () => {
  it("opens the Share dialog for the file, by its workspace path, never turning sharing on", () => {
    renderHost();
    act(() => requestFileAction(fileTarget("/repo/docs/guide.md"), "share"));
    const dialog = screen.getByRole("dialog", { name: "Share docs/guide.md in conv_1" });
    expect(dialog.dataset.enablesWorkspaceSharing).toBe("false");
  });

  it("waits until the owner shares the workspace's files, and says how", () => {
    renderHost({ snapshot: session({ shareWorkspaceFiles: false }) });
    expect(focusedShare("docs/guide.md")?.availability).toEqual({
      available: false,
      reason: WORKSPACE_FILES_NOT_SHARED_REASON,
    });
    act(() => requestFileAction(fileTarget("docs/guide.md"), "share"));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(toastSpy).toHaveBeenCalledWith(WORKSPACE_FILES_NOT_SHARED_REASON);
  });

  it("keeps a home-folder workspace's files private on a read-only server", () => {
    renderHost({
      snapshot: session({ workspace: "/home/someone" }),
      info: { ...MULTI_USER, sharing_mode: "restricted_read_only" } as ServerInfo,
    });
    expect(focusedShare("docs/guide.md")?.availability).toEqual({
      available: false,
      reason: WORKSPACE_SHARING_BLOCKED_REASON,
    });
  });

  it("waits for the session's snapshot before it can say who may share", () => {
    renderHost({ snapshot: null });
    expect(focusedShare("docs/guide.md")?.availability).toEqual({
      available: false,
      reason: "Can't tell who owns this session",
    });
  });

  it("offers the focused row's file to its owner in ⌘K, and never a folder", () => {
    renderHost();
    const share = focusedShare("docs/guide.md");
    expect(share?.label).toBe("Share file");
    expect(share?.availability).toEqual({ available: true });
    expect(focusedShare("docs", true)).toMatchObject({ availability: { available: false } });
    expect(isCommandListed(focusedShare("docs", true)!.availability)).toBe(false);
  });

  it("says why on a local server or with sharing turned off", () => {
    serverLocal.value = true;
    renderHost();
    expect(focusedShare("docs/guide.md")?.availability).toEqual({
      available: false,
      reason: "Sharing is unavailable from a local server.",
    });
    cleanup();
    serverLocal.value = false;
    renderHost({ info: { ...MULTI_USER, sharing_mode: "off" } as ServerInfo });
    expect(focusedShare("docs/guide.md")?.availability).toMatchObject({
      available: false,
      reason: "Sharing has been disabled for this Omnigent server.",
    });
  });

  it("is greyed for someone the session was shared with, and absent where nobody can share", () => {
    renderHost({ snapshot: session({ permissionLevel: READER }) });
    expect(focusedShare("docs/guide.md")?.availability).toEqual({
      available: false,
      reason: "Only the session owner can share this session",
    });
    cleanup();
    renderHost({ info: { ...MULTI_USER, single_user: true } as ServerInfo });
    expect(isCommandListed(focusedShare("docs/guide.md")!.availability)).toBe(false);
    cleanup();
    renderHost({ snapshot: session({ parentSessionId: "conv_root" }) });
    expect(isCommandListed(focusedShare("docs/guide.md")!.availability)).toBe(false);
  });

  it("doesn't open the dialog once the session can no longer be shared", () => {
    renderHost({ snapshot: session({ permissionLevel: READER }) });
    act(() => requestFileAction(fileTarget("docs/guide.md"), "share"));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("leaves Share out of ⌘K for a surface that doesn't offer it, such as the viewed file", () => {
    function ViewedFile() {
      useFilePaletteCommands("viewer", useFileCommands("docs/guide.md"), true);
      return null;
    }
    const client = new QueryClient();
    client.setQueryData(["session", "conv_1"], session());
    render(
      <QueryClientProvider client={client}>
        <CapabilitiesContext.Provider value={MULTI_USER}>
          <FileViewerContext.Provider value={VIEWER}>
            <ViewedFile />
          </FileViewerContext.Provider>
        </CapabilitiesContext.Provider>
      </QueryClientProvider>,
    );
    const viewed = Object.entries(usePaletteCommandsStore.getState().groups).find(([source]) =>
      source.startsWith("file:viewer:"),
    )?.[1];
    const share = viewed?.commands.find((command) => command.id === "file.share");
    expect(viewed?.commands.length).toBeGreaterThan(0);
    expect(share === undefined || !isCommandListed(share.availability)).toBe(true);
  });
});
