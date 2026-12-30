import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { NEW_SESSION_HANDOFF_PARAM, peekNewSessionHandoff } from "@/lib/newSessionHandoff";
import { renderWithQueryClient } from "@/test/renderWithQueryClient";
import { wireListRow } from "@/test/sessionListWire";
import { FailuresPage } from "./FailuresPage";

vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => "viewer" }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function Draft() {
  const { search } = useLocation();
  const draft = peekNewSessionHandoff(new URLSearchParams(search).get(NEW_SESSION_HANDOFF_PARAM));
  return <textarea aria-label="New session draft" value={draft?.text ?? ""} readOnly />;
}

function renderPage({ empty = false, fail = false, taskDetails = true } = {}) {
  const now = Math.floor(Date.now() / 1000);
  let rejectNextRunRequest = fail;
  const fetchMock = vi.fn(async (path: string, _options?: RequestInit) => {
    switch (new URL(path, "https://example.test").pathname) {
      case "/v1/scheduled-tasks/failed-runs":
        if (rejectNextRunRequest) {
          rejectNextRunRequest = false;
          return Response.json({ detail: "Not available" }, { status: 503 });
        }
        return Response.json({
          truncated: false,
          runs: empty
            ? []
            : [
                {
                  id: "run",
                  scheduled_task_id: "nightly",
                  status: "failed",
                  scheduled_at: now,
                  error_code: "host_offline",
                  conversation_id: "automation-session",
                },
                {
                  id: "check-in-run",
                  scheduled_task_id: "check-in",
                  status: "failed",
                  scheduled_at: now,
                  error_code: "host_offline",
                  conversation_id: "login",
                },
              ],
        });
      case "/v1/scheduled-tasks":
        return Response.json({
          scheduled_tasks: [
            {
              id: "nightly",
              name: "Nightly triage",
              state: "active",
              last_run_status: "succeeded",
            },
            { id: "check-in", name: "Check in", state: "active", session_mode: "continue" },
          ],
        });
      case "/v1/sessions":
        return Response.json({
          data: empty
            ? []
            : [
                wireListRow("login", { title: "Fix login", updated_at: now, status: "failed" }),
                wireListRow("automation-session", { updated_at: now, status: "failed" }),
              ],
          has_more: false,
        });
      case "/v1/sessions/projects":
        return Response.json([{ id: "payments", name: "Payments", factory_enabled: true }]);
      case "/v1/projects/payments/tickets":
        return Response.json({
          data: empty
            ? []
            : [
                {
                  id: "retry",
                  title: "Add retries",
                  number: 12,
                  updated_at: now,
                  ask: { reason: "question", responders: ["viewer"], question: "How many?" },
                },
              ],
          next_cursor: null,
        });
      default:
        throw new Error(`Unexpected request: ${path}`);
    }
  });
  vi.stubGlobal("fetch", fetchMock);
  renderWithQueryClient(
    <CapabilitiesProvider
      info={{
        ...FALLBACK_SERVER_INFO,
        automations_enabled: true,
        factory_available: true,
        features: { automations_v2: taskDetails },
      }}
    >
      <MemoryRouter initialEntries={["/failures"]}>
        <Routes>
          <Route path="/failures" element={<FailuresPage />} />
          <Route path="/" element={<Draft />} />
        </Routes>
      </MemoryRouter>
    </CapabilitiesProvider>,
  );
  return fetchMock;
}

it.each([true, false])(
  "lists groups and source links (automation detail: %s)",
  async (taskDetails) => {
    renderPage({ taskDetails });
    // A run's own session is listed with it; a session it continued is listed on its own too.
    expect(await screen.findByText("2 automations, 1 session, and 1 ticket")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "The host was offline." })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "The session failed." })).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Waiting for your answer or approval." }),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Nightly triage" })).toHaveAttribute(
      "href",
      taskDetails ? "/tasks/nightly" : "/tasks",
    );
    expect(screen.getByRole("link", { name: "Fix login" })).toHaveAttribute("href", "/c/login");
    expect(screen.getByRole("link", { name: "T-12 Add retries" })).toHaveAttribute(
      "href",
      "/projects/payments/T-12",
    );
    expect(
      screen
        .getAllByRole("link", { name: "Open session" })
        .map((link) => link.getAttribute("href")),
    ).toEqual(["/c/login", "/c/automation-session"]);
  },
);

it("keeps other sources when the automation feed fails and retries it", async () => {
  renderPage({ fail: true });
  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load automations.");
  expect(await screen.findByRole("link", { name: "Fix login" })).toBeInTheDocument();
  expect(await screen.findByRole("link", { name: "T-12 Add retries" })).toBeInTheDocument();
  expect(screen.queryByText(/No failures found/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("link", { name: "Nightly triage" })).toBeInTheDocument();
});

it("opens a composer with a group review, without sending it", async () => {
  const fetchMock = renderPage();
  fireEvent.click(await screen.findByRole("button", { name: "Review: The host was offline." }));
  const draft = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "New session draft" });
  expect(draft.value).toContain('Automation "Nightly triage": failed');
  expect(
    fetchMock.mock.calls.every(([_path, options]) => !options?.method || options.method === "GET"),
  ).toBe(true);
});

it("waits for the results before showing the empty state and requests the selected window", async () => {
  const fetchMock = renderPage({ empty: true });
  expect(screen.getByRole("status")).toHaveTextContent("Loading failures");
  expect(screen.queryByText(/No failures found/)).not.toBeInTheDocument();
  expect(await screen.findByText("No failures found in the last 24 hours.")).toBeInTheDocument();
  fireEvent.focus(screen.getByRole("tab", { name: "7 days" }));
  await waitFor(() =>
    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/scheduled-tasks/failed-runs?days=7",
      expect.anything(),
    ),
  );
  expect(await screen.findByText("No failures found in the last 7 days.")).toBeInTheDocument();
});
