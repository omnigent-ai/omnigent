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

function renderRules(
  search: string,
  permissionLevel = LEVEL_READ,
  extra: Partial<FactorySettings> = {},
) {
  const client = new QueryClient();
  client.setQueryData([...factoryKeys.identities(projectId), "rules"], {
    pages: [{ data: [], next_cursor: null }],
    pageParams: [null],
  });
  const tree = (current: Partial<FactorySettings>) => (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`${projectPath}?tab=rules&${search}`]}>
        <FactoryProjectRules
          projectId={projectId}
          settings={{ ...settings, permission_level: permissionLevel, ...current }}
          active
          owner={false}
          onMandate={() => undefined}
          onShare={() => undefined}
          onTeam={() => undefined}
        />
        <Location />
        <Toaster />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(tree(extra));
  // A settings refresh, as when another Manager saves; the page keeps its state.
  const refreshSettings = (changed: Partial<FactorySettings>) =>
    view.rerender(tree({ ...extra, ...changed }));
  return { client, refreshSettings };
}

const sessionDefaults = {
  host_type: "local",
  host_id: "owner-host",
  host_name: "Owner's computer",
  workspace: "/example",
  use_worktree: true,
  base_branch: "main",
  agent_id: "owner-agent",
  agent_name: "The owner's agent",
  model: "example-model",
  effort: "medium",
  can_edit: ["model", "effort"],
  unavailable: {},
};

/** The Rules page's other reads answer empty; helper-limit writes are recorded or refused. */
function serveHelperLimit(refuseNextWrite: boolean) {
  const writes: unknown[] = [];
  let refuse = refuseNextWrite;
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/factory/settings") && init?.method === "PATCH") {
      const written = JSON.parse(String(init.body));
      writes.push(written);
      if (refuse) {
        refuse = false;
        return new Response(JSON.stringify({ error: { message: "Server is busy" } }), {
          status: 500,
        });
      }
      return new Response(
        JSON.stringify({ ...settings, permission_level: LEVEL_MANAGE, ...written }),
        { status: 200 },
      );
    }
    if (url.endsWith("/factory/session-defaults")) {
      return new Response(JSON.stringify(sessionDefaults), { status: 200 });
    }
    return new Response(JSON.stringify({ data: [], next_cursor: null }), { status: 200 });
  });
  return writes;
}

// The helper limit saves only its own value: Enter and Save each send one write, a refused write
// keeps the draft, and nothing is saved while the draft is invalid.
it("saves a Manager's helper limit alone and keeps the draft when a write is refused", async () => {
  const writes = serveHelperLimit(true);
  const { client, refreshSettings } = renderRules("rules_section=advanced", LEVEL_MANAGE, {
    max_concurrent_helpers: 10,
  });
  const input = await screen.findByRole("spinbutton", { name: "Helpers per role at once" });
  const save = screen.getByRole("button", { name: "Save helper limit" });
  expect(input).toHaveValue(10);
  expect(save).toBeDisabled();

  fireEvent.change(input, { target: { value: "0" } });
  expect(screen.getByRole("alert")).toHaveTextContent("Enter a whole number from 1 to 20.");
  fireEvent.keyDown(input, { key: "Enter" });
  expect(save).toBeDisabled();
  expect(writes).toEqual([]);

  fireEvent.change(input, { target: { value: "4" } });
  fireEvent.keyDown(input, { key: "Enter" });
  expect(await screen.findByRole("alert")).toHaveTextContent("Not saved: Server is busy");
  expect(writes).toEqual([{ max_concurrent_helpers: 4 }]);
  expect(input).toHaveValue(4);

  // Another Manager saves 6 meanwhile. The unsaved draft and its refused-write error stay,
  // and the page says what changed.
  refreshSettings({ max_concurrent_helpers: 6 });
  // Re-query the field: a remount would reset the draft, which this assertion must catch.
  expect(screen.getByRole("spinbutton", { name: "Helpers per role at once" })).toHaveValue(4);
  expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Server is busy");
  expect(screen.getByText("Changed to 6 by someone else.")).toBeVisible();

  // Editing again clears the refused-write error and the notice, then the new draft saves.
  fireEvent.change(input, { target: { value: "5" } });
  expect(screen.queryByText(/Not saved: Server is busy/)).toBeNull();
  expect(screen.queryByText("Changed to 6 by someone else.")).toBeNull();
  expect(screen.getByText("Not saved yet.")).toBeVisible();

  fireEvent.click(save);
  await waitFor(() => expect(writes).toHaveLength(2));
  expect(writes[1]).toEqual({ max_concurrent_helpers: 5 });
  expect(client.getQueryData(factoryKeys.settings(projectId))).toMatchObject({
    max_concurrent_helpers: 5,
  });
});

it("hides a refused-write error once the server reports the draft's value", async () => {
  serveHelperLimit(true);
  const { refreshSettings } = renderRules("rules_section=advanced", LEVEL_MANAGE, {
    max_concurrent_helpers: 10,
  });
  const input = await screen.findByRole("spinbutton", { name: "Helpers per role at once" });
  fireEvent.change(input, { target: { value: "4" } });
  fireEvent.keyDown(input, { key: "Enter" });
  expect(await screen.findByRole("alert")).toHaveTextContent("Not saved: Server is busy");

  // Another Manager saves the same value, so the draft now matches what the server holds.
  refreshSettings({ max_concurrent_helpers: 4 });
  expect(screen.getByRole("spinbutton", { name: "Helpers per role at once" })).toHaveValue(4);
  expect(screen.queryByText(/Not saved/)).toBeNull();
  expect(screen.queryByText(/Changed to/)).toBeNull();
});

it("follows another Manager's saved limit while the draft is untouched", async () => {
  serveHelperLimit(false);
  const { refreshSettings } = renderRules("rules_section=advanced", LEVEL_MANAGE, {
    max_concurrent_helpers: 10,
  });
  const input = await screen.findByRole("spinbutton", { name: "Helpers per role at once" });
  expect(input).toHaveValue(10);

  refreshSettings({ max_concurrent_helpers: 6 });
  expect(input).toHaveValue(6);
  expect(screen.queryByText(/Changed to/)).toBeNull();
  expect(screen.queryByText("Not saved yet.")).toBeNull();
});

it("clears the notice once the draft it describes is saved", async () => {
  const writes = serveHelperLimit(false);
  const { refreshSettings } = renderRules("rules_section=advanced", LEVEL_MANAGE, {
    max_concurrent_helpers: 10,
  });
  const input = await screen.findByRole("spinbutton", { name: "Helpers per role at once" });
  fireEvent.change(input, { target: { value: "4" } });
  refreshSettings({ max_concurrent_helpers: 6 });
  expect(screen.getByText("Changed to 6 by someone else.")).toBeVisible();

  fireEvent.click(screen.getByRole("button", { name: "Save helper limit" }));
  await waitFor(() => expect(writes).toEqual([{ max_concurrent_helpers: 4 }]));
  // The server now reports the saved draft, so the notice no longer describes anything.
  refreshSettings({ max_concurrent_helpers: 4 });
  expect(input).toHaveValue(4);
  expect(screen.queryByText(/Changed to/)).toBeNull();
});

it("shows a READ member the helper limit with no field to change it", async () => {
  const writes = serveHelperLimit(false);
  renderRules("rules_section=advanced", LEVEL_READ, { max_concurrent_helpers: 10 });
  expect(
    await screen.findByText(
      "Roles are asked to run at most 10 helper sessions at once. Managers can change this.",
    ),
  ).toBeVisible();
  expect(screen.queryByRole("spinbutton", { name: "Helpers per role at once" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Save helper limit" })).toBeNull();
  expect(writes).toEqual([]);
});

it("shows no helper limit when the server omits it, so there is nothing to save", async () => {
  const writes = serveHelperLimit(false);
  renderRules("rules_section=advanced", LEVEL_MANAGE);
  await screen.findByRole("button", { name: "Save session defaults" });
  expect(screen.queryByRole("heading", { name: "Helpers per role" })).toBeNull();
  expect(screen.queryByRole("spinbutton", { name: "Helpers per role at once" })).toBeNull();
  expect(writes).toEqual([]);
});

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
