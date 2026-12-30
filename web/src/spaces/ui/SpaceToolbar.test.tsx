import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { QueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { APP_QUERY_DEFAULTS } from "@/lib/queryRetry";
import { copySpace, getSpaceShelf, pinSpace, renameSpace } from "@/spaces/api/spaceApi";
import { copyText } from "@/lib/clipboard";
import {
  hasRememberedSpaceConsent,
  isSpaceConsentRemembered,
  rememberSpaceConsent,
} from "@/spaces/host/spaceConsentStore";
import { SpaceActions, SpaceName, SpacePinButton } from "./SpaceToolbar";
import { spaceKey, updateCachedSpace } from "./spaceQueries";
import { SPACES_INFO, renderWithSpaces, spaceFixture } from "./testUtils";
import type * as IdentityModule from "@/lib/identity";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";

const transport = vi.hoisted(() => ({
  fetch: vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>(),
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: (input: RequestInfo | URL, init?: RequestInit) =>
    transport.fetch(input, init),
}));

vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  copySpace: vi.fn(),
  getSpaceShelf: vi.fn(),
  pinSpace: vi.fn(),
  renameSpace: vi.fn(),
}));
// The share dialog has its own tests; here it only says it opened.
vi.mock("sonner", () => ({
  toast: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }),
}));
vi.mock("@/lib/clipboard", () => ({ copyText: vi.fn(() => Promise.resolve()) }));

vi.mock("@/components/PermissionsModal", () => ({
  PermissionsModal: ({ open, space }: { open: boolean; space: { name: string } }) =>
    open ? <div role="dialog" aria-label={`Share ${space.name}`} /> : null,
}));

// The New automation form has its own tests; here it shows what it was filled in with.
vi.mock("@/components/scheduled/CreateScheduledTaskDialog", () => ({
  CreateScheduledTaskDialog: ({
    initialName,
    initialPrompt,
    initialSchedule,
    onCreated,
  }: {
    initialName?: string;
    initialPrompt?: string;
    initialSchedule?: string;
    onCreated?: (task: { id: string }) => void;
  }) => (
    <div role="dialog" aria-label="New automation">
      <span data-testid="automation-name">{initialName}</span>
      <span data-testid="automation-prompt">{initialPrompt}</span>
      <span data-testid="automation-schedule">{initialSchedule ?? ""}</span>
      <button type="button" onClick={() => onCreated?.({ id: "task-1" })}>
        Create
      </button>
    </div>
  ),
}));

const BOARD = spaceFixture({ id: "board", name: "Launch board" });
const VIEW_ONLY = spaceFixture({
  id: "board",
  name: "Launch board",
  permissions: { read: true, write_data: false, publish: false, manage: false },
});

beforeEach(() => {
  vi.mocked(getSpaceShelf).mockResolvedValue({ pinned: [], hasOwned: true });
});
afterEach(() => {
  vi.clearAllMocks();
  // Clearing keeps an implementation; a test's server answer must not reach the next test.
  transport.fetch.mockReset();
});

describe("the space's name", () => {
  it("renames in place: Enter saves, Escape cancels", async () => {
    vi.mocked(renameSpace).mockResolvedValue({ ...BOARD, name: "Release board" });
    renderWithSpaces(<SpaceName space={BOARD} />);

    fireEvent.click(screen.getByRole("button", { name: "Rename Launch board" }));
    let field = screen.getByRole("textbox", { name: "Space name" });
    fireEvent.change(field, { target: { value: "Nope" } });
    fireEvent.keyDown(field, { key: "Escape" });
    expect(screen.getByRole("button", { name: "Rename Launch board" })).toBeInTheDocument();
    expect(renameSpace).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Rename Launch board" }));
    field = screen.getByRole("textbox", { name: "Space name" });
    fireEvent.change(field, { target: { value: "  Release board  " } });
    fireEvent.keyDown(field, { key: "Enter" });
    await waitFor(() => expect(renameSpace).toHaveBeenCalledWith("board", "Release board"));
    await waitFor(() => expect(screen.queryByRole("textbox")).toBeNull());
  });

  it("saves on leaving the field, and keeps an unchanged name without a request", async () => {
    vi.mocked(renameSpace).mockRejectedValue(new Error("Name taken."));
    renderWithSpaces(<SpaceName space={BOARD} />);
    fireEvent.click(screen.getByRole("button", { name: "Rename Launch board" }));
    fireEvent.blur(screen.getByRole("textbox", { name: "Space name" }));
    expect(renameSpace).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Rename Launch board" }));
    const field = screen.getByRole("textbox", { name: "Space name" });
    fireEvent.change(field, { target: { value: "Other" } });
    fireEvent.blur(field);
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t rename: Name taken.");
  });

  it("is plain text for viewers who can't edit", () => {
    renderWithSpaces(<SpaceName space={VIEW_ONLY} />);
    expect(screen.getByText("Launch board")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });
});

describe("Pin", () => {
  it("pins the space to the viewer's sidebar, and shows the pin as pressed", async () => {
    vi.mocked(pinSpace).mockResolvedValue({
      pinned: [{ id: "board", name: "Launch board" }],
      hasOwned: true,
    });
    renderWithSpaces(<SpacePinButton space={BOARD} />);

    const pin = await screen.findByRole("button", { name: "Pin to sidebar" });
    await waitFor(() => expect(pin).toBeEnabled());
    fireEvent.click(pin);
    await waitFor(() => expect(pinSpace).toHaveBeenCalledWith("board", true));
    const pinned = await screen.findByRole("button", { name: "Pin to sidebar" });
    expect(pinned).toHaveAttribute("aria-pressed", "true");
    // A filled pin, not a crossed-out one, shows it is pinned.
    expect(pinned.querySelector("svg")).toHaveClass("fill-current");
  });
});

describe("Share and the ⋯ menu", () => {
  function openMenu() {
    fireEvent.pointerDown(screen.getByRole("button", { name: "More space actions" }), {
      button: 0,
    });
  }

  it("shows where a space was made from, reading it only when its lister left it out", async () => {
    // The server's answer for one space; the session panel's list carries no origin at all.
    const listed = spaceFixture({ id: "made", name: "My course" });
    transport.fetch.mockImplementation(async () =>
      Response.json({
        ...listed,
        origin: {
          template_id: "t1",
          revision_id: "r1",
          template_name: "Course planner",
          publisher_name: "Ada",
        },
      }),
    );
    const { unmount } = renderWithSpaces(
      <SpaceActions space={listed} onDeleted={vi.fn()} shareInMenu={false} />,
    );
    expect(transport.fetch).not.toHaveBeenCalled();
    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Space details" }));
    let details = await screen.findByRole("dialog", { name: "Space details" });
    expect(await within(details).findByText("Made from")).toBeInTheDocument();
    expect(within(details).getByText("Course planner, published by Ada")).toBeInTheDocument();
    unmount();

    // A space made before the template's name was recorded has only its IDs, which aren't shown.
    const old = spaceFixture({ id: "old", name: "Old course" });
    transport.fetch.mockImplementation(async () =>
      Response.json({ ...old, origin: { template_id: "t1", revision_id: "r1" } }),
    );
    const legacy = renderWithSpaces(
      <SpaceActions space={old} onDeleted={vi.fn()} shareInMenu={false} />,
    );
    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Space details" }));
    details = await screen.findByRole("dialog", { name: "Space details" });
    expect(await within(details).findByText("A template")).toBeInTheDocument();
    expect(details).not.toHaveTextContent("t1");
    legacy.unmount();

    // A space already read, and made from nothing, asks for nothing more and has no row.
    transport.fetch.mockClear();
    const plain = spaceFixture({ id: "plain", name: "Board", origin: null });
    renderWithSpaces(<SpaceActions space={plain} onDeleted={vi.fn()} shareInMenu={false} />);
    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Space details" }));
    details = await screen.findByRole("dialog", { name: "Space details" });
    expect(within(details).queryByText("Made from")).toBeNull();
    expect(transport.fetch).not.toHaveBeenCalled();
  });

  it("still shows where a space was made from after it is renamed", async () => {
    const origin = {
      template_id: "t1",
      revision_id: "r1",
      template_name: "Course planner",
      publisher_name: "Ada",
    };
    const appQueries = () =>
      new QueryClient({ defaultOptions: { queries: { ...APP_QUERY_DEFAULTS, retry: false } } });
    // A rename's answer, like a list's, has no origin; cached fresh, it is still read again.
    const renamed = spaceFixture({ id: "made", name: "Renamed course" });
    transport.fetch.mockImplementation(async () => Response.json({ ...renamed, origin }));
    let queryClient = appQueries();
    updateCachedSpace(queryClient, renamed);
    const first = renderWithSpaces(
      <SpaceActions space={renamed} onDeleted={vi.fn()} shareInMenu={false} />,
      { queryClient },
    );
    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Space details" }));
    let details = await screen.findByRole("dialog", { name: "Space details" });
    expect(await within(details).findByText("Course planner, published by Ada")).toBeVisible();
    expect(transport.fetch).toHaveBeenCalledTimes(1);
    first.unmount();

    // An origin already read survives the rename's answer, so nothing more is asked.
    transport.fetch.mockClear();
    queryClient = appQueries();
    queryClient.setQueryData(spaceKey("made"), { ...renamed, name: "My course", origin });
    updateCachedSpace(queryClient, renamed);
    expect(queryClient.getQueryData(spaceKey("made"))).toEqual({ ...renamed, origin });
    renderWithSpaces(<SpaceActions space={renamed} onDeleted={vi.fn()} shareInMenu={false} />, {
      queryClient,
    });
    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Space details" }));
    details = await screen.findByRole("dialog", { name: "Space details" });
    expect(within(details).getByText("Course planner, published by Ada")).toBeVisible();
    expect(transport.fetch).not.toHaveBeenCalled();
  });

  it("offers Share, details and Delete to managers", async () => {
    renderWithSpaces(<SpaceActions space={BOARD} onDeleted={vi.fn()} shareInMenu={false} />);

    fireEvent.click(screen.getByRole("button", { name: "Share space" }));
    expect(screen.getByRole("dialog", { name: "Share Launch board" })).toBeInTheDocument();

    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Delete space" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("menuitem", { name: "Space details" }));
    const details = await screen.findByRole("dialog", { name: "Space details" });
    // Names, not internal IDs: the viewer owns it, and its link is what people open.
    expect(within(details).queryByText("rev-1")).toBeNull();
    expect(within(details).getByText("Published")).toBeInTheDocument();
    expect(within(details).getByText("You")).toBeInTheDocument();
    expect(within(details).getByText(/\/space\/board$/)).toBeInTheDocument();
    expect(within(details).getByRole("button", { name: "Copy link" })).toBeInTheDocument();

    // A copy the browser refuses says so instead of failing quietly.
    vi.mocked(copyText).mockRejectedValueOnce(new Error("denied"));
    fireEvent.click(within(details).getByRole("button", { name: "Copy link" }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Couldn’t copy the link"));
    expect(within(details).getByRole("button", { name: "Copy link" })).toBeInTheDocument();
  });

  it("names someone else as the owner", async () => {
    renderWithSpaces(
      <SpaceActions
        space={{ ...VIEW_ONLY, viewer_id: "bob@example.com" }}
        onDeleted={vi.fn()}
        shareInMenu={false}
      />,
    );
    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Space details" }));
    const details = await screen.findByRole("dialog", { name: "Space details" });
    expect(within(details).getByText("owner@example.com")).toBeInTheDocument();
  });

  it("moves Share into the menu where the bar has little room", async () => {
    renderWithSpaces(<SpaceActions space={BOARD} onDeleted={vi.fn()} shareInMenu />);
    expect(screen.queryByRole("button", { name: "Share space" })).toBeNull();
    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Share" }));
    expect(screen.getByRole("dialog", { name: "Share Launch board" })).toBeInTheDocument();
  });

  it("offers only the details to viewers, and no Share on a single-user server", async () => {
    const { unmount } = renderWithSpaces(
      <SpaceActions space={VIEW_ONLY} onDeleted={vi.fn()} shareInMenu={false} />,
    );
    expect(screen.queryByRole("button", { name: "Share space" })).toBeNull();
    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Space details" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Delete space" })).toBeNull();
    unmount();

    renderWithSpaces(<SpaceActions space={BOARD} onDeleted={vi.fn()} shareInMenu={false} />, {
      info: { ...SPACES_INFO, single_user: true },
    });
    expect(screen.queryByRole("button", { name: "Share space" })).toBeNull();
  });

  it("offers no Share on a multi-user server whose store keeps no space grants", async () => {
    renderWithSpaces(<SpaceActions space={BOARD} onDeleted={vi.fn()} shareInMenu={false} />, {
      info: { ...SPACES_INFO, space_sharing: false, space_template_links: false },
    });
    expect(screen.queryByRole("button", { name: "Share space" })).toBeNull();
    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Delete space" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Share" })).toBeNull();
  });

  it("offers no Share in the bar or the menu while space sharing is off", async () => {
    const info = { ...SPACES_INFO, space_sharing: false, space_template_links: false };
    const { unmount } = renderWithSpaces(
      <SpaceActions space={BOARD} onDeleted={vi.fn()} shareInMenu={false} />,
      { info },
    );
    expect(screen.queryByRole("button", { name: "Share space" })).toBeNull();
    unmount();

    renderWithSpaces(<SpaceActions space={BOARD} onDeleted={vi.fn()} shareInMenu />, { info });
    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Delete space" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Share" })).toBeNull();
  });
});

describe("Ask again in Space details", () => {
  // Allows are kept per account registration, which the space's principal ID carries.
  const VIEWED = { ...BOARD, viewer_principal_id: "principal-1" };
  const VIEWER = VIEWED.viewer_principal_id;
  const READS_CONTENT = {
    revision_id: "rev-1",
    html: "<main></main>",
    sdk_version: 1,
    capabilities: ["data.read", "sessions.read", "tickets.read"],
  };

  beforeEach(() => window.localStorage.clear());
  afterEach(() => window.localStorage.clear());

  async function openDetails() {
    renderWithSpaces(
      <SpaceActions
        space={VIEWED}
        content={READS_CONTENT}
        onDeleted={vi.fn()}
        shareInMenu={false}
      />,
    );
    fireEvent.pointerDown(screen.getByRole("button", { name: "More space actions" }), {
      button: 0,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Space details" }));
    const details = await screen.findByRole("dialog", { name: "Space details" });
    return within(details).getByRole("list", { name: "Capabilities" });
  }

  it("offers Ask again only for a remembered Allow, and forgets it for every project on click", async () => {
    rememberSpaceConsent({
      kind: "tickets",
      viewerId: VIEWER,
      spaceId: BOARD.id,
      projectId: "project-1",
      revisionId: "rev-1",
      ownsSpace: false,
      capabilities: READS_CONTENT.capabilities,
    });
    const capabilities = await openDetails();

    const tickets = within(capabilities).getByText("Read this project's tickets").closest("li");
    expect(within(tickets as HTMLElement).getByRole("button", { name: "Ask again" })).toBeVisible();
    const sessions = within(capabilities).getByText("Read your sessions").closest("li");
    expect(within(sessions as HTMLElement).queryByRole("button", { name: "Ask again" })).toBeNull();

    fireEvent.click(within(tickets as HTMLElement).getByRole("button", { name: "Ask again" }));
    expect(within(tickets as HTMLElement).queryByRole("button", { name: "Ask again" })).toBeNull();
    expect(hasRememberedSpaceConsent("tickets", VIEWER, BOARD.id)).toBe(false);
  });

  it("says so when the browser refuses to forget the Allow, which this tab then stops using", async () => {
    rememberSpaceConsent({
      kind: "sessions",
      viewerId: VIEWER,
      spaceId: BOARD.id,
      revisionId: "rev-1",
      ownsSpace: false,
      capabilities: READS_CONTENT.capabilities,
    });
    const capabilities = await openDetails();
    const blocked = [
      vi.spyOn(Storage.prototype, "setItem"),
      vi.spyOn(Storage.prototype, "removeItem"),
    ].map((method) =>
      method.mockImplementation(() => {
        throw new Error("blocked");
      }),
    );

    const sessions = within(capabilities).getByText("Read your sessions").closest("li");
    fireEvent.click(within(sessions as HTMLElement).getByRole("button", { name: "Ask again" }));
    for (const method of blocked) method.mockRestore();

    expect(within(sessions as HTMLElement).getByRole("alert")).toHaveTextContent(
      "will ask again in this tab only",
    );
    // A space opened again in this tab does not use the Allow the browser kept.
    expect(
      isSpaceConsentRemembered({
        kind: "sessions",
        viewerId: VIEWER,
        spaceId: BOARD.id,
        revisionId: "rev-1",
        ownsSpace: false,
        capabilities: READS_CONTENT.capabilities,
      }),
    ).toBe(false);
  });

  it("forgets a remembered sessions Allow", async () => {
    rememberSpaceConsent({
      kind: "sessions",
      viewerId: VIEWER,
      spaceId: BOARD.id,
      revisionId: "rev-1",
      ownsSpace: false,
      capabilities: READS_CONTENT.capabilities,
    });
    const capabilities = await openDetails();

    const sessions = within(capabilities).getByText("Read your sessions").closest("li");
    fireEvent.click(within(sessions as HTMLElement).getByRole("button", { name: "Ask again" }));
    expect(hasRememberedSpaceConsent("sessions", VIEWER, BOARD.id)).toBe(false);
  });

  it("offers nothing when no Allow is remembered, or only one under the same username", async () => {
    rememberSpaceConsent({
      kind: "sessions",
      viewerId: "an-earlier-registration",
      spaceId: BOARD.id,
      revisionId: "rev-1",
      ownsSpace: false,
      capabilities: READS_CONTENT.capabilities,
    });
    const capabilities = await openDetails();
    expect(within(capabilities).queryByRole("button", { name: "Ask again" })).toBeNull();
  });
});

describe("Make a copy", () => {
  function openMenu() {
    fireEvent.pointerDown(screen.getByRole("button", { name: "More space actions" }), {
      button: 0,
    });
  }

  it("lets a viewer copy a published space, with its data if they ask", async () => {
    vi.mocked(copySpace).mockResolvedValue(
      spaceFixture({ id: "copy", name: "Copy of Launch board" }),
    );
    renderWithSpaces(<SpaceActions space={VIEW_ONLY} onDeleted={vi.fn()} shareInMenu={false} />);

    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Make a copy" }));
    const dialog = await screen.findByRole("dialog", { name: "Make a copy" });
    expect(within(dialog).getByRole("textbox", { name: "Name" })).toHaveValue(
      "Copy of Launch board",
    );
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Copy its data too" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Make a copy" }));

    await waitFor(() =>
      expect(copySpace).toHaveBeenCalledWith("board", {
        name: "Copy of Launch board",
        includeData: true,
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("status", { name: "location" })).toHaveTextContent("/space/copy");
  });

  it("keeps the dialog open with the error when the copy fails", async () => {
    vi.mocked(copySpace).mockRejectedValue(new Error("Too many records to copy."));
    renderWithSpaces(<SpaceActions space={VIEW_ONLY} onDeleted={vi.fn()} shareInMenu={false} />);

    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Make a copy" }));
    const dialog = await screen.findByRole("dialog", { name: "Make a copy" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Make a copy" }));

    expect(await within(dialog).findByText(/Too many records to copy/)).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Make a copy" })).toBeEnabled();
    // Still where it was: the modal dialog hides the rest of the page from queries.
    expect(screen.getByRole("status", { name: "location", hidden: true })).toHaveTextContent(
      /^\/$/,
    );
  });

  it("isn't offered by a server that can't make copies", async () => {
    renderWithSpaces(<SpaceActions space={VIEW_ONLY} onDeleted={vi.fn()} shareInMenu={false} />, {
      info: { ...SPACES_INFO, space_copy: undefined },
    });

    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Space details" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Make a copy" })).toBeNull();
  });

  it("isn't offered before the space is published", async () => {
    renderWithSpaces(
      <SpaceActions
        space={{ ...VIEW_ONLY, published_revision: null }}
        onDeleted={vi.fn()}
        shareInMenu={false}
      />,
    );

    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Space details" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Make a copy" })).toBeNull();
  });
});

describe("Create automation", () => {
  function openMenu() {
    fireEvent.pointerDown(screen.getByRole("button", { name: "More space actions" }), {
      button: 0,
    });
  }
  const CONTENT = {
    revision_id: "rev-1",
    html: "<main></main>",
    sdk_version: 1,
    capabilities: [],
  };
  const EDITOR = spaceFixture({
    id: "board",
    name: "Launch board",
    permissions: { read: true, write_data: true, publish: true, manage: false },
  });

  it("opens New automation over the space with the automation it suggests", async () => {
    renderWithSpaces(
      <SpaceActions
        space={EDITOR}
        content={{
          ...CONTENT,
          automation: {
            name: "Refresh the story",
            prompt: "Refresh the data as the guide describes under Refreshing.",
            schedule: "FREQ=WEEKLY;BYDAY=MO;BYHOUR=8;BYMINUTE=0",
          },
        }}
        onDeleted={vi.fn()}
        shareInMenu={false}
      />,
    );

    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Create automation" }));
    const dialog = await screen.findByRole("dialog", { name: "New automation" });
    expect(within(dialog).getByTestId("automation-name")).toHaveTextContent("Refresh the story");
    // The space's name and ID are added, so the run reaches this space.
    expect(within(dialog).getByTestId("automation-prompt")).toHaveTextContent(
      /^Refresh the data as the guide describes under Refreshing\..*"Launch board" \(space_id board\)/,
    );
    expect(within(dialog).getByTestId("automation-schedule")).toHaveTextContent(
      "FREQ=WEEKLY;BYDAY=MO;BYHOUR=8;BYMINUTE=0",
    );

    // Once created, it opens the new automation.
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() =>
      expect(screen.getByRole("status", { name: "location", hidden: true })).toHaveTextContent(
        /^\/tasks/,
      ),
    );
  });

  it("starts from a generic refresh when the space suggests none", async () => {
    renderWithSpaces(
      <SpaceActions space={EDITOR} content={CONTENT} onDeleted={vi.fn()} shareInMenu={false} />,
    );

    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Create automation" }));
    const dialog = await screen.findByRole("dialog", { name: "New automation" });
    expect(within(dialog).getByTestId("automation-name")).toHaveTextContent("Refresh Launch board");
    expect(within(dialog).getByTestId("automation-prompt")).toHaveTextContent(
      /^Refresh this space as its guide describes\./,
    );
    expect(within(dialog).getByTestId("automation-schedule")).toHaveTextContent(/^$/);
  });

  it("isn't offered to viewers who can't ask for its actions, before it loads, or with automations off", async () => {
    const { unmount } = renderWithSpaces(
      <SpaceActions space={VIEW_ONLY} content={CONTENT} onDeleted={vi.fn()} shareInMenu={false} />,
    );
    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Space details" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Create automation" })).toBeNull();
    unmount();

    // Not before the published revision, and the automation it suggests, has loaded.
    const loading = renderWithSpaces(
      <SpaceActions space={EDITOR} onDeleted={vi.fn()} shareInMenu={false} />,
    );
    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Space details" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Create automation" })).toBeNull();
    loading.unmount();

    renderWithSpaces(
      <SpaceActions space={EDITOR} content={CONTENT} onDeleted={vi.fn()} shareInMenu={false} />,
      { info: { ...SPACES_INFO, automations_enabled: false } },
    );
    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Space details" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Create automation" })).toBeNull();
  });
});
