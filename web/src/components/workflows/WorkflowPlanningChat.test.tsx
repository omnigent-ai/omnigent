import type { ComponentProps } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { useCanEdit } from "@/hooks/usePermissions";
import type * as PermissionsModule from "@/hooks/usePermissions";
import { useWorkflow, type WorkflowDetail } from "@/hooks/useWorkflow";
import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";
import type { Session } from "@/lib/types";
import { ApiError } from "@/lib/sessionsApi";
import { useChatStore } from "@/store/chatStore";
import { WorkflowPlanningChat } from "./WorkflowPlanningChat";

const unavailableSessions = vi.hoisted(
  () => new Map<string, "deleted" | "archived" | "offline" | "server-error" | "refresh-error">(),
);

// Session launch and transcript behavior are covered by their own component tests.
vi.mock("@/components/workflows/WorkflowSessionDialog", () => ({
  WorkflowSessionForm: ({
    onStarted,
  }: {
    onStarted: (session: Session, prompt: string) => Promise<void>;
  }) => (
    <button
      type="button"
      onClick={() => void onStarted({ id: SESSION } as Session, "Draft the release plan")}
    >
      Start planning
    </button>
  ),
}));
vi.mock("@/components/chat/SideChatPane", () => ({
  SideChatPane: ({
    childId,
    fullSession,
    readOnly,
  }: {
    childId: string;
    fullSession: boolean;
    readOnly: boolean;
  }) => (
    <div
      data-testid="chat"
      data-session={childId}
      data-full={String(fullSession)}
      data-read-only={String(readOnly)}
    />
  ),
}));
vi.mock("@/hooks/usePermissions", async (importOriginal) => ({
  ...(await importOriginal<typeof PermissionsModule>()),
  useCanEdit: vi.fn(),
}));
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  sessionQueryOptions: (await importOriginal<{ sessionQueryOptions: unknown }>())
    .sessionQueryOptions,
  useSession: (id: string | null) => {
    const state = id ? unavailableSessions.get(id) : undefined;
    return {
      session:
        id && state !== "deleted" && state !== "offline" && state !== "server-error"
          ? { id, labels: {}, archived: state === "archived" }
          : null,
      error:
        state === "deleted"
          ? new ApiError("Session not found", 404, null)
          : state === "server-error" || state === "refresh-error"
            ? new ApiError("Unavailable", 500, null)
            : state === "offline"
              ? new Error("Network unavailable")
              : null,
    };
  },
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

const SESSION = "a".repeat(32);
const WORKFLOW: WorkflowDetail = {
  id: "b".repeat(32),
  name: "Release",
  description: "Prepare a release",
  steps: [],
  is_draft: true,
};

type PanelProps = Pick<
  ComponentProps<typeof WorkflowPlanningChat>,
  "expanded" | "onExpandedChange"
>;

function Editor(props: PanelProps) {
  const { data } = useWorkflow(WORKFLOW.id);
  return data && <WorkflowPlanningChat workflow={data} onClose={vi.fn()} {...props} />;
}

function openEditor(props: PanelProps = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Editor {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}

beforeEach(() => {
  unavailableSessions.clear();
  vi.mocked(useCanEdit).mockReturnValue(true);
  useChatStore.getState().clearSideChatDraft(SESSION);
});
afterEach(() => {
  cleanup();
  useChatStore.getState().clearSideChatDraft(SESSION);
  useChatStore.getState().clearSideChatComposer(SESSION);
});

it("attaches the real session before seeding its first message, and restores it after reopening", async () => {
  let stored = WORKFLOW;
  vi.mocked(authenticatedFetch).mockImplementation(async (url, options) => {
    expect(url).toBe(`/v1/workflows/${WORKFLOW.id}`);
    if (options?.method === "PATCH") {
      expect(useChatStore.getState().sideChatDrafts[SESSION]).toBeUndefined();
      expect(JSON.parse(String(options.body))).toEqual({
        planning_session_id: SESSION,
      });
      stored = { ...stored, planning_session_id: SESSION };
    }
    return new Response(JSON.stringify(stored));
  });
  openEditor();
  fireEvent.click(await screen.findByRole("button", { name: "Start planning" }));
  const chat = await screen.findByTestId("chat");
  expect(chat).toHaveAttribute("data-session", SESSION);
  expect(chat).toHaveAttribute("data-full", "true");
  expect(chat).toHaveAttribute("data-read-only", "false");
  expect(useChatStore.getState().sideChatDrafts[SESSION]).toBe("Draft the release plan");
  expect(screen.getByRole("link", { name: "Open planning session" })).toHaveAttribute(
    "href",
    `/c/${SESSION}`,
  );
  // Without a handler, as on phones, the header offers no expand toggle.
  expect(screen.queryByRole("button", { name: "Expand planning chat" })).toBeNull();

  cleanup();
  useChatStore.getState().clearSideChatDraft(SESSION);
  openEditor();
  expect(await screen.findByTestId("chat")).toHaveAttribute("data-session", SESSION);
  expect(screen.queryByRole("button", { name: "Start planning" })).toBeNull();
  expect(useChatStore.getState().sideChatDrafts[SESSION]).toBeUndefined();
});

it("respects the session's edit permission when reopening", async () => {
  vi.mocked(useCanEdit).mockReturnValue(false);
  vi.mocked(authenticatedFetch).mockImplementation(
    async () => new Response(JSON.stringify({ ...WORKFLOW, planning_session_id: SESSION })),
  );
  openEditor();
  expect(await screen.findByTestId("chat")).toHaveAttribute("data-read-only", "true");
});

it("expands in place, apart from the link that opens the planning session", async () => {
  vi.mocked(authenticatedFetch).mockImplementation(
    async () => new Response(JSON.stringify({ ...WORKFLOW, planning_session_id: SESSION })),
  );
  const onExpandedChange = vi.fn();
  openEditor({ onExpandedChange });
  expect(await screen.findByRole("link", { name: "Open planning session" })).toHaveAttribute(
    "href",
    `/c/${SESSION}`,
  );
  fireEvent.click(screen.getByRole("button", { name: "Expand planning chat" }));
  expect(onExpandedChange).toHaveBeenCalledWith(true);

  cleanup();
  openEditor({ expanded: true, onExpandedChange });
  fireEvent.click(await screen.findByRole("button", { name: "Collapse planning chat" }));
  expect(onExpandedChange).toHaveBeenLastCalledWith(false);
});

it.each(["offline", "server-error", "refresh-error"] as const)(
  "keeps the planning session linked after a %s",
  async (state) => {
    unavailableSessions.set(SESSION, state);
    vi.mocked(authenticatedFetch).mockImplementation(async (_url, options) => {
      expect(options?.method).not.toBe("PATCH");
      return new Response(JSON.stringify({ ...WORKFLOW, planning_session_id: SESSION }));
    });
    const client = openEditor();
    await screen.findByRole("link", { name: "Open planning session" });
    expect(screen.queryByRole("button", { name: "Start planning" })).toBeNull();
    if (state === "refresh-error") {
      expect(screen.getByTestId("chat")).toHaveAttribute("data-session", SESSION);
    } else {
      expect(screen.getByRole("alert")).toHaveTextContent("Couldn’t load the planning chat");
      const retry = vi.spyOn(client, "invalidateQueries");
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
      expect(retry).toHaveBeenCalledWith({ queryKey: ["session", SESSION] });
    }
  },
);

it.each(["deleted", "archived"] as const)(
  "opens session setup directly when the planning session is %s and attaches its replacement",
  async (state) => {
    const previousSession = "c".repeat(32);
    unavailableSessions.set(previousSession, state);
    let stored = { ...WORKFLOW, planning_session_id: previousSession };
    vi.mocked(authenticatedFetch).mockImplementation(async (url, options) => {
      expect(url).toBe(`/v1/workflows/${WORKFLOW.id}`);
      if (options?.method === "PATCH") {
        expect(JSON.parse(String(options.body))).toEqual({ planning_session_id: SESSION });
        stored = { ...stored, planning_session_id: SESSION };
      }
      return new Response(JSON.stringify(stored));
    });

    openEditor();
    const start = await screen.findByRole("button", { name: "Start planning" });
    expect(screen.queryByRole("link", { name: "Open planning session" })).toBeNull();
    fireEvent.click(start);

    expect(await screen.findByTestId("chat")).toHaveAttribute("data-session", SESSION);
    expect(useChatStore.getState().sideChatDrafts[SESSION]).toBe("Draft the release plan");
    expect(screen.getByRole("link", { name: "Open planning session" })).toHaveAttribute(
      "href",
      `/c/${SESSION}`,
    );
  },
);
