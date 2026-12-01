import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { toast } from "sonner";

import { copyGadget, getGadgetShelf, pinGadget, renameGadget } from "@/gadgets/api/gadgetApi";
import { copyText } from "@/lib/clipboard";
import { GadgetActions, GadgetName, GadgetPinButton } from "./GadgetToolbar";
import { GADGETS_INFO, renderWithGadgets, gadgetFixture } from "./testUtils";
import type * as GadgetApiModule from "@/gadgets/api/gadgetApi";

vi.mock("@/gadgets/api/gadgetApi", async (importOriginal) => ({
  ...(await importOriginal<typeof GadgetApiModule>()),
  copyGadget: vi.fn(),
  getGadgetShelf: vi.fn(),
  pinGadget: vi.fn(),
  renameGadget: vi.fn(),
}));
// The share dialog has its own tests; here it only says it opened.
vi.mock("sonner", () => ({
  toast: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }),
}));
vi.mock("@/lib/clipboard", () => ({ copyText: vi.fn(() => Promise.resolve()) }));

vi.mock("@/components/PermissionsModal", () => ({
  PermissionsModal: ({ open, gadget }: { open: boolean; gadget: { name: string } }) =>
    open ? <div role="dialog" aria-label={`Share ${gadget.name}`} /> : null,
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

const BOARD = gadgetFixture({ id: "board", name: "Launch board" });
const VIEW_ONLY = gadgetFixture({
  id: "board",
  name: "Launch board",
  permissions: { read: true, write_data: false, publish: false, manage: false },
});

beforeEach(() => {
  vi.mocked(getGadgetShelf).mockResolvedValue({ pinned: [], hasOwned: true });
});
afterEach(() => vi.clearAllMocks());

describe("the gadget's name", () => {
  it("renames in place: Enter saves, Escape cancels", async () => {
    vi.mocked(renameGadget).mockResolvedValue({ ...BOARD, name: "Release board" });
    renderWithGadgets(<GadgetName gadget={BOARD} />);

    fireEvent.click(screen.getByRole("button", { name: "Rename Launch board" }));
    let field = screen.getByRole("textbox", { name: "Gadget name" });
    fireEvent.change(field, { target: { value: "Nope" } });
    fireEvent.keyDown(field, { key: "Escape" });
    expect(screen.getByRole("button", { name: "Rename Launch board" })).toBeInTheDocument();
    expect(renameGadget).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Rename Launch board" }));
    field = screen.getByRole("textbox", { name: "Gadget name" });
    fireEvent.change(field, { target: { value: "  Release board  " } });
    fireEvent.keyDown(field, { key: "Enter" });
    await waitFor(() => expect(renameGadget).toHaveBeenCalledWith("board", "Release board"));
    await waitFor(() => expect(screen.queryByRole("textbox")).toBeNull());
  });

  it("saves on leaving the field, and keeps an unchanged name without a request", async () => {
    vi.mocked(renameGadget).mockRejectedValue(new Error("Name taken."));
    renderWithGadgets(<GadgetName gadget={BOARD} />);
    fireEvent.click(screen.getByRole("button", { name: "Rename Launch board" }));
    fireEvent.blur(screen.getByRole("textbox", { name: "Gadget name" }));
    expect(renameGadget).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Rename Launch board" }));
    const field = screen.getByRole("textbox", { name: "Gadget name" });
    fireEvent.change(field, { target: { value: "Other" } });
    fireEvent.blur(field);
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t rename: Name taken.");
  });

  it("is plain text for viewers who can't edit", () => {
    renderWithGadgets(<GadgetName gadget={VIEW_ONLY} />);
    expect(screen.getByText("Launch board")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });
});

describe("Pin", () => {
  it("pins the gadget to the viewer's sidebar, then offers to unpin it", async () => {
    vi.mocked(pinGadget).mockResolvedValue({
      pinned: [{ id: "board", name: "Launch board" }],
      hasOwned: true,
    });
    renderWithGadgets(<GadgetPinButton gadget={BOARD} />);

    const pin = await screen.findByRole("button", { name: "Pin to sidebar" });
    await waitFor(() => expect(pin).toBeEnabled());
    fireEvent.click(pin);
    await waitFor(() => expect(pinGadget).toHaveBeenCalledWith("board", true));
    const unpin = await screen.findByRole("button", { name: "Unpin from sidebar" });
    expect(unpin).toHaveAttribute("aria-pressed", "true");
    // A filled pin, not a crossed-out one, shows it is pinned.
    expect(unpin.querySelector("svg")).toHaveClass("fill-current");
  });
});

describe("Share and the ⋯ menu", () => {
  function openMenu() {
    fireEvent.pointerDown(screen.getByRole("button", { name: "More gadget actions" }), {
      button: 0,
    });
  }

  it("offers Share, details and Delete to managers", async () => {
    renderWithGadgets(<GadgetActions gadget={BOARD} onDeleted={vi.fn()} shareInMenu={false} />);

    fireEvent.click(screen.getByRole("button", { name: "Share gadget" }));
    expect(screen.getByRole("dialog", { name: "Share Launch board" })).toBeInTheDocument();

    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Delete gadget" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("menuitem", { name: "Gadget details" }));
    const details = await screen.findByRole("dialog", { name: "Gadget details" });
    // Names, not internal IDs: the viewer owns it, and its link is what people open.
    expect(within(details).queryByText("rev-1")).toBeNull();
    expect(within(details).getByText("Published")).toBeInTheDocument();
    expect(within(details).getByText("You")).toBeInTheDocument();
    expect(within(details).getByText(/\/gadget\/board$/)).toBeInTheDocument();
    expect(within(details).getByRole("button", { name: "Copy link" })).toBeInTheDocument();

    // A copy the browser refuses says so instead of failing quietly.
    vi.mocked(copyText).mockRejectedValueOnce(new Error("denied"));
    fireEvent.click(within(details).getByRole("button", { name: "Copy link" }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith("Couldn’t copy the link"));
    expect(within(details).getByRole("button", { name: "Copy link" })).toBeInTheDocument();
  });

  it("names someone else as the owner", async () => {
    renderWithGadgets(
      <GadgetActions
        gadget={{ ...VIEW_ONLY, viewer_id: "bob@example.com" }}
        onDeleted={vi.fn()}
        shareInMenu={false}
      />,
    );
    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Gadget details" }));
    const details = await screen.findByRole("dialog", { name: "Gadget details" });
    expect(within(details).getByText("owner@example.com")).toBeInTheDocument();
  });

  it("moves Share into the menu where the bar has little room", async () => {
    renderWithGadgets(<GadgetActions gadget={BOARD} onDeleted={vi.fn()} shareInMenu />);
    expect(screen.queryByRole("button", { name: "Share gadget" })).toBeNull();
    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Share" }));
    expect(screen.getByRole("dialog", { name: "Share Launch board" })).toBeInTheDocument();
  });

  it("offers only the details to viewers, and no Share on a single-user server", async () => {
    const { unmount } = renderWithGadgets(
      <GadgetActions gadget={VIEW_ONLY} onDeleted={vi.fn()} shareInMenu={false} />,
    );
    expect(screen.queryByRole("button", { name: "Share gadget" })).toBeNull();
    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Gadget details" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Delete gadget" })).toBeNull();
    unmount();

    renderWithGadgets(<GadgetActions gadget={BOARD} onDeleted={vi.fn()} shareInMenu={false} />, {
      info: { ...GADGETS_INFO, single_user: true },
    });
    expect(screen.queryByRole("button", { name: "Share gadget" })).toBeNull();
  });

  it("offers no Share on a multi-user server whose store keeps no gadget grants", async () => {
    renderWithGadgets(<GadgetActions gadget={BOARD} onDeleted={vi.fn()} shareInMenu={false} />, {
      info: { ...GADGETS_INFO, gadget_sharing: false, gadget_template_links: false },
    });
    expect(screen.queryByRole("button", { name: "Share gadget" })).toBeNull();
    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Delete gadget" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Share" })).toBeNull();
  });
});

describe("Make a copy", () => {
  function openMenu() {
    fireEvent.pointerDown(screen.getByRole("button", { name: "More gadget actions" }), {
      button: 0,
    });
  }

  it("lets a viewer copy a published gadget, with its data if they ask", async () => {
    vi.mocked(copyGadget).mockResolvedValue(
      gadgetFixture({ id: "copy", name: "Copy of Launch board" }),
    );
    renderWithGadgets(<GadgetActions gadget={VIEW_ONLY} onDeleted={vi.fn()} shareInMenu={false} />);

    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Make a copy" }));
    const dialog = await screen.findByRole("dialog", { name: "Make a copy" });
    expect(within(dialog).getByRole("textbox", { name: "Name" })).toHaveValue(
      "Copy of Launch board",
    );
    fireEvent.click(within(dialog).getByRole("checkbox", { name: "Copy its data too" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Make a copy" }));

    await waitFor(() =>
      expect(copyGadget).toHaveBeenCalledWith("board", {
        name: "Copy of Launch board",
        includeData: true,
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("status", { name: "location" })).toHaveTextContent("/gadget/copy");
  });

  it("keeps the dialog open with the error when the copy fails", async () => {
    vi.mocked(copyGadget).mockRejectedValue(new Error("Too many records to copy."));
    renderWithGadgets(<GadgetActions gadget={VIEW_ONLY} onDeleted={vi.fn()} shareInMenu={false} />);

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
    renderWithGadgets(
      <GadgetActions gadget={VIEW_ONLY} onDeleted={vi.fn()} shareInMenu={false} />,
      { info: { ...GADGETS_INFO, gadget_copy: undefined } },
    );

    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Gadget details" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Make a copy" })).toBeNull();
  });

  it("isn't offered before the gadget is published", async () => {
    renderWithGadgets(
      <GadgetActions
        gadget={{ ...VIEW_ONLY, published_revision: null }}
        onDeleted={vi.fn()}
        shareInMenu={false}
      />,
    );

    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Gadget details" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Make a copy" })).toBeNull();
  });
});

describe("Create automation", () => {
  function openMenu() {
    fireEvent.pointerDown(screen.getByRole("button", { name: "More gadget actions" }), {
      button: 0,
    });
  }
  const CONTENT = {
    revision_id: "rev-1",
    html: "<main></main>",
    sdk_version: 1,
    capabilities: [],
  };
  const EDITOR = gadgetFixture({
    id: "board",
    name: "Launch board",
    permissions: { read: true, write_data: true, publish: true, manage: false },
  });

  it("opens New automation over the gadget with the automation it suggests", async () => {
    renderWithGadgets(
      <GadgetActions
        gadget={EDITOR}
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
    // The gadget's name and ID are added, so the run reaches this gadget.
    expect(within(dialog).getByTestId("automation-prompt")).toHaveTextContent(
      /^Refresh the data as the guide describes under Refreshing\..*"Launch board" \(gadget_id board\)/,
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

  it("starts from a generic refresh when the gadget suggests none", async () => {
    renderWithGadgets(
      <GadgetActions gadget={EDITOR} content={CONTENT} onDeleted={vi.fn()} shareInMenu={false} />,
    );

    openMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Create automation" }));
    const dialog = await screen.findByRole("dialog", { name: "New automation" });
    expect(within(dialog).getByTestId("automation-name")).toHaveTextContent("Refresh Launch board");
    expect(within(dialog).getByTestId("automation-prompt")).toHaveTextContent(
      /^Refresh this gadget as its guide describes\./,
    );
    expect(within(dialog).getByTestId("automation-schedule")).toHaveTextContent(/^$/);
  });

  it("isn't offered to viewers who can't ask for its actions, before it loads, or with automations off", async () => {
    const { unmount } = renderWithGadgets(
      <GadgetActions
        gadget={VIEW_ONLY}
        content={CONTENT}
        onDeleted={vi.fn()}
        shareInMenu={false}
      />,
    );
    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Gadget details" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Create automation" })).toBeNull();
    unmount();

    // Not before the published revision, and the automation it suggests, has loaded.
    const loading = renderWithGadgets(
      <GadgetActions gadget={EDITOR} onDeleted={vi.fn()} shareInMenu={false} />,
    );
    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Gadget details" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Create automation" })).toBeNull();
    loading.unmount();

    renderWithGadgets(
      <GadgetActions gadget={EDITOR} content={CONTENT} onDeleted={vi.fn()} shareInMenu={false} />,
      { info: { ...GADGETS_INFO, automations_enabled: false } },
    );
    openMenu();
    expect(await screen.findByRole("menuitem", { name: "Gadget details" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Create automation" })).toBeNull();
  });
});
