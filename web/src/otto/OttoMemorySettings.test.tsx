import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";
import { OttoMemoryGroup } from "./OttoMemorySettings";
import { renderWithOtto } from "./testUtils";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

const EMPTY_TEXT = "Nothing yet. When you tell Otto to show less of something, it appears here.";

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

function rule(overrides: Record<string, unknown> = {}) {
  return {
    id: "r1",
    text: "Less like this: Look at the red web-app build.",
    trigger_kind: "automation_failing",
    project_id: null,
    from_suggestion: "brief:d1",
    created_at: 1,
    updated_at: 1,
    ...overrides,
  };
}

/** Serves the person's rules and records each request; a write answers with the saved rule. */
function serveRules(rules: unknown[]): Request[] {
  const requests: Request[] = [];
  vi.mocked(authenticatedFetch).mockImplementation(async (url, init) => {
    const method = init?.method ?? "GET";
    const path = String(url);
    const body = init?.body
      ? (JSON.parse(String(init.body)) as Record<string, unknown>)
      : undefined;
    requests.push({ method, url: path, body });
    if (method === "GET") return json({ rules, suggestions: {} });
    if (method === "PATCH") {
      const saved = rules.find(
        (candidate) => (candidate as { id: string }).id === path.split("/").pop(),
      );
      return json({ ...(saved as object), text: body?.text });
    }
    return json({ deleted: true });
  });
  return requests;
}

function requestTo(requests: Request[], method: string, url: string) {
  return requests.find((request) => request.method === method && request.url === url);
}

afterEach(() => vi.mocked(authenticatedFetch).mockReset());

describe("What Otto knows about the person", () => {
  it("lists each rule with what it applies to", async () => {
    serveRules([
      rule(),
      rule({
        id: "r2",
        text: "Less about web-app",
        trigger_kind: null,
        project_id: "0123456789abcdef0123456789abcdef",
        from_suggestion: null,
      }),
    ]);
    renderWithOtto(<OttoMemoryGroup />);

    const rows = await screen.findAllByTestId("otto-rule");
    expect(rows).toHaveLength(2);
    expect(
      within(rows[0]).getByText("Less like this: Look at the red web-app build."),
    ).toBeVisible();
    expect(within(rows[0]).getByText("Applies to: Failing automations")).toBeVisible();
    expect(within(rows[1]).getByText("Applies to: One project")).toBeVisible();
  });

  it("says what will appear here when nothing is saved yet", async () => {
    serveRules([]);
    renderWithOtto(<OttoMemoryGroup />);

    expect(await screen.findByText(EMPTY_TEXT)).toBeInTheDocument();
  });

  it("edits a rule's text and saves it", async () => {
    const user = userEvent.setup();
    const requests = serveRules([rule()]);
    renderWithOtto(<OttoMemoryGroup />);

    await user.click(await screen.findByRole("button", { name: "Edit" }));
    const field = screen.getByRole("textbox", { name: "What Otto knows, rule 1" });
    await user.clear(field);
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    await user.type(field, "  Less about the web-app build  ");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(requestTo(requests, "PATCH", "/v1/assistant/rules/r1")?.body).toEqual({
        text: "Less about the web-app build",
      }),
    );
    expect(await screen.findByText("Less about the web-app build")).toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "What Otto knows, rule 1" })).toBeNull();
  });

  it("deletes a rule", async () => {
    const user = userEvent.setup();
    const requests = serveRules([rule()]);
    renderWithOtto(<OttoMemoryGroup />);

    await user.click(await screen.findByRole("button", { name: "Delete" }));

    expect(await screen.findByText(EMPTY_TEXT)).toBeInTheDocument();
    expect(requestTo(requests, "DELETE", "/v1/assistant/rules/r1")).toBeDefined();
  });
});
