// Guards Rules navigation, settings writes, clipboard feedback, Markdown and board reader discovery.
import userEvent from "@testing-library/user-event";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import {
  defaultScheduler,
  notifyManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { flushSync } from "react-dom";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { Toaster, toast } from "sonner";
import { afterEach, expect, it, vi } from "vitest";
import type { ProjectSummary } from "@/hooks/useConversations";
import { factoryKeys, type FactorySettings } from "@/lib/factoryApi";
import { LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
import { editBoardReaders } from "./FactoryBoardReadersField";
import { FactoryProjectRules } from "./FactoryProjectRules";

const projectId = "project-rules";
const projectPath = "/projects/Example";
const settings: FactorySettings = {
  enabled: true,
  mandate: "Example instructions",
  stages: { stages: [] },
  permission_level: LEVEL_READ,
};
const identities = [
  {
    id: "orchestrator",
    name: "Lead",
    is_lead: true,
    instructions: "Coordinate this project.",
    agent_id: null,
    session_overrides: {},
    active_session_id: null,
    created_by_session_id: null,
    router: true,
    reviewer: false,
    retired: null,
  },
  {
    id: "reviewer",
    name: "Reviewer",
    is_lead: false,
    instructions: "Review changes.",
    agent_id: null,
    session_overrides: {},
    active_session_id: null,
    created_by_session_id: null,
    router: false,
    reviewer: true,
    retired: null,
  },
];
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
  const navigate = useNavigate();
  return (
    <>
      <output data-testid="location">{location.pathname + location.search}</output>
      <button type="button" onClick={() => void navigate(-1)}>
        Back once
      </button>
      <button type="button" onClick={() => void navigate(1)}>
        Forward once
      </button>
    </>
  );
}

function renderRules(
  search: string,
  permissionLevel = LEVEL_READ,
  extra: Partial<FactorySettings> = {},
  owner = false,
  ownedProjects?: ProjectSummary[],
) {
  const client = new QueryClient({ defaultOptions: { queries: { retryDelay: 0 } } });
  if (ownedProjects) client.setQueryData(["projects"], ownedProjects);
  client.setQueryData(factoryKeys.identities(projectId), {
    data: identities,
    next_cursor: null,
    router_identity_id: "orchestrator",
    reviewer_identity_id: "reviewer",
    reviewer_identity_ids: ["reviewer"],
  });
  let currentProjectId = projectId;
  let currentSettings = extra;
  let visibility = { active: true, viewActive: true };
  const tree = () => (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`${projectPath}?tab=rules&${search}`]}>
        <FactoryProjectRules
          projectId={currentProjectId}
          projectName="Example"
          settings={{ ...settings, permission_level: permissionLevel, ...currentSettings }}
          active={visibility.active}
          viewActive={visibility.viewActive}
          owner={owner}
          onMandate={() => undefined}
          onShare={() => undefined}
        />
        <Location />
        <Toaster />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(tree());
  // A settings refresh, as when another Manager saves; the page keeps its state.
  const refreshSettings = (changed: Partial<FactorySettings>, nextProjectId = currentProjectId) => {
    currentProjectId = nextProjectId;
    currentSettings = { ...extra, ...changed };
    view.rerender(tree());
  };
  const setVisibility = (active: boolean, viewActive: boolean) => {
    visibility = { active, viewActive };
    view.rerender(tree());
  };
  return { client, refreshSettings, setVisibility, unmount: view.unmount };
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

/** The Rules page's other reads answer empty; settings writes are recorded or refused. */
function serveSettings(
  refuseNextWrite: boolean,
  patchPaths?: string[],
  read?: (url: URL, init?: RequestInit) => unknown,
) {
  const writes: unknown[] = [];
  let refuse = refuseNextWrite;
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const response = await read?.(new URL(url, "http://localhost"), init);
    if (response instanceof Response) return response;
    if (response !== undefined) return Response.json(response);
    if (url.endsWith("/factory/settings") && init?.method === "PATCH") {
      const written = JSON.parse(String(init.body));
      patchPaths?.push(new URL(url, "http://localhost").pathname);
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

const fullBoardReaders = Array.from({ length: 20 }, (_, index) => String(index));

it("renders the read-only mandate as headings, lists and safe links", async () => {
  renderRules("rules_section=mandate", LEVEL_READ, {
    mandate: "## Goals\n\n- Ship safely\n- Read the `guide`\n\n[Guide](https://example.com/guide)",
  });
  const mandate = screen.getByRole("region", { name: "Mandate" });
  expect(await within(mandate).findByRole("heading", { level: 2, name: "Goals" })).toBeVisible();
  expect(
    within(mandate)
      .getAllByRole("listitem")
      .map((item) => item.textContent),
  ).toEqual(["Ship safely", "Read the guide"]);
  expect(mandate).not.toHaveTextContent("## Goals");
  expect(within(mandate).getByText("guide", { selector: "code" })).toBeVisible();
  const link = within(mandate).getByRole("link", { name: "Guide" });
  expect(link).toHaveAttribute("href", "https://example.com/guide");
  expect(link).toHaveAttribute("target", "_blank");
  expect(link).toHaveAttribute("rel", expect.stringContaining("noopener"));
});

it.each([
  [["unknown", "first"], "add", "next", ["unknown", "first", "next"]],
  [["first"], "add", "first", ["first"]],
  [["first", "unknown"], "remove", "first", ["unknown"]],
  [[], "add", projectId, []],
  [fullBoardReaders, "add", "extra", fullBoardReaders],
] as const)("edits board readers in order: %j %s %s", (readers, action, id, expected) => {
  expect(editBoardReaders([...readers], projectId, action, id)).toEqual(expected);
});

it.each([false, true])(
  "offers Factory readers and saves the full list (keep plain %s)",
  async (keepPlain) => {
    const writes = serveSettings(false);
    const { client } = renderRules(
      "rules_section=people",
      LEVEL_MANAGE,
      {
        board_readers: ["unknown", "old"],
      },
      true,
    );
    client.setQueryData(
      ["projects"],
      [
        { id: "new", name: "Design", factory_enabled: true },
        { id: "plain", name: "Notes", factory_enabled: false },
        { id: "old", name: "Old board", factory_enabled: false },
        { id: projectId, name: "Current board", factory_enabled: true },
        { id: "unconfirmed", name: "Unconfirmed board" },
      ],
    );
    fireEvent.click(await screen.findByRole("button", { name: "Edit board readers" }));
    expect(screen.getAllByText(/not a Factory project, has no Lead/i)).toHaveLength(1);
    fireEvent.pointerDown(await screen.findByRole("combobox", { name: "Add a project" }), {
      button: 0,
      pointerType: "mouse",
    });
    expect(await screen.findByRole("option", { name: "Design" })).toBeVisible();
    // A project whose Factory status the server didn't report stays offered.
    expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual([
      "Design",
      "Unconfirmed board",
    ]);
    fireEvent.click(screen.getByRole("option", { name: "Design" }));
    if (!keepPlain) fireEvent.click(screen.getByRole("button", { name: "Remove Old board" }));
    fireEvent.click(screen.getByRole("button", { name: "Save board readers" }));
    await waitFor(() =>
      expect(writes).toEqual([
        { board_readers: keepPlain ? ["unknown", "old", "new"] : ["unknown", "new"] },
      ]),
    );
  },
);

it("deduplicates owned/shared choices, excludes this board and saves a shared id", async () => {
  const reads: string[] = [];
  const writes = serveSettings(false, undefined, (url) => {
    if (url.pathname !== "/v1/factory/shared-projects") return;
    reads.push(url.search);
    if (!url.searchParams.has("after")) {
      return {
        data: [
          { id: "team", name: "First Team" },
          { id: "owned", name: "Gamma Board" },
          { id: projectId, name: "Alpha Board" },
        ],
        next_cursor: "empty",
      };
    }
    if (url.searchParams.get("after") === "empty") return { data: [], next_cursor: "last" };
    return { data: [{ id: "beta", name: "Beta Team" }], next_cursor: null };
  });
  const { client } = renderRules("rules_section=people", LEVEL_MANAGE, { board_readers: [] }, true);
  client.setQueryData(
    ["projects"],
    [
      { id: projectId, name: "Alpha Board", factory_enabled: true },
      { id: "owned", name: "Gamma Board", factory_enabled: true },
      { id: "plain", name: "Notes", factory_enabled: false },
    ],
  );
  fireEvent.click(await screen.findByRole("button", { name: "Edit board readers" }));
  fireEvent.pointerDown(await screen.findByRole("combobox", { name: "Add a project" }), {
    button: 0,
    pointerType: "mouse",
  });
  const options = await screen.findAllByRole("option");
  expect(options.map((option) => option.textContent)).toEqual([
    "Gamma Board",
    "First Team (Shared)",
    "Beta Team (Shared)",
  ]);
  for (const option of options) expect(option).not.toHaveAttribute("title");
  fireEvent.click(screen.getByRole("option", { name: "Beta Team (Shared)" }));
  fireEvent.click(screen.getByRole("button", { name: "Save board readers" }));
  await waitFor(() => expect(writes).toEqual([{ board_readers: ["beta"] }]));
  expect(reads).toEqual(["?limit=200", "?after=empty&limit=200", "?after=last&limit=200"]);
});

it.each([false, true])("caps shared pages and counts offered choices (none %s)", async (none) => {
  let requests = 0;
  serveSettings(false, undefined, (url) => {
    if (url.pathname !== "/v1/factory/shared-projects") return;
    requests++;
    return {
      data: [
        requests === 1
          ? { id: projectId, name: "Current board" }
          : requests === 2 || (none && requests > 3)
            ? { id: "owned", name: "Gamma Board" }
            : requests === 3
              ? { id: "saved", name: "Saved Team" }
              : { id: `shared-${requests}`, name: `Team ${requests}` },
      ],
      next_cursor: requests < 6 ? `page-${requests + 1}` : null,
    };
  });
  renderRules("rules_section=people", LEVEL_MANAGE, { board_readers: ["saved"] }, true, [
    { id: "owned", name: "Gamma Board", factory_enabled: true },
  ]);
  expect(await screen.findByText("Saved Team")).toBeVisible();
  expect(requests).toBe(5);
  expect(screen.queryByText(/shared projects\./)).toBeNull();
  fireEvent.click(await screen.findByRole("button", { name: "Edit board readers" }));
  const note = none
    ? "Some shared projects may not be listed."
    : "Showing the first 2 shared projects.";
  expect(await screen.findByText(note)).toBeVisible();
  fireEvent.pointerDown(screen.getByRole("combobox", { name: "Add a project" }), {
    button: 0,
    pointerType: "mouse",
  });
  expect((await screen.findAllByRole("option")).map((option) => option.textContent)).toEqual([
    "Gamma Board",
    ...(none ? [] : ["Team 4 (Shared)", "Team 5 (Shared)"]),
  ]);
  fireEvent.click(screen.getByRole("option", { name: none ? "Gamma Board" : "Team 4 (Shared)" }));
  expect(screen.getByText(none ? note : "Showing the first 1 shared project.")).toBeVisible();
  expect(requests).toBe(5);
  expect(screen.queryByRole("button", { name: "Retry loading projects" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByText(/shared projects\./)).toBeNull();
});

it.each([
  [false, false],
  [true, false],
  [false, true],
  [true, true],
])(
  "keeps Retry focused and owned choices usable after shared load fails (cached %s, Retry fails %s)",
  async (cached, retryFails) => {
    const user = userEvent.setup();
    let requests = 0;
    let finishRetry!: (response: unknown) => void;
    const retryResponse = new Promise((resolve) => {
      finishRetry = resolve;
    });
    const writes = serveSettings(false, undefined, (url) => {
      if (url.pathname !== "/v1/factory/shared-projects") return;
      requests++;
      if (cached && requests === 1)
        return { data: [{ id: "cached", name: "Cached Team" }], next_cursor: null };
      if (requests === (cached ? 2 : 1))
        return Response.json({ error: { message: "Unavailable" } }, { status: 500 });
      return retryResponse;
    });
    const { client } = renderRules(
      "rules_section=people",
      LEVEL_MANAGE,
      { board_readers: ["missing"] },
      true,
      [{ id: "owned", name: "Gamma Board", factory_enabled: true }],
    );
    fireEvent.click(await screen.findByRole("button", { name: "Edit board readers" }));
    if (cached) {
      await screen.findByRole("combobox", { name: "Add a project" });
      // A later scan can fail while the query still holds a successful window.
      await act(() =>
        client.invalidateQueries({ queryKey: ["factory-board-reader-projects", "shared"] }),
      );
    }
    await screen.findByRole("button", { name: "Retry loading projects" });
    fireEvent.pointerDown(screen.getByRole("combobox", { name: "Add a project" }), {
      button: 0,
      pointerType: "mouse",
    });
    fireEvent.click(await screen.findByRole("option", { name: "Gamma Board" }));
    expect(screen.getByRole("combobox", { name: "Could not load more projects" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Save board readers" }));
    await screen.findByRole("button", { name: "Edit board readers" });
    expect(writes).toEqual([{ board_readers: ["missing", "owned"] }]);
    expect(requests).toBe(cached ? 2 : 1);
    fireEvent.click(screen.getByRole("button", { name: "Edit board readers" }));
    const retry = screen.getByRole("button", { name: "Retry loading projects" });
    await user.click(screen.getByRole("combobox", { name: "Add a project" }));
    await user.keyboard("{Escape}");
    await user.tab();
    expect(retry).toHaveFocus();
    const alert = screen.getByRole("alert");
    const messages: string[] = [];
    const observer = new MutationObserver(() => messages.push(alert.textContent ?? ""));
    const readers = screen.getByRole("list", { name: "Board readers" });
    const readerLabels: string[] = [];
    const settledReaderLabels: string[] = [];
    const successWindowLabels: string[] = [];
    // The scheduler exposes the query-success render before Retry’s finally; deferred fetches alone batch it away.
    notifyManager.setScheduler((notify) => {
      flushSync(notify);
      const label = readers.textContent ?? "";
      const query = client.getQueryState(["factory-board-reader-projects", "shared"]);
      if (query?.fetchStatus === "fetching") readerLabels.push(label);
      else settledReaderLabels.push(label);
      if (query?.status === "success" && query.fetchStatus === "idle") {
        successWindowLabels.push(label);
      }
    });
    try {
      fireEvent.click(retry);
      expect(await screen.findByRole("combobox", { name: "Loading projects…" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Retry loading projects" })).toBe(retry);
      expect(retry).toHaveAttribute("aria-disabled", "true");
      expect(retry).not.toBeDisabled();
      expect(retry).toHaveFocus();
      readerLabels.push(readers.textContent ?? "");
      await act(async () => {
        fireEvent.click(retry);
      });
      expect(requests).toBe(cached ? 3 : 2);
      expect(retry).toHaveFocus();
      expect(alert).toHaveTextContent("Loading shared projects…");
      observer.observe(alert, { childList: true, characterData: true, subtree: true });
      finishRetry(
        retryFails
          ? Response.json({ error: { message: "Still unavailable" } }, { status: 500 })
          : { data: [], next_cursor: null },
      );
      if (retryFails) {
        await waitFor(() =>
          expect(screen.getByRole("alert")).toHaveTextContent(
            "Could not load shared projects. Still unavailable",
          ),
        );
        expect(screen.getByRole("alert")).not.toHaveTextContent("Loading shared projects…");
        expect(
          screen.queryByRole("combobox", { name: "Loading projects…" }),
        ).not.toBeInTheDocument();
        // The error renders before Retry's own state clears.
        await waitFor(() => expect(retry).toHaveAttribute("aria-disabled", "false"));
        expect(retry).toBeEnabled();
        expect(retry).toHaveFocus();
        const picker = screen.getByRole("combobox", { name: "Add a project" });
        expect(picker).toBeEnabled();
        fireEvent.pointerDown(picker, { button: 0, pointerType: "mouse" });
        expect(await screen.findByRole("option", { name: "Gamma Board" })).toBeVisible();
        fireEvent.click(screen.getByRole("option", { name: "Gamma Board" }));
        expect(screen.getByRole("button", { name: "Remove Gamma Board" })).toBeVisible();
      } else {
        await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
        expect(screen.queryByRole("button", { name: "Retry loading projects" })).toBeNull();
        expect(screen.getByRole("combobox", { name: "Add a project" })).toBeEnabled();
        expect(messages.join("\n")).not.toContain("Could not load shared projects");
        expect(successWindowLabels).not.toHaveLength(0);
        expect(successWindowLabels[0]).toContain("Loading project name…");
        expect(successWindowLabels[0]).not.toContain("Unavailable project");
        expect([...readerLabels, ...settledReaderLabels].join("\n")).not.toContain(
          "(name not loaded)",
        );
        expect(screen.getByText("Unavailable project")).toBeVisible();
      }
      expect(readerLabels).not.toHaveLength(0);
      for (const label of readerLabels) {
        expect(label).not.toContain("(name not loaded)");
        expect(label).toContain("Loading project name…");
      }
    } finally {
      notifyManager.setScheduler(defaultScheduler);
      observer.disconnect();
    }
    expect(requests).toBe(cached ? 3 : 2);
  },
);

it.each([
  [
    "is loading",
    "loading",
    "Loading project name…",
    "Remove Loading project name… (project)",
    false,
  ],
  ["fails", "failed", "project (name not loaded)", "Remove project (name not loaded)", false],
  [
    "is truncated",
    "truncated",
    "project (name not loaded)",
    "Remove project (name not loaded)",
    false,
  ],
  [
    "succeeds without that project",
    "unavailable",
    "Unavailable project",
    "Remove Unavailable project (project)",
    true,
  ],
] as const)(
  "keeps unresolved readers identifiable while the scan %s in read and edit mode",
  async (_scan, state, label, removeLabel, expectUnavailable) => {
    let requests = 0;
    let finishScan!: () => void;
    const pending = new Promise<void>((resolve) => {
      finishScan = resolve;
    });
    serveSettings(false, undefined, async (url) => {
      if (url.pathname !== "/v1/factory/shared-projects") return;
      requests++;
      if (state === "loading") await pending;
      if (state === "failed")
        return Response.json({ error: { message: "Unavailable" } }, { status: 500 });
      return { data: [], next_cursor: state === "truncated" ? `page-${requests + 1}` : null };
    });
    const id = "project";
    renderRules("rules_section=people", LEVEL_MANAGE, { board_readers: [id] }, true);
    await screen.findByText(label);
    for (const edit of [false, true]) {
      if (edit) fireEvent.click(screen.getByRole("button", { name: "Edit board readers" }));
      const list = screen.getByRole("list", { name: "Board readers" });
      const readerLabel = within(list).getByText(label);
      expect(readerLabel).toBeVisible();
      if (state === "loading" && !edit) {
        // jsdom has no text layout, so classes guard wrapping here.
        expect(readerLabel).toHaveClass("break-words", "whitespace-normal");
        expect(readerLabel).not.toHaveClass("truncate");
        expect(list.querySelector("[title]")).toBeNull();
      }
      if (expectUnavailable) {
        expect(within(list).getByText("Unavailable project")).toBeInTheDocument();
      } else {
        expect(within(list).queryByText("Unavailable project")).not.toBeInTheDocument();
      }
      expect(within(list).getByText(id)).not.toBeVisible();
      fireEvent.click(within(list).getByText("Project ID"));
      expect(within(list).getByText(id)).toBeVisible();
      if (edit) {
        expect(within(list).getByRole("button", { name: removeLabel })).toBeEnabled();
      }
    }
    expect(requests).toBe(state === "truncated" ? 5 : 1);
    if (state === "loading") await act(async () => finishScan());
  },
);

it("keeps unavailable reader labels stable and the picker usable during a background shared-project refetch", async () => {
  let requests = 0;
  let finishScan!: () => void;
  const pending = new Promise<void>((resolve) => {
    finishScan = resolve;
  });
  serveSettings(false, undefined, async (url) => {
    if (url.pathname !== "/v1/factory/shared-projects") return;
    requests++;
    if (requests > 1) await pending;
    return { data: [{ id: "shared", name: "Shared Team" }], next_cursor: null };
  });
  const { client } = renderRules(
    "rules_section=people",
    LEVEL_MANAGE,
    { board_readers: ["missing"] },
    true,
    [{ id: "owned", name: "Gamma Board", factory_enabled: true }],
  );
  const readers = screen.getByRole("list", { name: "Board readers" });
  expect(await within(readers).findByText("Unavailable project")).toBeVisible();
  let refresh!: Promise<void>;
  act(() => {
    refresh = client.invalidateQueries({ queryKey: ["factory-board-reader-projects", "shared"] });
  });
  await waitFor(() => expect(requests).toBe(2));
  expect(within(readers).getByText("Unavailable project")).toBeVisible();
  expect(within(readers).queryByText("Loading project name…")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Edit board readers" }));
  const picker = screen.getByRole("combobox", { name: "Add a project" });
  expect(
    screen.getByRole("button", { name: "Remove Unavailable project (missing)" }),
  ).toBeEnabled();
  expect(picker).toBeEnabled();
  expect(picker).toHaveAccessibleName("Add a project");
  expect(screen.queryByRole("combobox", { name: "Loading projects…" })).toBeNull();
  fireEvent.pointerDown(picker, { button: 0, pointerType: "mouse" });
  expect((await screen.findAllByRole("option")).map((option) => option.textContent)).toEqual([
    "Gamma Board",
    "Shared Team (Shared)",
  ]);
  fireEvent.click(screen.getByRole("option", { name: "Shared Team (Shared)" }));
  expect(screen.getByRole("button", { name: "Remove Shared Team" })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  await screen.findByRole("button", { name: "Edit board readers" });
  expect(
    within(screen.getByRole("list", { name: "Board readers" })).getByText("Unavailable project"),
  ).toBeVisible();
  expect(screen.queryByText("Loading project name…")).toBeNull();
  await act(async () => {
    finishScan();
    await refresh;
  });
  expect(requests).toBe(2);
});

it("passes the query signal to the shared request and aborts it on unmount", async () => {
  let signal: AbortSignal | null | undefined;
  let requests = 0;
  serveSettings(false, undefined, (url, init) => {
    if (url.pathname !== "/v1/factory/shared-projects") return;
    requests++;
    signal = init?.signal;
    return new Promise((_resolve, reject) => {
      signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")), {
        once: true,
      });
    });
  });
  const { unmount } = renderRules(
    "rules_section=people",
    LEVEL_MANAGE,
    { board_readers: ["shared-reader"] },
    true,
  );
  await waitFor(() => expect(signal).toBeInstanceOf(AbortSignal));
  expect(signal?.aborted).toBe(false);
  unmount();
  expect(signal?.aborted).toBe(true);
  expect(requests).toBe(1);
});

it.each(["owned", "shared", "unavailable"] as const)(
  "names a saved %s reader on a fresh mount and fetches only missing names",
  async (ownership) => {
    const reader = {
      id: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      name:
        ownership === "shared"
          ? "Beta Team"
          : ownership === "owned"
            ? "Gamma Board"
            : "Unavailable project",
      factory_enabled: true,
    };
    const sharedReads: string[] = [];
    const personId = "reader@example.com";
    serveSettings(false, undefined, (url) => {
      if (ownership === "owned" && url.pathname.endsWith("/shares"))
        return {
          data: [{ user_id: personId, level: "viewer", factory_enabled: true }],
          next_cursor: null,
        };
      if (url.pathname !== "/v1/factory/shared-projects") return;
      sharedReads.push(url.search);
      return { data: ownership === "unavailable" ? [] : [reader], next_cursor: null };
    });
    const { setVisibility } = renderRules(
      "rules_section=mandate",
      LEVEL_MANAGE,
      { board_readers: [reader.id] },
      true,
      [
        { id: projectId, name: "Alpha Board", factory_enabled: true },
        ...(ownership === "owned" ? [reader] : []),
      ],
    );
    await screen.findByRole("region", { name: "Mandate" });
    expect(sharedReads).toEqual([]);
    setVisibility(false, true);
    fireEvent.click(screen.getByRole("link", { name: "Ownership & access" }));
    await screen.findByRole("heading", { name: "Ownership & access" });
    expect(sharedReads).toEqual([]);
    setVisibility(true, true);
    const list = await screen.findByRole("list", { name: "Board readers" });
    expect(await within(list).findByText(reader.name)).toBeVisible();
    expect(list.querySelector("[title]")).toBeNull();
    if (ownership === "owned") {
      const people = await screen.findByRole("list", { name: "People with access" });
      expect(within(people).getByText(personId)).toHaveAttribute("title", personId);
    }
    if (ownership === "unavailable") {
      expect(within(list).getByText(reader.id)).not.toBeVisible();
      fireEvent.click(within(list).getByText("Project ID"));
      expect(within(list).getByText(reader.id)).toBeVisible();
    }
    expect(screen.queryByRole("button", { name: "Save board readers" })).toBeNull();
    expect(sharedReads).toEqual(ownership === "owned" ? [] : ["?limit=200"]);
  },
);

it("drops the board reader draft when switching projects and saves only the new list", async () => {
  const paths: string[] = [];
  const writes = serveSettings(false, paths);
  const { refreshSettings } = renderRules(
    "rules_section=people",
    LEVEL_MANAGE,
    { board_readers: ["first", "old"] },
    true,
  );
  fireEvent.click(await screen.findByRole("button", { name: "Edit board readers" }));
  fireEvent.click(screen.getByRole("button", { name: "Remove Unavailable project (old)" }));
  refreshSettings({ board_readers: ["second", "other"] }, "next-project");
  expect(screen.queryByRole("button", { name: "Save board readers" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Edit board readers" }));
  fireEvent.click(screen.getByRole("button", { name: "Remove Unavailable project (other)" }));
  fireEvent.click(screen.getByRole("button", { name: "Save board readers" }));
  await waitFor(() => expect(writes).toEqual([{ board_readers: ["second"] }]));
  expect(paths).toEqual(["/v1/projects/next-project/factory/settings"]);
});

it("keeps a refused board reader draft so the owner can retry clearing the list", async () => {
  const writes = serveSettings(true);
  const { client } = renderRules(
    "rules_section=people",
    LEVEL_MANAGE,
    { board_readers: ["old"] },
    true,
  );
  fireEvent.click(await screen.findByRole("button", { name: "Edit board readers" }));
  fireEvent.click(screen.getByRole("button", { name: "Remove Unavailable project (old)" }));
  const save = screen.getByRole("button", { name: "Save board readers" });
  fireEvent.click(save);
  expect(await screen.findByRole("alert")).toHaveTextContent("Server is busy");
  expect(screen.getByText("Board readers: 0 of 20")).toBeVisible();
  fireEvent.click(save);
  await screen.findByRole("button", { name: "Edit board readers" });
  expect(writes).toEqual([{ board_readers: [] }, { board_readers: [] }]);
  expect(client.getQueryData(factoryKeys.settings(projectId))).toMatchObject({ board_readers: [] });
});

it.each([false, true])("requires ownership and a board readers list (owner %s)", async (owner) => {
  serveSettings(false);
  renderRules("rules_section=people", LEVEL_MANAGE, owner ? {} : { board_readers: ["old"] }, owner);
  await screen.findByRole("heading", { name: "Ownership & access" });
  expect(screen.queryByRole("button", { name: "Edit board readers" })).toBeNull();
  if (owner) expect(screen.getByText("Board readers: Not available yet")).toBeVisible();
  else expect(screen.queryByText(/Board readers:/)).toBeNull();
});

// The helper limit saves only its own value: Enter and Save each send one write, a refused write
// keeps the draft, and nothing is saved while the draft is invalid.
it("saves a Manager's helper limit alone and keeps the draft when a write is refused", async () => {
  const writes = serveSettings(true);
  const { client, refreshSettings } = renderRules("rules_section=advanced", LEVEL_MANAGE, {
    max_concurrent_helpers: 10,
  });
  const input = await screen.findByRole("spinbutton", { name: "Helpers per role at once" });
  const save = screen.getByRole("button", { name: "Save helper limit" });
  expect(input).toHaveValue(10);
  expect(save).toBeDisabled();

  fireEvent.change(input, { target: { value: "0" } });
  expect(screen.getByRole("alert")).toHaveTextContent("Enter a whole number from 1 to 1000.");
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
  serveSettings(true);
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
  serveSettings(false);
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
  const writes = serveSettings(false);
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
  const writes = serveSettings(false);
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
  const writes = serveSettings(false);
  renderRules("rules_section=advanced", LEVEL_MANAGE);
  await screen.findByRole("button", { name: "Save session defaults" });
  expect(screen.queryByRole("heading", { name: "Helpers per role" })).toBeNull();
  expect(screen.queryByRole("spinbutton", { name: "Helpers per role at once" })).toBeNull();
  expect(writes).toEqual([]);
});

/** Opens an app `Select` by its label and picks the named option. */
async function pick(label: string, option: string) {
  fireEvent.pointerDown(screen.getByRole("combobox", { name: label }), {
    button: 0,
    pointerType: "mouse",
  });
  fireEvent.click(await screen.findByRole("option", { name: option }));
}

/** Answers the agent catalog with the owner's Claude Code agent; other reads answer empty. */
function serveAgentCatalog(url: string) {
  if (!url.includes("/v1/agents")) return null;
  return new Response(
    JSON.stringify({
      data: [{ id: "owner-agent", name: "claude-native-ui", harness: "claude-native" }],
      has_more: false,
    }),
    { status: 200 },
  );
}

it("refreshes clean session defaults on reopen without replacing a draft", async () => {
  let reads = 0;
  let current = { model: "example-model", effort: "medium" };
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const url = String(input);
    const catalog = serveAgentCatalog(url);
    if (catalog) return catalog;
    if (url.endsWith("/factory/session-defaults")) {
      reads++;
      return new Response(JSON.stringify({ ...sessionDefaults, ...current }), { status: 200 });
    }
    return new Response(JSON.stringify({ data: [], next_cursor: null }), { status: 200 });
  });
  const { client } = renderRules("rules_section=mandate", LEVEL_MANAGE);

  fireEvent.click(screen.getByRole("link", { name: "Advanced" }));
  expect(await screen.findByRole("combobox", { name: "Default model" })).toHaveTextContent(
    "example-model",
  );
  expect(reads).toBe(1);

  fireEvent.click(screen.getByRole("link", { name: "Mandate" }));
  current = { model: "remote-model", effort: "high" };
  expect(reads).toBe(1);
  fireEvent.click(screen.getByRole("link", { name: "Advanced" }));
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "Default model" })).toHaveTextContent(
      "remote-model",
    ),
  );
  expect(reads).toBe(2);

  await pick("Default model", "Agent default");
  fireEvent.click(screen.getByRole("link", { name: "Mandate" }));
  current = { model: "newer-remote-model", effort: "low" };
  expect(reads).toBe(2);
  fireEvent.click(screen.getByRole("link", { name: "Advanced" }));
  await waitFor(() => expect(reads).toBe(3));
  await waitFor(() =>
    expect(client.getQueryState(["factory", projectId, "session-defaults"])?.fetchStatus).toBe(
      "idle",
    ),
  );
  expect(screen.getByRole("combobox", { name: "Default model" })).toHaveTextContent(
    "Agent default",
  );
  expect(screen.getByRole("combobox", { name: "Default effort" })).toHaveTextContent("High");
});

it("loads Manager session defaults only in Advanced, keeps owner fields read-only, and reloads conflicts", async () => {
  let reads = 0;
  const writes: unknown[] = [];
  let current = { model: "example-model", effort: "medium" };
  let failReload = false;
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const catalog = serveAgentCatalog(url);
    if (catalog) return catalog;
    if (!url.endsWith("/factory/session-defaults")) {
      return new Response(JSON.stringify({ data: [], next_cursor: null }), { status: 200 });
    }
    if (init?.method === "PATCH") {
      writes.push(JSON.parse(String(init.body)));
      if (writes.length === 1) {
        current = { model: "another-model", effort: "high" };
        failReload = true;
        return new Response(JSON.stringify({ current }), { status: 409 });
      }
      return new Response(JSON.stringify(current), { status: 403 });
    }
    reads++;
    if (failReload) {
      failReload = false;
      return new Response(JSON.stringify({ detail: "Reload failed" }), { status: 500 });
    }
    return new Response(JSON.stringify({ ...sessionDefaults, ...current }), { status: 200 });
  });
  const { client } = renderRules("rules_section=mandate", LEVEL_MANAGE);
  expect(reads).toBe(0);
  fireEvent.click(screen.getByRole("link", { name: "Advanced" }));
  const model = await screen.findByRole("combobox", { name: "Default model" });
  expect(reads).toBe(1);
  expect(screen.getByText("Owner's computer")).toBeTruthy();
  expect(screen.getByText("The owner's agent")).toBeTruthy();
  expect(screen.queryByRole("textbox", { name: "Working directory" })).toBeNull();
  // A saved model the agent's list doesn't offer still shows as the current choice.
  expect(model.textContent).toContain("example-model");
  fireEvent.pointerDown(model, { button: 0, pointerType: "mouse" });
  await screen.findByRole("option", { name: "Opus" });
  expect(screen.getByRole("option", { name: "example-model" })).toBeTruthy();
  fireEvent.click(screen.getByRole("option", { name: "Opus" }));
  // Effort lists only the levels the agent's harness supports.
  fireEvent.pointerDown(screen.getByRole("combobox", { name: "Default effort" }), {
    button: 0,
    pointerType: "mouse",
  });
  await screen.findByRole("option", { name: "High" });
  expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual([
    "Agent default",
    "Low",
    "Medium",
    "High",
    "xHigh",
    "Max",
  ]);
  fireEvent.click(screen.getByRole("option", { name: "High" }));
  fireEvent.click(screen.getByRole("button", { name: "Save session defaults" }));
  await screen.findByText(
    "Session defaults changed. Reload the current values before saving again.",
  );
  expect(writes).toEqual([
    { model: "opus", effort: "high", expected: { model: "example-model", effort: "medium" } },
  ]);
  fireEvent.click(screen.getByRole("link", { name: "Mandate" }));
  expect(reads).toBe(1);
  fireEvent.click(screen.getByRole("link", { name: "Advanced" }));
  await waitFor(() => expect(reads).toBe(2));
  await waitFor(() =>
    expect(client.getQueryState(["factory", projectId, "session-defaults"])?.fetchStatus).toBe(
      "idle",
    ),
  );
  expect(screen.getByRole("button", { name: "Reload session defaults" })).toBeVisible();
  expect(
    screen.getByText("Session defaults changed. Reload the current values before saving again."),
  ).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Default model" })).toHaveTextContent("Opus");
  expect(screen.getByRole("combobox", { name: "Default effort" })).toHaveTextContent("High");
  fireEvent.click(screen.getByRole("button", { name: "Reload session defaults" }));
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "Default model" }).textContent).toContain(
      "another-model",
    ),
  );
  expect(reads).toBe(3);
  await pick("Default model", "Agent default");
  fireEvent.click(screen.getByRole("button", { name: "Save session defaults" }));
  await screen.findByText(
    "Session defaults are read-only. Manager access is required to view or change them.",
  );
  expect(writes[1]).toEqual({
    model: null,
    effort: "high",
    expected: { model: "another-model", effort: "high" },
  });
  expect(screen.queryByRole("button", { name: "Save session defaults" })).toBeNull();
});

it("adopts a saved baseline but requires reload when its verification read fails", async () => {
  let reads = 0;
  let failVerification = false;
  let current: { model: string | null; effort: string | null } = {
    model: "example-model",
    effort: "medium",
  };
  const writes: unknown[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const catalog = serveAgentCatalog(url);
    if (catalog) return catalog;
    if (!url.endsWith("/factory/session-defaults")) {
      return new Response(JSON.stringify({ data: [], next_cursor: null }), { status: 200 });
    }
    if (init?.method === "PATCH") {
      writes.push(JSON.parse(String(init.body)));
      failVerification = true;
      current = { model: "confirmed-model", effort: "medium" };
      return new Response(JSON.stringify(current), { status: 200 });
    }
    reads++;
    if (failVerification) {
      failVerification = false;
      return new Response(JSON.stringify({ detail: "Reload failed" }), { status: 500 });
    }
    return new Response(JSON.stringify({ ...sessionDefaults, ...current }), { status: 200 });
  });
  renderRules("rules_section=advanced", LEVEL_MANAGE);
  await screen.findByRole("combobox", { name: "Default model" });
  await pick("Default model", "Agent default");
  await pick("Default effort", "High");
  fireEvent.click(screen.getByRole("button", { name: "Save session defaults" }));
  expect(
    await screen.findByText("Saved, but couldn't reload session defaults. Reload to continue."),
  ).toBeVisible();
  expect(writes).toEqual([
    { model: null, effort: "high", expected: { model: "example-model", effort: "medium" } },
  ]);
  expect(screen.getByRole("combobox", { name: "Default model" })).toHaveTextContent(
    "confirmed-model",
  );
  expect(screen.getByRole("combobox", { name: "Default effort" })).toHaveTextContent("Medium");
  fireEvent.click(screen.getByRole("button", { name: "Reload session defaults" }));
  await waitFor(() => expect(screen.queryByText(/couldn't reload session defaults/)).toBeNull());
  expect(screen.getByRole("button", { name: "Save session defaults" })).toBeVisible();
  expect(reads).toBe(3);
});

/** Serves session defaults with *extra*, records writes, and lists no agents to this Manager. */
function serveDefaultsWithoutCatalog(extra: Record<string, unknown>) {
  const writes: unknown[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/factory/session-defaults")) {
      if (init?.method === "PATCH") {
        writes.push(JSON.parse(String(init.body)));
        return new Response(JSON.stringify({ model: null, effort: "ultra" }), { status: 200 });
      }
      return new Response(JSON.stringify({ ...sessionDefaults, ...extra }), { status: 200 });
    }
    return new Response(JSON.stringify({ data: [], next_cursor: null, has_more: false }), {
      status: 200,
    });
  });
  return writes;
}

it.each([
  ["claude-native-ui", "Claude Code", "claude"],
  ["codex-native-ui", "Codex", "codex"],
  ["claude-native-ui (fork first) (switch second)", "Claude Code", "claude"],
  ["custom_agent", "custom_agent", null],
  ["custom_agent (fork first)", "custom_agent (fork first)", null],
  [null, "Not configured", null],
] as const)("shows the saved agent's name and product icon for %s", async (name, label, icon) => {
  serveDefaultsWithoutCatalog({ agent_name: name, harness: "claude-native" });
  renderRules("rules_section=advanced", LEVEL_MANAGE);
  const agent = await screen.findByText(label);
  const field = agent.closest("dd")!;
  expect(field).toHaveTextContent(label);
  expect(
    field.querySelector("[data-harness-icon]")?.getAttribute("data-harness-icon") ?? null,
  ).toBe(icon);
  if (name && name !== label) expect(field).not.toHaveTextContent(name);
});

it("offers the owner's agent's choices to a Manager whose catalog doesn't list it", async () => {
  serveDefaultsWithoutCatalog({ harness: "claude-native" });
  renderRules("rules_section=mandate", LEVEL_MANAGE);
  fireEvent.click(screen.getByRole("link", { name: "Advanced" }));
  fireEvent.pointerDown(await screen.findByRole("combobox", { name: "Default model" }), {
    button: 0,
    pointerType: "mouse",
  });
  expect(await screen.findByRole("option", { name: "Opus" })).toBeTruthy();
});

it.each([null, "claude-sdk"])(
  "keeps every level and a saved one when the agent's levels are unknown (%s)",
  async (harness) => {
    const writes = serveDefaultsWithoutCatalog({ effort: "ultra", harness });
    renderRules("rules_section=mandate", LEVEL_MANAGE);
    fireEvent.click(screen.getByRole("link", { name: "Advanced" }));
    await screen.findByRole("combobox", { name: "Default model" });
    fireEvent.pointerDown(screen.getByRole("combobox", { name: "Default effort" }), {
      button: 0,
      pointerType: "mouse",
    });
    await screen.findByRole("option", { name: "High" });
    expect(screen.getAllByRole("option")).toHaveLength(9);
    fireEvent.keyDown(screen.getByRole("listbox"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    await pick("Default model", "Agent default");
    fireEvent.click(screen.getByRole("button", { name: "Save session defaults" }));
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toEqual({
      model: null,
      effort: "ultra",
      expected: { model: "example-model", effort: "ultra" },
    });
  },
);

/** Serves a Codex project on the viewer's own host, whose catalog has a model without effort. */
function serveCodexCatalog() {
  const writes: unknown[] = [];
  const levels = (...efforts: string[]) => efforts.map((reasoningEffort) => ({ reasoningEffort }));
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/factory/session-defaults")) {
      if (init?.method === "PATCH") {
        writes.push(JSON.parse(String(init.body)));
        return new Response(JSON.stringify({ model: null, effort: null }), { status: 200 });
      }
      const body = {
        ...sessionDefaults,
        model: "gpt-full",
        effort: "high",
        harness: "codex-native",
      };
      return new Response(JSON.stringify(body), { status: 200 });
    }
    if (url.includes("/model-options")) {
      const models = [
        {
          id: "gpt-full",
          displayName: "GPT full",
          supportedReasoningEfforts: levels("low", "high"),
        },
        { id: "gpt-plain", displayName: "GPT plain", supportedReasoningEfforts: [] },
      ];
      return new Response(JSON.stringify({ models }), { status: 200 });
    }
    if (url.endsWith("/v1/hosts")) {
      const hosts = [
        { host_id: "owner-host", name: "Owner's computer", owner: "o", status: "online" },
      ];
      return new Response(JSON.stringify({ hosts }), { status: 200 });
    }
    return new Response(JSON.stringify({ data: [], next_cursor: null, has_more: false }), {
      status: 200,
    });
  });
  return writes;
}

// A model whose catalog row lists no effort must save the same result in either order.
it.each(["effort first", "model first"])(
  "offers and saves no effort for a model without levels (%s)",
  async (order) => {
    const writes = serveCodexCatalog();
    renderRules("rules_section=mandate", LEVEL_MANAGE);
    fireEvent.click(screen.getByRole("link", { name: "Advanced" }));
    const effort = await screen.findByRole("combobox", { name: "Default effort" });
    await waitFor(() => expect(effort.textContent).toContain("High"));
    fireEvent.pointerDown(screen.getByRole("combobox", { name: "Default model" }), {
      button: 0,
      pointerType: "mouse",
    });
    await screen.findByRole("option", { name: "GPT plain" });
    fireEvent.keyDown(screen.getByRole("listbox"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    if (order === "effort first") await pick("Default effort", "Low");
    await pick("Default model", "GPT plain");
    fireEvent.pointerDown(screen.getByRole("combobox", { name: "Default effort" }), {
      button: 0,
      pointerType: "mouse",
    });
    await screen.findByRole("listbox");
    expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual([
      "Agent default",
    ]);
    fireEvent.keyDown(screen.getByRole("listbox"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Save session defaults" }));
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toEqual({
      model: "gpt-plain",
      effort: null,
      expected: { model: "gpt-full", effort: "high" },
    });
  },
);

it("shows session defaults with no editable field to a session that may not change them", async () => {
  serveDefaultsWithoutCatalog({ can_edit: [] });
  renderRules("rules_section=mandate", LEVEL_MANAGE);
  fireEvent.click(screen.getByRole("link", { name: "Advanced" }));
  const model = await screen.findByRole("combobox", { name: "Default model" });
  expect((model as HTMLButtonElement).disabled).toBe(true);
  expect(
    (screen.getByRole("combobox", { name: "Default effort" }) as HTMLButtonElement).disabled,
  ).toBe(true);
  expect(
    (screen.getByRole("button", { name: "Save session defaults" }) as HTMLButtonElement).disabled,
  ).toBe(true);
});

// Old bookmarks and unrelated panel state can break despite correct-looking section links.
it("opens legacy Project tools links as Advanced and preserves query parameters", () => {
  renderRules("rules_section=tools&ticket=ticket-1&chat=chat-1&filter=needs+review");
  expect(screen.getByRole("link", { name: "Advanced" })).toHaveAttribute("aria-current", "page");
  expect(screen.getByRole("heading", { name: "Advanced" })).toBeVisible();
  fireEvent.click(screen.getByRole("link", { name: "Ownership & access" }));
  expect(screen.getByRole("heading", { name: "Ownership & access" })).toBeVisible();
  const sectionLinks = within(screen.getByRole("navigation", { name: "Config sections" }));
  expect(sectionLinks.getByRole("link", { name: "Ownership & access" })).toHaveAttribute(
    "aria-current",
    "page",
  );
  for (const link of sectionLinks.getAllByRole("link")) {
    expect(link).toHaveClass(
      "h-8",
      "shrink-0",
      "items-center",
      "py-1.5",
      "text-sm",
      "leading-5",
      "whitespace-nowrap",
    );
  }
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

// The Team editor is a normal Rules section: its role selection is history-backed while
// project and unrelated query state survive each selection.
it("opens Agent teams at a direct member URL and restores selections with history", async () => {
  renderRules(
    "rules_section=team&team_member=reviewer&section=insights&projectId=project-rules&filter=needs+review",
  );
  expect(screen.getByRole("link", { name: "Agent teams" })).toHaveAttribute("aria-current", "page");
  const heading = screen.getByRole("heading", { name: "Agent teams" });
  expect(heading).toBeVisible();
  expect(heading).not.toHaveFocus();
  expect(await screen.findByRole("heading", { name: "Reviewer" })).toBeVisible();

  fireEvent.click(
    within(screen.getByRole("navigation", { name: "Team" })).getByRole("button", {
      name: "Routing",
    }),
  );
  expect(screen.getByRole("heading", { name: "Routing" })).toBeVisible();
  let url = new URL(screen.getByTestId("location").textContent!, window.location.origin);
  expect(Object.fromEntries(url.searchParams)).toMatchObject({
    tab: "rules",
    rules_section: "team",
    team_member: "routing",
    section: "insights",
    projectId: "project-rules",
    filter: "needs review",
  });

  fireEvent.click(screen.getByRole("button", { name: "Back once" }));
  expect(await screen.findByRole("heading", { name: "Reviewer" })).toBeVisible();
  url = new URL(screen.getByTestId("location").textContent!, window.location.origin);
  expect(url.searchParams.get("team_member")).toBe("reviewer");
  fireEvent.click(screen.getByRole("button", { name: "Forward once" }));
  expect(await screen.findByRole("heading", { name: "Routing" })).toBeVisible();
});

it("lets a read-only user open Routing from the Agent teams summary", async () => {
  renderRules("rules_section=approvals", LEVEL_READ);
  expect(screen.queryByText(/^Router:/)).toBeNull();
  fireEvent.click(await screen.findByRole("link", { name: "Agent teams" }));
  expect(await screen.findByText(/^Router:/)).toBeVisible();
  fireEvent.click(
    within(await screen.findByRole("navigation", { name: "Team" })).getByRole("button", {
      name: "Routing",
    }),
  );
  expect(await screen.findByRole("heading", { name: "Routing" })).toBeVisible();
  expect(screen.getByTestId("location")).toHaveTextContent(
    "tab=rules&rules_section=team&team_member=routing",
  );
});

it("replaces a created member's URL while a phone panel covers the Rules page", async () => {
  let finishCreate: () => void = () => undefined;
  const pendingCreate = new Promise<void>((resolve) => {
    finishCreate = resolve;
  });
  let createStarted = false;
  let createdOnServer = false;
  let proposalReads = 0;
  const created = {
    id: "created-member",
    name: "Builder",
    is_lead: false,
    instructions: "Build what's planned.",
    agent_id: null,
    session_overrides: {},
    active_session_id: null,
    created_by_session_id: null,
    router: false,
    reviewer: false,
    retired: null,
  };
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/identities") && init?.method === "POST") {
      createStarted = true;
      await pendingCreate;
      createdOnServer = true;
      return new Response(JSON.stringify(created), { status: 201 });
    }
    if (url.endsWith("/identities")) {
      return new Response(
        JSON.stringify({
          data: createdOnServer ? [...identities, created] : identities,
          next_cursor: null,
          router_identity_id: null,
          reviewer_identity_id: null,
        }),
        { status: 200 },
      );
    }
    if (url.endsWith("/factory/session-defaults")) {
      return new Response(JSON.stringify(sessionDefaults), { status: 200 });
    }
    if (url.endsWith("/factory/mandate-proposals")) {
      proposalReads += 1;
      return new Response(JSON.stringify({ items: [], next_cursor: null }), { status: 200 });
    }
    return new Response(JSON.stringify({ data: [], next_cursor: null }), { status: 200 });
  });

  const { client, setVisibility } = renderRules("rules_section=team", LEVEL_MANAGE);
  await act(() =>
    client.invalidateQueries({
      queryKey: factoryKeys.mandateProposals(projectId),
      exact: true,
    }),
  );
  expect(proposalReads).toBe(0);
  fireEvent.click(
    within(screen.getByRole("navigation", { name: "Team" })).getByRole("button", {
      name: "New team member",
    }),
  );
  fireEvent.change(screen.getByRole("textbox", { name: "Name" }), {
    target: { value: created.name },
  });
  fireEvent.change(screen.getByRole("textbox", { name: "Instructions" }), {
    target: { value: created.instructions },
  });
  fireEvent.click(screen.getByRole("button", { name: "Add member" }));
  await waitFor(() => expect(createStarted).toBe(true));

  // The Rules view remains selected while a phone panel temporarily covers its main area.
  setVisibility(false, true);
  await act(async () => {
    finishCreate();
    await pendingCreate;
  });

  await waitFor(() => {
    const url = new URL(screen.getByTestId("location").textContent!, window.location.origin);
    expect(url.searchParams.get("team_member")).toBe(created.id);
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

it.each([true, false])(
  "uses creator controls for Manager board readers (%s)",
  async (creator_controls) => {
    const writes = serveSettings(false);
    renderRules("rules_section=people", LEVEL_MANAGE, { creator_controls, board_readers: ["old"] });
    await screen.findByRole("heading", { name: "Ownership & access" });
    if (!creator_controls) {
      expect(screen.queryByRole("button", { name: "Edit board readers" })).toBeNull();
      return;
    }
    fireEvent.click(await screen.findByRole("button", { name: "Edit board readers" }));
    fireEvent.click(screen.getByRole("button", { name: /Remove/ }));
    fireEvent.click(screen.getByRole("button", { name: "Save board readers" }));
    await waitFor(() => expect(writes).toEqual([{ board_readers: [] }]));
  },
);

it.each([true, false])(
  "uses creator controls for Manager approval editing (%s)",
  async (creator_controls) => {
    const writes = serveSettings(false);
    renderRules("rules_section=approvals", LEVEL_MANAGE, {
      creator_controls,
      approval_delegation: true,
      approval_limits: { ordinary: 5, confirmation_id: "approved" },
      work_rules_fingerprint: "revision",
      work_rules: { format: 3, kinds: [], approvals: [] },
    });
    await screen.findByRole("heading", { name: "Approvals" });
    expect(screen.queryByRole("button", { name: "Add approval" }) !== null).toBe(creator_controls);
    if (creator_controls) {
      fireEvent.click(screen.getByRole("button", { name: "Add approval" }));
      fireEvent.change(screen.getByRole("textbox", { name: "Approval name" }), {
        target: { value: "Change review" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(writes).toHaveLength(1));
      expect(writes[0]).toMatchObject({
        work_rules: {
          approvals: [{ name: "Change review", approvers: { roles: ["owner"], members: [] } }],
        },
      });
    }
  },
);
