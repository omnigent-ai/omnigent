// A linked channel shows its watcher's state, and what its last Repair couldn't carry.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import * as factoryApi from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import { FactorySlackLinksSettings } from "./FactorySlackLinksSettings";

vi.mock("@/hooks/useConversations", () => ({
  useProjects: () => ({ data: [{ id: "project-1" }] }),
}));

vi.mock("@/lib/factoryApi", async (importOriginal) => ({
  ...(await importOriginal<typeof factoryApi>()),
  getFactoryOptInSettings: vi.fn(async () => ({ enabled: true, beta_available: true })),
  linkSlackChannel: vi.fn(),
  listSlackLinks: vi.fn(async () => ({
    data: [
      {
        id: "link-1",
        channel_id: "C0STARTING",
        channel_name: "starting",
        team_id: null,
        desired_state: "active",
        health: {
          state: "starting",
          action: null,
          reason: "Starting the Slack manager… Retrying at the next check if it fails.",
        },
        manager_recovery: {
          complete: false,
          since: "2026-12-12T10:00:00Z",
          older: true,
          unknown: ["Slack C0STARTING 1797000000.000100"],
          failed: ["Slack C0STARTING 1797000100.000100"],
        },
      },
    ],
    next_cursor: null,
  })),
}));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

function renderSettings(owner = true, canManage = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, factory_available: true, features: { factory: true } }}
      >
        <MemoryRouter>
          <FactorySlackLinksSettings projectId="project-1" owner={owner} canManage={canManage} />
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

describe("FactorySlackLinksSettings", () => {
  it.each([true, false])(
    "uses the Slack management capability for a non-owner, canManage=%s",
    async (canManage) => {
      const initial = await factoryApi.listSlackLinks("project-1", null);
      vi.mocked(factoryApi.listSlackLinks).mockResolvedValueOnce({
        ...initial,
        data: initial.data.map((link) => ({
          ...link,
          // As the server sends it: only a manager gets the action and reason.
          health: canManage
            ? { ...link.health, state: "needs_repair", action: "repair_watcher" as const }
            : { state: "needs_repair" },
          manager_task_id: "private-watcher",
          allow_lead_reply: true,
          ask_ticket_link: false,
          post_as_bot: false,
          post_as_bot_available: false,
        })),
      });
      renderSettings(false, canManage);
      await screen.findByText("#starting");
      for (const action of ["Pause", "Repair", "Disconnect"]) {
        expect(Boolean(screen.queryByRole("button", { name: `${action} #starting` }))).toBe(
          canManage,
        );
      }
      expect(screen.queryByRole("button", { name: "Link channel" })).toBeNull();
      fireEvent.click(screen.getByText("Connection details", { exact: true }));
      expect(Boolean(screen.queryByRole("link", { name: "Open watcher" }))).toBe(canManage);
      expect(Boolean(screen.queryByText(/Starting the Slack manager/))).toBe(canManage);
      expect(Boolean(screen.queryByText(/Not a full recovery/))).toBe(canManage);
      const checkboxes = screen.getAllByRole("checkbox");
      expect(checkboxes.length).toBeGreaterThan(0);
      for (const checkbox of checkboxes) expect(checkbox).toHaveProperty("disabled", !canManage);
    },
  );

  it.each([false, true])(
    "keeps Disconnect and Pause but hides Link outside the pilot, linked=%s",
    async (linked) => {
      vi.mocked(factoryApi.getFactoryOptInSettings).mockResolvedValueOnce({
        enabled: true,
        beta_available: true,
        slack_connection_available: false,
      } as factoryApi.FactorySettings);
      const initial = await factoryApi.listSlackLinks("project-1", null);
      vi.mocked(factoryApi.listSlackLinks).mockResolvedValueOnce({
        ...initial,
        data: linked ? initial.data : [],
      });
      renderSettings(false, true);
      await screen.findByText(linked ? "#starting" : "No connections configured.");
      expect(screen.queryByRole("textbox", { name: "Channel link or ID" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Link channel" })).toBeNull();
      expect(Boolean(screen.queryByRole("button", { name: "Disconnect #starting" }))).toBe(linked);
      expect(Boolean(screen.queryByRole("button", { name: "Pause #starting" }))).toBe(linked);
      expect(screen.queryByText("Disconnect this channel to connect a different one.")).toBeNull();
    },
  );

  // Guards the privacy notice above Link and the conflict's project link; the link is
  // missed because the server message alone reads fine.
  it("links the holding project's name in a link conflict", async () => {
    vi.mocked(factoryApi.listSlackLinks).mockResolvedValueOnce({ data: [], next_cursor: null });
    const message =
      "That Slack channel is linked to Launch plan, owned by Alice. Ask Alice to unlink it first.";
    vi.mocked(factoryApi.linkSlackChannel).mockRejectedValueOnce(
      new ApiError(message, 409, "conflict", null, {
        holder_project: { id: "project-9", name: "Launch plan" },
      }),
    );
    renderSettings();
    fireEvent.change(await screen.findByLabelText("Channel link or ID"), {
      target: { value: "C0EXAMPLE" },
    });
    const privacy =
      "Anyone who can see this project’s board can open its Lead session and read the Slack messages it receives from this channel, including who sent them. The bot forwards messages that @mention it, and replies in those threads.";
    const linkButton = screen.getByRole("button", { name: "Link channel" });
    expect(screen.getByText(privacy).closest("[role=note]")?.nextElementSibling).toContainElement(
      linkButton,
    );
    expect(linkButton).toHaveAccessibleDescription(privacy);
    fireEvent.click(screen.getByRole("button", { name: "Link channel" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(`Not saved: ${message}`);
    expect(within(alert).getByRole("link", { name: "Launch plan" })).toHaveAttribute(
      "href",
      "/projects/Launch%20plan?projectId=project-9",
    );
  });

  // Guards the new state label and the Repair notice; a reviewer would miss swapped lists
  // because both render the same way.
  it("labels a starting watcher and lists what Repair couldn't carry, apart", async () => {
    renderSettings();
    expect(await screen.findByText("Active · Starting")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Connection details", { exact: true }));
    expect(screen.getByText(/Starting the Slack manager/)).toBeInTheDocument();
    expect(screen.getByText(/Not a full recovery/)).toBeInTheDocument();
    expect(screen.getByText(/started from 2026-12-12T10:00:00Z/)).toBeInTheDocument();
    expect(screen.getByText(/a message may be forwarded twice/)).toBeInTheDocument();
    const items = (name: string) =>
      within(screen.getByRole("list", { name }))
        .getAllByRole("listitem")
        .map((item) => item.textContent);
    expect(items("Deliveries with an unknown outcome")).toEqual([
      "Slack C0STARTING 1797000000.000100",
    ]);
    expect(items("Refused deliveries")).toEqual(["Slack C0STARTING 1797000100.000100"]);
  });

  it.each(["active", "needs_repair"] as const)("refreshes Starting until %s", async (state) => {
    const list = vi.mocked(factoryApi.listSlackLinks);
    const initial = await list("project-1", null);
    vi.useFakeTimers();
    renderSettings();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(screen.getByText("Active · Starting")).toBeInTheDocument();
    const health =
      state === "active"
        ? { state: "healthy", action: null, reason: null }
        : { state, action: "repair_watcher" as const, reason: null };
    list.mockResolvedValueOnce({
      ...initial,
      data: initial.data.map((link) => ({ ...link, health })),
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15050);
    });
    expect(
      screen.getByText(state === "active" ? "Active" : "Active · Needs repair"),
    ).toBeInTheDocument();
    expect(Boolean(screen.queryByRole("button", { name: "Repair #starting" }))).toBe(
      state === "needs_repair",
    );
    if (state === "needs_repair") {
      expect(screen.getByRole("button", { name: "Repair #starting" })).toHaveAttribute(
        "data-variant",
        "default",
      );
    }
    const calls = list.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30000);
    });
    expect(list).toHaveBeenCalledTimes(calls);
  });
});
