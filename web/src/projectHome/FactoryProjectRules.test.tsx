// Rules deep links must survive navigation and provide usable clipboard feedback.
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { Toaster, toast } from "sonner";
import { afterEach, expect, it, vi } from "vitest";
import { factoryKeys, type FactorySettings } from "@/lib/factoryApi";
import { LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
import { FactoryProjectRules } from "./FactoryProjectRules";

const projectId = "project-rules";
const projectPath = "/projects/Example";
const settings: FactorySettings = {
  enabled: true,
  mandate: "Example instructions",
  stages: { stages: [] },
  permission_level: LEVEL_READ,
};
const execCommandDescriptor = Object.getOwnPropertyDescriptor(document, "execCommand");

afterEach(() => {
  toast.dismiss();
  vi.unstubAllGlobals();
  if (execCommandDescriptor) {
    Object.defineProperty(document, "execCommand", execCommandDescriptor);
  } else {
    delete (document as { execCommand?: unknown }).execCommand;
  }
});

function Location() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname + location.search}</output>;
}

function renderRules(search: string, permissionLevel = LEVEL_READ) {
  const client = new QueryClient();
  client.setQueryData([...factoryKeys.identities(projectId), "rules"], {
    pages: [{ data: [], next_cursor: null }],
    pageParams: [null],
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`${projectPath}?tab=rules&${search}`]}>
        <FactoryProjectRules
          projectId={projectId}
          settings={{ ...settings, permission_level: permissionLevel }}
          active
          owner={false}
          onMandate={() => undefined}
          onShare={() => undefined}
          onTeam={() => undefined}
        />
        <Location />
        <Toaster />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

it("loads Manager session defaults only in Advanced, keeps owner fields read-only, and reloads conflicts", async () => {
  let reads = 0;
  const writes: unknown[] = [];
  let current = { model: "example-model", effort: "medium" };
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (!url.endsWith("/factory/session-defaults")) {
      return new Response(JSON.stringify({ data: [], next_cursor: null }), { status: 200 });
    }
    if (init?.method === "PATCH") {
      writes.push(JSON.parse(String(init.body)));
      if (writes.length === 1) {
        current = { model: "another-model", effort: "high" };
        return new Response(JSON.stringify({ current }), { status: 409 });
      }
      return new Response(JSON.stringify(current), { status: 403 });
    }
    reads++;
    return new Response(
      JSON.stringify({
        host_type: "local",
        host_id: "owner-host",
        host_name: "Owner's computer",
        workspace: "/example",
        use_worktree: true,
        base_branch: "main",
        agent_id: "owner-agent",
        agent_name: "The owner's agent",
        ...current,
        can_edit: ["model", "effort"],
        unavailable: {},
      }),
      { status: 200 },
    );
  });
  renderRules("rules_section=mandate", LEVEL_MANAGE);
  expect(reads).toBe(0);
  fireEvent.click(screen.getByRole("link", { name: "Advanced" }));
  const model = await screen.findByRole("textbox", { name: "Default model" });
  expect(reads).toBe(1);
  expect(screen.getByText("Owner's computer")).toBeTruthy();
  expect(screen.getByText("The owner's agent")).toBeTruthy();
  expect(screen.queryByRole("textbox", { name: "Working directory" })).toBeNull();
  fireEvent.change(model, { target: { value: "new-model" } });
  fireEvent.change(screen.getByRole("combobox", { name: "Default effort" }), {
    target: { value: "high" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Save session defaults" }));
  await screen.findByText(
    "Session defaults changed. Reload the current values before saving again.",
  );
  expect(writes).toEqual([
    { model: "new-model", effort: "high", expected: { model: "example-model", effort: "medium" } },
  ]);
  fireEvent.click(screen.getByRole("button", { name: "Reload session defaults" }));
  await waitFor(() =>
    expect((screen.getByRole("textbox", { name: "Default model" }) as HTMLInputElement).value).toBe(
      "another-model",
    ),
  );
  expect(reads).toBe(2);
  fireEvent.click(screen.getByRole("button", { name: "Save session defaults" }));
  await screen.findByText(
    "Session defaults are read-only. Manager access is required to view or change them.",
  );
  expect(screen.queryByRole("button", { name: "Save session defaults" })).toBeNull();
});

// Old bookmarks and unrelated panel state can break despite correct-looking section links.
it("opens legacy Project tools links as Advanced and preserves query parameters", () => {
  renderRules("rules_section=tools&ticket=ticket-1&chat=chat-1&filter=needs+review");
  expect(screen.getByRole("link", { name: "Advanced" })).toHaveAttribute("aria-current", "page");
  expect(screen.getByRole("heading", { name: "Advanced" })).toBeVisible();
  fireEvent.click(screen.getByRole("link", { name: "Ownership & access" }));
  expect(screen.getByRole("heading", { name: "Ownership & access" })).toBeVisible();
  fireEvent.click(screen.getByRole("link", { name: "Mandate" }));
  const url = new URL(screen.getByTestId("location").textContent!, window.location.origin);
  expect(url.pathname).toBe(projectPath);
  expect(Object.fromEntries(url.searchParams)).toEqual({
    tab: "rules",
    ticket: "ticket-1",
    chat: "chat-1",
    filter: "needs review",
  });
});

// When both clipboard paths fail, keep the recovery URL instead of claiming success.
it.each([false, true])(
  "copies the access deep link with clipboard rejection=%s",
  async (reject) => {
    let copied = "";
    if (reject) {
      Object.defineProperty(document, "execCommand", { configurable: true, value: () => false });
    }
    vi.stubGlobal("navigator", {
      clipboard: {
        async writeText(value: string) {
          if (reject) throw new Error("Clipboard permission denied");
          copied = value;
        },
      },
    });
    renderRules("rules_section=people&ticket=ticket-1&chat=chat-1");
    fireEvent.click(screen.getByRole("button", { name: "Copy URL" }));
    const message = await screen.findByText(reject ? "Couldn't copy the link" : "Link copied");
    const url = new URL(
      reject ? within(message.closest("li")!).getByText(/https?:/).textContent! : copied,
    );
    expect(url.origin).toBe(window.location.origin);
    expect(url.pathname).toBe(projectPath);
    expect(Object.fromEntries(url.searchParams)).toEqual({ tab: "rules", rules_section: "people" });
    expect(screen.queryByText(reject ? "Link copied" : "Couldn't copy the link")).toBeNull();
  },
);
