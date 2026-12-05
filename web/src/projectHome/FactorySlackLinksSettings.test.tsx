import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FactorySlackLinksSettings } from "./FactorySlackLinksSettings";
import { FactoryOptInField } from "./FactoryOptInField";

const gate = vi.hoisted(() => ({ feature: true, owner: true }));
vi.mock("@/lib/capabilities", () => ({ isFeatureEnabled: () => gate.feature }));
vi.mock("@/lib/CapabilitiesContext", () => ({ useServerInfo: () => ({}) }));
vi.mock("@/hooks/useConversations", () => ({
  useProjects: () => ({ data: gate.owner ? [{ id: PROJECT_ID, name: "Work" }] : [] }),
}));

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const FACTORY = `/v1/projects/${PROJECT_ID}/factory`;
const LINKS = `/v1/projects/${PROJECT_ID}/slack/links`;

interface Recorded {
  method: string;
  path: string;
  body: unknown;
  sliceKey: string | null;
}

interface Link {
  manager_state?: "active" | "paused" | "needs_repair" | "lead_not_started";
  manager_reason?: string;
  id: string;
  channel_id: string;
  team_id: string | null;
  channel_name: string | null;
  linked_by: string;
  linked_at: number;
}

function slackLink(id: string, channelId: string, name: string | null): Link {
  return {
    id,
    channel_id: channelId,
    team_id: "T0WORK",
    channel_name: name,
    linked_by: "owner@example.com",
    linked_at: 1,
  };
}

function serve({
  enabled = true,
  betaAvailable = true,
  factoryMissing = false,
  initial = [],
  conflict = false,
  listFails = false,
  listNotFound = false,
  failRefresh = false,
  unlinkMissing = false,
  unlinkFails = false,
  repairFails = false,
  routingRefusals = 0,
  settingsFails = false,
  pages,
  holdLink,
}: {
  enabled?: boolean;
  betaAvailable?: boolean | null;
  factoryMissing?: boolean;
  initial?: Link[];
  conflict?: boolean;
  listFails?: boolean;
  listNotFound?: boolean;
  failRefresh?: boolean;
  unlinkMissing?: boolean;
  unlinkFails?: boolean;
  repairFails?: boolean;
  routingRefusals?: number;
  settingsFails?: boolean;
  pages?: Link[][];
  holdLink?: Promise<void>;
} = {}): Recorded[] {
  const recorded: Recorded[] = [];
  let links = [...initial];
  let linkReads = 0;
  let factoryEnabled = enabled;
  let remainingRefusals = routingRefusals;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
      recorded.push({
        method,
        path: `${url.pathname}${url.search}`,
        body,
        sliceKey: new Headers(init?.headers).get("x-databricks-omnigent-slice-key"),
      });
      if (method === "POST" && url.pathname.startsWith(LINKS) && remainingRefusals-- > 0)
        return json({ error: { code: "wrong_replica", slice_key: "owner-host" } }, 400);
      if (url.pathname === FACTORY && settingsFails)
        return json(
          { error: { code: "internal_error", message: "Factory settings unavailable" } },
          500,
        );
      if (url.pathname === FACTORY && factoryMissing)
        return json({ error: { code: "not_found", message: "Project not found" } }, 404);
      if (url.pathname === FACTORY && method === "PUT") {
        factoryEnabled = (body as { enabled: boolean }).enabled;
        return json({
          enabled: factoryEnabled,
          ...(betaAvailable === null ? {} : { beta_available: betaAvailable }),
          stages: { stages: [] },
          permission_level: 4,
        });
      }
      if (url.pathname === FACTORY)
        return json({
          enabled: factoryEnabled,
          ...(betaAvailable === null ? {} : { beta_available: betaAvailable }),
          stages: { stages: [] },
          permission_level: 4,
        });
      if (url.pathname === LINKS && method === "GET") {
        linkReads += 1;
        if (listNotFound)
          return json({ error: { code: "not_found", message: "Project not found" } }, 404);
        if (failRefresh && linkReads > 1)
          return json({ error: { code: "internal_error", message: "Refresh unavailable" } }, 500);
        if (listFails)
          return json(
            { error: { code: "internal_error", message: "Slack links unavailable" } },
            500,
          );
        if (pages) {
          const page = url.searchParams.has("after") ? 1 : 0;
          return json({
            object: "list",
            data: pages[page] ?? [],
            next_cursor: page + 1 < pages.length ? `page-${page + 2}` : null,
          });
        }
        return json({ object: "list", data: links, next_cursor: null });
      }
      if (url.pathname === LINKS && method === "POST") {
        if (conflict)
          return json(
            {
              error: {
                code: "conflict",
                message: "That Slack channel is linked to another project.",
              },
            },
            409,
          );
        await holdLink;
        const submitted = body as { channel_id: string; team_id?: string; channel_name?: string };
        const created = slackLink("link_new", submitted.channel_id, submitted.channel_name ?? null);
        created.team_id = submitted.team_id ?? null;
        links.push(created);
        return json(created, 201);
      }
      if (url.pathname.endsWith("/repair") && method === "POST") {
        if (repairFails)
          return json({ error: { code: "conflict", message: "Repair unavailable" } }, 409);
        const id = url.pathname.slice(LINKS.length + 1, -"/repair".length);
        links = links.map((link) =>
          link.id === id
            ? {
                ...link,
                manager_state: link.manager_state === "paused" ? "paused" : "lead_not_started",
              }
            : link,
        );
        return json(links.find((link) => link.id === id));
      }
      if (url.pathname.startsWith(`${LINKS}/`) && method === "DELETE") {
        const id = decodeURIComponent(url.pathname.slice(LINKS.length + 1));
        if (unlinkFails)
          return json({ error: { code: "internal_error", message: "Unlink unavailable" } }, 500);
        links = links.filter((link) => link.id !== id);
        if (unlinkMissing)
          return json({ error: { code: "not_found", message: "No such Slack link" } }, 404);
        return json({ object: "project.slack_link", id, deleted: true });
      }
      return json({ error: { code: "not_found", message: "Not found" } }, 404);
    }),
  );
  return recorded;
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderSettings(parentSubmit?: () => void, withOptIn = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      {parentSubmit ? (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            parentSubmit();
          }}
        >
          <FactorySlackLinksSettings projectId={PROJECT_ID} />
        </form>
      ) : (
        <>
          {withOptIn && <FactoryOptInField projectId={PROJECT_ID} />}
          <FactorySlackLinksSettings projectId={PROJECT_ID} />
        </>
      )}
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  gate.feature = true;
  gate.owner = true;
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Factory Slack link settings", () => {
  it.each([
    ["the Factory rollout is off", false, true],
    ["the viewer is not the owner", true, false],
  ])("makes no request when %s", (_case, feature, owner) => {
    gate.feature = feature;
    gate.owner = owner;
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    renderSettings();
    expect(fetch).not.toHaveBeenCalled();
    expect(screen.queryByText("Slack channels")).toBeNull();
  });

  it("makes no Slack request while Factory is off for the project", async () => {
    const recorded = serve({ factoryMissing: true });
    renderSettings(undefined, true);
    await waitFor(() => expect(recorded).toHaveLength(1));
    expect(recorded[0].path).toBe(FACTORY);
    expect(recorded.some((call) => call.path.startsWith(LINKS))).toBe(false);
    expect(screen.queryByText("Slack channels")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("preserves links without a request while Factory is disabled", async () => {
    const recorded = serve({
      initial: [slackLink("link_one", "C0FIRST", "project-updates")],
      failRefresh: true,
    });
    renderSettings(undefined, true);
    await screen.findByText("#project-updates");
    const slackReads = () =>
      recorded.filter((call) => call.method === "GET" && call.path.startsWith(LINKS));
    expect(slackReads()).toHaveLength(1);

    fireEvent.click(screen.getByRole("switch", { name: "Factory" }));
    await waitFor(() => expect(screen.getByRole("switch", { name: "Factory" })).not.toBeChecked());
    await waitFor(() => expect(screen.queryByText("Slack channels")).toBeNull());
    expect(recorded.some((call) => call.method === "PUT" && call.path === FACTORY)).toBe(true);
    expect(slackReads()).toHaveLength(1);

    fireEvent.click(screen.getByRole("switch", { name: "Factory" }));
    await waitFor(() => expect(screen.getByRole("switch", { name: "Factory" })).toBeChecked());
    const section = await screen.findByRole("region", { name: /Slack channels/ });
    expect(await within(section).findByText("#project-updates")).toBeInTheDocument();
    expect(await within(section).findByRole("alert")).toHaveTextContent(
      "Couldn’t refresh linked channels: Refresh unavailable",
    );
    expect(within(section).queryByText("No Slack channels linked.")).toBeNull();
    expect(slackReads()).toHaveLength(2);
  });

  it("lists, links and unlinks channels, refreshing after each success", async () => {
    const recorded = serve({ initial: [slackLink("link_one", "C0FIRST", "project-updates")] });
    renderSettings();
    const section = await screen.findByRole("region", { name: /Slack channels/ });
    expect(within(section).getByText("Beta")).toBeInTheDocument();
    expect(await within(section).findByText("#project-updates")).toBeInTheDocument();

    fireEvent.change(within(section).getByLabelText("Channel ID"), {
      target: { value: " C0SECOND " },
    });
    fireEvent.change(within(section).getByLabelText("Workspace ID (optional)"), {
      target: { value: " T0WORK " },
    });
    fireEvent.change(within(section).getByLabelText("Channel name (optional)"), {
      target: { value: " releases " },
    });
    fireEvent.click(within(section).getByRole("button", { name: "Link channel" }));
    expect(await within(section).findByText("#releases")).toBeInTheDocument();
    expect(within(section).getByLabelText("Channel ID")).toHaveValue("");

    fireEvent.click(within(section).getByRole("button", { name: "Unlink #project-updates" }));
    await waitFor(() => expect(within(section).queryByText("#project-updates")).toBeNull());
    expect(
      recorded.filter((call) => call.method === "GET" && call.path.startsWith(LINKS)),
    ).toHaveLength(3);
    expect(recorded.find((call) => call.method === "POST")?.body).toEqual({
      channel_id: "C0SECOND",
      team_id: "T0WORK",
      channel_name: "releases",
    });
  });

  it("shows a channel conflict without losing any form input", async () => {
    serve({ conflict: true });
    renderSettings();
    const section = await screen.findByRole("region", { name: /Slack channels/ });
    expect(await within(section).findByText("No Slack channels linked.")).toBeInTheDocument();
    fireEvent.change(within(section).getByLabelText("Channel ID"), {
      target: { value: "C0CLAIMED" },
    });
    fireEvent.change(within(section).getByLabelText("Workspace ID (optional)"), {
      target: { value: "T0WORKSPACE" },
    });
    fireEvent.change(within(section).getByLabelText("Channel name (optional)"), {
      target: { value: "updates" },
    });
    fireEvent.click(within(section).getByRole("button", { name: "Link channel" }));
    expect(await within(section).findByRole("alert")).toHaveTextContent(
      "Not saved: That Slack channel is linked to another project.",
    );
    expect(within(section).getByLabelText("Channel ID")).toHaveValue("C0CLAIMED");
    expect(within(section).getByLabelText("Workspace ID (optional)")).toHaveValue("T0WORKSPACE");
    expect(within(section).getByLabelText("Channel name (optional)")).toHaveValue("updates");
    const alert = within(section).getByRole("alert");
    for (const label of ["Channel ID", "Workspace ID (optional)", "Channel name (optional)"])
      expect(within(section).getByLabelText(label)).toHaveAttribute("aria-describedby", alert.id);
  });

  it("links on Enter without submitting the enclosing project form", async () => {
    serve();
    const parentSubmit = vi.fn();
    renderSettings(parentSubmit);
    const section = await screen.findByRole("region", { name: /Slack channels/ });
    await within(section).findByText("No Slack channels linked.");
    const channelId = within(section).getByLabelText("Channel ID");
    fireEvent.change(channelId, { target: { value: "C0ENTER" } });
    expect(fireEvent.keyDown(channelId, { key: "Enter" })).toBe(false);
    expect(await within(section).findByText("C0ENTER")).toBeInTheDocument();
    expect(parentSubmit).not.toHaveBeenCalled();
  });

  it.each([
    ["an active composition", { isComposing: true }],
    ["Safari's IME processing key", { keyCode: 229 }],
  ])("does not link on Enter during %s", async (_case, native) => {
    const recorded = serve();
    renderSettings();
    const section = await screen.findByRole("region", { name: /Slack channels/ });
    await within(section).findByText("No Slack channels linked.");
    const channelId = within(section).getByLabelText("Channel ID");
    fireEvent.change(channelId, { target: { value: "C0COMPOSE" } });
    expect(fireEvent.keyDown(channelId, { key: "Enter", ...native })).toBe(true);
    expect(recorded.some((call) => call.method === "POST")).toBe(false);
  });

  it.each([
    ["unavailable", false],
    ["not reported by an older server", null],
  ])("makes no Slack request when beta storage is %s", async (_case, betaAvailable) => {
    const recorded = serve({ betaAvailable });
    renderSettings(undefined, true);
    await waitFor(() => expect(screen.getByRole("switch", { name: "Factory" })).toBeChecked());
    expect(recorded).toHaveLength(1);
    expect(recorded[0].path).toBe(FACTORY);
    expect(recorded.some((call) => call.path.startsWith(LINKS))).toBe(false);
    expect(screen.queryByText("Slack channels")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("hides the section if beta storage disappears after the availability read", async () => {
    const recorded = serve({ listNotFound: true });
    renderSettings();
    await waitFor(() =>
      expect(recorded.filter((call) => call.path.startsWith(LINKS))).toHaveLength(1),
    );
    await waitFor(() => expect(screen.queryByText("Slack channels")).toBeNull());
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows a failed refresh beside the retained list and offers retry", async () => {
    serve({ initial: [slackLink("link_one", "C0FIRST", "project-updates")], failRefresh: true });
    renderSettings();
    const section = await screen.findByRole("region", { name: /Slack channels/ });
    await within(section).findByText("#project-updates");
    fireEvent.change(within(section).getByLabelText("Channel ID"), {
      target: { value: "C0SECOND" },
    });
    fireEvent.click(within(section).getByRole("button", { name: "Link channel" }));
    expect(await within(section).findByRole("alert")).toHaveTextContent(
      "Couldn’t refresh linked channels: Refresh unavailable",
    );
    expect(within(section).getByText("#project-updates")).toBeInTheDocument();
    expect(within(section).getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("refreshes a stale row after unlink reports it already missing", async () => {
    const recorded = serve({
      initial: [slackLink("link_one", "C0FIRST", "project-updates")],
      unlinkMissing: true,
    });
    renderSettings();
    const section = await screen.findByRole("region", { name: /Slack channels/ });
    await within(section).findByText("#project-updates");
    fireEvent.click(within(section).getByRole("button", { name: "Unlink #project-updates" }));
    expect(await within(section).findByText("No Slack channels linked.")).toBeInTheDocument();
    expect(within(section).queryByRole("alert")).toBeNull();
    expect(
      recorded.filter((call) => call.method === "GET" && call.path.startsWith(LINKS)),
    ).toHaveLength(2);
  });

  it("loads another page with the bounded cursor request", async () => {
    const recorded = serve({
      pages: [
        [slackLink("link_one", "C0FIRST", "project-updates")],
        [slackLink("link_two", "C0SECOND", "releases")],
      ],
    });
    renderSettings();
    const section = await screen.findByRole("region", { name: /Slack channels/ });
    expect(await within(section).findByText("#project-updates")).toBeInTheDocument();
    fireEvent.click(within(section).getByRole("button", { name: "Show more" }));
    expect(await within(section).findByText("#releases")).toBeInTheDocument();
    expect(within(section).getByText("#project-updates")).toBeInTheDocument();
    expect(recorded.filter((call) => call.method === "GET" && call.path.startsWith(LINKS))).toEqual(
      [
        expect.objectContaining({ path: `${LINKS}?limit=50` }),
        expect.objectContaining({ path: `${LINKS}?after=page-2&limit=50` }),
      ],
    );
    expect(within(section).queryByRole("button", { name: "Show more" })).toBeNull();
  });

  it("preserves edits made while a link request is pending", async () => {
    let finishLink = () => {};
    const holdLink = new Promise<void>((resolve) => {
      finishLink = resolve;
    });
    const recorded = serve({ holdLink });
    renderSettings();
    const section = await screen.findByRole("region", { name: /Slack channels/ });
    await within(section).findByText("No Slack channels linked.");
    const channelId = within(section).getByLabelText("Channel ID");
    const workspaceId = within(section).getByLabelText("Workspace ID (optional)");
    const channelName = within(section).getByLabelText("Channel name (optional)");
    fireEvent.change(channelId, { target: { value: "C0FIRST" } });
    fireEvent.change(workspaceId, { target: { value: "T0FIRST" } });
    fireEvent.change(channelName, { target: { value: "first" } });
    fireEvent.click(within(section).getByRole("button", { name: "Link channel" }));
    await waitFor(() => expect(recorded.some((call) => call.method === "POST")).toBe(true));
    fireEvent.change(channelName, { target: { value: "next" } });
    finishLink();
    expect(await within(section).findByText("#first")).toBeInTheDocument();
    expect(channelId).toHaveValue("C0FIRST");
    expect(workspaceId).toHaveValue("T0FIRST");
    expect(channelName).toHaveValue("next");
  });

  it("shows an unlink failure and keeps the linked channel", async () => {
    serve({
      initial: [slackLink("link_one", "C0FIRST", "project-updates")],
      unlinkFails: true,
    });
    renderSettings();
    const section = await screen.findByRole("region", { name: /Slack channels/ });
    await within(section).findByText("#project-updates");
    fireEvent.click(within(section).getByRole("button", { name: "Unlink #project-updates" }));
    expect(await within(section).findByRole("alert")).toHaveTextContent("Unlink unavailable");
    expect(within(section).getByText("#project-updates")).toBeInTheDocument();
  });

  it("shares a failed Factory settings read without requesting Slack links", async () => {
    const recorded = serve({ settingsFails: true });
    renderSettings(undefined, true);
    expect(await screen.findByRole("alert")).toHaveTextContent("Factory settings unavailable");
    expect(recorded.filter((call) => call.path === FACTORY)).toHaveLength(1);
    expect(recorded.some((call) => call.path.startsWith(LINKS))).toBe(false);
  });

  it("uses a distinct heading id for each rendered settings section", async () => {
    serve();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <FactorySlackLinksSettings projectId={PROJECT_ID} />
        <FactorySlackLinksSettings projectId={PROJECT_ID} />
      </QueryClientProvider>,
    );

    const sections = await screen.findAllByRole("region", { name: /Slack channels/ });
    expect(sections).toHaveLength(2);
    const titleIds = sections.map((section) => section.getAttribute("aria-labelledby"));
    expect(titleIds[0]).toBeTruthy();
    expect(titleIds[1]).toBeTruthy();
    expect(titleIds[0]).not.toBe(titleIds[1]);
    for (const titleId of titleIds) {
      expect(document.getElementById(titleId!)).toHaveTextContent("Slack channels Beta");
    }
  });

  it("shows a failed list with a retry and no empty-state lie", async () => {
    serve({ listFails: true });
    renderSettings();
    const section = await screen.findByRole("region", { name: /Slack channels/ });
    expect(await within(section).findByRole("alert")).toHaveTextContent("Slack links unavailable");
    expect(within(section).queryByText("No Slack channels linked.")).toBeNull();
    expect(within(section).getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });
});

describe("Slack manager states", () => {
  it.each([
    ["active", "Active"],
    ["paused", "Paused"],
    ["needs_repair", "Needs repair"],
    ["lead_not_started", "Lead not started"],
  ] as const)("shows %s and offers repair only for drift", async (state, label) => {
    // Deferred setup reasons must survive the API-to-settings journey.
    const reason = ["needs_repair", "lead_not_started"].includes(state)
      ? "The project Lead has not started yet"
      : undefined;
    const current = {
      ...slackLink("link_state", "C0STATE", "demo"),
      manager_state: state,
      manager_reason: reason,
    };
    const requests = serve({ initial: [current] });
    renderSettings();
    expect(await screen.findByText(label)).toBeInTheDocument();
    if (reason) expect(screen.getByText(reason)).toBeInTheDocument();
    if (state === "paused") {
      expect(screen.getByText(/Resume from Automations/)).toBeInTheDocument();
    }
    if (state === "needs_repair") {
      expect(screen.getByText(/Repair, then Resume/)).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Repair #demo" }));
      await waitFor(() =>
        expect(
          requests.filter((request) => request.method === "GET" && request.path.startsWith(LINKS)),
        ).toHaveLength(2),
      );
      expect(await screen.findByText("Lead not started")).toBeInTheDocument();
      expect(requests.filter((r) => r.method === "POST")).toEqual([
        { method: "POST", path: `${LINKS}/link_state/repair`, body: {}, sliceKey: null },
      ]);
    } else {
      expect(screen.queryByRole("button", { name: "Repair #demo" })).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Unlink #demo" })).toBeEnabled();
      expect(requests.filter((request) => request.method === "POST")).toHaveLength(0);
    }
  });
});

it("keeps link and unlink without offering repair on an older server", async () => {
  const requests = serve({ initial: [slackLink("link_old", "C0OLD", "old-server")] });
  renderSettings();
  await screen.findByText("#old-server");
  expect(screen.queryByRole("button", { name: "Repair #old-server" })).not.toBeInTheDocument();
  expect(screen.queryByText("Needs repair")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Link channel" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Unlink #old-server" }));
  await screen.findByText("No Slack channels linked.");
  expect(requests.filter((request) => request.method === "DELETE")).toHaveLength(1);
  expect(requests.some((request) => request.path.endsWith("/repair"))).toBe(false);
});

it("shows a failed repair and preserves the linked row", async () => {
  const current = {
    ...slackLink("link_failed", "C0FAILED", "repair-failed"),
    manager_state: "needs_repair" as const,
  };
  const requests = serve({ initial: [current], repairFails: true });
  renderSettings();
  await screen.findByText("#repair-failed");
  fireEvent.click(screen.getByRole("button", { name: "Repair #repair-failed" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Repair unavailable");
  expect(screen.getByText("#repair-failed")).toBeInTheDocument();
  expect(screen.getByText("Needs repair")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Repair #repair-failed" })).toBeEnabled();
  expect(requests.filter((request) => request.method === "DELETE")).toHaveLength(0);
});

describe("Slack manager replica routing", () => {
  it.each(["link", "repair"])("retries %s once on its owner's host", async (action) => {
    const recorded = serve({
      routingRefusals: 1,
      initial:
        action === "repair"
          ? [{ ...slackLink("one", "C0FIRST", null), manager_state: "needs_repair" }]
          : [],
    });
    renderSettings();
    if (action === "repair")
      fireEvent.click(await screen.findByRole("button", { name: "Repair C0FIRST" }));
    else {
      fireEvent.change(await screen.findByRole("textbox", { name: "Channel ID" }), {
        target: { value: "C0FIRST" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Link channel" }));
    }
    await waitFor(() => expect(recorded.filter((call) => call.method === "POST")).toHaveLength(2));
    const posts = recorded.filter((call) => call.method === "POST");
    expect(posts[1].sliceKey).toBe("owner-host");
    expect(posts[1].body).toEqual(posts[0].body);
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  });

  it("shows a moved-host message after the second refusal without a loop", async () => {
    const recorded = serve({ routingRefusals: 3 });
    renderSettings();
    fireEvent.change(await screen.findByRole("textbox", { name: "Channel ID" }), {
      target: { value: "C0FIRST" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Link channel" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Your host just moved; try again.");
    expect(recorded.filter((call) => call.method === "POST")).toHaveLength(2);
  });
});
