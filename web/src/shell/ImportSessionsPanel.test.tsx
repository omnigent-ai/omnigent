import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";

import { buildImportConnectHostCommand, ImportSessionsPanel } from "./ImportSessionsPanel";
import { setOmnigentHostConfig } from "@/lib/host";
import { useHosts } from "@/hooks/useHosts";
import {
  ApiError,
  importLocalSessions,
  type ImportErrorInfo,
  type ImportFailureRef,
  type LocalImportResult,
} from "@/lib/sessionsApi";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import { useSessionImportStore } from "@/store/sessionImport";

vi.mock("@/hooks/useHosts", () => ({ useHosts: vi.fn() }));
// Only the network call is faked; ApiError / importErrorFromException stay real
// so the panel's mapping of thrown errors is exercised.
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  importLocalSessions: vi.fn(),
}));
vi.mock("@/store/chatStore", () => ({ reloadConversation: vi.fn() }));
vi.mock("./HostLabel", () => ({
  HostLabel: ({ host }: { host: { name: string } }) => host.name,
}));
// Radix Select uses a portal + pointer events jsdom can't drive; a native
// <select> keeps the option list assertable.
vi.mock("@/components/ui/select", async () => {
  const { Children, isValidElement } = await import("react");
  const SelectTrigger = ({ children }: { children: ReactNode }) => children;
  return {
    Select: ({
      value,
      onValueChange,
      children,
      disabled,
    }: {
      disabled?: boolean;
      value: string;
      onValueChange: (v: string) => void;
      children: ReactNode;
    }) => {
      // The native select takes its name from the trigger's Settings props, which the mock drops otherwise.
      const trigger = Children.toArray(children).find(
        (child) => isValidElement(child) && child.type === SelectTrigger,
      );
      const triggerProps = (isValidElement(trigger) ? trigger.props : {}) as Record<
        string,
        unknown
      >;
      return (
        <select
          aria-label={triggerProps["aria-label"] as string | undefined}
          aria-labelledby={triggerProps["aria-labelledby"] as string | undefined}
          disabled={disabled}
          value={value}
          onChange={(e) => onValueChange(e.target.value)}
        >
          {children}
        </select>
      );
    },
    SelectTrigger,
    SelectValue: () => null,
    SelectContent: ({ children }: { children: ReactNode }) => children,
    SelectItem: ({ value, children }: { value: string; children: ReactNode }) => (
      <option value={value}>{children}</option>
    ),
  };
});

const useHostsMock = vi.mocked(useHosts);
const importLocalSessionsMock = vi.mocked(importLocalSessions);

function renderPanel() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const invalidateSpy = vi.spyOn(client, "invalidateQueries");
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ImportSessionsPanel />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...view, invalidateSpy };
}

function withOnlineHost() {
  useHostsMock.mockReturnValue({
    data: [{ host_id: "host_1", name: "mac-laptop", owner: "alice", status: "online" }],
  } as unknown as ReturnType<typeof useHosts>);
}

function result(overrides: Partial<LocalImportResult> = {}): LocalImportResult {
  return {
    imported: 0,
    alreadyImported: 0,
    failed: 0,
    sessions: [],
    failures: [],
    skipped: 0,
    skippedSessions: [],
    total: null,
    complete: true,
    error: null,
    ...overrides,
  };
}

function emptySession(id: string, source = "codex"): ImportFailureRef {
  return failure({
    externalSessionId: id,
    source,
    reason: `Codex session '${id}' has no importable history`,
    code: "session_empty",
    retryable: false,
  });
}

function failure(overrides: Partial<ImportFailureRef> = {}): ImportFailureRef {
  return {
    externalSessionId: "ext-1",
    source: "claude",
    reason: "Could not import.",
    code: null,
    retryable: true,
    errorId: null,
    ...overrides,
  };
}

function importError(overrides: Partial<ImportErrorInfo> = {}): ImportErrorInfo {
  return {
    code: null,
    message: "Import stopped.",
    retryable: true,
    errorId: null,
    fixCommands: [],
    hostName: null,
    ...overrides,
  };
}

function hostsInvalidated(spy: ReturnType<typeof renderPanel>["invalidateSpy"]): boolean {
  return spy.mock.calls.some(
    (call) => JSON.stringify(call[0]?.queryKey) === JSON.stringify(["hosts"]),
  );
}

async function runImport(res: LocalImportResult) {
  withOnlineHost();
  importLocalSessionsMock.mockResolvedValue(res);
  const view = renderPanel();
  fireEvent.click(screen.getByTestId("import-submit"));
  await waitFor(() => expect(screen.getByTestId("import-submit")).not.toBeDisabled());
  await waitFor(() => expect(screen.queryByTestId("import-progress")).toBeNull());
  return view;
}

beforeEach(() => {
  useHostsMock.mockReset();
  importLocalSessionsMock.mockReset();
  // The import run lives in a module-scope store; reset it so one test's
  // outcome never leaks into the next.
  useSessionImportStore.setState({
    importing: false,
    importedCount: 0,
    streamed: [],
    progress: null,
    request: null,
    result: null,
    error: null,
  });
});

afterEach(() => {
  cleanup();
  setOmnigentHostConfig({});
});

describe("buildImportConnectHostCommand", () => {
  it("falls back to omnigent host when no wrapper is configured", () => {
    expect(buildImportConnectHostCommand({ serverUrl: "https://ws.example/omnigent" })).toBe(
      "omnigent host --server 'https://ws.example/omnigent'",
    );
    expect(
      buildImportConnectHostCommand({ serverUrl: "https://ws.example", connectHostCommand: "  " }),
    ).toBe("omnigent host --server 'https://ws.example'");
  });

  it("appends a quoted --server to the configured wrapper", () => {
    expect(
      buildImportConnectHostCommand({
        serverUrl: "https://ws.example/api?profile=dev",
        connectHostCommand: "mycli omni",
      }),
    ).toBe("mycli omni --server 'https://ws.example/api?profile=dev'");
  });
});

describe("ImportSessionsPanel", () => {
  it("prompts to start a host when none are online", () => {
    useHostsMock.mockReturnValue({ data: [] } as unknown as ReturnType<typeof useHosts>);
    renderPanel();
    expect(screen.getByTestId("import-no-hosts")).toBeInTheDocument();
    expect(screen.queryByTestId("import-submit")).toBeNull();
  });

  it("renders each row as its Settings catalog entry, in the recent-sessions mode", () => {
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_1", name: "mac-laptop", owner: "alice", status: "online" }],
    } as unknown as ReturnType<typeof useHosts>);
    renderPanel();
    for (const id of [
      "import-machine",
      "import-mode",
      "import-harness",
      "import-recent-count",
      "import-run",
    ]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(document.querySelector('[data-settings-item="import-session-id"]')).toBeNull();
  });

  it("names the mode row as its catalog label, the same text the select shows", () => {
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_1", name: "mac-laptop", owner: "alice", status: "online" }],
    } as unknown as ReturnType<typeof useHosts>);
    renderPanel();
    expect(screen.getByText("What to import")).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "What to import" })).toBeInTheDocument();
  });

  it("shows the generic connect command when no hosts are online", () => {
    useHostsMock.mockReturnValue({ data: [] } as unknown as ReturnType<typeof useHosts>);
    renderPanel();
    expect(screen.getByTestId("import-connect-host-command")).toHaveTextContent(
      `omnigent host --server '${window.location.origin}'`,
    );
  });

  it("shows the host-configured connect command with --server when no hosts are online", () => {
    setOmnigentHostConfig({ connectHostCommand: "mycli omni" });
    useHostsMock.mockReturnValue({ data: [] } as unknown as ReturnType<typeof useHosts>);
    renderPanel();
    expect(screen.getByTestId("import-connect-host-command")).toHaveTextContent(
      `mycli omni --server '${window.location.origin}'`,
    );
  });

  it("imports and lists each new session by title (null title falls back)", async () => {
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_1", name: "mac-laptop", owner: "alice", status: "online" }],
    } as unknown as ReturnType<typeof useHosts>);
    // Deliver each session through the streaming callback, then resolve with
    // the final tally — mirrors the NDJSON stream the panel consumes live.
    importLocalSessionsMock.mockImplementation(async (_host, _source, _limit, onSession) => {
      onSession?.({ id: "c1", title: "First session" });
      onSession?.({ id: "c2", title: null });
      return result({
        imported: 2,
        alreadyImported: 1,
        sessions: [
          { id: "c1", title: "First session" },
          { id: "c2", title: null },
        ],
      });
    });

    renderPanel();
    fireEvent.click(screen.getByTestId("import-submit"));

    await waitFor(() => expect(screen.getByTestId("import-result")).toBeInTheDocument());
    // Defaults to the online host + "all" harnesses + 25 recent, plus the
    // per-session streaming and progress callbacks.
    expect(importLocalSessionsMock).toHaveBeenCalledWith(
      "host_1",
      "all",
      25,
      expect.any(Function),
      undefined,
      { onProgress: expect.any(Function) },
    );
    expect(screen.getByTestId("import-result").textContent).toBe("Imported 2");
    expect(screen.getByTestId("import-already-imported").textContent).toBe(
      "1 session was already imported before",
    );
    // The streamed list holds only this run's sessions, under its own heading.
    expect(screen.getByTestId("import-new-sessions-heading")).toHaveTextContent(
      "Newly imported sessions",
    );
    // Nothing failed and nothing is retryable: no retry button, no banner.
    expect(screen.queryByTestId("import-retry")).toBeNull();
    expect(screen.queryByTestId("import-error")).toBeNull();
    const link1 = screen.getByTestId("import-result-link-c1");
    expect(link1).toHaveTextContent("First session");
    expect(link1).toHaveAttribute("href", "/c/c1");
    // A null title renders the placeholder rather than crashing.
    expect(screen.getByTestId("import-result-link-c2")).toHaveTextContent("Untitled session");
  });

  it("shows a reason for each failed session and retries without re-importing successes", async () => {
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_1", name: "mac-laptop", owner: "alice", status: "online" }],
    } as unknown as ReturnType<typeof useHosts>);
    importLocalSessionsMock.mockImplementation(async (_host, _source, _limit, onSession) => {
      onSession?.({ id: "c1", title: "Imported one" });
      // Failures from a server that predates codes: retryable by default.
      return result({
        imported: 1,
        failed: 2,
        sessions: [{ id: "c1", title: "Imported one" }],
        failures: [
          failure({
            externalSessionId: "bad-1",
            source: "codex",
            reason: "No visible messages to import.",
          }),
          failure({
            externalSessionId: null,
            source: null,
            reason: "This session could not be read.",
          }),
        ],
      });
    });

    renderPanel();
    fireEvent.click(screen.getByTestId("import-submit"));

    await waitFor(() => expect(screen.getByTestId("import-failures")).toBeInTheDocument());
    expect(screen.getByTestId("import-result")).toHaveTextContent("Imported 1 · 2 failed");
    const failures = screen.getAllByTestId("import-failure-item");
    expect(failures).toHaveLength(2);
    expect(failures[0]).toHaveTextContent("No visible messages to import.");
    expect(failures[0]).toHaveTextContent("Codex · bad-1");
    // No code / error id from an old server → no empty details disclosure.
    expect(screen.queryByTestId("import-failure-details")).toBeNull();
    expect(screen.getByTestId("import-retry")).toHaveTextContent("Retry failed (2)");

    // Retrying just re-runs the import; server-side dedup skips the successes.
    importLocalSessionsMock.mockClear();
    fireEvent.click(screen.getByTestId("import-retry"));
    await waitFor(() => expect(importLocalSessionsMock).toHaveBeenCalledTimes(1));
  });

  it("imports one session by harness and ID without listing sessions", async () => {
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_1", name: "mac-laptop", owner: "alice", status: "online" }],
    } as unknown as ReturnType<typeof useHosts>);
    importLocalSessionsMock.mockImplementation(async (_host, _source, _limit, onSession) => {
      onSession?.({ id: "c1", title: "Exact session" });
      return result({ imported: 1, sessions: [{ id: "c1", title: "Exact session" }] });
    });

    renderPanel();
    fireEvent.change(screen.getAllByRole("combobox")[1], {
      target: { value: "session" },
    });

    expect(screen.queryByTestId("import-limit-select")).toBeNull();
    expect(screen.getByRole("switch", { name: "Replace existing snapshot" })).not.toBeChecked();
    const idInput = screen.getByTestId("import-session-id");
    expect(screen.getByTestId("import-submit")).toBeDisabled();
    fireEvent.change(idInput, { target: { value: "  session-exact  " } });
    fireEvent.click(screen.getByTestId("import-submit"));

    await waitFor(() =>
      expect(importLocalSessionsMock).toHaveBeenCalledWith(
        "host_1",
        "claude",
        25,
        expect.any(Function),
        "session-exact",
        { onProgress: expect.any(Function) },
      ),
    );
  });

  it("offers replacing an earlier import only for a session by ID", () => {
    withOnlineHost();

    renderPanel();
    expect(screen.queryByTestId("import-replace-toggle")).toBeNull();
    fireEvent.change(screen.getAllByRole("combobox")[1], { target: { value: "session" } });

    expect(
      screen.getByRole("switch", { name: "Replace existing snapshot" }),
    ).toHaveAccessibleDescription(/replace that copy with the latest transcript/);
  });

  it("turns replacing off after a forced import succeeds, including after a remount", async () => {
    withOnlineHost();
    importLocalSessionsMock.mockResolvedValue(result({ imported: 1 }));
    const replaceToggle = () => screen.getByRole("switch", { name: "Replace existing snapshot" });

    const first = renderPanel();
    fireEvent.change(screen.getAllByRole("combobox")[1], { target: { value: "session" } });
    fireEvent.change(screen.getByTestId("import-session-id"), {
      target: { value: "session-exact" },
    });
    fireEvent.click(replaceToggle());
    expect(replaceToggle()).toBeChecked();
    fireEvent.click(screen.getByTestId("import-submit"));

    await waitFor(() =>
      expect(screen.getByTestId("import-result")).toHaveTextContent("Imported 1"),
    );
    expect(importLocalSessionsMock).toHaveBeenLastCalledWith(
      "host_1",
      "claude",
      25,
      expect.any(Function),
      "session-exact",
      { onProgress: expect.any(Function), force: true },
    );
    expect(replaceToggle()).not.toBeChecked();
    first.unmount();
    renderPanel();
    expect(replaceToggle()).not.toBeChecked();
  });

  it.each([
    // A server that ignores `force` reports the session as already imported.
    { name: "replaced nothing", res: result({ alreadyImported: 1 }) },
    {
      name: "stopped early",
      res: result({ complete: false, error: importError({ code: "stream_interrupted" }) }),
    },
  ])("keeps replacing on when a forced import $name", async ({ res }) => {
    withOnlineHost();
    importLocalSessionsMock.mockResolvedValue(res);
    const replaceToggle = () => screen.getByRole("switch", { name: "Replace existing snapshot" });

    renderPanel();
    fireEvent.change(screen.getAllByRole("combobox")[1], { target: { value: "session" } });
    fireEvent.change(screen.getByTestId("import-session-id"), {
      target: { value: "session-exact" },
    });
    fireEvent.click(replaceToggle());
    fireEvent.click(screen.getByTestId("import-submit"));

    await waitFor(() => expect(useSessionImportStore.getState().result).not.toBeNull());
    expect(replaceToggle()).toBeChecked();
  });

  it("keeps imported progress visible when the import stops early", async () => {
    withOnlineHost();
    const message =
      "The connection to Omnigent dropped after 2 sessions. Import again to continue — sessions already imported are skipped.";
    importLocalSessionsMock.mockImplementation(async (_host, _source, _limit, onSession) => {
      onSession?.({ id: "c1", title: "First session" });
      onSession?.({ id: "c2", title: "Second session" });
      return result({
        imported: 2,
        sessions: [
          { id: "c1", title: "First session" },
          { id: "c2", title: "Second session" },
        ],
        complete: false,
        error: importError({ code: "stream_interrupted", message }),
      });
    });

    renderPanel();
    fireEvent.click(screen.getByTestId("import-submit"));

    await waitFor(() => expect(screen.getByTestId("import-error")).toBeInTheDocument());
    expect(screen.getByTestId("import-error-message")).toHaveTextContent(
      "dropped after 2 sessions",
    );
    expect(screen.getByTestId("import-retry")).toHaveTextContent("Import again");
  });

  it("keeps an in-flight import running and shows its progress after a remount", async () => {
    withOnlineHost();
    let finish!: (res: LocalImportResult) => void;
    importLocalSessionsMock.mockImplementation((_host, _source, _limit, onSession) => {
      onSession?.({ id: "c1", title: "First session" });
      return new Promise<LocalImportResult>((resolve) => {
        finish = resolve;
      });
    });

    const first = renderPanel();
    fireEvent.click(screen.getByTestId("import-submit"));
    await waitFor(() =>
      expect(screen.getByTestId("import-progress")).toHaveTextContent("Importing… 1 so far"),
    );

    // Leaving Settings unmounts the panel; the host keeps streaming, and
    // coming back shows the same run rather than a blank form.
    first.unmount();
    renderPanel();
    expect(screen.getByTestId("import-progress")).toHaveTextContent("Importing… 1 so far");
    for (const control of screen.getAllByRole("combobox")) expect(control).toBeDisabled();
    // A second Import while one is running does not start another stream.
    fireEvent.click(screen.getByTestId("import-submit"));
    expect(importLocalSessionsMock).toHaveBeenCalledTimes(1);

    finish(result({ imported: 1, sessions: [{ id: "c1", title: "First session" }] }));
    await waitFor(() =>
      expect(screen.getByTestId("import-result")).toHaveTextContent("Imported 1"),
    );
  });
});

describe("ImportSessionsPanel import outcomes", () => {
  it.each([
    {
      imported: 12,
      alreadyImported: 3,
      failed: 2,
      text: "Imported 12 · 2 failed",
      already: "3 sessions were already imported before",
    },
    { imported: 4, alreadyImported: 0, failed: 0, text: "Imported 4", already: null },
    { imported: 0, alreadyImported: 0, failed: 2, text: "2 failed", already: null },
    {
      imported: 0,
      alreadyImported: 45,
      failed: 0,
      text: "Nothing new to import",
      already: "45 sessions were already imported before",
    },
    {
      imported: 0,
      alreadyImported: 1,
      failed: 0,
      text: "Nothing new to import",
      already: "1 session was already imported before",
    },
    {
      imported: 0,
      alreadyImported: 0,
      failed: 0,
      text: "No sessions to import.",
      already: null,
    },
  ])("summarizes $imported/$alreadyImported/$failed", async ({ text, already, ...counts }) => {
    await runImport(result(counts));
    expect(screen.getByTestId("import-result").textContent).toBe(text);
    if (already === null) {
      expect(screen.queryByTestId("import-already-imported")).toBeNull();
    } else {
      expect(screen.getByTestId("import-already-imported").textContent).toBe(already);
    }
    // No session streamed in, so no "Newly imported sessions" heading.
    expect(screen.queryByTestId("import-new-sessions-heading")).toBeNull();
  });

  it("shows live progress from progress events", async () => {
    withOnlineHost();
    let onProgress: ((p: { done: number; total: number | null }) => void) | undefined;
    let finish: (r: LocalImportResult) => void = () => {};
    importLocalSessionsMock.mockImplementation((_h, _s, _l, _onSession, _id, options) => {
      onProgress = options?.onProgress;
      return new Promise<LocalImportResult>((resolve) => {
        finish = resolve;
      });
    });
    renderPanel();
    fireEvent.click(screen.getByTestId("import-submit"));

    await waitFor(() =>
      expect(screen.getByTestId("import-progress")).toHaveTextContent("Importing…"),
    );
    act(() => onProgress?.({ done: 7, total: 20 }));
    expect(screen.getByTestId("import-progress")).toHaveTextContent("Importing 7 of 20…");
    // A host that doesn't know the total yet: a running count instead.
    act(() => onProgress?.({ done: 3, total: null }));
    expect(screen.getByTestId("import-progress")).toHaveTextContent("Importing… 3 so far");

    await act(async () => finish(result({ imported: 3, total: 20 })));
    await waitFor(() => expect(screen.queryByTestId("import-progress")).toBeNull());
    expect(screen.getByTestId("import-result")).toHaveTextContent("Imported 3");
  });

  it("keeps the partial tally, sessions and failures when the import stops with an error", async () => {
    withOnlineHost();
    importLocalSessionsMock.mockImplementation(async (_h, _s, _l, onSession) => {
      onSession?.({ id: "c1", title: "One" });
      onSession?.({ id: "c2", title: "Two" });
      return result({
        imported: 2,
        failed: 1,
        sessions: [
          { id: "c1", title: "One" },
          { id: "c2", title: "Two" },
        ],
        failures: [
          failure({
            reason: "Saving this session timed out (812 messages).",
            code: "session_save_timeout",
            retryable: true,
          }),
        ],
        complete: false,
        error: importError({
          code: "host_disconnected",
          message:
            "mac-laptop disconnected after 3 of 10 sessions. Reconnect it (run `omnigent host`) and import again — sessions already imported are skipped.",
          errorId: "err_disc",
          hostName: "mac-laptop",
        }),
      });
    });
    renderPanel();
    fireEvent.click(screen.getByTestId("import-submit"));

    await waitFor(() => expect(screen.getByTestId("import-error")).toBeInTheDocument());
    expect(screen.getByTestId("import-result").textContent).toBe(
      "Imported 2 · 1 failed · stopped early",
    );
    expect(screen.queryByTestId("import-already-imported")).toBeNull();
    expect(screen.getByTestId("import-new-sessions-heading")).toHaveTextContent(
      "Newly imported sessions",
    );
    expect(screen.getByTestId("import-result-link-c1")).toHaveTextContent("One");
    expect(screen.getByTestId("import-result-link-c2")).toHaveTextContent("Two");
    expect(screen.getAllByTestId("import-failure-item")).toHaveLength(1);
    expect(screen.getByTestId("import-error-message")).toHaveTextContent(
      "mac-laptop disconnected after 3 of 10 sessions.",
    );
    // Backticked commands render as copyable inline code.
    expect(screen.getByTestId("import-error-message").querySelector("code")).toHaveTextContent(
      "omnigent host",
    );
    expect(screen.getByTestId("import-retry")).toHaveTextContent("Retry failed (1)");
  });

  it.each([
    {
      code: "host_disconnected",
      message: "mac-laptop disconnected after 3 of 10 sessions.",
      retryable: true,
      refreshesHosts: true,
    },
    {
      code: "host_unresponsive",
      message: "mac-laptop stopped responding after 3 of 10 sessions (nothing for 30 s).",
      retryable: true,
      refreshesHosts: true,
    },
    {
      code: "time_limit_reached",
      message: "Imported 40 of 100 before the time limit — run it again to continue.",
      retryable: true,
      refreshesHosts: false,
    },
    {
      code: "stream_interrupted",
      message: "The connection to Omnigent dropped after 3 sessions. Import again to continue.",
      retryable: true,
      refreshesHosts: false,
    },
    {
      code: "internal",
      message: "Import stopped because of an internal error. Try again.",
      retryable: true,
      refreshesHosts: false,
    },
    {
      code: "host_python_missing_sqlite",
      message: "Your machine's Python was built without SQLite.",
      retryable: false,
      refreshesHosts: false,
    },
    // A server that predates codes: message verbatim, offered for retry.
    { code: null, message: "host stalled mid-import", retryable: true, refreshesHosts: false },
  ])("renders a $code stream error", async ({ code, message, retryable, refreshesHosts }) => {
    const { invalidateSpy } = await runImport(
      result({ complete: false, error: importError({ code, message, retryable }) }),
    );

    const banner = screen.getByTestId("import-error");
    expect(banner).toHaveAttribute("data-import-code", code ?? "");
    expect(screen.getByTestId("import-error-message")).toHaveTextContent(message);
    // Nothing processed: the banner alone, no "Imported 0" line.
    expect(screen.queryByTestId("import-result")).toBeNull();
    if (retryable) {
      expect(screen.getByTestId("import-retry")).toHaveTextContent("Import again");
    } else {
      expect(screen.queryByTestId("import-retry")).toBeNull();
    }
    expect(hostsInvalidated(invalidateSpy)).toBe(refreshesHosts);
  });

  it.each([
    {
      name: "host_offline 409",
      error: new ApiError(
        "mac-laptop is offline (last seen 5 minutes ago). Start `omnigent host` on that machine, then try again.",
        409,
        "conflict",
        null,
        null,
        null,
        { importCode: "host_offline", retryable: true, errorFields: { host_name: "mac-laptop" } },
      ),
      code: "host_offline",
      retryable: true,
      refreshesHosts: true,
    },
    {
      name: "host_unreachable 409",
      error: new ApiError(
        "mac-laptop isn't responding (nothing heard for 2 minutes).",
        409,
        "conflict",
        null,
        null,
        null,
        { importCode: "host_unreachable", retryable: true },
      ),
      code: "host_unreachable",
      retryable: true,
      refreshesHosts: true,
    },
    {
      name: "422 validation",
      error: new ApiError("limit: Input should be less than or equal to 100", 422, null),
      code: "invalid_request",
      retryable: false,
      refreshesHosts: false,
    },
    {
      name: "old-server 409 without import_code",
      error: new ApiError("Host is offline.", 409, "conflict"),
      code: null,
      retryable: true,
      refreshesHosts: true,
    },
    {
      name: "old-server 400",
      error: new ApiError("Bad request.", 400, "invalid_input"),
      code: null,
      retryable: false,
      refreshesHosts: false,
    },
  ])("renders a pre-stream $name", async ({ error, code, retryable, refreshesHosts }) => {
    withOnlineHost();
    importLocalSessionsMock.mockRejectedValue(error);
    const { invalidateSpy } = renderPanel();
    fireEvent.click(screen.getByTestId("import-submit"));

    await waitFor(() => expect(screen.getByTestId("import-error")).toBeInTheDocument());
    expect(screen.getByTestId("import-error")).toHaveAttribute("data-import-code", code ?? "");
    expect(screen.getByTestId("import-error-message")).toHaveTextContent(
      error.message.replace(/`/g, ""),
    );
    expect(screen.queryByTestId("import-retry") !== null).toBe(retryable);
    await waitFor(() => expect(hostsInvalidated(invalidateSpy)).toBe(refreshesHosts));
  });

  it.each([
    { code: "session_too_large", retryable: false },
    { code: "session_unreadable", retryable: false },
    { code: "session_save_timeout", retryable: true },
    { code: "encryption_unavailable", retryable: true },
    { code: "internal", retryable: true },
  ])("renders a $code failed session", async ({ code, retryable }) => {
    await runImport(
      result({
        imported: 1,
        failed: 1,
        failures: [
          failure({
            externalSessionId: "sess-9",
            source: "codex",
            reason: `Reason for ${code}.`,
            code,
            retryable,
            errorId: "err_row",
          }),
        ],
      }),
    );

    const row = screen.getByTestId("import-failure-item");
    expect(row).toHaveTextContent(`Reason for ${code}.`);
    expect(row).toHaveTextContent("Codex · sess-9");
    const details = screen.getByTestId("import-failure-details");
    expect(details).toHaveTextContent(code);
    expect(details).toHaveTextContent("err_row");
    if (retryable) {
      expect(screen.getByTestId("import-retry")).toHaveTextContent("Retry failed (1)");
    } else {
      expect(screen.queryByTestId("import-retry")).toBeNull();
    }
  });

  it("shows an import_incomplete session's --force command as code, with no retry", async () => {
    await runImport(
      result({
        failed: 1,
        failures: [
          failure({
            externalSessionId: "sess-7",
            source: "claude",
            reason:
              "This claude session's earlier import did not finish. Run `omnigent import --harness claude --session sess-7 --force` to replace it.",
            code: "import_incomplete",
            retryable: false,
          }),
        ],
      }),
    );

    const row = screen.getByTestId("import-failure-item");
    expect(row.querySelector("code")).toHaveTextContent(
      "omnigent import --harness claude --session sess-7 --force",
    );
    expect(row).not.toHaveTextContent("`");
    expect(screen.queryByTestId("import-retry")).toBeNull();
  });

  it("counts only retryable failures in the retry button", async () => {
    await runImport(
      result({
        failed: 3,
        failures: [
          failure({ externalSessionId: "a", code: "session_too_large", retryable: false }),
          failure({ externalSessionId: "b", code: "session_save_timeout", retryable: true }),
          failure({ externalSessionId: "c", code: "encryption_unavailable", retryable: true }),
        ],
      }),
    );
    expect(screen.getByTestId("import-retry")).toHaveTextContent("Retry failed (2)");
  });

  it("offers a plain re-run when only the whole-import error is retryable", async () => {
    await runImport(
      result({
        imported: 5,
        failed: 1,
        failures: [failure({ code: "session_too_large", retryable: false })],
        complete: false,
        error: importError({
          code: "time_limit_reached",
          message: "Imported 6 of 30 before the time limit.",
        }),
      }),
    );
    expect(screen.getByTestId("import-retry")).toHaveTextContent("Import again");
  });

  it("shows no retry when nothing is retryable", async () => {
    await runImport(
      result({
        failed: 1,
        failures: [failure({ code: "session_too_large", retryable: false })],
        complete: false,
        error: importError({ code: "host_python_missing_sqlite", retryable: false }),
      }),
    );
    expect(screen.queryByTestId("import-retry")).toBeNull();
  });

  it("renders fix_commands as copyable code blocks and the error id under Details", async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    await runImport(
      result({
        complete: false,
        error: importError({
          code: "host_python_missing_sqlite",
          retryable: false,
          message:
            "Your machine's Python was built without SQLite (`_sqlite3` is missing), so `omnigent host` can't read local sessions.",
          errorId: "err_sqlite",
          fixCommands: [
            { label: "macOS", command: "brew install sqlite && pyenv install --force 3.12" },
            {
              label: "Linux",
              command: "sudo apt-get install libsqlite3-dev && pyenv install --force 3.12",
            },
            { label: null, command: "omnigent host" },
          ],
        }),
      }),
    );

    expect(screen.getByTestId("import-fix-0-command")).toHaveTextContent(
      "brew install sqlite && pyenv install --force 3.12",
    );
    // The label sits outside the code block, so Copy yields a runnable command.
    expect(screen.getByTestId("import-fix-0-label")).toHaveTextContent("macOS");
    expect(screen.getByTestId("import-fix-0-command")).not.toHaveTextContent("macOS");
    expect(screen.getByTestId("import-fix-1-label")).toHaveTextContent("Linux");
    expect(screen.queryByTestId("import-fix-2-label")).toBeNull();
    expect(screen.getByTestId("import-fix-1-command")).toHaveTextContent(
      "sudo apt-get install libsqlite3-dev && pyenv install --force 3.12",
    );
    fireEvent.click(screen.getByTestId("import-fix-1-copy"));
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith(
        "sudo apt-get install libsqlite3-dev && pyenv install --force 3.12",
      ),
    );
    const details = screen.getByTestId("import-error-details");
    expect(details.tagName).toBe("DETAILS");
    expect(details).not.toHaveAttribute("open");
    expect(details).toHaveTextContent("host_python_missing_sqlite");
    expect(details).toHaveTextContent("err_sqlite");
  });

  it("keeps the tally and banner when the machine goes offline mid-import", async () => {
    let hostsData = [{ host_id: "host_1", name: "mac-laptop", owner: "alice", status: "online" }];
    useHostsMock.mockImplementation(
      () => ({ data: hostsData }) as unknown as ReturnType<typeof useHosts>,
    );
    importLocalSessionsMock.mockImplementation(async (_h, _s, _l, onSession) => {
      onSession?.({ id: "c1", title: "One" });
      // The hosts query refetches as the host drops (poll / host_offline refresh).
      hostsData = [{ ...hostsData[0], status: "offline" }];
      return result({
        imported: 1,
        sessions: [{ id: "c1", title: "One" }],
        complete: false,
        error: importError({
          code: "host_disconnected",
          message: "mac-laptop disconnected after 1 of 5 sessions.",
          hostName: "mac-laptop",
        }),
      });
    });
    const { rerender } = renderPanel();
    fireEvent.click(screen.getByTestId("import-submit"));
    await waitFor(() => expect(screen.getByTestId("import-error")).toBeInTheDocument());
    rerender(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <ImportSessionsPanel />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(screen.getByTestId("import-no-hosts")).toBeInTheDocument();
    expect(screen.getByTestId("import-error-message")).toHaveTextContent(
      "mac-laptop disconnected after 1 of 5 sessions.",
    );
    expect(screen.getByTestId("import-result")).toHaveTextContent("Imported 1");
    expect(screen.getByTestId("import-result-link-c1")).toHaveTextContent("One");
    // Nothing to re-run on until a machine is back; the notice says how.
    expect(screen.queryByTestId("import-retry")).toBeNull();
    expect(screen.queryByTestId("import-submit")).toBeNull();
  });

  it("shows only the offline notice when nothing was imported yet", () => {
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_1", name: "mac-laptop", owner: "alice", status: "offline" }],
    } as unknown as ReturnType<typeof useHosts>);
    renderPanel();
    expect(screen.getByTestId("import-no-hosts")).toBeInTheDocument();
    expect(screen.queryByTestId("import-outcome")).toBeNull();
  });

  it.each([
    {
      shape: "S12 time limit",
      code: "time_limit_reached",
      message: "Imported 10 of 14 before the time limit — run it again to continue.",
    },
    {
      shape: "S7 host disconnected",
      code: "host_disconnected",
      message: "mac-laptop disconnected after 10 of 20 sessions.",
    },
  ])(
    "never says 'Nothing new to import' when the run stopped early ($shape)",
    async ({ code, message }) => {
      await runImport(
        result({
          alreadyImported: 10,
          complete: false,
          error: importError({ code, message }),
        }),
      );
      const summary = screen.getByTestId("import-result");
      expect(summary.textContent).toBe("Imported 0 · stopped early");
      expect(summary).not.toHaveTextContent("Nothing new");
      expect(screen.getByTestId("import-already-imported").textContent).toBe(
        "10 sessions were already imported before",
      );
      expect(screen.getByTestId("import-error-message")).toHaveTextContent(message);
    },
  );

  it("marks a partial tally as stopped early", async () => {
    await runImport(
      result({
        imported: 3,
        alreadyImported: 2,
        complete: false,
        error: importError({ code: "time_limit_reached" }),
      }),
    );
    expect(screen.getByTestId("import-result").textContent).toBe("Imported 3 · stopped early");
    expect(screen.getByTestId("import-already-imported").textContent).toBe(
      "2 sessions were already imported before",
    );
  });

  it("names the machine when a wrong_replica outlives the re-address", async () => {
    withOnlineHost();
    importLocalSessionsMock.mockRejectedValue(
      new ApiError("host is on another replica", 400, "wrong_replica"),
    );
    renderPanel();
    fireEvent.click(screen.getByTestId("import-submit"));
    await waitFor(() => expect(screen.getByTestId("import-error")).toBeInTheDocument());
    expect(screen.getByTestId("import-error-message")).toHaveTextContent(
      "Couldn't reach “mac-laptop”'s connection. Try again in a few seconds.",
    );
    expect(screen.getByTestId("import-error")).toHaveAttribute(
      "data-import-code",
      "host_unreachable",
    );
    expect(screen.getByTestId("import-retry")).toHaveTextContent("Import again");
  });

  it("clears the previous error when the import is re-run", async () => {
    withOnlineHost();
    importLocalSessionsMock.mockResolvedValueOnce(
      result({ complete: false, error: importError({ code: "stream_interrupted" }) }),
    );
    importLocalSessionsMock.mockResolvedValueOnce(result({ imported: 2 }));
    renderPanel();
    fireEvent.click(screen.getByTestId("import-submit"));
    await waitFor(() => expect(screen.getByTestId("import-retry")).toBeInTheDocument());

    fireEvent.click(screen.getByTestId("import-retry"));

    await waitFor(() =>
      expect(screen.getByTestId("import-result")).toHaveTextContent("Imported 2"),
    );
    expect(screen.queryByTestId("import-error")).toBeNull();
    expect(screen.queryByTestId("import-retry")).toBeNull();
  });

  it("names a retry of a retryable whole-import error by its visible caption", async () => {
    withOnlineHost();
    importLocalSessionsMock.mockResolvedValueOnce(
      result({
        imported: 1,
        complete: false,
        error: importError({
          code: "time_limit_reached",
          message: "Imported 1 before the time limit. Import again to continue.",
          retryable: true,
        }),
      }),
    );
    importLocalSessionsMock.mockResolvedValueOnce(result({ imported: 2 }));
    renderPanel();
    fireEvent.click(screen.getByTestId("import-submit"));

    fireEvent.click(await screen.findByRole("button", { name: "Import again" }));

    await waitFor(() =>
      expect(screen.getByTestId("import-result")).toHaveTextContent("Imported 2"),
    );
    expect(importLocalSessionsMock).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("button", { name: "Retry failed" })).toBeNull();
  });
});

describe("ImportSessionsPanel skipped (empty) sessions", () => {
  it("shows empty sessions as a collapsed warning, not as failures", async () => {
    await runImport(
      result({
        imported: 2,
        sessions: [
          { id: "c1", title: "One" },
          { id: "c2", title: "Two" },
        ],
        skipped: 3,
        skippedSessions: [emptySession("e1"), emptySession("e2"), emptySession("e3", "claude")],
      }),
    );
    expect(screen.getByTestId("import-result").textContent).toBe("Imported 2");
    const notice = screen.getByTestId("import-skipped");
    expect(notice.tagName).toBe("DETAILS");
    expect(notice).not.toHaveAttribute("open");
    const summary = screen.getByTestId("import-skipped-summary");
    expect(summary).toHaveTextContent("3 sessions skipped: no history to import");
    expect(summary).toHaveClass("text-warning");
    expect(summary).not.toHaveClass("text-destructive");
    expect(screen.getAllByTestId("import-skipped-item").map((item) => item.textContent)).toEqual([
      "Codex · e1",
      "Codex · e2",
      "Claude Code · e3",
    ]);
    // Not failures: no red list and nothing to retry.
    expect(screen.queryByTestId("import-failures")).toBeNull();
    expect(screen.queryByTestId("import-failure-item")).toBeNull();
    expect(screen.queryByTestId("import-retry")).toBeNull();
    expect(screen.queryByTestId("import-error")).toBeNull();
  });

  it("reads a re-run with only empty and already-imported sessions as nothing new", async () => {
    await runImport(
      result({ alreadyImported: 22, skipped: 1, skippedSessions: [emptySession("e1")] }),
    );
    expect(screen.getByTestId("import-result").textContent).toBe("Nothing new to import");
    expect(screen.getByTestId("import-already-imported").textContent).toBe(
      "22 sessions were already imported before",
    );
    expect(screen.getByTestId("import-skipped-summary")).toHaveTextContent(
      "1 session skipped: no history to import",
    );
    expect(screen.queryByTestId("import-retry")).toBeNull();
  });

  it("reads a batch of only empty sessions as nothing new", async () => {
    await runImport(
      result({ skipped: 2, skippedSessions: [emptySession("e1"), emptySession("e2")] }),
    );
    expect(screen.getByTestId("import-result").textContent).toBe("Nothing new to import");
    expect(screen.queryByTestId("import-already-imported")).toBeNull();
  });

  it("counts failures without the skipped sessions and retries only the failures", async () => {
    await runImport(
      result({
        imported: 1,
        failed: 1,
        failures: [failure({ externalSessionId: "f1", code: "session_save_timeout" })],
        skipped: 2,
        skippedSessions: [emptySession("e1"), emptySession("e2")],
      }),
    );
    expect(screen.getByTestId("import-result").textContent).toBe("Imported 1 · 1 failed");
    expect(screen.getByText("1 couldn't be imported")).toBeInTheDocument();
    expect(screen.getAllByTestId("import-failure-item")).toHaveLength(1);
    expect(screen.getByTestId("import-retry")).toHaveTextContent("Retry failed (1)");
    expect(screen.getByTestId("import-skipped-summary")).toHaveTextContent(
      "2 sessions skipped: no history to import",
    );
  });

  it("shows the count even when the server listed no skipped sessions", async () => {
    await runImport(result({ imported: 1, skipped: 2 }));
    expect(screen.getByTestId("import-skipped-summary")).toHaveTextContent(
      "2 sessions skipped: no history to import",
    );
    expect(screen.queryByTestId("import-skipped-item")).toBeNull();
  });

  it("keeps a stopped-early run with only skipped sessions as stopped early", async () => {
    await runImport(
      result({
        skipped: 1,
        skippedSessions: [emptySession("e1")],
        complete: false,
        error: importError({ code: "host_disconnected" }),
      }),
    );
    expect(screen.getByTestId("import-result").textContent).toBe("Imported 0 · stopped early");
    expect(screen.getByTestId("import-skipped")).toBeInTheDocument();
  });
});

it("Retry failed preserves the original request after leaving Settings", async () => {
  useHostsMock.mockReturnValue({
    data: [
      { host_id: "host_1", name: "first-machine", owner: "alice", status: "online" },
      { host_id: "host_2", name: "selected-machine", owner: "alice", status: "online" },
    ],
  } as unknown as ReturnType<typeof useHosts>);
  let finish!: (res: LocalImportResult) => void;
  const failed = result({
    failed: 1,
    failures: [
      failure({
        externalSessionId: "thread-to-retry",
        source: "codex",
        reason: "Could not read session",
      }),
    ],
  });
  importLocalSessionsMock.mockImplementation(
    () =>
      new Promise<LocalImportResult>((resolve) => {
        finish = resolve;
      }),
  );
  const first = renderPanel();
  fireEvent.change(screen.getAllByRole("combobox")[0], { target: { value: "host_2" } });
  fireEvent.change(screen.getAllByRole("combobox")[3], { target: { value: "50" } });
  fireEvent.change(screen.getAllByRole("combobox")[1], { target: { value: "session" } });
  fireEvent.change(screen.getAllByRole("combobox")[2], { target: { value: "codex" } });
  fireEvent.change(screen.getByTestId("import-session-id"), {
    target: { value: "thread-to-retry" },
  });
  fireEvent.click(screen.getByRole("switch", { name: "Replace existing snapshot" }));
  fireEvent.click(screen.getByTestId("import-submit"));
  expect(importLocalSessionsMock).toHaveBeenLastCalledWith(
    "host_2",
    "codex",
    50,
    expect.any(Function),
    "thread-to-retry",
    { onProgress: expect.any(Function), force: true },
  );
  first.unmount();
  finish(failed);
  await waitFor(() => expect(useSessionImportStore.getState().importing).toBe(false));
  importLocalSessionsMock.mockResolvedValue(failed);
  renderPanel();
  await waitFor(() => expect(screen.getByTestId("import-retry")).toBeInTheDocument());
  // The run's own request, not the current form, drives the retry: a host swap
  // after the fact does not change which session is re-imported.
  expect(screen.getAllByRole("combobox")[0]).toHaveValue("host_2");
  expect(screen.getAllByRole("combobox")[2]).toHaveValue("codex");
  expect(screen.getByTestId("import-session-id")).toHaveValue("thread-to-retry");
  expect(screen.getByTestId("import-replace-toggle")).toBeChecked();
  fireEvent.change(screen.getAllByRole("combobox")[0], { target: { value: "host_1" } });
  fireEvent.click(screen.getByTestId("import-retry"));
  await waitFor(() => expect(importLocalSessionsMock).toHaveBeenCalledTimes(2));
  expect(importLocalSessionsMock).toHaveBeenLastCalledWith(
    "host_2",
    "codex",
    50,
    expect.any(Function),
    "thread-to-retry",
    { onProgress: expect.any(Function), force: true },
  );
});
