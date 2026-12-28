// What the Link a PR picker's context reads. The picker stays mounted after it closes, so it
// can animate out: closed, it must read nothing of the workspace's remotes, GitHub's
// suggestions or a typed link's preview. A form that doesn't offer suggestions or previews
// reads none of them.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, renderHook, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { PullRequestInfo } from "@/newPullRequestPage/hooks/usePullRequests";
import type * as UseWorkspaceChangedFilesModule from "@/hooks/useWorkspaceChangedFiles";
import type * as CodeHostContextModule from "@/lib/codeHostContext";
import { openPullRequestAttach, usePullRequestAttachStore } from "@/store/pullRequestAttach";

// What each of the picker's three gated reads was last asked for.
const asked = vi.hoisted(() => ({
  codeHost: [] as boolean[],
  suggestions: [] as boolean[],
  preview: [] as boolean[],
  info: undefined as PullRequestInfo | undefined,
}));

vi.mock("@/newPullRequestPage/hooks/usePullRequests", () => ({
  usePullRequestInfo: () => ({ data: asked.info, error: null }),
  useUpdateSessionPr: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("@/newPullRequestPage/hooks/useSessionPullRequests", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  storesSessionPullRequests: () => true,
  useSessionPullRequests: () => ({ data: { prs: [], synced: true }, isError: false }),
}));
vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => ({
  ...(await importOriginal<typeof UseWorkspaceChangedFilesModule>()),
  useWorkspaceAsleep: () => false,
  useWorkspaceServeable: () => true,
}));
vi.mock("@/hooks/useSandboxResume", () => ({
  useSandboxResume: () => ({
    status: "none",
    failure: null,
    availability: { available: true },
    resume: () => {},
  }),
}));
vi.mock("@/lib/codeHostContext", async (importOriginal) => {
  const original = await importOriginal<typeof CodeHostContextModule>();
  return {
    ...original,
    useCodeHostContext: (
      _sessionId: string | undefined,
      options: { enabled?: boolean } = {},
    ): ReturnType<typeof original.useCodeHostContext> => {
      asked.codeHost.push(options.enabled !== false);
      return { data: undefined, isFetching: false } as ReturnType<
        typeof original.useCodeHostContext
      >;
    },
  };
});
vi.mock("@/hooks/usePullRequestSuggestions", () => ({
  usePullRequestSuggestions: (_account: unknown, _repository: unknown, enabled: boolean) => {
    asked.suggestions.push(enabled);
    return { status: "idle" };
  },
}));
vi.mock("@/hooks/usePullRequestPreview", () => ({
  usePullRequestPreview: (_input: string, enabled: boolean) => {
    asked.preview.push(enabled);
    return { status: "idle" };
  },
}));

import { AttachPullRequestDialog } from "./AttachPullRequestDialog";
import {
  LINK_PULL_REQUEST_INPUT_LABEL,
  LinkPullRequestInline,
} from "./pullRequestLinks/LinkPullRequestInline";
import { useAttachPullRequestContext } from "./pullRequestLinks/useAttachPullRequestContext";

beforeEach(() => {
  asked.codeHost = [];
  asked.suggestions = [];
  asked.preview = [];
  asked.info = {
    object: "session.github.info",
    available: true,
    provider: "github",
    tracking_available: true,
    repo: { name_with_owner: "acme/app" },
    prs: [],
    pr: null,
  } as unknown as PullRequestInfo;
});

afterEach(() => {
  cleanup();
  act(() => usePullRequestAttachStore.getState().close());
});

describe("a closed Link a PR picker", () => {
  it("reads no remotes, suggestions or preview while it stays mounted", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <TooltipProvider>
          <AttachPullRequestDialog />
        </TooltipProvider>
      </QueryClientProvider>,
    );
    act(() => openPullRequestAttach("current"));
    const input = await screen.findByRole("combobox", { name: "Link a pull request" });
    expect([asked.codeHost.at(-1), asked.suggestions.at(-1), asked.preview.at(-1)]).toEqual([
      true,
      true,
      true,
    ]);
    await userEvent.type(input, "https://github.com/acme/app/pull/9");
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    // Still mounted to animate out, with a draft that a shown picker would preview.
    expect(usePullRequestAttachStore.getState().drafts.current).toContain("/pull/9");
    expect([asked.codeHost.at(-1), asked.suggestions.at(-1), asked.preview.at(-1)]).toEqual([
      false,
      false,
      false,
    ]);
  });
});

describe("useAttachPullRequestContext", () => {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>
  );

  it("offers suggestions by default, and reads none with suggestions off", () => {
    renderHook(() => useAttachPullRequestContext("current", { open: true, draft: "" }), {
      wrapper,
    });
    expect(asked.suggestions.at(-1)).toBe(true);
    renderHook(
      () => useAttachPullRequestContext("current", { open: true, draft: "", suggestions: false }),
      { wrapper },
    );
    expect(asked.suggestions.at(-1)).toBe(false);
    // The rest of what an open form reads is unchanged.
    expect(asked.codeHost.at(-1)).toBe(true);
    expect(asked.preview.at(-1)).toBe(true);
  });

  it("looks up a typed link by default, and reads no preview with preview off", () => {
    const draft = "https://github.com/acme/app/pull/9";
    renderHook(() => useAttachPullRequestContext("current", { open: true, draft }), { wrapper });
    expect(asked.preview.at(-1)).toBe(true);
    renderHook(
      () => useAttachPullRequestContext("current", { open: true, draft, preview: false }),
      { wrapper },
    );
    expect(asked.preview.at(-1)).toBe(false);
    expect(asked.codeHost.at(-1)).toBe(true);
    expect(asked.suggestions.at(-1)).toBe(true);
  });
});

describe("the empty list's inline Link a PR", () => {
  it("reads no suggestions or preview, even with a link typed", async () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <TooltipProvider>
          <LinkPullRequestInline sessionId="current" />
        </TooltipProvider>
      </QueryClientProvider>,
    );
    await userEvent.click(screen.getByRole("button", { name: "Link a PR" }));
    await userEvent.type(
      screen.getByRole("textbox", { name: LINK_PULL_REQUEST_INPUT_LABEL }),
      "https://github.com/acme/app/pull/9",
    );
    expect(asked.suggestions.length).toBeGreaterThan(0);
    expect(asked.suggestions.every((enabled) => !enabled)).toBe(true);
    expect(asked.preview.every((enabled) => !enabled)).toBe(true);
    // It still reads the workspace's remotes, which resolve a typed number.
    expect(asked.codeHost.at(-1)).toBe(true);
  });
});
