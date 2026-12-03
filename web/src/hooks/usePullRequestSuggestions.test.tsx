import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { usePullRequestSuggestions } from "./usePullRequestSuggestions";

function installShell(operations: string[]) {
  const githubQuery = vi.fn(async (_operation: string, ..._rest: unknown[]): Promise<unknown> => ({
    ok: false,
    error: { code: "signed_out", message: "The host's account isn't signed in on this Mac." },
  }));
  (window as unknown as Record<string, unknown>).omnigentDesktop = {
    kind: "electron",
    githubQuery,
    getDesktopFeatures: async () => ({
      githubFastTrack: true,
      githubFastTrackOperations: operations,
    }),
  };
  return { githubQuery };
}

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

afterEach(() => {
  delete (window as unknown as Record<string, unknown>).omnigentDesktop;
});

const SUGGESTIONS = {
  repository: [
    {
      url: "https://github.com/acme/app/pull/7",
      number: 7,
      title: "Fix login",
      state: "OPEN",
      is_draft: false,
      repository: "acme/app",
      updated_at: "2026-01-02T03:04:05Z",
    },
  ],
  mine: [],
  recent: [],
};

describe("usePullRequestSuggestions", () => {
  it("reads suggestions with the fast track as the host's account", async () => {
    const { githubQuery } = installShell(["account_status", "pull_request_suggestions"]);
    githubQuery.mockImplementation(async (operation: string) =>
      operation === "account_status"
        ? { ok: true, data: { login: "host-user" } }
        : { ok: true, data: SUGGESTIONS },
    );
    const { result } = renderHook(
      () => usePullRequestSuggestions({ host: "github.com", login: "host-user" }, "acme/app", true),
      { wrapper },
    );
    await waitFor(() =>
      expect(result.current).toEqual({ status: "ready", suggestions: SUGGESTIONS }),
    );
    const account = { host: "github.com", login: "host-user" };
    expect(githubQuery).toHaveBeenCalledWith("pull_request_suggestions", account, {
      repository: "acme/app",
    });
  });

  it("says why when the host's account can't read suggestions", async () => {
    installShell(["account_status", "pull_request_suggestions"]);
    const { result } = renderHook(
      () => usePullRequestSuggestions({ host: "github.com", login: "host-user" }, null, true),
      { wrapper },
    );
    await waitFor(() =>
      expect(result.current).toEqual({
        status: "error",
        message: "The host's account isn't signed in on this Mac.",
      }),
    );
  });

  it("keeps paste-only linking where the shell can't suggest", async () => {
    const { githubQuery } = installShell(["account_status"]);
    const { result } = renderHook(
      () => usePullRequestSuggestions({ host: "github.com", login: "host-user" }, null, true),
      { wrapper },
    );
    await waitFor(() => expect(result.current.status).toBe("unsupported"));
    expect(githubQuery).not.toHaveBeenCalled();
  });
});
