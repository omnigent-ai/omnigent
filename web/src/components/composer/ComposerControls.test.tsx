import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SHIFT_KEY } from "@/components/KeyboardShortcut";
import {
  ComposerHostTrigger,
  ComposerWorkspaceBar,
  ComposerWorkspaceTrigger,
  ComposerHarnessTrigger,
  ComposerPermissionPicker,
  HostStatusDot,
} from "./ComposerControls";
import {
  COMPOSER_COLLAPSED_LABEL_CLASS,
  COMPOSER_WORKSPACE_COLLAPSED_LABEL_CLASS,
} from "./ChatComposer";

describe("shared composer controls", () => {
  it("uses the same workspace header and host geometry in either context", () => {
    render(
      <>
        <ComposerWorkspaceBar data-testid="workspace-bar">
          <ComposerWorkspaceTrigger kind="directory" label="repo" tooltip="repo" menuOpen={false} />
          <ComposerWorkspaceTrigger kind="worktree" label="main" tooltip="main" menuOpen={false} />
        </ComposerWorkspaceBar>
        <ComposerHostTrigger label="This machine" status="online" />
      </>,
    );
    expect(screen.getByRole("button", { name: "repo" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "main" })).toBeInTheDocument();
    expect(screen.getByTestId("workspace-bar")).toHaveClass(
      "items-center",
      "py-0.5",
      "h-7",
      "md:h-[37px]",
      "md:py-1.5",
      "gap-0.5",
      "md:gap-2",
    );
    expect(screen.getByTestId("workspace-bar")).not.toHaveClass("items-start", "pt-1.5");
    expect(screen.getByRole("button", { name: "This machine" })).toHaveClass("w-11", "md:h-7");
  });

  it.each([
    ["online", ["bg-success"], ["border-[1.5px]", "animate-spin"]],
    ["offline", ["border-[1.5px]"], ["bg-success", "animate-spin", "bg-destructive"]],
    ["unknown", ["border-[1.5px]"], ["bg-success", "animate-spin"]],
    [
      "starting",
      ["border-[1.5px]", "border-t-transparent", "animate-spin", "motion-reduce:animate-none"],
      ["bg-success"],
    ],
  ] as const)("draws a %s host status dot", (status, present, absent) => {
    render(<HostStatusDot status={status} testId="dot" />);
    const dot = screen.getByTestId("dot");
    expect(dot).toHaveAttribute("data-status", status);
    expect(dot).toHaveAttribute("aria-hidden");
    expect(dot).toHaveClass("size-2", "rounded-full", ...present);
    for (const className of absent) expect(dot).not.toHaveClass(className);
  });

  it("lets workspace labels use half the bar instead of a fixed pixel cap", () => {
    render(
      <ComposerWorkspaceBar>
        <ComposerWorkspaceTrigger
          kind="directory"
          label="new-composer-width"
          tooltip="new-composer-width"
          menuOpen={false}
        />
        <ComposerWorkspaceTrigger
          kind="worktree"
          label="feature/new-composer-width"
          tooltip="feature/new-composer-width"
          menuOpen={false}
        />
      </ComposerWorkspaceBar>,
    );

    for (const trigger of screen.getAllByRole("button")) {
      expect(trigger).toHaveClass("min-w-10", "md:min-w-11", "px-1", "max-w-full");
      // The tooltip wrapper is the bar's flex item, so it carries the cap.
      expect(trigger.parentElement).toHaveClass("max-w-[calc(50%-0.25rem)]");
      expect(trigger).not.toHaveClass("max-w-[180px]");
      expect(trigger.querySelector("span")).toHaveClass("min-w-0", "truncate");
      for (const icon of trigger.querySelectorAll("svg")) {
        expect(icon).toHaveClass("shrink-0");
      }
    }
  });

  it("shows workspace details in a tooltip that stays hidden while the menu is open", async () => {
    const user = userEvent.setup();
    const { rerender } = render(
      <ComposerWorkspaceTrigger
        kind="directory"
        label="repo"
        tooltip="Working directory: /home/alice/repo"
        menuOpen={false}
      />,
    );
    const trigger = screen.getByRole("button", { name: "repo" });
    expect(trigger).not.toHaveAttribute("title");
    // Screen readers get the details without hovering.
    expect(trigger).toHaveAccessibleDescription("Working directory: /home/alice/repo");
    await user.hover(trigger);
    expect(await screen.findByRole("tooltip", {}, { timeout: 3000 })).toHaveTextContent(
      "Working directory: /home/alice/repo",
    );
    rerender(
      <ComposerWorkspaceTrigger
        kind="directory"
        label="repo"
        tooltip="Working directory: /home/alice/repo"
        menuOpen
      />,
    );
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("renders a product-icon model trigger instead of a separate settings gear", () => {
    render(
      <ComposerHarnessTrigger
        label="Codex configuration"
        model="GPT-5.6-Sol"
        effort="High"
        icon={<span data-testid="product-icon" />}
      />,
    );
    const trigger = screen.getByRole("button", { name: "Codex configuration" });
    expect(trigger).toHaveTextContent("GPT-5.6-Sol");
    expect(trigger).toHaveClass("w-auto", "shrink");
    expect(trigger).toHaveClass("px-2", "py-0", "border-0", "leading-5", "md:min-h-7");
    expect(trigger).not.toHaveClass("pr-0");
    expect(trigger).not.toHaveClass("max-w-[7.25rem]", "md:max-w-40");
    expect(trigger).toHaveTextContent("High");
    expect(screen.getByTestId("composer-agent-model-value")).toHaveClass("truncate");
    expect(screen.getByTestId("composer-agent-model-value")).toHaveAttribute(
      "title",
      "GPT-5.6-Sol",
    );
    expect(screen.getByTestId("composer-agent-effort-value")).not.toHaveClass("hidden");
    expect(screen.getByTestId("product-icon")).toBeInTheDocument();
    expect(screen.getByTestId("composer-agent-config-value")).toHaveClass(
      COMPOSER_COLLAPSED_LABEL_CLASS,
    );
  });

  it("keeps an icon-less model label visible when the action row collapses", () => {
    render(<ComposerHarnessTrigger label="Agent" model="No agents" />);
    expect(screen.getByTestId("composer-agent-config-value")).not.toHaveClass(
      COMPOSER_COLLAPSED_LABEL_CLASS,
    );
  });

  it("keeps the model trigger clickable with an accessible, mobile-visible loading spinner", () => {
    const onClick = vi.fn();
    render(
      <ComposerHarnessTrigger
        label="Configure session"
        model=""
        icon={<span>Harness</span>}
        loading
        pending
        onClick={onClick}
      />,
    );
    const trigger = screen.getByRole("button", { name: "Configure session" });
    const spinner = screen.getByRole("status", { name: "Loading model" });
    expect(trigger).toBeEnabled();
    expect(trigger).toHaveAttribute("aria-busy", "true");
    expect(spinner.parentElement).toBe(trigger);
    expect(screen.getByTestId("composer-agent-config-value")).not.toContainElement(spinner);
    expect(screen.queryByLabelText("Model change pending")).toBeNull();
    fireEvent.click(trigger);
    expect(onClick).toHaveBeenCalledOnce();
  });

  it("shows the cycle chord in the permission chip tooltip when it is bound", async () => {
    const { unmount } = render(
      <ComposerPermissionPicker
        label="Permission mode"
        value="Plan"
        options={[{ value: "plan", label: "Plan" }]}
        shortcut={[SHIFT_KEY, "Tab"]}
        onSelect={vi.fn()}
      />,
    );
    fireEvent.pointerMove(screen.getByRole("button", { name: "Permission mode: Plan" }), {
      pointerType: "mouse",
    });
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Permission mode: Plan");
    const keys = Array.from(tooltip.querySelectorAll<HTMLElement>('[data-slot="kbd"]'));
    expect(keys.map((key) => key.textContent)).toEqual([SHIFT_KEY, "Tab"]);
    unmount();
  });

  it("dispatches permission selections through the caller's handler", () => {
    const onSelect = vi.fn();
    render(
      <ComposerPermissionPicker
        label="Permission mode"
        value="Bypass permissions"
        options={[
          { value: "manual", label: "Manual" },
          { value: "plan", label: "Plan" },
        ]}
        onSelect={onSelect}
      />,
    );
    const trigger = screen.getByRole("button", { name: "Permission mode: Bypass permissions" });
    for (const forbidden of ["hidden", "max-w-20"]) {
      expect(screen.getByText("Bypass permissions")).not.toHaveClass(forbidden);
    }
    expect(screen.getByText("Bypass permissions")).toHaveClass(COMPOSER_COLLAPSED_LABEL_CLASS);
    expect(trigger).toHaveClass("w-auto", "gap-1", "px-2");
    fireEvent.keyDown(trigger, {
      key: "ArrowDown",
    });
    fireEvent.click(screen.getByRole("menuitemradio", { name: "Plan" }));
    expect(onSelect).toHaveBeenCalledWith("plan");
  });

  it("greys out a permission mode that can't be picked and says why", () => {
    const onSelect = vi.fn();
    render(
      <ComposerPermissionPicker
        label="Permission mode"
        value="Ask for approval"
        selectedValue="ask-for-approval"
        options={[
          { value: "ask-for-approval", label: "Ask for approval" },
          {
            value: "full-access",
            label: "Full Access",
            disabledReason: "Your Genie admin policy doesn't allow full access",
          },
        ]}
        onSelect={onSelect}
      />,
    );
    fireEvent.keyDown(screen.getByRole("button", { name: "Permission mode: Ask for approval" }), {
      key: "ArrowDown",
    });
    const row = screen.getByTestId("composer-permission-option-full-access");
    expect(row).toHaveAttribute("aria-disabled", "true");
    expect(row).toHaveTextContent("Your Genie admin policy doesn't allow full access");
    fireEvent.click(row);
    expect(onSelect).not.toHaveBeenCalled();
    expect(screen.getByTestId("composer-permission-option-ask-for-approval")).not.toHaveAttribute(
      "aria-disabled",
    );
  });

  it("marks the selected permission mode and leaves the rest unchecked", () => {
    render(
      <ComposerPermissionPicker
        label="Permission mode"
        value="Auto"
        selectedValue="auto"
        options={[
          { value: "default", label: "Manual" },
          { value: "auto", label: "Auto" },
          { value: "plan", label: "Plan" },
        ]}
        onSelect={vi.fn()}
      />,
    );
    fireEvent.keyDown(screen.getByRole("button", { name: "Permission mode: Auto" }), {
      key: "ArrowDown",
    });
    const selectedRow = screen.getByTestId("composer-permission-option-auto");
    expect(selectedRow).toHaveAttribute("aria-checked", "true");
    expect(
      selectedRow.querySelector('[data-slot="dropdown-menu-radio-item-indicator"]'),
    ).toBeInTheDocument();
    for (const other of ["default", "plan"]) {
      expect(screen.getByTestId(`composer-permission-option-${other}`)).toHaveAttribute(
        "aria-checked",
        "false",
      );
    }
  });

  it("marks no permission mode when the selected value is unknown", () => {
    render(
      <ComposerPermissionPicker
        label="Permission mode"
        value="Permission mode"
        options={[
          { value: "default", label: "Manual" },
          { value: "auto", label: "Auto" },
        ]}
        onSelect={vi.fn()}
      />,
    );
    fireEvent.keyDown(screen.getByRole("button", { name: "Permission mode: Permission mode" }), {
      key: "ArrowDown",
    });
    for (const mode of ["default", "auto"]) {
      expect(screen.getByTestId(`composer-permission-option-${mode}`)).toHaveAttribute(
        "aria-checked",
        "false",
      );
    }
  });

  it("exposes shared permission concepts without changing harness wire values", () => {
    const { rerender } = render(
      <ComposerPermissionPicker
        label="Permission mode"
        value="Plan"
        harness="claude-native"
        selectedValue="plan"
        options={[{ value: "plan", label: "Plan" }]}
        onSelect={vi.fn()}
      />,
    );
    expect(screen.getByRole("button", { name: "Permission mode: Plan" })).toHaveAttribute(
      "data-permission-concept",
      "read-only",
    );

    rerender(
      <ComposerPermissionPicker
        label="Permission mode"
        value="Read only"
        harness="codex-native"
        selectedValue="read-only"
        options={[{ value: "approve-for-me", label: "Approve for me" }]}
        onSelect={vi.fn()}
      />,
    );
    const trigger = screen.getByRole("button", { name: "Permission mode: Read only" });
    expect(trigger).toHaveAttribute("data-permission-concept", "read-only");
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    expect(screen.getByRole("menuitemradio", { name: "Approve for me" })).toHaveAttribute(
      "data-permission-concept",
      "automatic",
    );
  });

  it.each([false, true])(
    "restores permission focus unless another menu has opened (next menu=%s)",
    async (nextMenuOpen) => {
      vi.useFakeTimers();
      try {
        render(
          <>
            <ComposerPermissionPicker
              label="Permission mode"
              value="Manual"
              options={[{ value: "plan", label: "Plan" }]}
              onSelect={vi.fn()}
            />
            <div role="menu" data-state="open" tabIndex={-1} data-testid="next-menu" />
          </>,
        );
        const trigger = screen.getByRole("button", { name: "Permission mode: Manual" });
        fireEvent.keyDown(trigger, { key: "ArrowDown" });
        fireEvent.click(screen.getByRole("menuitemradio", { name: "Plan" }));
        const nextMenu = screen.getByTestId("next-menu");
        if (nextMenuOpen) nextMenu.focus();

        await act(() => vi.runOnlyPendingTimersAsync());

        expect(nextMenuOpen ? nextMenu : trigger).toHaveFocus();
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("keeps cached permissions readable but inert while their live configuration loads", () => {
    const onSelect = vi.fn();
    render(
      <ComposerPermissionPicker
        label="Permission mode"
        value="Plan"
        options={[{ value: "plan", label: "Plan" }]}
        loading
        onSelect={onSelect}
      />,
    );
    const trigger = screen.getByRole("button", { name: "Permission mode: Plan" });
    expect(trigger).toBeDisabled();
    expect(trigger).toHaveAttribute("aria-busy", "true");
    expect(trigger).toHaveClass("disabled:opacity-100");
    fireEvent.pointerDown(trigger, { button: 0 });
    fireEvent.click(trigger);
    expect(screen.queryByRole("menu")).toBeNull();
    expect(onSelect).not.toHaveBeenCalled();
  });

  it.each([false, true])(
    "allows cached permission choices while refreshing unless explicitly disabled (%s)",
    (disabled) => {
      const onSelect = vi.fn();
      render(
        <ComposerPermissionPicker
          label="Permission mode"
          value="Default"
          options={[{ value: "plan", label: "Plan" }]}
          loading
          interactiveWhileLoading
          disabled={disabled}
          onSelect={onSelect}
        />,
      );
      const trigger = screen.getByRole("button", { name: "Permission mode: Default" });
      expect(trigger).toHaveAttribute("aria-busy", "true");
      if (disabled) {
        expect(trigger).toBeDisabled();
        fireEvent.pointerDown(trigger, { button: 0 });
        expect(screen.queryByRole("menu")).toBeNull();
      } else {
        expect(trigger).toBeEnabled();
        fireEvent.keyDown(trigger, { key: "ArrowDown" });
        fireEvent.click(screen.getByRole("menuitemradio", { name: "Plan" }));
        expect(onSelect).toHaveBeenCalledWith("plan");
      }
    },
  );
});

describe("workspace bar label collapse", () => {
  class StubResizeObserver {
    static callbacks: ResizeObserverCallback[] = [];
    constructor(callback: ResizeObserverCallback) {
      StubResizeObserver.callbacks.push(callback);
    }
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
  }
  const fireResize = () => {
    for (const callback of StubResizeObserver.callbacks) callback([], {} as ResizeObserver);
  };

  afterEach(() => {
    StubResizeObserver.callbacks = [];
    vi.unstubAllGlobals();
  });

  // jsdom does no layout, so stand in for it with fixed scroll/client widths.
  const defineWidth = (element: HTMLElement, clientWidth: number, scrollWidth: number) => {
    Object.defineProperty(element, "clientWidth", { configurable: true, get: () => clientWidth });
    Object.defineProperty(element, "scrollWidth", { configurable: true, get: () => scrollWidth });
  };

  it("marks each chip label to collapse to its icon and keeps the label as the name", () => {
    render(
      <ComposerWorkspaceBar>
        <ComposerWorkspaceTrigger kind="directory" label="repo" tooltip="repo" menuOpen={false} />
        <ComposerWorkspaceTrigger
          kind="worktree"
          label="main"
          tooltip="main"
          menuOpen={false}
          aria-label="Branch: main"
        />
      </ComposerWorkspaceBar>,
    );
    const label = screen.getByText("repo");
    expect(label).toHaveAttribute("data-workspace-collapse-label");
    expect(label).toHaveClass(COMPOSER_WORKSPACE_COLLAPSED_LABEL_CLASS);
    // The name survives the text hiding; a caller's explicit name still wins.
    expect(screen.getByRole("button", { name: "repo" })).toHaveAttribute("aria-label", "repo");
    expect(screen.getByRole("button", { name: "Branch: main" })).toBeInTheDocument();
  });

  it("collapses the labels to icons once a chip can no longer show its full text", () => {
    vi.stubGlobal("ResizeObserver", StubResizeObserver);
    render(
      <ComposerWorkspaceBar data-testid="bar">
        <ComposerWorkspaceTrigger
          kind="worktree"
          label="feature/really-long-branch-name"
          tooltip="feature/really-long-branch-name"
          menuOpen={false}
        />
      </ComposerWorkspaceBar>,
    );
    const bar = screen.getByTestId("bar");
    const label = bar.querySelector<HTMLElement>("[data-workspace-collapse-label]")!;
    defineWidth(bar, 200, 200);
    // The label's text is wider than the box it was given: it is truncating.
    defineWidth(label, 40, 120);
    fireResize();
    expect(bar).toHaveAttribute("data-labels", "collapsed");
    // Given room for the full text again, the labels come back.
    defineWidth(label, 120, 120);
    fireResize();
    expect(bar).not.toHaveAttribute("data-labels");
  });

  it("collapses when the row overflows even if no single label is truncating", () => {
    vi.stubGlobal("ResizeObserver", StubResizeObserver);
    render(
      <ComposerWorkspaceBar data-testid="bar">
        <ComposerWorkspaceTrigger kind="directory" label="repo" tooltip="repo" menuOpen={false} />
      </ComposerWorkspaceBar>,
    );
    const bar = screen.getByTestId("bar");
    const label = bar.querySelector<HTMLElement>("[data-workspace-collapse-label]")!;
    defineWidth(label, 40, 40);
    defineWidth(bar, 150, 300);
    fireResize();
    expect(bar).toHaveAttribute("data-labels", "collapsed");
  });
});
