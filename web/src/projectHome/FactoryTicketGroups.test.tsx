// Grouping journeys guard advertised options, action intersections and cache refresh after kind edits.
import { useState } from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import {
  factoryKeys,
  ticketGroupings,
  type FactorySettings,
  type TicketGroup,
} from "@/lib/factoryApi";
import { FactoryTicketGroups, TicketGroupMenu } from "./FactoryTicketGroups";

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

function Board({ settings: currentSettings }: { settings: FactorySettings }) {
  const [group, setGroup] = useState<TicketGroup | null>(null);
  const groups = ticketGroupings(currentSettings);
  return (
    <>
      {groups.length > 0 && (
        <TicketGroupMenu groupings={groups} group={group} onChange={setGroup} />
      )}
      {group && groups.includes(group) && (
        <FactoryTicketGroups
          key={group}
          actions={actions}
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

afterEach(() => vi.unstubAllGlobals());

it("switches advertised groups and refreshes Kind with Yours after a kind edit", async () => {
  let changed = false;
  const tickets = [
    { id: "one", title: "Your defect", owner: VIEWER, kind: () => (changed ? "" : "bug") },
    { id: "two", title: "Your unclassified work", owner: VIEWER, kind: () => "" },
    { id: "three", title: "Other person's defect", owner: "other@example.test", kind: () => "bug" },
  ];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const url = new URL(input instanceof Request ? input.url : String(input), "http://localhost");
    const group = url.searchParams.get("group");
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
        data: owned.filter(
          (ticket) =>
            !url.searchParams.has("kind") || ticket.kind() === url.searchParams.get("kind"),
        ),
        next_cursor: null,
      });
    throw new Error(`Unexpected request: ${url.pathname}`);
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = (value: FactorySettings) => (
    <MemoryRouter>
      <TooltipProvider>
        <QueryClientProvider client={client}>
          <Board settings={value} />
        </QueryClientProvider>
      </TooltipProvider>
    </MemoryRouter>
  );
  const page = render(view(settings));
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
  page.rerender(view({ ...settings, ticket_filter_groups: ["owner"] }));
  fireEvent.pointerDown(screen.getByRole("button", { name: "Group tickets into lanes" }), {
    button: 0,
    ctrlKey: false,
  });
  expect(await screen.findByRole("menuitemradio", { name: "Owner" })).toBeVisible();
  for (const name of ["Kind", "Assignee", "Label"])
    expect(screen.queryByRole("menuitemradio", { name })).toBeNull();
  fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
  client.clear();
});
