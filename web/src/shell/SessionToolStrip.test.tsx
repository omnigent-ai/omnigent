// Guards the session tool strip: pin, unpin, reorder and saved order across reloads.
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { SessionToolStrip } from "./SessionToolStrip";

const tools = [
  ["files", "Files"],
  ["changes", "Changes"],
  ["github", "GitHub"],
  ["subagents", "Subagents"],
  ["browser", "Browser"],
  ["shell", "Shell"],
  ["sidechat", "Side chat"],
  ["tasks", "Tasks"],
  ["content-search", "Search"],
  ["chrome-browser", "Chrome browser"],
].map(([id, label]) => ({ id, label, icon: <svg aria-hidden="true" /> }));

const defaultLabels = ["Files", "Changes", "GitHub", "Subagents", "Browser", "More tools"];

function InteractiveStrip({
  initialActiveId,
  available,
}: {
  initialActiveId: string | null;
  available: typeof tools;
}) {
  const [activeId, setActiveId] = useState(initialActiveId);
  return (
    <SessionToolStrip
      tools={available}
      activeId={activeId}
      onSelect={setActiveId}
      onCollapse={() => setActiveId(null)}
    />
  );
}

function strip(initialActiveId: string | null = null, available = tools) {
  const props = { initialActiveId, available };
  return { ...render(<InteractiveStrip {...props} />), props };
}

function railLabels(rail = screen.getByRole("toolbar", { name: "Session tools" })) {
  return within(rail)
    .getAllByRole("button")
    .map((button) => button.getAttribute("aria-label"));
}

function menuLabels() {
  return within(screen.getByRole("list", { name: "Available tools" }))
    .getAllByRole("button", { name: /^Open / })
    .map((button) => button.getAttribute("aria-label")?.slice(5));
}

beforeEach(() => localStorage.clear());
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("defaults to five ordered pins and permanent More, with no selected tool when closed", () => {
  strip();
  expect(railLabels()).toEqual(defaultLabels);
  expect(screen.getByRole("button", { name: "More tools" })).toHaveAttribute(
    "aria-pressed",
    "false",
  );
  expect(screen.getByRole("toolbar").querySelector('[aria-pressed="true"]')).toBeNull();
});

it("collapses an active rail tool but always selects from the menu, including an unpinned active tool", async () => {
  strip("files");
  await userEvent.click(screen.getByRole("button", { name: "Files" }));
  expect(screen.getByRole("button", { name: "Files" })).toHaveAttribute("aria-pressed", "false");
  await userEvent.click(screen.getByRole("button", { name: "More tools" }));
  await userEvent.click(screen.getByRole("button", { name: "Open Files" }));
  expect(screen.getByRole("button", { name: "Files" })).toHaveAttribute("aria-pressed", "true");
  await userEvent.click(screen.getByRole("button", { name: "More tools" }));
  await userEvent.click(screen.getByRole("button", { name: "Unpin Files" }));
  expect(screen.getByRole("dialog")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Files" })).toBeNull();
  expect(screen.getByRole("button", { name: "More tools" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await userEvent.click(screen.getByRole("button", { name: "Open Files" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.getByRole("button", { name: "More tools" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
});

it("shares pin and keyboard order changes across mounted strips and reloads without closing the menu", async () => {
  const { unmount, props } = strip();
  const other = render(<InteractiveStrip {...props} />);
  const rails = screen.getAllByRole("toolbar", { name: "Session tools" });
  await userEvent.click(within(rails[0]).getByRole("button", { name: "More tools" }));
  expect(menuLabels()).toEqual(tools.map((tool) => tool.label));
  await userEvent.click(screen.getByRole("button", { name: "Pin Shell" }));
  const grip = screen.getByRole("button", { name: "Reorder Shell" });
  await userEvent.click(grip);
  await userEvent.keyboard("{ArrowUp}");
  expect(grip).toHaveFocus();
  await userEvent.keyboard("{ArrowDown}{ArrowDown}");
  expect(grip).toHaveFocus();
  expect(menuLabels().slice(5, 7)).toEqual(["Side chat", "Shell"]);
  await userEvent.keyboard("{ArrowUp}{ArrowUp}");
  expect(grip).toHaveFocus();
  expect(screen.getByRole("dialog")).toBeInTheDocument();
  const expected = ["Files", "Changes", "GitHub", "Subagents", "Shell", "Browser", "More tools"];
  expect(railLabels(rails[0])).toEqual(expected);
  expect(railLabels(rails[1])).toEqual(expected);
  unmount();
  other.unmount();
  strip();
  expect(railLabels()).toEqual(expected);
});

it("uses Chrome as the default Browser fallback and keeps its pin preference when native Browser returns", async () => {
  const fallbackTools = tools.filter((tool) => tool.id !== "browser");
  const { rerender, props } = strip(null, fallbackTools);
  expect(railLabels()).toEqual(defaultLabels);
  await userEvent.click(screen.getByRole("button", { name: "Browser" }));
  expect(screen.getByRole("button", { name: "Browser" })).toHaveAttribute("aria-pressed", "true");
  await userEvent.click(screen.getByRole("button", { name: "More tools" }));
  await userEvent.click(screen.getByRole("button", { name: "Unpin Browser" }));
  await userEvent.keyboard("{Escape}");
  rerender(
    <InteractiveStrip
      {...props}
      available={tools.filter((tool) => tool.id !== "browser" && tool.id !== "chrome-browser")}
    />,
  );
  rerender(<InteractiveStrip {...props} available={tools} />);
  expect(railLabels()).toEqual(["Files", "Changes", "GitHub", "Subagents", "More tools"]);
});

it("opens by keyboard, restores focus on Escape, and dismisses on an outside click", async () => {
  strip();
  const trigger = screen.getByRole("button", { name: "More tools" });
  trigger.focus();
  await userEvent.keyboard("{ArrowLeft}");
  expect(screen.getByRole("button", { name: "Open Files" })).toHaveFocus();
  await userEvent.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(trigger).toHaveFocus();
  await userEvent.keyboard("{Enter}");
  expect(screen.getByRole("dialog")).toBeInTheDocument();
  await userEvent.click(document.body);
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("uses 180ms hover and leave grace without stealing focus, and a click keeps a hovered menu open", () => {
  vi.useFakeTimers();
  render(<input aria-label="Message" />);
  strip();
  const input = screen.getByRole("textbox");
  input.focus();
  const trigger = screen.getByRole("button", { name: "More tools" });
  fireEvent.pointerEnter(trigger, { pointerType: "mouse" });
  act(() => vi.advanceTimersByTime(179));
  expect(screen.queryByRole("dialog")).toBeNull();
  act(() => vi.advanceTimersByTime(1));
  expect(screen.getByRole("dialog")).toBeInTheDocument();
  expect(input).toHaveFocus();
  fireEvent.pointerLeave(trigger);
  act(() => vi.advanceTimersByTime(179));
  fireEvent.pointerEnter(screen.getByRole("dialog"));
  act(() => vi.advanceTimersByTime(1));
  expect(screen.getByRole("dialog")).toBeInTheDocument();
  fireEvent.pointerLeave(screen.getByRole("dialog"));
  act(() => vi.advanceTimersByTime(180));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(input).toHaveFocus();
  fireEvent.pointerEnter(trigger, { pointerType: "mouse" });
  act(() => vi.advanceTimersByTime(180));
  fireEvent.click(trigger);
  expect(screen.getByRole("button", { name: "Open Files" })).toHaveFocus();
  fireEvent.pointerLeave(trigger);
  fireEvent.pointerLeave(screen.getByRole("dialog"));
  act(() => vi.advanceTimersByTime(180));
  expect(screen.getByRole("dialog")).toBeInTheDocument();
});

it.each([false, true])(
  "previews a drag with a stable menu and %s after-target insertion, then saves on drop",
  async (after) => {
    strip();
    await userEvent.click(screen.getByRole("button", { name: "More tools" }));
    const grip = screen.getByRole("button", { name: "Reorder Files" });
    const target = screen.getByRole("button", { name: "Open GitHub" }).closest("li")!;
    vi.spyOn(target, "getBoundingClientRect").mockReturnValue({ top: 100, height: 32 } as DOMRect);
    const dataTransfer = { setData: vi.fn(), effectAllowed: "", dropEffect: "" };
    const dragAt = (type: string) => {
      const event = new MouseEvent(type, {
        bubbles: true,
        cancelable: true,
        clientY: after ? 128 : 104,
      });
      Object.defineProperty(event, "dataTransfer", { value: dataTransfer });
      fireEvent(target, event);
    };
    fireEvent.dragStart(grip, { dataTransfer });
    dragAt("dragover");
    const expected = after
      ? ["Changes", "GitHub", "Files", "Subagents", "Browser", "More tools"]
      : ["Changes", "Files", "GitHub", "Subagents", "Browser", "More tools"];
    expect(railLabels()).toEqual(expected);
    expect(menuLabels()).toEqual(tools.map((tool) => tool.label));
    expect(target.querySelector("[data-drop-position]")).toHaveAttribute(
      "data-drop-position",
      after ? "after" : "before",
    );
    dragAt("dragover");
    expect(railLabels()).toEqual(expected);
    dragAt("drop");
    expect(menuLabels().slice(0, 3)).toEqual(expected.slice(0, 3));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(target.querySelector("[data-drop-position]")).toBeNull();
  },
);

it("disables tool opening and safely falls back from corrupt or blocked storage", async () => {
  localStorage.setItem("omnigent:session-tool-strip", '{"pinned":[null],"order":[]}');
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new Error("Storage blocked");
  });
  strip(
    null,
    tools.map((tool) => ({ ...tool, disabled: tool.id === "files" })),
  );
  expect(railLabels()).toEqual(defaultLabels);
  expect(screen.getByRole("button", { name: "Files" })).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "More tools" }));
  expect(screen.getByRole("button", { name: "Open Files" })).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Pin Shell" }));
  expect(screen.getByRole("button", { name: "Shell" })).toBeInTheDocument();
  expect(screen.getByRole("toolbar").querySelector('[aria-pressed="true"]')).toBeNull();
});

it("follows localStorage events and preserves an unavailable tool's saved place and pin", async () => {
  const { rerender, props } = strip();
  const stored = {
    pinned: ["shell", "files", "browser"],
    order: ["shell", "files", "browser", "changes", "github", "subagents"],
  };
  localStorage.setItem("omnigent:session-tool-strip", JSON.stringify(stored));
  act(() =>
    window.dispatchEvent(
      new StorageEvent("storage", {
        key: "omnigent:session-tool-strip",
        storageArea: localStorage,
      }),
    ),
  );
  expect(railLabels()).toEqual(["Shell", "Files", "Browser", "More tools"]);
  rerender(<InteractiveStrip {...props} available={tools.filter((tool) => tool.id !== "shell")} />);
  await userEvent.click(screen.getByRole("button", { name: "More tools" }));
  await userEvent.click(screen.getByRole("button", { name: "Pin Changes" }));
  await userEvent.click(screen.getByRole("button", { name: "Reorder Changes" }));
  await userEvent.keyboard("{ArrowUp}{Escape}");
  rerender(<InteractiveStrip {...props} />);
  expect(railLabels()).toEqual(["Shell", "Files", "Changes", "Browser", "More tools"]);
  expect(JSON.parse(localStorage.getItem("omnigent:session-tool-strip")!)).toEqual({
    pinned: [...stored.pinned, "changes"],
    order: [
      "shell",
      "files",
      "changes",
      "browser",
      "github",
      "subagents",
      "sidechat",
      "tasks",
      "content-search",
      "chrome-browser",
    ],
  });
});
