import { createRef, useState, version, type FormEvent, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ChatComposer,
  ComposerTextarea,
  ComposerSendButton,
  COMPOSER_LABELS_MIN_GAP_PX,
} from "./ChatComposer";
import { composerTargetOf, type ComposerTextTarget } from "./engine/composerInput";

describe("ChatComposer", () => {
  function renderEditor(initial: string, submitWithModEnter = false) {
    const onKeyDown = vi.fn();
    function Editor() {
      const [value, setValue] = useState(initial);
      return (
        <ChatComposer
          keyboard={{ submitWithModEnter, preventsKeyboardSubmit: false }}
          input={{
            "aria-label": "Draft",
            value,
            onChange: (event) => setValue(event.target.value),
            onKeyDown,
          }}
          actions={{ leading: null, trailing: null }}
        />
      );
    }
    render(<Editor />);
    return { input: screen.getByRole("textbox") as HTMLTextAreaElement, onKeyDown };
  }

  function caretToEnd(input: HTMLTextAreaElement) {
    input.setSelectionRange(input.value.length, input.value.length);
  }

  it.each([
    ["1.", "  1. "],
    ["2)", "  2) "],
    ["-", "  - "],
    ["*", "  * "],
  ])("indents %s when typed with a space and keeps the Markdown marker", (marker, expected) => {
    const { input } = renderEditor(marker);
    caretToEnd(input);
    fireEvent.keyDown(input, { key: " " });
    expect(input).toHaveValue(expected);
  });

  it.each([false, true])("detaches forwarded root and input refs (engine=%s)", (withEngine) => {
    const rootSeen: (HTMLDivElement | null)[] = [];
    const inputSeen: (ComposerTextTarget | null)[] = [];
    const rootCleanup = vi.fn();
    const inputCleanup = vi.fn();
    const { unmount } = render(
      <ChatComposer
        {...(withEngine ? { engine: "textarea" as const } : {})}
        ref={(element) => {
          rootSeen.push(element);
          return element ? rootCleanup : undefined;
        }}
        input={{
          "aria-label": "Draft",
          ref: (element: ComposerTextTarget | null) => {
            inputSeen.push(element);
            return element ? inputCleanup : undefined;
          },
        }}
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
        actions={{ leading: null, trailing: null }}
      />,
    );
    const root = rootSeen[0];
    const input = screen.getByRole("textbox");
    expect(root).toBeInstanceOf(HTMLDivElement);
    expect(inputSeen).toEqual([input]);
    unmount();
    // React 18 calls the refs with null; React 19 calls their cleanups.
    const onReact18 = version.startsWith("18.");
    expect(rootSeen).toEqual(onReact18 ? [root, null] : [root]);
    expect(inputSeen).toEqual(onReact18 ? [input, null] : [input]);
    expect(rootCleanup).toHaveBeenCalledTimes(onReact18 ? 0 : 1);
    expect(inputCleanup).toHaveBeenCalledTimes(onReact18 ? 0 : 1);
  });

  it("marks its textarea as a composer input target", () => {
    const { input } = renderEditor("draft");
    expect(composerTargetOf(input)).toBe(input);
  });

  it("leaves markers after other text alone", () => {
    const { input } = renderEditor("Step 1.");
    caretToEnd(input);
    fireEvent.keyDown(input, { key: " " });
    expect(input).toHaveValue("Step 1.");
  });

  it("increments numbered lists with Shift+Enter", () => {
    const { input, onKeyDown } = renderEditor("  9. First item");
    caretToEnd(input);
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(input).toHaveValue("  9. First item\n  10. ");
    expect(onKeyDown).toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ shouldSubmitFromKeyboard: false }),
    );
  });

  it.each(["-", "*", "•"])("continues %s bullets with the same marker", (marker) => {
    const { input } = renderEditor(`  ${marker} First item`);
    caretToEnd(input);
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(input).toHaveValue(`  ${marker} First item\n  ${marker} `);
  });

  it("ends a list when Shift+Enter follows an empty marker", () => {
    const { input } = renderEditor("- First item\n- ");
    caretToEnd(input);
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(input).toHaveValue("- First item\n");
  });

  it("preserves the unselected marker when Shift+Enter replaces a selected list body", () => {
    const { input } = renderEditor("- selected text");
    input.setSelectionRange(2, input.value.length);
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(input).toHaveValue("- \n- ");
    expect(input.selectionStart).toBe(5);
    expect(input.selectionEnd).toBe(5);
  });

  it("leaves list continuation to a route handler that prevents Shift+Enter", () => {
    const { input, onKeyDown } = renderEditor("- First item");
    onKeyDown.mockImplementation((event) => event.preventDefault());
    caretToEnd(input);
    expect(fireEvent.keyDown(input, { key: "Enter", shiftKey: true })).toBe(false);
    expect(onKeyDown).toHaveBeenCalledOnce();
    expect(input).toHaveValue("- First item");
  });

  it("ignores Enter and Space while an IME composition is active", () => {
    const { input } = renderEditor("  1. 日本", true);
    caretToEnd(input);
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    expect(input).toHaveValue("  1. 日本");
    fireEvent.change(input, { target: { value: "-" } });
    caretToEnd(input);
    fireEvent.keyDown(input, { key: " ", isComposing: true });
    expect(input).toHaveValue("-");
  });

  it("submits a list on plain Enter with the default shortcut", () => {
    const { input, onKeyDown } = renderEditor("  1. First item");
    caretToEnd(input);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(input).toHaveValue("  1. First item");
    expect(onKeyDown).toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ shouldSubmitFromKeyboard: true }),
    );
  });

  it("continues a list on plain Enter when Mod+Enter is the send shortcut", () => {
    const { input, onKeyDown } = renderEditor("  1. First item", true);
    caretToEnd(input);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(input).toHaveValue("  1. First item\n  2. ");
    expect(onKeyDown).toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ shouldSubmitFromKeyboard: false }),
    );
  });

  it("sends on Mod+Enter without continuing the list", () => {
    const { input, onKeyDown } = renderEditor("  1. First item", true);
    caretToEnd(input);
    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
    expect(input).toHaveValue("  1. First item");
    expect(onKeyDown).toHaveBeenLastCalledWith(
      expect.anything(),
      expect.objectContaining({ shouldSubmitFromKeyboard: true }),
    );
  });

  it("keeps route-owned input and submit handlers on the shared surface", () => {
    const onChange = vi.fn();
    const onSubmit = vi.fn((event: FormEvent) => event.preventDefault());
    const inputRef = createRef<HTMLTextAreaElement>();
    render(
      <form onSubmit={onSubmit}>
        <ChatComposer
          data-testid="shared-composer"
          keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
          input={{ ref: inputRef, "aria-label": "Message", onChange }}
          actions={{
            leading: <span>Context controls</span>,
            trailing: <ComposerSendButton label="Send" />,
          }}
        />
      </form>,
    );
    expect(screen.getByTestId("shared-composer")).toHaveAttribute("data-composer-card");
    expect(screen.getByTestId("shared-composer")).not.toHaveAttribute("data-mobile-composer");
    expect(inputRef.current).toBe(screen.getByRole("textbox"));
    expect(inputRef.current?.parentElement).toHaveClass("relative", "overflow-hidden");
    expect(screen.getByText("Context controls").parentElement?.parentElement).toHaveClass(
      "group/composer-actions",
    );
    fireEvent.change(inputRef.current!, { target: { value: "Keep this draft" } });
    expect(onChange).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(onSubmit).toHaveBeenCalledOnce();
  });

  it("scopes responsive draft typography to the input area, not the toolbar", () => {
    render(
      <ChatComposer
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
        input={{ "aria-label": "Draft" }}
        actions={{ leading: <span>Composer actions</span>, trailing: null }}
      />,
    );
    const input = screen.getByRole("textbox");
    expect(input).toHaveClass("composer-input-text", "text-ui");
    expect(input.parentElement).toHaveClass("composer-input-text", "text-ui");
    expect(input).not.toHaveClass("text-[13px]", "leading-[20.8px]");
    expect(screen.getByText("Composer actions").closest(".composer-input-text")).toBeNull();
  });

  it("backs only the glass composer with the palette surface behind its text", () => {
    const composer = (appearance: "default" | "glass") => (
      <ChatComposer
        appearance={appearance}
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
        input={{ "aria-label": "Draft" }}
        actions={{ leading: null, trailing: null }}
      />
    );
    const { container, rerender } = render(composer("glass"));
    const card = container.querySelector("[data-composer-card]")!;
    const surface = card.querySelector<HTMLElement>(":scope > [aria-hidden] > .omni-glass-surface");
    expect(surface?.style.background).toBe(
      "var(--omni-glass-background, color-mix(in srgb, var(--card-solid) 94%, transparent))",
    );

    rerender(composer("default"));
    expect(card).toHaveClass("composer-reference-surface");
    expect(card.querySelector(".omni-glass-surface")).toBeNull();
  });

  it("preserves interrupt and pending-creation states", () => {
    const { rerender } = render(<ComposerSendButton label="Interrupt" interrupt />);
    expect(screen.getByRole("button", { name: "Interrupt" })).toBeEnabled();
    rerender(<ComposerSendButton label="Starting session" busy disabled />);
    expect(screen.getByRole("button", { name: "Starting session" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Starting session" })).toHaveAttribute(
      "aria-busy",
      "true",
    );
  });

  it("keeps an enabled send action independent from the theme accent", () => {
    render(<ComposerSendButton label="Send" />);
    expect(screen.getByRole("button", { name: "Send" })).toHaveClass(
      "bg-primary-cta",
      "text-primary-cta-foreground",
      "disabled:bg-muted",
      "disabled:text-muted-foreground",
    );
  });

  it("uses the same button size in send and interrupt states", () => {
    const { rerender } = render(<ComposerSendButton label="Send" />);
    const send = screen.getByRole("button", { name: "Send" });
    expect(send).toHaveClass("size-8");
    expect(send.className).toContain("md:size-7");
    rerender(<ComposerSendButton label="Interrupt" interrupt />);
    const interrupt = screen.getByRole("button", { name: "Interrupt" });
    expect(interrupt).toHaveClass("size-8");
    expect(interrupt.className).toContain("md:size-7");
  });

  it("places context, overlays, attachments and controls around the same input", () => {
    const cardRef = createRef<HTMLDivElement>();
    render(
      <ChatComposer
        ref={cardRef}
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
        input={{ "aria-label": "Message", disabled: true }}
        slots={{
          beforeInput: <span>Quote</span>,
          inputBackdrop: <span>Highlight</span>,
          inputHint: <span>Skills</span>,
          attachments: <span>Attachment</span>,
        }}
        actions={{
          leading: <span>Add</span>,
          trailing: <ComposerSendButton label="Send" disabled />,
        }}
      />,
    );
    const input = screen.getByRole("textbox");
    const inputArea = input.parentElement!;
    expect(Array.from(inputArea.children)).toEqual([
      screen.getByText("Highlight"),
      input,
      screen.getByText("Skills"),
    ]);
    // Attachment rows sit in one region a host can cap as a whole.
    const attachments = screen.getByText("Attachment").parentElement!;
    expect(attachments).toHaveAttribute("data-composer-attachments");
    expect(Array.from(cardRef.current!.children)).toEqual([
      screen.getByText("Quote"),
      inputArea,
      attachments,
      screen.getByText("Add").parentElement!.parentElement,
    ]);
    expect(input).toBeDisabled();
    expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
  });

  it("filters composition keys before invoking controller keyboard behavior", () => {
    const onKeyDown = vi.fn();
    render(<ComposerTextarea aria-label="Draft" onKeyDown={onKeyDown} />);
    const input = screen.getByRole("textbox");
    fireEvent.compositionStart(input);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onKeyDown).not.toHaveBeenCalled();
    fireEvent.compositionEnd(input);
    fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    expect(onKeyDown).not.toHaveBeenCalled();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onKeyDown).toHaveBeenCalledOnce();
  });

  it("shares send intent and touch newline precedence without submitting for the controller", () => {
    const onKeyDown = vi.fn();
    const props = {
      input: { "aria-label": "Draft", onKeyDown },
      actions: { leading: null, trailing: null },
    };
    const { rerender } = render(
      <ChatComposer
        {...props}
        keyboard={{ submitWithModEnter: true, preventsKeyboardSubmit: false }}
      />,
    );
    const input = screen.getByRole("textbox");
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onKeyDown).toHaveBeenLastCalledWith(expect.anything(), {
      shouldSubmitFromKeyboard: false,
      shouldPreferSendOverCompletion: false,
      shouldSteerAllFromKeyboard: false,
      shouldInterruptAndSendFromKeyboard: false,
    });
    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
    expect(onKeyDown).toHaveBeenLastCalledWith(expect.anything(), {
      shouldSubmitFromKeyboard: true,
      shouldPreferSendOverCompletion: true,
      shouldSteerAllFromKeyboard: false,
      shouldInterruptAndSendFromKeyboard: false,
    });
    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true, shiftKey: true });
    expect(onKeyDown).toHaveBeenLastCalledWith(expect.anything(), {
      shouldSubmitFromKeyboard: false,
      shouldPreferSendOverCompletion: false,
      shouldSteerAllFromKeyboard: true,
      shouldInterruptAndSendFromKeyboard: false,
    });
    onKeyDown.mockClear();
    rerender(
      <ChatComposer
        {...props}
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
      />,
    );
    fireEvent.keyDown(input, { key: "Enter", metaKey: true });
    expect(onKeyDown).toHaveBeenLastCalledWith(expect.anything(), {
      shouldSubmitFromKeyboard: true,
      shouldPreferSendOverCompletion: false,
      shouldSteerAllFromKeyboard: true,
      shouldInterruptAndSendFromKeyboard: false,
    });
    // Mod+Alt+Enter interrupts and sends in either mode; no other intent claims it.
    fireEvent.keyDown(input, { key: "Enter", metaKey: true, altKey: true });
    expect(onKeyDown).toHaveBeenLastCalledWith(expect.anything(), {
      shouldSubmitFromKeyboard: false,
      shouldPreferSendOverCompletion: false,
      shouldSteerAllFromKeyboard: false,
      shouldInterruptAndSendFromKeyboard: true,
    });
    onKeyDown.mockClear();
    rerender(
      <ChatComposer
        {...props}
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: true }}
      />,
    );
    // Touch or narrow layout: plain Enter stays the browser's newline and never
    // reaches the controller, while an attached keyboard's chords use the ⌘↵ mapping
    // whatever the setting.
    expect(fireEvent.keyDown(input, { key: "Enter" })).toBe(true);
    expect(onKeyDown).not.toHaveBeenCalled();
    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
    expect(onKeyDown).toHaveBeenLastCalledWith(expect.anything(), {
      shouldSubmitFromKeyboard: true,
      shouldPreferSendOverCompletion: true,
      shouldSteerAllFromKeyboard: false,
      shouldInterruptAndSendFromKeyboard: false,
    });
    fireEvent.keyDown(input, { key: "Enter", metaKey: true, shiftKey: true });
    expect(onKeyDown).toHaveBeenLastCalledWith(expect.anything(), {
      shouldSubmitFromKeyboard: false,
      shouldPreferSendOverCompletion: false,
      shouldSteerAllFromKeyboard: true,
      shouldInterruptAndSendFromKeyboard: false,
    });
    fireEvent.keyDown(input, { key: "Enter", metaKey: true, altKey: true });
    expect(onKeyDown).toHaveBeenLastCalledWith(expect.anything(), {
      shouldSubmitFromKeyboard: false,
      shouldPreferSendOverCompletion: false,
      shouldSteerAllFromKeyboard: false,
      shouldInterruptAndSendFromKeyboard: true,
    });
  });

  it.each([
    [false, false],
    [true, false],
    [false, true],
  ])(
    "inserts a line break at the caret on Alt+Enter (mod-enter: %s, touch: %s)",
    (submitWithModEnter, preventsKeyboardSubmit) => {
      const onKeyDown = vi.fn();
      const onChange = vi.fn();
      render(
        <ChatComposer
          keyboard={{ submitWithModEnter, preventsKeyboardSubmit }}
          input={{ "aria-label": "Draft", defaultValue: "firstsecond", onChange, onKeyDown }}
          actions={{ leading: null, trailing: null }}
        />,
      );
      const input = screen.getByRole<HTMLTextAreaElement>("textbox");
      input.setSelectionRange(5, 5);

      expect(fireEvent.keyDown(input, { key: "Enter", altKey: true })).toBe(false);
      expect(input).toHaveValue("first\nsecond");
      expect(input.selectionStart).toBe(6);
      expect(onChange).toHaveBeenCalledOnce();
      // Menus and send chords never see it, so it can't complete or submit.
      expect(onKeyDown).not.toHaveBeenCalled();
    },
  );

  it("leaves Alt chords with Ctrl/Cmd, or mid-composition, to the browser", () => {
    const onKeyDown = vi.fn();
    render(
      <ChatComposer
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
        input={{ "aria-label": "Draft", defaultValue: "draft", onKeyDown }}
        actions={{ leading: null, trailing: null }}
      />,
    );
    const input = screen.getByRole("textbox");
    expect(fireEvent.keyDown(input, { key: "Enter", altKey: true, ctrlKey: true })).toBe(true);
    expect(fireEvent.keyDown(input, { key: "Enter", altKey: true, metaKey: true })).toBe(true);
    fireEvent.compositionStart(input);
    expect(fireEvent.keyDown(input, { key: "Enter", altKey: true })).toBe(true);
    expect(input).toHaveValue("draft");
  });

  describe("mobile expansion", () => {
    beforeEach(() => {
      vi.stubGlobal("matchMedia", (query: string) => ({
        matches: query === "(max-width: 1180.98px)",
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      }));
    });

    afterEach(() => vi.unstubAllGlobals());

    it("expands on focus and collapses after leaving an empty composer", () => {
      const { input } = renderEditor("");
      const card = input.closest("[data-composer-card]")!;
      expect(card).toHaveAttribute("data-mobile-composer", "collapsed");
      fireEvent.focus(input);
      expect(card).toHaveAttribute("data-mobile-composer", "expanded");
      fireEvent.blur(input, { relatedTarget: document.body });
      expect(card).toHaveAttribute("data-mobile-composer", "collapsed");
      expect(screen.getByRole("textbox")).toBe(input);
    });

    it("keeps a draft and its caret when focus leaves, then collapses after clearing it", () => {
      const { input } = renderEditor("");
      const card = input.closest("[data-composer-card]")!;
      fireEvent.focus(input);
      fireEvent.change(input, { target: { value: "Keep this draft" } });
      input.setSelectionRange(4, 4);
      fireEvent.blur(input, { relatedTarget: document.body });
      expect(card).toHaveAttribute("data-mobile-composer", "expanded");
      expect(screen.getByRole("textbox")).toBe(input);
      expect(input.selectionStart).toBe(4);
      fireEvent.change(input, { target: { value: "" } });
      expect(card).toHaveAttribute("data-mobile-composer", "collapsed");
    });

    it("retains expansion between local controls and ignores focus in portaled header controls", () => {
      const onFocus = vi.fn();
      const onBlur = vi.fn();
      render(
        <ChatComposer
          keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
          input={{ "aria-label": "Draft", onFocus, onBlur }}
          actions={{
            leading: createPortal(<button type="button">Header model</button>, document.body),
            trailing: <ComposerSendButton label="Send" />,
          }}
        />,
      );
      const input = screen.getByRole("textbox");
      const card = input.closest("[data-composer-card]")!;
      const send = screen.getByRole("button", { name: "Send" });
      fireEvent.focus(input);
      fireEvent.blur(input, { relatedTarget: send });
      fireEvent.focus(send, { relatedTarget: input });
      expect(card).toHaveAttribute("data-mobile-composer", "expanded");
      fireEvent.blur(send, { relatedTarget: document.body });
      fireEvent.focus(screen.getByRole("button", { name: "Header model" }));
      expect(card).toHaveAttribute("data-mobile-composer", "collapsed");
      expect(onFocus).toHaveBeenCalledOnce();
      expect(onBlur).toHaveBeenCalledOnce();
    });

    it.each(["attachment", "quote"])("keeps a %s expanded until removed", (content) => {
      const composer = (hasContent: boolean) => (
        <ChatComposer
          hasContent={content === "attachment" && hasContent}
          keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
          input={{ "aria-label": "Draft", value: "", readOnly: true }}
          slots={{
            inputPrefix: content === "quote" && hasContent ? <span>Quoted reply</span> : undefined,
            attachments: (
              <>
                <input type="file" hidden />
                {content === "attachment" && hasContent && <span>File</span>}
              </>
            ),
          }}
          actions={{ leading: null, trailing: null }}
        />
      );
      const { rerender } = render(composer(true));
      const card = screen.getByRole("textbox").closest("[data-composer-card]")!;
      expect(card).toHaveAttribute("data-mobile-composer", "expanded");
      rerender(composer(false));
      expect(card).toHaveAttribute("data-mobile-composer", "collapsed");
    });

    it("also retains an uncontrolled draft after blur", () => {
      render(
        <ChatComposer
          keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
          input={{ "aria-label": "Draft" }}
          actions={{ leading: null, trailing: null }}
        />,
      );
      const input = screen.getByRole("textbox");
      fireEvent.change(input, { target: { value: "Uncontrolled draft" } });
      fireEvent.blur(input, { relatedTarget: document.body });
      expect(input.closest("[data-composer-card]")).toHaveAttribute(
        "data-mobile-composer",
        "expanded",
      );
    });

    it("keeps mobile composer expanded across null-relatedTarget blur during an action tap", async () => {
      const onVoiceClick = vi.fn();
      render(
        <ChatComposer
          keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
          input={{ "aria-label": "Draft" }}
          actions={{
            leading: null,
            trailing: (
              <button
                type="button"
                data-composer-action="voice-conversation"
                onClick={onVoiceClick}
              >
                Voice conversation
              </button>
            ),
          }}
        />,
      );
      const input = screen.getByRole("textbox");
      const card = input.closest("[data-composer-card]")!;
      const voice = screen.getByRole("button", { name: "Voice conversation" });

      fireEvent.focus(input);
      expect(card).toHaveAttribute("data-mobile-composer", "expanded");

      fireEvent.pointerDown(voice);
      fireEvent.blur(input, { relatedTarget: null });
      expect(card).toHaveAttribute("data-mobile-composer", "expanded");

      fireEvent.pointerUp(window);
      fireEvent.click(voice);
      expect(onVoiceClick).toHaveBeenCalledOnce();

      await waitFor(() => expect(card).toHaveAttribute("data-mobile-composer", "collapsed"));
    });

    it("does not expand mobile composer when focusing voice-conversation while collapsed", () => {
      render(
        <ChatComposer
          keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
          input={{ "aria-label": "Draft" }}
          actions={{
            leading: null,
            trailing: (
              <button type="button" data-composer-action="voice-conversation">
                Voice conversation
              </button>
            ),
          }}
        />,
      );
      const card = screen.getByRole("textbox").closest("[data-composer-card]")!;
      const voice = screen.getByRole("button", { name: "Voice conversation" });
      expect(card).toHaveAttribute("data-mobile-composer", "collapsed");
      fireEvent.focus(voice);
      expect(card).toHaveAttribute("data-mobile-composer", "collapsed");
    });
  });
});

describe("ChatComposer label collapse", () => {
  class StubResizeObserver {
    static callbacks: ResizeObserverCallback[] = [];
    static targets = new Map<Element, ResizeObserverCallback>();
    callback: ResizeObserverCallback;
    constructor(callback: ResizeObserverCallback) {
      this.callback = callback;
      StubResizeObserver.callbacks.push(callback);
    }
    observe(target: Element): void {
      StubResizeObserver.targets.set(target, this.callback);
    }
    unobserve(): void {}
    disconnect(): void {}
  }
  const fireResize = (target?: Element) => {
    if (target) {
      StubResizeObserver.targets.get(target)?.([], {} as ResizeObserver);
      return;
    }
    for (const callback of StubResizeObserver.callbacks) callback([], {} as ResizeObserver);
  };
  // Width of a group once its label is hidden and only the icon remains.
  const ICON_WIDTH = 40;
  const ROW_PADDING = 16;

  afterEach(() => {
    StubResizeObserver.callbacks = [];
    StubResizeObserver.targets.clear();
    vi.unstubAllGlobals();
  });

  /**
   * jsdom does no layout, so stand in for it: the row is `layout.rowWidth`
   * wide with 8px side padding, and each group's natural width follows the
   * text inside it (10px per character) — except that, exactly like the real
   * CSS, a collapsed row hides the labels and leaves each group its icon width.
   */
  function renderMeasuredComposer(actions: { leading: ReactNode; trailing: ReactNode }) {
    vi.stubGlobal("ResizeObserver", StubResizeObserver);
    const layout = { rowWidth: 0 };
    const composer = (next: typeof actions) => (
      <ChatComposer
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
        input={{ "aria-label": "Message" }}
        actions={{ ...next, testId: "row", leadingTestId: "leading", trailingTestId: "trailing" }}
      />
    );
    const view = render(composer(actions));
    const row = screen.getByTestId("row");
    row.style.paddingLeft = "8px";
    row.style.paddingRight = "8px";
    Object.defineProperty(row, "clientWidth", { configurable: true, get: () => layout.rowWidth });
    for (const group of [screen.getByTestId("leading"), screen.getByTestId("trailing")]) {
      Object.defineProperty(group, "scrollWidth", {
        configurable: true,
        get: () =>
          row.dataset.labels === "collapsed" ? ICON_WIDTH : (group.textContent?.length ?? 0) * 10,
      });
    }
    return { row, layout, rerender: (next: typeof actions) => view.rerender(composer(next)) };
  }

  it("collapses the labels to icons once both groups stop fitting on one line with a gap", () => {
    const { row, layout } = renderMeasuredComposer({
      leading: <span>Bypass permissions</span>,
      trailing: <span>Fable 5.1 xHigh</span>,
    });
    const needed = 180 + 150 + COMPOSER_LABELS_MIN_GAP_PX;
    layout.rowWidth = needed + ROW_PADDING;
    fireResize();
    expect(row).not.toHaveAttribute("data-labels");
    layout.rowWidth = needed + ROW_PADDING - 1;
    fireResize();
    expect(row).toHaveAttribute("data-labels", "collapsed");
  });

  it("judges the expanded labels while collapsed, so icon-width room never brings them back", () => {
    const { row, layout } = renderMeasuredComposer({
      leading: <span>Bypass permissions</span>,
      trailing: <span>Fable 5.1 xHigh</span>,
    });
    layout.rowWidth = 200;
    fireResize();
    expect(row).toHaveAttribute("data-labels", "collapsed");
    // Plenty of room for two icons (2 × 40 + 24), none for the labels (354).
    layout.rowWidth = 300;
    fireResize();
    expect(row).toHaveAttribute("data-labels", "collapsed");
    layout.rowWidth = 180 + 150 + COMPOSER_LABELS_MIN_GAP_PX + ROW_PADDING;
    fireResize();
    expect(row).not.toHaveAttribute("data-labels");
  });

  it.each(["resize", "class"])(
    "restores labels after a control group settles without changing the row width (%s)",
    async (change) => {
      const { row, layout } = renderMeasuredComposer({
        leading: <span>Manual</span>,
        trailing: <span>Sonnet</span>,
      });
      layout.rowWidth = 300;
      const leading = screen.getByTestId("leading");
      let naturalWidth = 350;
      Object.defineProperty(leading, "scrollWidth", {
        configurable: true,
        get: () => naturalWidth,
      });
      fireResize();
      expect(row).toHaveAttribute("data-labels", "collapsed");
      naturalWidth = 80;
      if (change === "resize") fireResize(leading);
      else leading.firstElementChild!.classList.add("desktop-control");
      await waitFor(() => expect(row).not.toHaveAttribute("data-labels"));
    },
  );

  it("re-measures after crossing the mobile breakpoint without a row resize", () => {
    let mobile = false;
    const listeners = new Set<() => void>();
    vi.stubGlobal("matchMedia", () => ({
      matches: mobile,
      addEventListener: (_event: string, listener: () => void) => listeners.add(listener),
      removeEventListener: (_event: string, listener: () => void) => listeners.delete(listener),
    }));
    const { row, layout } = renderMeasuredComposer({
      leading: <span>Manual</span>,
      trailing: <span>Sonnet</span>,
    });
    layout.rowWidth = 300;
    let naturalWidth = 80;
    for (const id of ["leading", "trailing"]) {
      Object.defineProperty(screen.getByTestId(id), "scrollWidth", {
        configurable: true,
        get: () => naturalWidth,
      });
    }
    fireResize();
    expect(row).not.toHaveAttribute("data-labels");
    act(() => {
      naturalWidth = 200;
      mobile = true;
      listeners.forEach((listener) => listener());
    });
    expect(row).toHaveAttribute("data-labels", "collapsed");
    act(() => {
      naturalWidth = 80;
      mobile = false;
      listeners.forEach((listener) => listener());
    });
    expect(row).not.toHaveAttribute("data-labels");
  });

  it("re-measures when the controls inside the row change", async () => {
    const { row, layout, rerender } = renderMeasuredComposer({
      leading: <span>Manual</span>,
      trailing: <span>Sonnet 5</span>,
    });
    layout.rowWidth = 300;
    fireResize();
    expect(row).not.toHaveAttribute("data-labels");
    rerender({ leading: <span>Manual</span>, trailing: <span>Fable 5.1 (1M context) xHigh</span> });
    await waitFor(() => expect(row).toHaveAttribute("data-labels", "collapsed"));
    rerender({ leading: <span>Manual</span>, trailing: <span>Sonnet 5</span> });
    await waitFor(() => expect(row).not.toHaveAttribute("data-labels"));
  });
});

describe("ChatComposer body clicks", () => {
  it("focuses the input when the empty body is clicked", () => {
    render(
      <ChatComposer
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
        input={{ "aria-label": "Draft" }}
        actions={{ leading: null, trailing: null }}
      />,
    );
    const body = document.querySelector("[data-composer-input-area]")!;
    fireEvent.mouseDown(body);
    expect(document.activeElement).toBe(screen.getByRole("textbox"));
  });

  it("leaves a control in the body to handle its own click", () => {
    render(
      <ChatComposer
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
        input={{ "aria-label": "Draft" }}
        slots={{ inputPrefix: <button type="button">Skill</button> }}
        actions={{ leading: null, trailing: null }}
      />,
    );
    // fireEvent returns false when the handler called preventDefault.
    expect(fireEvent.mouseDown(screen.getByRole("button", { name: "Skill" }))).toBe(true);
  });

  it("leaves text in the body, such as a quoted reply, selectable", () => {
    render(
      <ChatComposer
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
        input={{ "aria-label": "Draft" }}
        slots={{ inputPrefix: <blockquote>quoted reply</blockquote> }}
        actions={{ leading: null, trailing: null }}
      />,
    );
    expect(fireEvent.mouseDown(screen.getByText("quoted reply"))).toBe(true);
    expect(document.activeElement).not.toBe(screen.getByRole("textbox"));
  });

  it("leaves a right-click on the empty body to the browser", () => {
    render(
      <ChatComposer
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
        input={{ "aria-label": "Draft" }}
        actions={{ leading: null, trailing: null }}
      />,
    );
    const body = document.querySelector("[data-composer-input-area]")!;
    expect(fireEvent.mouseDown(body, { button: 2 })).toBe(true);
    expect(document.activeElement).not.toBe(screen.getByRole("textbox"));
  });

  it("focuses the caller's input ref through the body click", () => {
    const ref = createRef<HTMLTextAreaElement>();
    render(
      <ChatComposer
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
        input={{ "aria-label": "Draft", ref }}
        actions={{ leading: null, trailing: null }}
      />,
    );
    expect(ref.current).toBe(screen.getByRole("textbox"));
    fireEvent.mouseDown(document.querySelector("[data-composer-input-area]")!);
    expect(document.activeElement).toBe(ref.current);
  });
});
