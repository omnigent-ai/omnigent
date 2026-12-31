import { useState } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import {
  HarnessPicker,
  HarnessPickerConfigPage,
  HarnessPickerEntry,
  HarnessPickerSubContent,
  HarnessPickerSubTrigger,
} from "./HarnessPicker";
import {
  DropdownMenuItem,
  DropdownMenuSub,
  DropdownMenuSubTrigger,
} from "@/components/ui/dropdown-menu";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

function PickerFixture({
  mobile = false,
  disabled = false,
  tooltipVariant = "default",
  nested = false,
  active = true,
  editable = true,
  modal,
}: {
  modal?: boolean;
  mobile?: boolean;
  disabled?: boolean;
  tooltipVariant?: "default" | "session-info";
  nested?: boolean;
  active?: boolean;
  editable?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [configOpen, setConfigOpen] = useState(false);
  // A real focusable option (role=menuitem) so the Escape test can start focus
  // on an actual flyout option, not the menu container.
  const config = (
    <DropdownMenuItem data-testid="config-option">Model configuration</DropdownMenuItem>
  );
  const entry = (
    <HarnessPickerEntry
      icon={<span>Icon</span>}
      label="Claude Code"
      summary="Opus 4.8 (1M)"
      active={active}
      editable={editable}
      isMobile={mobile}
      open={configOpen}
      onOpenChange={setConfigOpen}
      configContent={config}
      configTestId="config-menu"
      testId="entry"
      summaryTestId="model"
      editTestId="edit"
    />
  );
  return (
    <HarnessPicker
      modal={modal}
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (!next) setConfigOpen(false);
      }}
      trigger={{ label: "Harness", model: "Opus 4.8 (1M)", disabled }}
      tooltip="Current harness configuration"
      tooltipTestId="tooltip"
      tooltipVariant={tooltipVariant}
      testId="menu"
      configOpen={configOpen}
    >
      {mobile && configOpen ? (
        <HarnessPickerConfigPage onBack={() => setConfigOpen(false)} backTestId="back">
          {config}
        </HarnessPickerConfigPage>
      ) : nested ? (
        <DropdownMenuSub>
          <DropdownMenuSubTrigger data-testid="other">Other...</DropdownMenuSubTrigger>
          <HarnessPickerSubContent className="composer-agent-menu" data-testid="other-menu">
            {entry}
          </HarnessPickerSubContent>
        </DropdownMenuSub>
      ) : (
        entry
      )}
    </HarnessPicker>
  );
}

function GraceAreaPicker() {
  const [open, setOpen] = useState(false);
  const [configOpen, setConfigOpen] = useState(false);
  return (
    <HarnessPicker
      open={open}
      onOpenChange={setOpen}
      trigger={{ label: "Harness", model: "Default" }}
      testId="menu"
    >
      <DropdownMenuSub>
        <HarnessPickerSubTrigger data-testid="other">Other...</HarnessPickerSubTrigger>
        <HarnessPickerSubContent data-testid="other-menu">
          <DropdownMenuItem data-testid="last-harness">Last harness</DropdownMenuItem>
        </HarnessPickerSubContent>
      </DropdownMenuSub>
      <HarnessPickerEntry
        icon={<span>Icon</span>}
        label="Polly"
        summary="Default"
        active={false}
        open={configOpen}
        onOpenChange={setConfigOpen}
        configContent={<DropdownMenuItem>Model configuration</DropdownMenuItem>}
        testId="sibling"
        configTestId="sibling-config"
      />
    </HarnessPicker>
  );
}

function retainClosingMenus() {
  const getComputedStyle = window.getComputedStyle.bind(window);
  vi.spyOn(window, "getComputedStyle").mockImplementation((element, pseudo) => {
    const styles = getComputedStyle(element, pseudo);
    if (element.getAttribute("role") !== "menu") return styles;
    // jsdom does not run the exit animation that keeps Radix content mounted.
    return new Proxy(styles, {
      get(target, property) {
        if (property === "animationName")
          return element.getAttribute("data-state") === "closed" ? "menu-exit" : "menu-enter";
        const value = Reflect.get(target, property);
        return typeof value === "function" ? value.bind(target) : value;
      },
    });
  });
}

describe("HarnessPicker", () => {
  it.each(
    [
      { depth: 0, editable: false },
      { depth: 0, editable: true },
      { depth: 1, editable: true },
      { depth: 2, editable: true },
    ].flatMap((entry) =>
      ["pointerout", "pointermove"].map((eventType) => ({ ...entry, eventType })),
    ),
  )(
    "preserves outside input through a closing menu's late pointer event: %j",
    async ({ depth, editable, eventType }) => {
      retainClosingMenus();
      const user = userEvent.setup({ skipHover: true });
      const onBlur = vi.fn();
      render(
        <>
          <input aria-label="Draft" defaultValue="9:3" onBlur={onBlur} />
          <PickerFixture nested={depth === 2} editable={editable} />
        </>,
      );
      fireEvent.pointerDown(screen.getByRole("button", { name: "Harness" }), { button: 0 });
      if (depth === 2) fireEvent.click(screen.getByTestId("other"));
      if (depth > 0) fireEvent.click(screen.getByTestId("edit"));
      const departing = screen.getByTestId(depth > 0 ? "config-option" : "model");
      const menu = departing.closest<HTMLElement>('[role="menu"]')!;
      const draft = screen.getByRole("textbox", { name: "Draft" }) as HTMLInputElement;
      // Create the event before closing; deliver it after the actual Radix state change.
      const latePointer = new PointerEvent(eventType, {
        bubbles: true,
        cancelable: true,
        pointerType: "mouse",
        relatedTarget: draft,
      });
      await user.click(draft);
      draft.setSelectionRange(3, 3);
      expect(menu).toBeInTheDocument();
      expect(menu).toHaveAttribute("data-state", "closed");
      const focusMenu = vi.spyOn(menu, "focus");

      fireEvent(departing, latePointer);

      expect(draft).toHaveFocus();
      expect(onBlur).not.toHaveBeenCalled();
      expect(focusMenu).not.toHaveBeenCalled();
      expect(draft.selectionStart).toBe(3);
      await user.keyboard("7");
      expect(draft).toHaveValue("9:37");
      expect(draft.selectionStart).toBe(4);
      fireEvent(
        menu,
        Object.assign(new Event("animationend", { bubbles: true }), { animationName: "menu-exit" }),
      );
      expect(menu).not.toBeInTheDocument();
      expect(draft).toHaveFocus();
    },
  );

  it.each(["pointerout", "pointermove"])(
    "allows %s focus again after reopening a closing menu",
    async (eventType) => {
      retainClosingMenus();
      const user = userEvent.setup({ skipHover: true });
      render(
        <>
          <input aria-label="Draft" />
          <PickerFixture editable={false} />
        </>,
      );
      const trigger = screen.getByRole("button", { name: "Harness" });
      await user.click(trigger);
      const menu = screen.getByTestId("menu");
      await user.click(screen.getByRole("textbox", { name: "Draft" }));
      expect(menu).toHaveAttribute("data-state", "closed");
      await user.click(trigger);
      expect(screen.getByTestId("menu")).toBe(menu);
      expect(menu).toHaveAttribute("data-state", "open");
      act(() => screen.getByTestId("entry").focus());
      const focusMenu = vi.spyOn(menu, "focus");

      const pointer = new PointerEvent(eventType, {
        bubbles: true,
        cancelable: true,
        pointerType: "mouse",
        relatedTarget: document.body,
      });
      fireEvent(screen.getByTestId("model"), pointer);

      expect(pointer.defaultPrevented).toBe(false);
      expect(focusMenu).toHaveBeenCalledTimes(eventType === "pointerout" ? 1 : 0);
      expect(screen.getByTestId("entry")).toHaveFocus();
    },
  );

  it.each(["pointerout", "pointermove"])(
    "keeps open cycle-preview %s behavior when the full picker is closed",
    (eventType) => {
      render(
        <HarnessPicker
          open={false}
          onOpenChange={vi.fn()}
          trigger={{ label: "Harness", model: "Opus" }}
          testId="menu"
          cyclePreview={{
            testId: "preview-models",
            header: "Models",
            choices: [{ key: "opus", label: "Opus", checked: true }],
          }}
        >
          <DropdownMenuItem>Full configuration</DropdownMenuItem>
        </HarnessPicker>,
      );
      const menu = screen.getByTestId("menu");
      const choice = screen.getByRole("menuitemcheckbox", { name: "Opus" });
      act(() => choice.focus());
      expect(menu).toHaveAttribute("data-state", "open");

      const pointer = new PointerEvent(eventType, {
        bubbles: true,
        cancelable: true,
        pointerType: "mouse",
        relatedTarget: document.body,
      });
      fireEvent(choice, pointer);

      expect(pointer.defaultPrevented).toBe(false);
      expect(eventType === "pointerout" ? menu : choice).toHaveFocus();
    },
  );

  it.each(["click", "Enter", " ", "ArrowDown"])(
    "opens the full picker directly from a cycle preview with %s",
    async (gesture) => {
      function PreviewPicker() {
        const [open, setOpen] = useState(false);
        const [preview, setPreview] = useState(true);
        return (
          <HarnessPicker
            open={open}
            onOpenChange={setOpen}
            trigger={{ label: "Harness", model: "Opus" }}
            onDismissCyclePreview={() => setPreview(false)}
            cyclePreview={
              preview
                ? {
                    testId: "preview-models",
                    header: "Models",
                    choices: [{ key: "opus", label: "Opus", checked: true }],
                  }
                : undefined
            }
          >
            <DropdownMenuItem data-active="true">Full configuration</DropdownMenuItem>
          </HarnessPicker>
        );
      }
      render(<PreviewPicker />);
      const trigger = screen.getByRole("button", { name: "Harness" });
      if (gesture === "click") fireEvent.pointerDown(trigger, { button: 0 });
      else fireEvent.keyDown(trigger, { key: gesture });
      await waitFor(() => expect(screen.getByText("Full configuration")).toHaveFocus());
      expect(screen.queryByRole("menuitemcheckbox", { name: "Opus" })).toBeNull();
    },
  );

  it.each(["preview choice", "outside input", "full menu"])(
    "preserves the intended focus when leaving a cycle preview for %s",
    async (destination) => {
      const picker = (mode: "closed" | "preview" | "menu") => (
        <>
          <input aria-label="Draft" />
          <input aria-label="Other input" />
          <HarnessPicker
            open={mode === "menu"}
            onOpenChange={vi.fn()}
            trigger={{ label: "Harness", model: "Opus" }}
            cyclePreview={
              mode === "preview"
                ? {
                    testId: "preview-models",
                    header: "Models",
                    choices: [{ key: "opus", label: "Opus", checked: true, onSelect: vi.fn() }],
                  }
                : undefined
            }
          >
            <DropdownMenuItem data-active="true">Full configuration</DropdownMenuItem>
          </HarnessPicker>
        </>
      );
      const { rerender } = render(picker("closed"));
      const draft = screen.getByRole("textbox", { name: "Draft" });
      act(() => draft.focus());
      rerender(picker("preview"));
      const choice = await screen.findByRole("menuitemcheckbox", { name: "Opus" });
      expect(draft).toHaveFocus();

      if (destination === "full menu") {
        rerender(picker("menu"));
        await waitFor(() => expect(screen.getByText("Full configuration")).toHaveFocus());
      } else {
        const outside = screen.getByRole("textbox", { name: "Other input" });
        act(() => (destination === "preview choice" ? choice : outside).focus());
        rerender(picker("closed"));
        await waitFor(() =>
          expect(destination === "preview choice" ? draft : outside).toHaveFocus(),
        );
        expect(screen.queryByRole("menu")).toBeNull();
      }
    },
  );

  it.each([
    ["right", "sideways"],
    ["left", "sideways"],
    ["left", "vertical"],
  ])(
    "keeps a %s submenu open while crossing a harness row toward its lower items after a %s approach",
    (side, approach) => {
      render(<GraceAreaPicker />);
      fireEvent.pointerDown(screen.getByRole("button", { name: "Harness" }), { button: 0 });
      const other = screen.getByTestId("other");
      fireEvent.click(other);
      const submenu = screen.getByTestId("other-menu");
      expect(submenu).toHaveClass("menu-surface");
      // Mirror the diagonal path for flyouts flipped by viewport collisions.
      vi.spyOn(submenu, "getBoundingClientRect").mockReturnValue(
        new DOMRect(side === "right" ? 200 : 0, 0, 100, 300),
      );
      submenu.dataset.side = side;
      const x = (rightX: number) => (side === "right" ? rightX : 300 - rightX);
      // A vertical approach leaves the trigger on the pointer's first move toward the flyout.
      const vertical = approach === "vertical";
      fireEvent.pointerMove(other, {
        pointerType: "mouse",
        clientX: vertical ? x(80) : x(60),
        clientY: vertical ? 60 : 80,
      });
      fireEvent.pointerMove(other, { pointerType: "mouse", clientX: x(80), clientY: 80 });
      const sibling = screen.getByTestId("sibling");
      fireEvent.pointerLeave(other, {
        pointerType: "mouse",
        clientX: x(100),
        clientY: 80,
        relatedTarget: sibling,
      });
      fireEvent.pointerMove(sibling, { pointerType: "mouse", clientX: x(150), clientY: 120 });
      expect(submenu).toBeInTheDocument();
      expect(other).toHaveFocus();
      expect(screen.queryByTestId("sibling-config")).not.toBeInTheDocument();

      const last = screen.getByTestId("last-harness");
      fireEvent.pointerLeave(sibling, {
        pointerType: "mouse",
        clientX: x(190),
        clientY: 180,
        relatedTarget: last,
      });
      fireEvent.pointerMove(last, { pointerType: "mouse", clientX: x(210), clientY: 200 });
      expect(submenu).toBeInTheDocument();
      expect(last).toHaveFocus();
      fireEvent.click(last);
      expect(screen.queryByTestId("menu")).not.toBeInTheDocument();
    },
  );

  it("keeps a left flyout open when it opens under a resting pointer", () => {
    render(<GraceAreaPicker />);
    fireEvent.pointerDown(screen.getByRole("button", { name: "Harness" }), { button: 0 });
    const other = screen.getByTestId("other");
    fireEvent.pointerMove(other, { pointerType: "mouse", clientX: 202, clientY: 80 });
    fireEvent.click(other);
    const submenu = screen.getByTestId("other-menu");
    vi.spyOn(submenu, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 204, 300));
    submenu.dataset.side = "left";
    const last = screen.getByTestId("last-harness");
    // The flyout overlaps the row's edge, so it appears under the pointer without any movement.
    fireEvent.pointerLeave(other, {
      pointerType: "mouse",
      clientX: 202,
      clientY: 80,
      relatedTarget: last,
    });
    fireEvent.pointerMove(last, { pointerType: "mouse", clientX: 202, clientY: 80 });
    expect(submenu).toBeInTheDocument();
    expect(last).toHaveFocus();
  });

  it("focuses a hovered harness without opening configuration, then allows keyboard editing", async () => {
    render(<GraceAreaPicker />);
    fireEvent.pointerDown(screen.getByRole("button", { name: "Harness" }), { button: 0 });
    fireEvent.click(screen.getByTestId("other"));
    const sibling = screen.getByTestId("sibling");
    vi.useFakeTimers();
    fireEvent.pointerMove(sibling, { pointerType: "mouse", clientX: 50, clientY: 150 });
    act(() => vi.advanceTimersByTime(500));
    expect(sibling).toHaveFocus();
    expect(screen.queryByTestId("other-menu")).not.toBeInTheDocument();
    expect(screen.queryByTestId("sibling-config")).not.toBeInTheDocument();
    vi.useRealTimers();
    fireEvent.keyDown(sibling, { key: "ArrowRight" });
    await waitFor(() => expect(screen.getByText("Model configuration")).toHaveFocus());
  });

  it.each([false, true])("shares row geometry and config navigation on mobile=%s", (mobile) => {
    render(<PickerFixture mobile={mobile} />);
    fireEvent.pointerDown(screen.getByRole("button", { name: "Harness" }), { button: 0 });
    expect(screen.getByTestId("menu")).toHaveClass(
      "menu-surface",
      "w-[17.5rem]",
      "min-w-[17.5rem]",
      "p-2",
    );
    expect(screen.getByTestId("entry").closest("[data-harness-menu-row]")).toHaveClass("min-h-8");
    expect(screen.getByTestId("entry")).toHaveAttribute("data-active", "true");
    expect(screen.getByTestId("model")).toHaveClass("text-right");
    expect(screen.getByTestId("edit")).toHaveTextContent("Edit");
    expect(screen.getByTestId("edit")).toHaveClass("opacity-100");
    expect(screen.getByTestId("edit")).toHaveClass("hover:underline");
    expect(screen.queryByTestId("tooltip")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("edit"));
    expect(screen.getByText("Model configuration")).toBeInTheDocument();
    if (mobile) {
      fireEvent.click(screen.getByTestId("back"));
      expect(screen.getByTestId("entry")).toBeInTheDocument();
      expect(screen.queryByText("Model configuration")).not.toBeInTheDocument();
    }
  });

  it("keeps a non-modal picker open while focusing its active row inside a dialog", async () => {
    const user = userEvent.setup();
    render(
      <Dialog open>
        <DialogContent>
          <DialogTitle>Configure automation</DialogTitle>
          <DialogDescription>Choose the harness for this automation.</DialogDescription>
          <PickerFixture />
        </DialogContent>
      </Dialog>,
    );

    await user.click(screen.getByRole("button", { name: "Harness" }));

    await waitFor(() => expect(screen.getByTestId("menu")).toBeInTheDocument());
    expect(screen.getByTestId("entry")).toHaveFocus();
  });

  it.each([0, 1, 2])(
    "lets the first outside click reach its target with submenu depth %s",
    async (depth) => {
      // Flyout hover geometry needs a browser; this case verifies click/focus delivery.
      const user = userEvent.setup({ skipHover: true });
      const onOutsideClick = vi.fn();
      render(
        <>
          <textarea aria-label="Message" />
          <button type="button" onClick={onOutsideClick}>
            Other control
          </button>
          <PickerFixture nested={depth === 2} />
        </>,
      );
      const trigger = screen.getByRole("button", { name: "Harness" });
      const openPicker = async () => {
        await user.click(trigger);
        if (depth === 2) await user.click(screen.getByTestId("other"));
        if (depth > 0) await user.click(screen.getByTestId("edit"));
        expect(screen.getAllByRole("menu")).toHaveLength(depth + 1);
      };
      await openPicker();
      const textarea = screen.getByRole("textbox", { name: "Message" });
      await user.click(textarea);
      await waitFor(() => expect(screen.queryByTestId("menu")).not.toBeInTheDocument());
      expect(textarea).toHaveFocus();
      await user.keyboard("continue typing");
      expect(textarea).toHaveValue("continue typing");

      await openPicker();
      const outside = screen.getByRole("button", { name: "Other control" });
      await user.click(outside);
      await waitFor(() => expect(screen.queryByTestId("menu")).not.toBeInTheDocument());
      expect(outside).toHaveFocus();
      expect(onOutsideClick).toHaveBeenCalledTimes(1);
      await user.tab();
      expect(trigger).toHaveFocus();
      expect(trigger).not.toHaveAttribute("data-pointer-interaction");

      await openPicker();
      await user.keyboard("{Escape}");
      await waitFor(() => expect(trigger).toHaveFocus());
      expect(screen.queryByTestId("menu")).not.toBeInTheDocument();
    },
  );

  it("preserves pointer-vs-keyboard trigger ring behavior for explicit modal embeddings", async () => {
    render(<PickerFixture modal />);
    const trigger = screen.getByRole("button", { name: "Harness" });
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    await waitFor(() => expect(screen.getByTestId("entry")).toHaveFocus());
    fireEvent.pointerDown(document.body, { button: 0 });
    await waitFor(() => expect(trigger).toHaveFocus());
    expect(screen.queryByTestId("menu")).not.toBeInTheDocument();
    expect(trigger).toHaveAttribute("data-pointer-interaction", "true");
    expect(trigger).toHaveClass("data-[pointer-interaction=true]:focus-visible:ring-0");

    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    await waitFor(() => expect(screen.getByTestId("entry")).toHaveFocus());
    fireEvent.keyDown(screen.getByTestId("entry"), { key: "Escape" });
    await waitFor(() => expect(trigger).toHaveFocus());
    expect(trigger).not.toHaveAttribute("data-pointer-interaction");
  });

  it("does not carry modal pointer ring suppression into a later keyboard visit", async () => {
    render(<PickerFixture modal />);
    const trigger = screen.getByRole("button", { name: "Harness" });
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    await waitFor(() => expect(screen.getByTestId("entry")).toHaveFocus());
    fireEvent.pointerDown(document.body, { button: 0 });
    await waitFor(() => expect(trigger).toHaveFocus());
    expect(trigger).toHaveAttribute("data-pointer-interaction", "true");
    fireEvent.blur(trigger);
    expect(trigger).not.toHaveAttribute("data-pointer-interaction");
  });

  it("does not suppress later keyboard entry after hovering an unfocused closed trigger", () => {
    render(<PickerFixture />);
    const trigger = screen.getByRole("button", { name: "Harness" });
    fireEvent.pointerMove(trigger, { pointerType: "mouse" });
    fireEvent.focus(trigger);
    expect(trigger).not.toHaveAttribute("data-pointer-interaction");
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    expect(screen.getByTestId("menu")).toHaveAttribute("data-input-method", "keyboard");
  });

  it("keeps pointer mode when focus transfers from the trigger into the menu", async () => {
    render(<PickerFixture />);
    const trigger = screen.getByRole("button", { name: "Harness" });
    trigger.focus();
    fireEvent.pointerDown(trigger, { button: 0 });
    await waitFor(() => expect(screen.getByTestId("entry")).toHaveFocus());
    expect(screen.getByTestId("menu")).toHaveAttribute("data-input-method", "pointer");
  });

  it("switches focus styling with the last input without blurring the focused row", async () => {
    render(<PickerFixture active={false} />);
    fireEvent.keyDown(screen.getByRole("button", { name: "Harness" }), { key: "ArrowDown" });
    const entry = screen.getByTestId("entry");
    await waitFor(() => expect(entry).toHaveFocus());
    expect(screen.getByTestId("model")).toHaveClass("group-focus-within/agent:opacity-100");
    fireEvent.pointerMove(entry, { pointerType: "mouse" });
    expect(entry).toHaveFocus();
    expect(screen.getByTestId("menu")).toHaveAttribute("data-input-method", "pointer");
    expect(screen.getByTestId("model")).not.toHaveClass("group-focus-within/agent:opacity-100");
    fireEvent.keyDown(entry, { key: "ArrowRight" });
    await waitFor(() => expect(screen.getByTestId("config-option")).toHaveFocus());
    expect(screen.getByTestId("menu")).toHaveAttribute("data-input-method", "keyboard");
    expect(screen.getByTestId("config-menu")).toHaveAttribute("data-input-method", "keyboard");
    expect(entry).toHaveAttribute("data-state", "open");
  });

  it("shares input mode across nested portals without closing expanded parents on pointer exit", () => {
    render(<PickerFixture nested />);
    fireEvent.pointerDown(screen.getByRole("button", { name: "Harness" }), { button: 0 });
    fireEvent.click(screen.getByTestId("other"));
    fireEvent.click(screen.getByTestId("edit"));
    expect(screen.getAllByRole("menu")).toHaveLength(3);
    fireEvent.pointerMove(screen.getByTestId("config-option"), { pointerType: "mouse" });
    for (const id of ["menu", "other-menu", "config-menu"]) {
      expect(screen.getByTestId(id)).toHaveAttribute("data-input-method", "pointer");
    }
    expect(screen.getByTestId("other")).toHaveAttribute("data-state", "open");
    expect(screen.getByTestId("entry")).toHaveAttribute("data-state", "open");
    fireEvent.pointerLeave(screen.getByTestId("menu"), { relatedTarget: document.body });
    expect(screen.getByTestId("other")).toHaveAttribute("data-state", "open");
    expect(screen.getByTestId("entry")).toHaveAttribute("data-state", "open");
    fireEvent.click(screen.getByTestId("edit"));
    expect(screen.queryByTestId("config-menu")).not.toBeInTheDocument();
    expect(screen.getByTestId("entry")).toHaveAttribute("data-state", "closed");
  });

  it("does not open when the trigger is disabled", () => {
    render(<PickerFixture disabled />);
    fireEvent.pointerDown(screen.getByRole("button", { name: "Harness" }), { button: 0 });
    expect(screen.queryByTestId("menu")).not.toBeInTheDocument();
  });

  it("can use the light session-info tooltip surface without changing tooltip defaults", async () => {
    render(<PickerFixture tooltipVariant="session-info" />);
    fireEvent.focus(screen.getByRole("button", { name: "Harness" }));
    expect(await screen.findByTestId("tooltip")).toHaveClass(
      "w-64",
      "rounded-lg",
      "bg-popover",
      "p-2.5",
      "text-popover-foreground",
      "shadow-menu",
      "ring-1",
    );
  });
});

describe("HarnessPickerEntry Edit flyout dismissal (#7069)", () => {
  function openConfig() {
    render(<PickerFixture />);
    fireEvent.pointerDown(screen.getByRole("button", { name: "Harness" }), { button: 0 });
    fireEvent.click(screen.getByTestId("edit"));
    expect(screen.getByText("Model configuration")).toBeInTheDocument();
  }

  it("keeps the config flyout closed when the row is clicked", () => {
    render(<PickerFixture />);
    fireEvent.pointerDown(screen.getByRole("button", { name: "Harness" }), { button: 0 });
    fireEvent.click(screen.getByTestId("entry"));
    expect(screen.queryByText("Model configuration")).not.toBeInTheDocument();
  });

  it("closes the config flyout on a second click of Edit (pointer toggle)", () => {
    openConfig();
    fireEvent.click(screen.getByTestId("edit"));
    expect(screen.queryByText("Model configuration")).not.toBeInTheDocument();
    // The parent harness menu stays open so the user can pick another row.
    expect(screen.getByTestId("menu")).toBeInTheDocument();
  });

  it("dismisses the whole menu on Escape from a focused flyout option (keyboard)", () => {
    openConfig();
    // Start focus on an actual flyout OPTION, not the menu container.
    const option = screen.getByTestId("config-option");
    option.focus();
    const flyout = screen.getByText("Model configuration").closest<HTMLElement>('[role="menu"]');
    expect(flyout).not.toBeNull();
    expect(flyout!.contains(document.activeElement)).toBe(true);
    fireEvent.keyDown(document.activeElement as HTMLElement, { key: "Escape" });
    // Accepted #7069 behavior: Escape dismisses the flyout AND the parent menu
    // (Radix's nested-menu Escape) — it is not scoped to the sub. The
    // parent-stays-open "close just this flyout" path is the second-click
    // pointer toggle above. Root-close + focus-to-root-trigger is confirmed in
    // the real-browser CDP check.
    expect(screen.queryByText("Model configuration")).not.toBeInTheDocument();
    expect(screen.queryByTestId("menu")).not.toBeInTheDocument();
  });
});
