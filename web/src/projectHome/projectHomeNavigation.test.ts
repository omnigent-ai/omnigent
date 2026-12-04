// @vitest-environment node
import { describe, expect, it } from "vitest";
import { parseAskPosition } from "./useTicketAsk";
import {
  closedPanelSearch,
  PROJECT_PANEL_SESSION_PARAM,
  RETURN_ON_TICKET_CLOSE_STATE,
  returnsOnTicketClose,
  TICKET_ASK_PARAM,
  projectHomePath,
  projectHomeView,
  personaPanelPath,
  projectOrchestratorPath,
  projectRefFromHomePath,
  ticketPanelSearch,
  isLegacyOrchestratorLink,
  ticketBatchSearch,
  ticketSelectionIds,
} from "./projectHomeNavigation";

describe("project home navigation", () => {
  it.each(["", "/ml/omnigent-embed"])("round-trips a project name under mount %j", (mount) => {
    expect(projectHomePath("My Project")).toBe("/projects/My%20Project");
    expect(projectRefFromHomePath(`${mount}${projectHomePath("My Project")}`)).toBe("My Project");
    expect(projectRefFromHomePath(`${mount}${projectHomePath("a/b")}/`)).toBe("a/b");
    expect(projectRefFromHomePath(`${mount}${projectOrchestratorPath("My Project")}`)).toBe(
      "My Project",
    );
    expect(projectRefFromHomePath(`${mount}/projects/%E0`)).toBeNull();
    expect(projectRefFromHomePath(`${mount}/projects`)).toBeNull();
    expect(projectRefFromHomePath(`${mount}/projects/a/extra`)).toBeNull();
    expect(projectRefFromHomePath(`${mount}/c/session`)).toBeNull();
  });

  it("opens the orchestrator panel with board filters and clears other panel targets", () => {
    expect(projectOrchestratorPath("My Project/One")).toBe(
      "/projects/My%20Project%2FOne/orchestrator",
    );
    expect(
      projectOrchestratorPath(
        "My Project",
        new URLSearchParams(
          "tickets=one,two&ticket=two&session=worker&view=chat&orchestrator=1&agent=primary",
        ),
      ),
    ).toBe("/projects/My%20Project/orchestrator?tickets=one%2Ctwo");
    const ticket = "a b/c&d";
    expect(new URLSearchParams(ticketPanelSearch(ticket)).get("ticket")).toBe(ticket);
    expect(new URLSearchParams(ticketPanelSearch(ticket)).has("session")).toBe(false);
  });

  it.each([
    ["", false],
    ["orchestrator=1", true],
    ["ticket=one", false],
    ["session=worker", false],
    ["ticket=one&orchestrator=1", true],
    ["view=chat&ticket=one", true],
    ["agent=primary", true],
    ["view=board", false],
  ])("recognizes legacy orchestrator navigation for %s", (search, legacy) => {
    expect(isLegacyOrchestratorLink(new URLSearchParams(search))).toBe(legacy);
  });

  it("retains a batch through ticket navigation while clearing legacy session targets", () => {
    const board = new URLSearchParams(ticketBatchSearch(["one", "two", "one"]));
    expect(ticketSelectionIds(board)).toEqual(["one", "two"]);
    const ticket = new URLSearchParams(ticketPanelSearch("two", board));
    const worker = new URLSearchParams(ticket);
    worker.set(PROJECT_PANEL_SESSION_PARAM, "worker");
    expect(ticketSelectionIds(worker)).toEqual(["one", "two"]);
    const back = new URLSearchParams(ticketPanelSearch("two", worker));
    expect(back.get("ticket")).toBe("two");
    expect(back.has("session")).toBe(false);
    expect(ticketSelectionIds(back)).toEqual(["one", "two"]);
  });
});

describe("persona side chat links", () => {
  it("opens a persona's session beside the board and drops other panels", () => {
    const search = new URLSearchParams("ticket=t1&ask=4&tickets=a,b&orchestrator=1");
    expect(personaPanelPath("My Project", "s1", search)).toBe(
      "/projects/My%20Project?tickets=a%2Cb&persona=s1",
    );
  });

  it("leaves the persona chat when opening the Lead", () => {
    expect(projectOrchestratorPath("P", new URLSearchParams("persona=s1"))).toBe(
      "/projects/P/orchestrator",
    );
  });
});

describe("ticket ask links", () => {
  it("drops another ticket's scroll target when opening a ticket", () => {
    const next = new URLSearchParams(
      ticketPanelSearch("two", new URLSearchParams({ ticket: "one", [TICKET_ASK_PARAM]: "7" })),
    );
    expect(next.get("ticket")).toBe("two");
    expect(next.has(TICKET_ASK_PARAM)).toBe(false);
  });

  it("accepts only non-negative integer positions", () => {
    expect(parseAskPosition("12")).toBe(12);
    expect(parseAskPosition("0")).toBe(0);
    expect(parseAskPosition(null)).toBeNull();
    expect(parseAskPosition("-1")).toBeNull();
    expect(parseAskPosition("3.5")).toBeNull();
    expect(parseAskPosition("abc")).toBeNull();
  });
});

describe("projectHomeView", () => {
  const view = (search: string, hasHome: boolean) =>
    projectHomeView(new URLSearchParams(search), { hasHome });

  it("opens a project with a Home page on it, and only from a bare link", () => {
    expect(view("", true)).toBe("home");
    // A file open in the viewer rides over the Home page.
    expect(view("artifact=f1&full=1", true)).toBe("home");
    expect(view("panel=files&folder=notes", true)).toBe("home");
    expect(view("tab=summary&panel=rules", true)).toBe("rules");
    for (const search of ["tab=board", "ticket=t1", "session=s1", "needs_you=1", "group=kind"])
      expect(view(search, true)).toBe("board");
    expect(view("tab=files", true)).toBe("files");
  });

  it("keeps the Home page while a team member's side chat is open", () => {
    expect(view("persona=s1", true)).toBe("home");
    expect(view("tab=summary&persona=s1", true)).toBe("summary");
    expect(view("persona=s1", false)).toBe("board");
  });

  it("keeps the board as the front page without one", () => {
    expect(view("", false)).toBe("board");
    expect(view("tab=board", false)).toBe("board");
    expect(view("tab=summary", false)).toBe("summary");
  });

  it("shows the board while a ticket is open from another tab", () => {
    expect(view("tab=summary&ticket=t1", true)).toBe("board");
    expect(view("tab=files&folder=f1&ticket=t1", false)).toBe("board");
  });
});

describe("closing the side panel", () => {
  const closed = (search: string, hasHome: boolean) =>
    closedPanelSearch(new URLSearchParams(search), { hasHome }).toString();

  it("keeps the tab a ticket was opened from, with its filters", () => {
    const opened = ticketPanelSearch("t1", new URLSearchParams("tab=board&group=kind&needs_you=1"));
    expect(opened).toBe("?tab=board&group=kind&needs_you=1&ticket=t1");
    expect(closed(opened.slice(1), true)).toBe("tab=board&group=kind&needs_you=1");
    expect(closed("tab=summary&ticket=t1", true)).toBe("tab=summary");
    expect(closed("tab=files&folder=f1&ticket=t1", true)).toBe("tab=files&folder=f1");
  });

  it("falls back to the Board, not Home, for a ticket link without a tab", () => {
    expect(closed(`ticket=t1&${TICKET_ASK_PARAM}=3`, true)).toBe("tab=board");
    // Without a Home page, a bare link already shows the Board.
    expect(closed("ticket=t1", false)).toBe("");
  });

  it("leaves other panels' views alone", () => {
    // The Lead's chat opened from Home still closes back to Home.
    expect(closed("orchestrator=1", true)).toBe("");
    expect(closed(`${PROJECT_PANEL_SESSION_PARAM}=s1&tab=board`, true)).toBe("tab=board");
  });

  it("recognizes only the return marker as a request to go back", () => {
    expect(returnsOnTicketClose(RETURN_ON_TICKET_CLOSE_STATE)).toBe(true);
    for (const state of [null, undefined, "returnOnTicketClose", { returnOnTicketClose: "yes" }])
      expect(returnsOnTicketClose(state)).toBe(false);
  });
});
