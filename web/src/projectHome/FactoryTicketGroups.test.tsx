// Grouping journeys guard action intersections, cache refresh and mixed-version refusals.
import { useState } from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import {
  factoryKeys,
  getFactorySettings,
  ticketGroupings,
  type FactorySettings,
  type TicketGroup,
  type TicketSort,
} from "@/lib/factoryApi";
import { FactoryTicketGroups, TicketGroupMenu } from "./FactoryTicketGroups";
import { serveFactoryHttp } from "@/test/factoryHttp";
import { TicketSortMenu } from "./FactoryTicketSortMenu";
import { useLoadedTicketPages } from "./useLoadedTicketPages";

const PROJECT = "0123456789abcdef0123456789abcdef";
const VIEWER = "viewer@example.test";
const actions = { owner: VIEWER };
const stages = [{ id: "open", name: "Open" }];
const settings: FactorySettings = {
  enabled: true,
  mandate: "",
  stages: { stages },
  permission_level: 3,
  ticket_filters: true,
  ticket_filter_groups: ["owner", "kind", "assignee", "label"],
};

function Board({ settings: currentSettings, kind }: { settings: FactorySettings; kind?: string }) {
  const [group, setGroup] = useState<TicketGroup | null>(null);
  const [chosenSort, setSort] = useState<TicketSort | undefined>();
  const loadedPages = useLoadedTicketPages("group-test");
  const supported = loadedPages.tickets.some((ticket) => ticket.priority !== undefined);
  const sort = supported ? chosenSort : undefined;
  const settingsQuery = useQuery({
    queryKey: factoryKeys.settings(PROJECT),
    queryFn: () => getFactorySettings(PROJECT),
    initialData: currentSettings,
    staleTime: Infinity,
  });
  const groups = ticketGroupings(settingsQuery.data);
  const supportedGroup = group && groups.includes(group) ? group : null;
  return (
    <>
      {supported && <TicketSortMenu sort={sort} onChange={setSort} />}
      {groups.length > 0 && (
        <TicketGroupMenu groupings={groups} group={supportedGroup} onChange={setGroup} />
      )}
      {group && groups.includes(group) && (
        <FactoryTicketGroups
          sort={sort}
          reportTicketPages={loadedPages.report}
          key={group}
          actions={kind === undefined ? actions : { kind }}
          viewerId={VIEWER}
          projectId={PROJECT}
          projectName="Synthetic"
          stages={stages}
          group={group}
          stageCounts={new Map()}
          renderCards={(tickets, empty) => (
            <div>
              {tickets.length
                ? tickets.map((ticket) => <p key={ticket.id}>{ticket.title}</p>)
                : empty}
            </div>
          )}
        />
      )}
    </>
  );
}

function mount(currentSettings: FactorySettings, kind?: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <MemoryRouter>
      <TooltipProvider>
        <QueryClientProvider client={client}>
          <Board settings={currentSettings} kind={kind} />
        </QueryClientProvider>
      </TooltipProvider>
    </MemoryRouter>,
  );
  return client;
}

afterEach(() => vi.unstubAllGlobals());

it.each(["supported", "unmarked", "wrong-group", "wrong-value", "lanes422", "counts422"])(
  "switches groups, refreshes caches and refuses unsupported Kind responses: %s",
  async (mode) => {
    let changed = false;
    const tickets = [
      { id: "one", title: "Your defect", owner: VIEWER, kind: () => (changed ? "" : "bug") },
      { id: "two", title: "Your unclassified work", owner: VIEWER, kind: () => "" },
      {
        id: "three",
        title: "Other person's defect",
        owner: "other@example.test",
        kind: () => "bug",
      },
    ];
    serveFactoryHttp(async (url) => {
      const group = url.searchParams.get("group");
      if (url.pathname.endsWith("/factory"))
        return Response.json({ ...settings, ticket_filter_groups: ["owner"] });
      if (
        group === "kind" &&
        url.pathname.endsWith(
          mode === "lanes422" ? "/lanes" : mode === "counts422" ? "/counts" : "/never",
        )
      )
        return Response.json({ detail: "unsupported group" }, { status: 422 });
      const owned = tickets.filter((ticket) => ticket.owner === url.searchParams.get("owner"));
      if (url.pathname.endsWith("/lanes"))
        return Response.json({
          group,
          lanes:
            group === "owner"
              ? [{ value: VIEWER }]
              : [
                  { value: "bug", label: "Defect" },
                  { value: "", no_value: true },
                ],
          next_cursor: null,
          has_more: false,
        });
      if (url.pathname.endsWith("/counts"))
        return Response.json({
          group,
          lanes: url.searchParams.getAll("value").map((value) => ({
            value,
            stages: [
              {
                id: "open",
                more: false,
                count: owned.filter((ticket) =>
                  group === "owner" ? ticket.owner === value : ticket.kind() === value,
                ).length,
              },
            ],
          })),
        });
      if (url.pathname.endsWith("/tickets"))
        return Response.json({
          ...(url.searchParams.has("kind") && mode !== "unmarked"
            ? {
                group: mode === "wrong-group" ? "owner" : "kind",
                value: mode === "wrong-value" ? "feature" : url.searchParams.get("kind"),
              }
            : {}),
          data: owned.filter(
            (ticket) =>
              mode === "unmarked" ||
              !url.searchParams.has("kind") ||
              ticket.kind() === url.searchParams.get("kind"),
          ),
          next_cursor: null,
        });
      throw new Error(`Unexpected request: ${url.pathname}`);
    });
    const client = mount(settings);
    const choose = async (label: string, option: string) => {
      fireEvent.pointerDown(screen.getByRole("button", { name: label }), {
        button: 0,
        ctrlKey: false,
      });
      fireEvent.click(await screen.findByRole("menuitemradio", { name: option }));
    };
    await choose("Group tickets into lanes", "Owner");
    await screen.findByText("Your defect");
    await choose("Group: Owner", "Kind");
    if (mode !== "supported") {
      await screen.findByRole("button", { name: "Group tickets into lanes" });
      expect(screen.queryByTestId("factory-ticket-groups")).toBeNull();
      expect(screen.queryByText("Your defect")).toBeNull();
      client.clear();
      return;
    }
    const defect = await screen.findByRole("region", { name: "Defect lane" });
    await within(defect).findByText("Your defect");
    const noKind = await screen.findByRole("region", { name: "No kind lane" });
    await within(noKind).findByText("Your unclassified work");
    expect(screen.queryByText("Other person's defect")).toBeNull();
    changed = true;
    await act(() => client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT) }));
    await waitFor(() => expect(within(defect).queryByText("Your defect")).toBeNull());
    await within(noKind).findByText("Your defect");
    const grouped = {
      queryKey: [...factoryKeys.boardView(PROJECT, VIEWER, actions), "group", "kind"],
    };
    expect(client.getQueryCache().findAll(grouped).length).toBeGreaterThan(0);
    await choose("Group: Kind", "None");
    await waitFor(() => expect(client.getQueryCache().findAll(grouped)).toEqual([]));
    await act(() =>
      client.setQueryData(factoryKeys.settings(PROJECT), {
        ...settings,
        ticket_filter_groups: ["owner"],
      }),
    );
    fireEvent.pointerDown(screen.getByRole("button", { name: "Group tickets into lanes" }), {
      button: 0,
      ctrlKey: false,
    });
    expect(await screen.findByRole("menuitemradio", { name: "Owner" })).toBeVisible();
    for (const name of ["Kind", "Assignee", "Label"])
      expect(screen.queryByRole("menuitemradio", { name })).toBeNull();
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    client.clear();
  },
);

it.each(["counts", "cell"])(
  "detects a Kind refusal from %s without lane discovery",
  async (refusedAt) => {
    const requests = serveFactoryHttp((url) => {
      if (url.pathname.endsWith("/factory"))
        return Response.json({ ...settings, ticket_filter_groups: ["owner"] });
      if (url.pathname.endsWith("/counts"))
        return refusedAt === "counts"
          ? Response.json({ detail: "unsupported kind" }, { status: 422 })
          : Response.json({
              group: "kind",
              lanes: [{ value: "bug", stages: [{ id: "open", count: 1, more: false }] }],
            });
      if (url.pathname.endsWith("/tickets"))
        return Response.json({ detail: "unsupported kind" }, { status: 409 });
      if (url.pathname.endsWith("/lanes"))
        return Response.json({
          group: "kind",
          lanes: [{ value: "bug" }],
          has_more: false,
          next_cursor: null,
        });
      throw new Error(`Unexpected request: ${url.pathname}`);
    });
    const client = mount(settings, "bug");
    fireEvent.keyDown(screen.getByRole("button", { name: "Group tickets into lanes" }), {
      key: "ArrowDown",
    });
    fireEvent.click(await screen.findByRole("menuitemradio", { name: "Kind" }));
    await waitFor(() =>
      expect(requests.some((url) => url.pathname.endsWith("/counts"))).toBe(true),
    );
    await screen.findByRole("button", { name: "Group tickets into lanes" });
    expect(screen.queryByTestId("factory-ticket-groups")).toBeNull();
    expect(requests.filter((url) => url.pathname.endsWith("/lanes"))).toEqual([]);
    expect(requests.filter((url) => url.pathname.endsWith("/factory"))).toHaveLength(1);
    if (refusedAt === "cell")
      expect(requests.filter((url) => url.pathname.endsWith("/tickets"))).toHaveLength(1);
    client.clear();
  },
);

it.each(["owner", "kind"] as const)(
  "pages %s stage cells with sort-bound cursors across sort changes",
  async (group) => {
    const requests: URLSearchParams[] = [];
    let release!: () => void;
    const priorityGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    let defaultGate: Promise<void> | undefined;
    vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname.endsWith("/lanes"))
        return Response.json({
          group,
          lanes: [{ value: group === "owner" ? VIEWER : "bug" }],
          has_more: false,
          next_cursor: null,
        });
      if (url.pathname.endsWith("/counts"))
        return Response.json({
          group,
          lanes: [
            {
              value: group === "owner" ? VIEWER : "bug",
              stages: [{ id: "open", count: 4, more: false }],
            },
          ],
        });
      if (url.pathname.endsWith("/tickets")) {
        requests.push(new URLSearchParams(url.search));
        const sort = url.searchParams.get("sort") ?? "default";
        const after = url.searchParams.get("after");
        if (after && after !== `${sort}:next`)
          return Response.json({ detail: "Cursor sort mismatch" }, { status: 400 });
        if (sort === "priority" && !after) await priorityGate;
        if (sort === "default" && !after) await defaultGate;
        return Response.json({
          ...(group === "kind" ? { group: "kind", value: "bug" } : {}),
          data: [
            {
              id: `${sort}-${after ?? "first"}`,
              title: `${sort} ${after ? "next" : "first"}`,
              priority: 1,
            },
          ],
          next_cursor: after ? (sort === "default" ? "default:extra" : null) : `${sort}:next`,
        });
      }
      throw new Error(`Unexpected request: ${url.pathname}`);
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <MemoryRouter>
        <TooltipProvider>
          <QueryClientProvider client={client}>
            <Board settings={settings} />
          </QueryClientProvider>
        </TooltipProvider>
      </MemoryRouter>,
    );
    fireEvent.pointerDown(screen.getByRole("button", { name: "Group tickets into lanes" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(
      await screen.findByRole("menuitemradio", { name: group === "owner" ? "Owner" : "Kind" }),
    );
    await screen.findByText("default first");
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("default next");
    fireEvent.pointerDown(await screen.findByRole("button", { name: "Sort tickets" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitemradio", { name: "Priority" }));
    await waitFor(() => expect(requests.at(-1)?.get("sort")).toBe("priority"));
    expect(screen.getByLabelText("Loading Open")).toBeVisible();
    expect(screen.queryByText("default next")).toBeNull();
    release();
    await screen.findByText("priority first");
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("priority next");
    let releaseDefault!: () => void;
    defaultGate = new Promise<void>((resolve) => {
      releaseDefault = resolve;
    });
    fireEvent.pointerDown(screen.getByRole("button", { name: "Sort: Priority" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitemradio", { name: "Default" }));
    await waitFor(() => expect(requests).toHaveLength(5));
    expect(screen.getByLabelText("Loading Open")).toBeVisible();
    expect(screen.queryByText("priority next")).toBeNull();
    releaseDefault();
    await screen.findByText("default first");
    expect(
      requests.map((query) => [
        query.get("stage_id"),
        query.get("sort"),
        query.get("after"),
        query.get("limit"),
      ]),
    ).toEqual([
      ["open", null, null, "10"],
      ["open", null, "default:next", "10"],
      ["open", "priority", null, "10"],
      ["open", "priority", "priority:next", "10"],
      ["open", null, null, "10"],
    ]);
    expect(requests.map((query) => query.get("owner"))).toEqual(Array(5).fill(VIEWER));
    client.clear();
  },
);
