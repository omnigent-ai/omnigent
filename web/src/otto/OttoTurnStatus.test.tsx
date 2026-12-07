import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { SessionStatus } from "@/lib/types";
import type * as EntryStateModule from "@/hooks/useConversationEntryState";
import type * as ChatStoreModule from "@/store/chatStore";
import { ensureConversationStreamed } from "@/store/chatStore";
import { OTTO_WAITING_ON_CARD, OttoTurnStatus, ottoTurnFailedText } from "./OttoTurnStatus";
import { renderWithOtto } from "./testUtils";

const live = vi.hoisted(() => ({ status: "idle" as SessionStatus }));
const snapshot = vi.hoisted(() => ({
  session: null as null | {
    status: string;
    lastTaskError: { code: string; message: string; title?: string } | null;
  },
}));

vi.mock("@/hooks/useConversationEntryState", async (importOriginal) => ({
  ...(await importOriginal<typeof EntryStateModule>()),
  useConversationEntryValue: () => live.status,
}));
vi.mock("@/hooks/useSession", () => ({
  useSession: () => ({ session: snapshot.session, isLoading: false, error: null }),
}));
vi.mock("@/store/chatStore", async (importOriginal) => ({
  ...(await importOriginal<typeof ChatStoreModule>()),
  ensureConversationStreamed: vi.fn(),
}));

function renderStatus(overrides: Partial<Parameters<typeof OttoTurnStatus>[0]> = {}) {
  return renderWithOtto(
    <OttoTurnStatus
      sessionId="otto-1"
      personsTurn
      sending={false}
      waitingOnCard={false}
      errorShown={false}
      {...overrides}
    />,
  );
}

describe("Otto's turn status", () => {
  beforeEach(() => {
    live.status = "idle";
    snapshot.session = null;
  });
  afterEach(cleanup);

  it("shows the session view's working row while Otto works on the person's turn", () => {
    live.status = "running";
    renderStatus();

    expect(screen.getByTestId("working-indicator")).toBeInTheDocument();
    expect(screen.getByTestId("working-indicator")).toHaveTextContent(/…$/);
    expect(ensureConversationStreamed).toHaveBeenCalledWith("otto-1");
  });

  it("shows it as soon as the person sends, before the turn starts", () => {
    renderStatus({ sending: true });

    expect(screen.getByTestId("working-indicator")).toBeInTheDocument();
  });

  it("stays quiet while Otto works on a background turn", () => {
    live.status = "running";
    renderStatus({ personsTurn: false });

    expect(screen.queryByTestId("working-indicator")).toBeNull();
  });

  it("says Otto is waiting for the person, not working, while a card waits", () => {
    live.status = "waiting";
    renderStatus({ waitingOnCard: true });

    expect(screen.queryByTestId("working-indicator")).toBeNull();
    expect(screen.getByText(OTTO_WAITING_ON_CARD)).toBeInTheDocument();
  });

  it("clears when the turn ends", () => {
    live.status = "running";
    const { rerender, queryClient } = renderStatus();
    expect(screen.getByTestId("working-indicator")).toBeInTheDocument();

    live.status = "idle";
    rerender(
      <QueryClientProvider client={queryClient}>
        <OttoTurnStatus
          sessionId="otto-1"
          personsTurn
          sending={false}
          waitingOnCard={false}
          errorShown={false}
        />
      </QueryClientProvider>,
    );

    expect(screen.queryByText(OTTO_WAITING_ON_CARD)).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("gives way to the error a failed turn left", () => {
    live.status = "failed";
    snapshot.session = {
      status: "failed",
      lastTaskError: {
        code: "harness_error",
        message: "claude-sdk harness error",
        title: "The model run stopped",
      },
    };
    renderStatus();

    expect(screen.queryByTestId("working-indicator")).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Otto couldn't finish that. The model run stopped. Try sending it again.",
    );
  });

  it("drops an old failure once a retry works, even while the snapshot still says failed", () => {
    live.status = "idle";
    snapshot.session = { status: "failed", lastTaskError: { code: "x", message: "Old failure" } };
    renderStatus();

    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows a failure that happens while the page is open, and reloads it for the reason", () => {
    live.status = "failed";
    snapshot.session = { status: "running", lastTaskError: null };
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");

    renderStatus();

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Otto couldn't finish that. Try sending it again.",
    );
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["session", "otto-1"] });
    invalidate.mockRestore();
  });

  it("adds no second error when the chat already shows one", () => {
    live.status = "failed";
    snapshot.session = { status: "failed", lastTaskError: { code: "x", message: "Broke" } };
    renderStatus({ errorShown: true });

    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("words a failure without a reason plainly", () => {
    expect(ottoTurnFailedText(null)).toBe("Otto couldn't finish that. Try sending it again.");
    expect(ottoTurnFailedText("Runner went away")).toBe(
      "Otto couldn't finish that. Runner went away. Try sending it again.",
    );
  });
});
