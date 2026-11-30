import { renderSidebar as renderSidebarAt } from "@/test/sidebarTestHelpers";
import { useLocation } from "react-router-dom";
import { conversation, conversationPage } from "@/test/sidebarMockHelpers";
import { PROJECT_KANBAN_BOARD_STORAGE_KEY } from "@/lib/projectKanbanPreferences";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
// Layout regression tests for the project-folder header's icon/chevron.
// Desired behaviour: a project folder shows its folder icon by default and,
// on desktop hover/focus, swaps that folder icon for a chevron *in place*
// (rather than trailing the name). On mobile (no hover) the folder icon
// stays put and the trailing chevron is shown instead. Plain section headers
// with no leading icon keep the old behaviour: a trailing chevron revealed on
// desktop hover/focus. These tests lock that structure in:
//   1. The project header renders the folder icon and an overlaid chevron in
//      the icon slot; the folder fades out and the chevron fades in on
//      desktop hover/focus.
//   2. The project header's trailing chevron is mobile-only (`md:hidden`).
//   3. A header without a leading icon (the "Projects" group header) keeps a
//      hover-revealed trailing chevron and does NOT swap an icon.

import { act, cleanup, fireEvent, screen, within } from "@testing-library/react";

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return {
    ...conversationHooksMock(),
    useProjects: () => ({ data: [{ id: "p_my", name: "My Project" }] }),
  };
});

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

import { type Conversation, useConversations } from "@/hooks/useConversations";

const useConvMock = vi.mocked(useConversations);

function mockConversations(conversations: Conversation[]) {
  const withData = conversationPage(conversations);
  useConvMock.mockImplementation(() => withData);
}

function renderSidebar(initialEntry = "/") {
  return renderSidebarAt({ route: initialEntry });
}

/** The <button> header for a section/folder, found by its accessible name. */
function headerButton(name: string): HTMLElement {
  return screen.getByRole("button", { name });
}

/** SVG elements expose `className` as an SVGAnimatedString, not a string;
 *  read the raw class attribute instead. */
function classOf(el: Element): string {
  return el.getAttribute("class") ?? "";
}

beforeEach(() => {
  mockConversations([]);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllTimers();
  vi.useRealTimers();
  window.history.replaceState({}, "", "/");
});

describe("project folder header icon/chevron", () => {
  it("shows the folder icon and overlays a chevron that swaps on desktop hover/focus", () => {
    renderSidebar();
    const header = headerButton("My Project");

    // Project folders are real rows, not muted section labels: use the shared
    // text-ui compact treatment with 8px insets/gap and foreground text.
    expect(header).toHaveClass(
      "sidebar-row",
      "h-auto",
      "min-h-0",
      "gap-2",
      "rounded-[var(--radius-otto-button)]",
      "px-2",
      "py-1.5",
      "md:py-1",
      "sidebar-compact-text",
      "text-foreground",
    );
    // Project names sit heavier than the regular-weight session rows below.
    expect(within(header).getByText("My Project")).toHaveClass("font-medium");

    const folder = header.querySelector(".lucide-folder") as HTMLElement;
    expect(folder).not.toBeNull();
    expect(folder).toHaveClass("text-muted-foreground");

    // The folder icon sits in a wrapper that fades out on desktop hover/focus.
    const folderWrapper = folder.parentElement as HTMLElement;
    expect(classOf(folderWrapper)).toMatch(/md:group-hover:opacity-0/);
    expect(classOf(folderWrapper)).toMatch(/md:group-focus-visible:opacity-0/);

    // A chevron shares the icon slot (absolute), hidden by default and fading
    // in on desktop hover/focus so it takes the folder's place.
    const chevrons = Array.from(header.querySelectorAll(".lucide-chevron-right"));
    const swap = chevrons.find((c) => classOf(c).includes("absolute")) as HTMLElement;
    expect(swap).toBeTruthy();
    expect(classOf(swap)).toMatch(/opacity-0/);
    expect(classOf(swap)).toMatch(/md:group-hover:opacity-100/);
    expect(classOf(swap)).toMatch(/md:group-focus-visible:opacity-100/);

    // The swap chevron lives in the same icon slot as the folder (not trailing
    // the title), so it overlays the folder position.
    expect(swap.parentElement).toBe(folderWrapper.parentElement);
  });

  it("keeps the project header's trailing chevron mobile-only", () => {
    renderSidebar();
    const header = headerButton("My Project");

    const chevrons = Array.from(header.querySelectorAll(".lucide-chevron-right"));
    // Two chevrons: the in-slot swap (absolute) and the trailing one.
    const trailing = chevrons.find((c) => !classOf(c).includes("absolute")) as HTMLElement;
    expect(trailing).toBeTruthy();
    // Trailing chevron is hidden on desktop (the swap replaces it there) and
    // shown on mobile where there's no hover.
    expect(classOf(trailing)).toMatch(/md:hidden/);
    expect(classOf(trailing)).not.toMatch(/md:group-hover:opacity-100/);
  });

  it("lists a highlighted ghost row under the project for a project-scoped composer", () => {
    renderSidebar("/?project=My%20Project");

    const header = headerButton("My Project");
    expect(header).not.toHaveAttribute("aria-current");
    expect(header).not.toHaveClass("bg-[var(--sidebar-active)]");
    expect(header.querySelector(".lucide-folder")).toHaveClass("text-muted-foreground");

    const ghost = within(header.closest("section")!).getByRole("link", { name: /^New session$/ });
    expect(ghost).toHaveAttribute("href", "/?project=My%20Project");
    expect(ghost).toHaveClass(
      "bg-[var(--sidebar-active)]",
      "text-[var(--sidebar-active-foreground)]",
    );

    const newSession = screen.getByTestId("new-chat-button");
    expect(newSession).not.toHaveClass("bg-[var(--sidebar-active)]");
    expect(newSession.querySelector("svg")).toHaveClass("text-muted-foreground");
  });

  it("shows a left-aligned empty-project message and new-session action", () => {
    renderSidebar();
    fireEvent.click(headerButton("My Project"));

    const action = screen
      .getAllByRole("link", { name: "new session" })
      .find((link) => link.getAttribute("href") === "/?project=My%20Project")!;
    const empty = action.closest(".sidebar-row")!;
    expect(empty.parentElement).toHaveClass("pl-6");
    expect(empty).toHaveClass(
      "sidebar-row",
      "sidebar-compact-text",
      "h-auto",
      "min-h-0",
      "w-full",
      "px-2",
      "py-1.5",
      "md:py-1",
      "justify-center",
      "rounded-[var(--radius-otto-button)]",
      "text-left",
      "text-muted-foreground",
    );
    expect(empty).not.toHaveClass(
      "ml-8",
      "mr-2",
      "border",
      "border-dashed",
      "items-center",
      "text-center",
      "px-0",
      "pb-2",
      "md:pb-2",
    );
    const message = empty.querySelector("p")!;
    expect(message).not.toHaveClass("text-ui");
    const body = message.querySelector("span")!;
    expect(body).not.toHaveClass("text-ui");
    expect(body).toHaveTextContent("No sessions. Start a new session.");
    expect(body).toContainElement(action);
    expect(message).toContainElement(action);
    expect(within(empty as HTMLElement).getByRole("link", { name: "new session" })).toBe(action);
    expect(action).toHaveAttribute("href", "/?project=My%20Project");
    expect(action).toHaveClass("text-primary", "hover:underline");
    expect(action).not.toHaveAttribute("data-slot", "button");
    expect(action.querySelector("svg")).toBeNull();
  });

  it("leaves iconless section headers with a hover-revealed trailing chevron and no swap", () => {
    renderSidebar();
    // The "Projects" group header carries no leading icon.
    const header = headerButton("Projects");

    // The parent section label uses the settings-scaled subtitle tier.
    expect(header).toHaveClass("gap-1", "pl-2", "text-sm", "font-normal");
    expect(header).not.toHaveClass("font-medium", "uppercase");

    expect(header.querySelector(".lucide-folder")).toBeNull();

    const chevrons = Array.from(header.querySelectorAll(".lucide-chevron-right"));
    // Exactly one chevron (no in-slot swap), and it is the classic
    // desktop-hover-revealed trailing caret — not mobile-only.
    expect(chevrons).toHaveLength(1);
    const [chevron] = chevrons;
    expect(classOf(chevron)).not.toMatch(/\babsolute\b/);
    expect(classOf(chevron)).not.toMatch(/md:hidden/);
    expect(classOf(chevron)).toMatch(/md:group-hover:opacity-100/);
  });
});

it("opens the project home from the row and expands or collapses it only from the chevron", () => {
  localStorage.clear();
  renderSidebarAt({ features: { project_kanban: true } });
  const header = headerButton("My Project");
  const title = within(header).getByText("My Project");
  const chevron = header.querySelector("[data-section-toggle]")!;
  expect(header).toHaveAttribute("aria-expanded", "false");

  fireEvent.click(title);
  expect(header).toHaveAttribute("aria-expanded", "false");
  expect(header).toHaveAttribute("aria-current", "page");
  expect(screen.getByTestId("new-chat-button")).not.toHaveClass("bg-[var(--sidebar-active)]");

  fireEvent.click(chevron);
  expect(header).toHaveAttribute("aria-expanded", "true");
  expect(
    within(header.closest("section")!).queryByRole("link", { name: /^New session$/ }),
  ).toBeNull();
  fireEvent.click(title);
  expect(header).toHaveAttribute("aria-expanded", "true");
  fireEvent.click(chevron);
  expect(header).toHaveAttribute("aria-expanded", "false");
  expect(header).toHaveAttribute("aria-current", "page");
});

it("keeps the project row a collapse toggle when the board is turned off in Settings", () => {
  localStorage.clear();
  localStorage.setItem(PROJECT_KANBAN_BOARD_STORAGE_KEY, "false");
  renderSidebarAt({ features: { project_kanban: true } });
  const header = headerButton("My Project");
  const title = within(header).getByText("My Project");

  fireEvent.click(title);
  expect(header).toHaveAttribute("aria-expanded", "true");
  expect(header).not.toHaveAttribute("aria-current");
  fireEvent.click(title);
  expect(header).toHaveAttribute("aria-expanded", "false");
  localStorage.clear();
});

it("opens New project without toggling the Projects header", () => {
  renderSidebar();
  const projects = headerButton("Projects");
  const expanded = projects.getAttribute("aria-expanded");
  fireEvent.click(projects);
  expect(projects.getAttribute("aria-expanded")).not.toBe(expanded);
  const afterToggle = projects.getAttribute("aria-expanded");
  fireEvent.click(screen.getByRole("button", { name: "New project" }));
  expect(screen.getByRole("dialog", { name: "New project" })).toBeVisible();
  expect(projects.getAttribute("aria-expanded")).toBe(afterToggle);
});

function NavigationPath() {
  return <span data-testid="navigation-path">{useLocation().pathname}</span>;
}

function renderBrowserSidebar() {
  localStorage.clear();
  window.history.replaceState({}, "", "/c/conv_a");
  mockConversations([conversation("conv_a"), conversation("conv_b")]);
  const acknowledgements: (() => void)[] = [];
  const browserSetActive = vi.fn((id: string | null) =>
    id === null
      ? new Promise((resolve) => {
          acknowledgements.push(() => resolve({ ok: true }));
        })
      : Promise.resolve({ ok: true }),
  );
  vi.stubGlobal("omnigentDesktop", { browserSetActive });
  renderSidebarAt({
    route: "/c/conv_a",
    features: { project_kanban: true },
    children: (
      <>
        <NavigationPath />
        <div data-native-browser-view="conv_a" />
      </>
    ),
  });
  return { browserSetActive, acknowledgements };
}

it.each(["session", "project", "nav", "removed"])(
  "defers the sidebar %s click until native detach acknowledges",
  async (kind) => {
    const { browserSetActive, acknowledgements } = renderBrowserSidebar();
    const target =
      kind === "session" || kind === "removed"
        ? screen.getByText("conv_b")
        : kind === "project"
          ? headerButton("My Project")
          : screen.getByRole("link", { name: "Inbox" });
    const clicked = vi.fn();
    target.addEventListener("click", clicked);
    await act(async () => fireEvent.click(target, { detail: 1 }));
    expect(browserSetActive).toHaveBeenCalledWith(null);
    expect(screen.getByTestId("navigation-path")).toHaveTextContent("/c/conv_a");
    expect(target.closest("a,button")).toHaveAttribute("data-browser-pending");
    if (kind === "removed") target.remove();
    await act(async () => acknowledgements[0]());
    if (kind === "removed") {
      expect(clicked).not.toHaveBeenCalled();
      expect(browserSetActive).toHaveBeenLastCalledWith("conv_a");
      expect(screen.getByTestId("navigation-path")).toHaveTextContent("/c/conv_a");
      return;
    }
    expect(clicked).toHaveBeenCalledOnce();
    expect(clicked.mock.calls[0][0].target).toBe(target);
    expect(clicked.mock.calls[0][0].detail).toBe(1);
    expect(browserSetActive).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("navigation-path")).toHaveTextContent(
      kind === "session" ? "/c/conv_b" : kind === "project" ? "/projects/My%20Project" : "/inbox",
    );
  },
);

it("restores a canceled source click, ignores superseded clicks, and caps the latest wait", async () => {
  const { browserSetActive, acknowledgements } = renderBrowserSidebar();
  vi.useFakeTimers();
  await act(async () => fireEvent.click(screen.getByText("conv_b")));
  await act(async () => fireEvent.click(screen.getByText("conv_a")));
  expect(browserSetActive).toHaveBeenLastCalledWith("conv_a");
  await act(async () => fireEvent.click(screen.getByText("conv_b")));
  await act(async () => fireEvent.click(screen.getByRole("link", { name: "Inbox" })));
  await act(async () => {
    acknowledgements[0]();
    acknowledgements[1]();
  });
  await act(async () => vi.advanceTimersByTimeAsync(1999));
  expect(screen.getByTestId("navigation-path")).toHaveTextContent("/c/conv_a");
  await act(async () => vi.advanceTimersByTimeAsync(1));
  expect(screen.getByTestId("navigation-path")).toHaveTextContent("/inbox");
});

it("leaves web navigation synchronous without the native bridge", () => {
  const { browserSetActive } = renderBrowserSidebar();
  vi.stubGlobal("omnigentDesktop", undefined);
  fireEvent.click(screen.getByRole("link", { name: "Inbox" }));
  expect(screen.getByTestId("navigation-path")).toHaveTextContent("/inbox");
  expect(browserSetActive).not.toHaveBeenCalled();
});
