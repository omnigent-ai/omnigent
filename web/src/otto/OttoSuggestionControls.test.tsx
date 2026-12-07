import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";
import { RULE_TEXT_MAX_CHARS, snoozeUntil } from "./ottoApi";
import type { OttoSuggestion } from "./ottoChat";
import { OttoSuggestionControls } from "./OttoSuggestionControls";
import { renderWithOtto } from "./testUtils";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

const PROJECT_ID = "0123456789abcdef0123456789abcdef";

interface Request {
  method: string;
  url: string;
  body: Record<string, unknown> | undefined;
}

const json = (body: unknown) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });

/** Answers the Otto routes these tests use, and records every request made. */
function serveOtto({
  rules = [],
  suggestions = {},
}: {
  rules?: unknown[];
  suggestions?: Record<string, { state: string; until: number | null }>;
} = {}): Request[] {
  const requests: Request[] = [];
  vi.mocked(authenticatedFetch).mockImplementation(async (url, init) => {
    const method = init?.method ?? "GET";
    const path = String(url);
    const body = init?.body
      ? (JSON.parse(String(init.body)) as Record<string, unknown>)
      : undefined;
    requests.push({ method, url: path, body });
    if (method === "GET" && path === "/v1/assistant/rules") return json({ rules, suggestions });
    if (method === "POST" && path === "/v1/assistant/rules") {
      return json({
        id: "r9",
        text: body?.text,
        trigger_kind: body?.trigger_kind ?? null,
        project_id: body?.project_id ?? null,
        from_suggestion: body?.from_suggestion ?? null,
        created_at: 1,
        updated_at: 1,
      });
    }
    if (path.endsWith("/snooze")) return json({ state: "snoozed", until: body?.until });
    if (path.endsWith("/dismiss")) return json({ state: "dismissed", until: null });
    return json({ status: "accepted" });
  });
  return requests;
}

function requestTo(requests: Request[], method: string, url: string) {
  return requests.find((request) => request.method === method && request.url === url);
}

function suggestion(overrides: Partial<OttoSuggestion> = {}): OttoSuggestion {
  return {
    id: "brief:d1",
    text: "Look at the red web-app build.",
    why: "It has failed on each of the last three runs.",
    sources: [{ label: "Build", href: "/tickets/T-1" }],
    trigger: { kind: "automation_failing", subject: "web-app" },
    ...overrides,
  };
}

afterEach(() => vi.mocked(authenticatedFetch).mockReset());

describe("Otto's suggestion controls", () => {
  it("sends the suggestion to Otto as the person's own message", async () => {
    const user = userEvent.setup();
    const requests = serveOtto();
    renderWithOtto(<OttoSuggestionControls sessionId="otto-1" suggestions={[suggestion()]} />);

    await user.click(await screen.findByRole("button", { name: "Do it" }));

    await waitFor(() =>
      expect(requestTo(requests, "POST", "/v1/sessions/otto-1/events")?.body).toEqual({
        type: "message",
        data: {
          role: "user",
          content: [{ type: "input_text", text: "Please do this: Look at the red web-app build." }],
        },
      }),
    );
    expect(await screen.findByText("Asked Otto to do this.")).toBeInTheDocument();
  });

  it("snoozes a suggestion until the chosen time, with the choice", async () => {
    const user = userEvent.setup();
    const requests = serveOtto();
    renderWithOtto(<OttoSuggestionControls sessionId="otto-1" suggestions={[suggestion()]} />);

    await user.click(await screen.findByRole("button", { name: "Snooze" }));
    await user.click(await screen.findByRole("menuitem", { name: "Tomorrow" }));

    expect(await screen.findByText(/^Snoozed until /)).toBeInTheDocument();
    expect(
      requestTo(requests, "POST", "/v1/assistant/suggestions/brief%3Ad1/snooze")?.body,
    ).toEqual({ until: Math.floor(snoozeUntil("tomorrow").getTime() / 1000), choice: "tomorrow" });
  });

  it("dismisses a suggestion", async () => {
    const user = userEvent.setup();
    const requests = serveOtto();
    renderWithOtto(<OttoSuggestionControls sessionId="otto-1" suggestions={[suggestion()]} />);

    await user.click(await screen.findByRole("button", { name: "Dismiss" }));

    expect(await screen.findByText("Dismissed")).toBeInTheDocument();
    expect(
      requestTo(requests, "POST", "/v1/assistant/suggestions/brief%3Ad1/dismiss")?.body,
    ).toEqual({});
  });

  it("saves 'this kind of nudge' as a rule for the suggestion's kind", async () => {
    const user = userEvent.setup();
    const requests = serveOtto();
    renderWithOtto(<OttoSuggestionControls sessionId="otto-1" suggestions={[suggestion()]} />);

    await user.click(await screen.findByRole("button", { name: "Less like this" }));
    await user.click(await screen.findByRole("menuitem", { name: "This kind of nudge" }));

    expect(await screen.findByText("Got it, I'll show less of this")).toBeInTheDocument();
    expect(requestTo(requests, "POST", "/v1/assistant/rules")?.body).toEqual({
      text: "Less like this: Look at the red web-app build.",
      trigger_kind: "automation_failing",
      from_suggestion: "brief:d1",
    });
  });

  it("cuts a long suggestion's words to fit a rule", async () => {
    const user = userEvent.setup();
    const requests = serveOtto();
    renderWithOtto(
      <OttoSuggestionControls
        sessionId="otto-1"
        suggestions={[suggestion({ text: "Look at this. ".repeat(20).trim() })]}
      />,
    );

    await user.click(await screen.findByRole("button", { name: "Less like this" }));
    await user.click(await screen.findByRole("menuitem", { name: "This kind of nudge" }));

    await screen.findByText("Got it, I'll show less of this");
    const saved = requestTo(requests, "POST", "/v1/assistant/rules");
    if (saved === undefined) throw new Error("no rule was saved");
    const { text } = saved.body as { text: string };
    expect([...text]).toHaveLength(RULE_TEXT_MAX_CHARS);
    expect(text.endsWith("…")).toBe(true);
  });

  it("offers a project only when a link names it by ID, and saves it by that ID", async () => {
    const user = userEvent.setup();
    const requests = serveOtto();
    renderWithOtto(
      <OttoSuggestionControls
        sessionId="otto-1"
        suggestions={[
          suggestion({ sources: [{ label: "web-app", href: `/projects/${PROJECT_ID}` }] }),
        ]}
      />,
    );

    await user.click(await screen.findByRole("button", { name: "Less like this" }));
    await user.click(await screen.findByRole("menuitem", { name: "Anything about web-app" }));

    expect(
      await screen.findByText("Got it, I'll show less about that project"),
    ).toBeInTheDocument();
    expect(requestTo(requests, "POST", "/v1/assistant/rules")?.body).toEqual({
      text: "Less about web-app",
      project_id: PROJECT_ID,
      from_suggestion: "brief:d1",
    });
  });

  it("leaves out the project when no link names one by ID", async () => {
    const user = userEvent.setup();
    serveOtto();
    renderWithOtto(<OttoSuggestionControls sessionId="otto-1" suggestions={[suggestion()]} />);

    await user.click(await screen.findByRole("button", { name: "Less like this" }));

    expect(await screen.findByRole("menuitem", { name: "This kind of nudge" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /Anything about/ })).toBeNull();
  });

  it("saves the person's own words for 'something else'", async () => {
    const user = userEvent.setup();
    const requests = serveOtto();
    renderWithOtto(<OttoSuggestionControls sessionId="otto-1" suggestions={[suggestion()]} />);

    await user.click(await screen.findByRole("button", { name: "Less like this" }));
    await user.click(await screen.findByRole("menuitem", { name: "Something else…" }));
    await user.type(
      screen.getByRole("textbox", { name: "What should Otto show less of?" }),
      "  Build alerts on weekends  ",
    );
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Got it, I'll remember that")).toBeInTheDocument();
    expect(requestTo(requests, "POST", "/v1/assistant/rules")?.body).toEqual({
      text: "Build alerts on weekends",
      from_suggestion: "brief:d1",
    });
  });

  it("keeps a dismissal from before a reload, and drops a snooze that has passed", async () => {
    serveOtto({
      suggestions: {
        "brief:d1": { state: "dismissed", until: null },
        "brief:d2": { state: "snoozed", until: 1 },
      },
    });
    renderWithOtto(
      <OttoSuggestionControls
        sessionId="otto-1"
        suggestions={[suggestion(), suggestion({ id: "brief:d2", text: "Ask the Lead." })]}
      />,
    );

    expect(await screen.findByText("Dismissed")).toBeInTheDocument();
    expect(await screen.findByText("Ask the Lead.")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Do it" })).toHaveLength(1);
  });
});
