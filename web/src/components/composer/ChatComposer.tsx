import {
  createContext,
  forwardRef,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ComponentPropsWithRef,
  type ComponentPropsWithoutRef,
  type KeyboardEvent,
  type MouseEvent,
  type ReactNode,
  type RefObject,
} from "react";
import { ArrowUpIcon, Loader2Icon, SquareIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { OmniGlassSurface } from "@/components/OmniGlassSurface";
import { cn } from "@/lib/utils";
import { composeRefs } from "@/lib/composeRefs";
import { insertComposerText } from "@/lib/composerText";
import {
  COMPOSER_INPUT_ID_ATTRIBUTE,
  COMPOSER_INPUT_MARKER,
  COMPOSER_TAIL_INPUT_ID,
  type ComposerInputEngine,
  type ComposerInputProps,
  type ComposerKeyboardEvent,
  type ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import { useCodeMirrorComposerLoad } from "@/components/composer/engine/composerEnginePolicy";
import { useComposerEngineHandoff } from "@/components/composer/engine/useComposerEngineHandoff";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  isComposerAltNewlineKey,
  isComposerInterruptSendKey,
  isComposerSendKey,
  isComposerSteerAllKey,
} from "@/lib/composerSendShortcutPreferences";
import { CHAT_COLUMN_WIDTH } from "@/pages/chatLayout";

export const COMPOSER_COLUMN_WIDTH = `w-full ${CHAT_COLUMN_WIDTH}`;

/**
 * The composer layout contract: one 12px inset, two roles.
 *
 * Inside the card, every content row - the input text, chip rows
 * (attachment/mention chips), feedback rows (attachment/command errors), and
 * the action row's controls - aligns to a shared left/right inset line 12px
 * from the card's edges. Outside the card, the docked trays (workspace bar,
 * queued-messages strip, sub-agent tray) nest 12px in from the card's outer
 * edges: a tray is a shelf peeking above the card, not a content row, so it
 * keeps its own inset rather than sharing the card's border box.
 *
 * Padding vs margin follows what each row's border box must coincide with:
 * chip and action rows are measured through their children (chips, buttons),
 * so they pad; a feedback row's own box sits on the inset line, so it uses
 * margins. Vertical rhythm: the input area is `pt-3 pb-1`, each content row
 * carries `pb-2`, and the action row is `pt-1 pb-2`.
 */
export const COMPOSER_CONTENT_INSET_CLASS = "px-3";
export const COMPOSER_BLOCK_INSET_CLASS = "mx-3";
export const COMPOSER_TRAY_INSET_CLASS = "mx-3";

/**
 * Minimum free space (px) the action row keeps between its leading and
 * trailing groups. Once the row is narrower than both groups plus this gap,
 * the controls' text labels collapse to icons instead of wrapping.
 */
export const COMPOSER_LABELS_MIN_GAP_PX = 24;

/** Hides a control's text label while the action row is collapsed to icons. */
export const COMPOSER_COLLAPSED_LABEL_CLASS =
  "group-data-[labels=collapsed]/composer-actions:hidden";

/**
 * Hides a workspace-bar chip's text label while the bar is collapsed to icons.
 * Only the directory and branch chips carry it: the PR number and the context
 * percentage are short and informative, so they stay visible.
 */
export const COMPOSER_WORKSPACE_COLLAPSED_LABEL_CLASS =
  "group-data-[labels=collapsed]/composer-workspace:hidden";

export interface ComposerKeyIntent {
  shouldSubmitFromKeyboard: boolean;
  shouldPreferSendOverCompletion: boolean;
  shouldSteerAllFromKeyboard: boolean;
  /** Mod+Alt+Enter: stop the running turn and send the draft first. */
  shouldInterruptAndSendFromKeyboard: boolean;
}

/** Input props for a composer that only ever renders today's textarea. */
type TextareaComposerInput = Omit<ComponentPropsWithRef<"textarea">, "onKeyDown"> & {
  onKeyDown?: (event: KeyboardEvent<HTMLTextAreaElement>, intent: ComposerKeyIntent) => void;
  "data-testid"?: string;
  "data-slash-command"?: string;
  "data-shell-command"?: string;
  "data-has-draft"?: string;
};

/** Input props for a composer that can run any input engine. */
export type EngineComposerInput = Omit<ComposerInputProps, "onKeyDown"> & {
  onKeyDown?: (event: ComposerKeyboardEvent, intent: ComposerKeyIntent) => void;
  /** The textarea's rows; the editor sizes itself. */
  rows?: number;
};

/** The engine a ChatComposer renders, for the inputs inside it (the tail and quote blocks). */
export const ComposerEngineContext = createContext<ComposerInputEngine>("textarea");

type ChatComposerInputProps =
  | {
      engine?: undefined;
      input: TextareaComposerInput;
      dictating?: undefined;
      draftKey?: undefined;
      activeInputId?: undefined;
      onActiveInputChange?: undefined;
      onRenderedEngineChange?: undefined;
    }
  | {
      /** The engine to switch to; the composer hands off once that is safe. */
      engine: ComposerInputEngine;
      input: EngineComposerInput;
      /** Dictation is streaming into the draft, so an engine switch waits. */
      dictating?: boolean;
      /** The draft shown, such as its session; a new one forgets the last one's inputs. */
      draftKey?: string | null;
      /** The input the owner treats as active ("tail" or a quote's id). */
      activeInputId?: string | null;
      /** The active input, on its new engine, after a switch. */
      onActiveInputChange?: (target: ComposerTextTarget) => void;
      /** The engine rendered, told at mount and in the commit of each switch. */
      onRenderedEngineChange?: (engine: ComposerInputEngine) => void;
    };

type ChatComposerProps = ChatComposerBaseProps & ChatComposerInputProps;

interface ChatComposerBaseProps extends Omit<ComponentPropsWithoutRef<"div">, "children"> {
  /** `panel` fills a window that is itself the card: no border, the input grows, actions at the foot. */
  appearance?: "default" | "glass" | "panel";
  /** Attachments, mentions, or feedback that need the expanded mobile layout. */
  hasContent?: boolean;
  keyboard: {
    submitWithModEnter: boolean;
    preventsKeyboardSubmit: boolean;
  };
  slots?: {
    beforeInput?: ReactNode;
    inputPrefix?: ReactNode;
    inputBackdrop?: ReactNode;
    inputHint?: ReactNode;
    attachments?: ReactNode;
  };
  actions: {
    leading: ReactNode;
    trailing: ReactNode;
    testId?: string;
    leadingTestId?: string;
    trailingTestId?: string;
  };
}

/** The card's own surface for each appearance; a panel has none, since its window is the card. */
const COMPOSER_SURFACE_CLASS = {
  panel: "min-h-0 flex-1",
  glass: "isolate rounded-[20px] border-0 bg-transparent md:min-h-[105px]",
  default:
    "composer-reference-surface rounded-2xl border transition-shadow duration-150 hover:shadow-[var(--composer-shadow)] has-[[data-composer-input]:focus]:shadow-[var(--composer-shadow)] md:min-h-[105px]",
} as const;

export const ChatComposer = forwardRef<HTMLDivElement, ChatComposerProps>(function ChatComposer(
  {
    appearance = "default",
    hasContent = false,
    className,
    input,
    engine,
    dictating,
    draftKey,
    activeInputId,
    onActiveInputChange,
    onRenderedEngineChange,
    keyboard,
    slots,
    actions,
    onPointerDownCapture,
    onFocusCapture,
    onBlurCapture,
    ...props
  },
  ref,
) {
  const rootRef = useRef<HTMLDivElement | null>(null);
  const setRoot = useMemo(() => composeRefs(rootRef, ref), [ref]);
  const isMobile = useIsMobileViewport();
  // The editor renders only once its chunk has loaded; until then the textarea stays.
  const chunkReady = useCodeMirrorComposerLoad().status === "ready";
  const renderedEngine = useComposerEngineHandoff(
    engine === "codemirror" && chunkReady ? "codemirror" : "textarea",
    rootRef,
    { dictating, draftKey, activeInputId, onActiveInputChange, onRenderedEngineChange },
  );
  const [focusWithin, setFocusWithin] = useState(false);
  const { pointerActionActiveRef, armPointerAction } = useComposerActionPointerGuard(
    rootRef,
    setFocusWithin,
  );
  const [uncontrolledValue, setUncontrolledValue] = useState(input.defaultValue ?? "");
  const expanded =
    focusWithin ||
    hasContent ||
    Boolean(slots?.inputPrefix) ||
    String(input.value ?? uncontrolledValue).length > 0;
  const needsHintPlaceholder = input.placeholder === "" && Boolean(slots?.inputHint);
  const panel = appearance === "panel";
  // Shared by both input paths: one row on mobile, and the label as a hint-only placeholder.
  // In a panel the input takes all the height its area has, and the area scrolls.
  const inputLayout = {
    rows: input.rows ?? (isMobile ? 1 : undefined),
    placeholder: isMobile && needsHintPlaceholder ? input["aria-label"] : input.placeholder,
    ...(panel && { className: cn(input.className, "max-h-none flex-1") }),
  };
  const trackUncontrolled = (value: string) => {
    if (input.value === undefined) setUncontrolledValue(value);
  };
  const actionRowRef = useRef<HTMLDivElement>(null);
  const actionWidthRef = useRef<HTMLDivElement>(null);
  const leadingRef = useRef<HTMLDivElement>(null);
  const trailingRef = useRef<HTMLDivElement>(null);
  useCollapsedComposerLabels(actionRowRef, actionWidthRef, leadingRef, trailingRef, isMobile);
  // Kept so a click on the body's empty space can focus whichever engine is rendered.
  const inputHandle = useRef<ComposerTextTarget | null>(null);
  const bindInput = useMemo(() => composeRefs(inputHandle, input.ref), [input.ref]);
  const focusInputOnBodyClick = (event: MouseEvent<HTMLDivElement>) => {
    // Only the body's own empty space: its text, chips, controls and editor keep their clicks.
    if (event.target !== event.currentTarget || event.button !== 0) return;
    // Keeps focus from falling to the page, so the input's own selection stays put.
    event.preventDefault();
    inputHandle.current?.focus();
  };
  return (
    <div
      ref={setRoot}
      data-composer-card
      data-mobile-composer={isMobile ? (expanded ? "expanded" : "collapsed") : undefined}
      data-composer-hint-placeholder={needsHintPlaceholder || undefined}
      data-composer-appearance={panel ? "panel" : undefined}
      className={cn("relative flex w-full flex-col", COMPOSER_SURFACE_CLASS[appearance], className)}
      {...props}
      onPointerDownCapture={(event) => {
        if (
          event.target instanceof Element &&
          event.currentTarget.contains(event.target) &&
          event.target.closest("[data-composer-actions]")
        ) {
          armPointerAction();
        }
        onPointerDownCapture?.(event);
      }}
      onFocusCapture={(event) => {
        // Header controls bubble through React portals outside this card.
        if (hasExpandedFocusWithin(event.currentTarget, event.target)) {
          setFocusWithin(true);
        }
        onFocusCapture?.(event);
      }}
      onBlurCapture={(event) => {
        if (event.currentTarget.contains(event.target)) {
          if (hasExpandedFocusWithin(event.currentTarget, event.relatedTarget)) {
            setFocusWithin(true);
          } else if (!(pointerActionActiveRef.current && event.relatedTarget === null)) {
            setFocusWithin(false);
          }
        }
        onBlurCapture?.(event);
      }}
    >
      {appearance === "glass" && (
        <OmniGlassSurface variant="composer" borderRadius={20} className="-z-10" />
      )}
      {slots?.beforeInput}
      <ComposerInputArea
        data-composer-input-area
        onMouseDown={focusInputOnBodyClick}
        className={cn(
          panel && "flex min-h-0 flex-1 flex-col overflow-y-auto",
          // A host can lower these caps with CSS variables, as a space's composer popover does
          // to keep Send in view: under its budget the whole region, padding included, is capped.
          !panel &&
            slots?.inputPrefix &&
            "max-h-[var(--composer-input-max-height,320px)] overflow-y-auto",
          !panel &&
            "in-data-[composer-budget]:max-h-(--composer-input-max-height) in-data-[composer-budget]:overflow-y-auto",
        )}
      >
        <ComposerEngineContext.Provider value={renderedEngine}>
          {slots?.inputPrefix}
          {/* The backdrop paints a command's tint behind the textarea's transparent text. */}
          {renderedEngine === "textarea" && slots?.inputBackdrop}
          {engine === undefined ? (
            <ComposerTextInput
              input={{
                ...input,
                ...inputLayout,
                ref: bindInput,
                onChange: (event) => {
                  trackUncontrolled(event.currentTarget.value);
                  input.onChange?.(event);
                },
              }}
              keyboard={keyboard}
            />
          ) : (
            <ComposerEngineInput
              input={{
                ...input,
                ...inputLayout,
                ref: bindInput,
                inputId: input.inputId ?? COMPOSER_TAIL_INPUT_ID,
                ...(panel && { heightMode: "unbounded" as const }),
                onChange: (event) => {
                  trackUncontrolled(event.currentTarget.value);
                  input.onChange?.(event);
                },
              }}
              keyboard={keyboard}
            />
          )}
        </ComposerEngineContext.Provider>
        {slots?.inputHint}
      </ComposerInputArea>
      {slots?.attachments && (
        // One region for every attachment row (files, review comments), which a host can cap as
        // a whole: a space's composer popover sets `data-composer-budget` and the height.
        <div
          data-composer-attachments
          className="in-data-[composer-budget]:max-h-(--composer-attachments-max-height) in-data-[composer-budget]:overflow-y-auto"
        >
          {slots.attachments}
        </div>
      )}
      <ComposerActionRow
        ref={actionRowRef}
        data-composer-actions
        data-testid={actions.testId}
        className={panel ? "shrink-0 border-t border-border py-2" : undefined}
      >
        {/* Zero-height width probe: resize-observed instead of the row itself,
            whose height the collapse verdict can change. */}
        <div ref={actionWidthRef} className="absolute inset-x-0 top-0 h-0" />
        <ComposerActionGroup ref={leadingRef} side="left" data-testid={actions.leadingTestId}>
          {actions.leading}
        </ComposerActionGroup>
        <ComposerActionGroup ref={trailingRef} side="right" data-testid={actions.trailingTestId}>
          {actions.trailing}
        </ComposerActionGroup>
      </ComposerActionRow>
    </div>
  );
});

/**
 * Collapse the action row's text labels to icons whenever its leading and
 * trailing groups would not fit on one line with `COMPOSER_LABELS_MIN_GAP_PX`
 * between them, and restore them as soon as they fit again. The verdict lands
 * on the row as `data-labels="collapsed"`, which `COMPOSER_COLLAPSED_LABEL_CLASS`
 * turns into `display: none` on each label.
 *
 * Every measurement probes the expanded layout: the attribute is removed, the
 * groups' natural widths are read, and the verdict is written back within the
 * same task, so the probe never paints and the verdict never depends on the
 * previous one. Re-measured when the row's width changes and when the controls
 * inside it change.
 */
function useCollapsedComposerLabels(
  rowRef: RefObject<HTMLDivElement | null>,
  widthRef: RefObject<HTMLDivElement | null>,
  leadingRef: RefObject<HTMLDivElement | null>,
  trailingRef: RefObject<HTMLDivElement | null>,
  isMobile: boolean,
) {
  useLayoutEffect(() => {
    const row = rowRef.current;
    const width = widthRef.current;
    const leading = leadingRef.current;
    const trailing = trailingRef.current;
    if (!row || !width || !leading || !trailing) return;
    const measure = () => {
      const style = getComputedStyle(row);
      const available =
        row.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
      // Not laid out yet (hidden, or jsdom): keep the current verdict.
      if (!(available > 0)) return;
      delete row.dataset.labels;
      const previousWrap = leading.style.flexWrap;
      leading.style.flexWrap = "nowrap";
      const gap = Math.max(parseFloat(style.columnGap) || 0, COMPOSER_LABELS_MIN_GAP_PX);
      if (leading.scrollWidth + trailing.scrollWidth + gap > available)
        row.dataset.labels = "collapsed";
      leading.style.flexWrap = previousWrap;
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const resizeObserver = new ResizeObserver(measure);
    resizeObserver.observe(width);
    resizeObserver.observe(leading);
    resizeObserver.observe(trailing);
    const mutationObserver = new MutationObserver(measure);
    // Portaled controls can change appearance without resizing their collapsed groups.
    mutationObserver.observe(row, {
      childList: true,
      characterData: true,
      attributes: true,
      attributeFilter: ["class"],
      subtree: true,
    });
    return () => {
      resizeObserver.disconnect();
      mutationObserver.disconnect();
    };
  }, [rowRef, widthRef, leadingRef, trailingRef, isMobile]);
}

/**
 * Collapse the workspace bar's directory and branch labels to icons whenever
 * the bar cannot show every label in full — a label is truncating (the PR
 * number included, since freeing the directory and branch text gives it room),
 * or the row overflows its width — and restore them once they fit again. The
 * verdict lands on the bar as `data-labels="collapsed"`, which
 * `COMPOSER_WORKSPACE_COLLAPSED_LABEL_CLASS` turns into `display: none` on the
 * labels that carry it.
 *
 * The bar's height is fixed, so it is safe to resize-observe directly — the
 * collapse never changes the observed box, so there is no probe element and no
 * observer loop. That holds only while the bar is mounted in a width-constrained
 * parent (it is, in both composers); a shrink-to-fit parent would let the
 * collapse change the bar's width and re-fire the observer. Every measure probes
 * the expanded layout first (labels shown), so the verdict never feeds on its
 * own collapsed widths.
 */
export function useCollapsedWorkspaceLabels(barRef: RefObject<HTMLElement | null>) {
  useLayoutEffect(() => {
    const bar = barRef.current;
    if (!bar) return;
    const measure = () => {
      delete bar.dataset.labels;
      // Not laid out yet (hidden, or jsdom): keep the current verdict.
      if (!(bar.clientWidth > 0)) return;
      const labels = bar.querySelectorAll<HTMLElement>("[data-workspace-collapse-label]");
      const cramped =
        bar.scrollWidth > bar.clientWidth + 1 ||
        Array.from(labels).some((label) => label.scrollWidth > label.clientWidth + 1);
      if (cramped) bar.dataset.labels = "collapsed";
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const resizeObserver = new ResizeObserver(measure);
    resizeObserver.observe(bar);
    const mutationObserver = new MutationObserver(measure);
    mutationObserver.observe(bar, { childList: true, characterData: true, subtree: true });
    return () => {
      resizeObserver.disconnect();
      mutationObserver.disconnect();
    };
  }, [barRef]);
}

type ComposerKeyboard = ChatComposerBaseProps["keyboard"];

/**
 * The composer's own keys, shared by every engine: ⌥↵ newlines, list continuation, and the
 * send intent handed to `onKeyDown`.
 */
function handleComposerKeyDown<Event extends ComposerKeyboardEvent>(
  event: Event,
  keyboard: ComposerKeyboard,
  onKeyDown: ((event: Event, intent: ComposerKeyIntent) => void) | undefined,
) {
  const keyEvent = { ...event, isComposing: event.nativeEvent.isComposing };
  // A newline in every mode and on touch devices; completion menus never see it.
  if (isComposerAltNewlineKey(keyEvent)) {
    event.preventDefault();
    insertComposerText(event.currentTarget, "\n");
    return;
  }
  // On a touch or narrow layout plain Enter stays a newline; an attached
  // keyboard's Cmd/Ctrl+Enter chords still reach the send logic below.
  if (
    keyboard.preventsKeyboardSubmit &&
    event.key === "Enter" &&
    !event.metaKey &&
    !event.ctrlKey
  ) {
    return;
  }
  const insertNewline =
    event.key === "Enter" &&
    (event.shiftKey || keyboard.submitWithModEnter) &&
    !event.altKey &&
    !event.metaKey &&
    !event.ctrlKey;
  const listEdit = insertNewline ? composerListEdit(event.currentTarget) : null;
  const listStartEdit =
    event.key === " " && !event.altKey && !event.shiftKey && !event.metaKey && !event.ctrlKey
      ? composerListStartEdit(event.currentTarget)
      : null;
  const shouldSubmitFromKeyboard = isComposerSendKey(
    keyEvent,
    keyboard.submitWithModEnter,
    keyboard.preventsKeyboardSubmit,
  );
  const shouldSteerAllFromKeyboard = isComposerSteerAllKey(
    keyEvent,
    keyboard.submitWithModEnter,
    keyboard.preventsKeyboardSubmit,
  );
  onKeyDown?.(event, {
    shouldSubmitFromKeyboard,
    shouldPreferSendOverCompletion:
      (keyboard.submitWithModEnter || keyboard.preventsKeyboardSubmit) && shouldSubmitFromKeyboard,
    shouldSteerAllFromKeyboard,
    shouldInterruptAndSendFromKeyboard: isComposerInterruptSendKey(keyEvent),
  });
  if (event.defaultPrevented) return;
  const edit = listStartEdit ?? listEdit;
  if (edit) {
    event.preventDefault();
    insertComposerText(event.currentTarget, edit.text, edit.start, edit.end);
  }
}

/** Today's textarea input, for composers that don't choose an engine. */
export function ComposerTextInput({
  input,
  keyboard,
}: {
  input: TextareaComposerInput;
  keyboard: ComposerKeyboard;
}) {
  return (
    <ComposerTextarea
      {...input}
      onKeyDown={(event) => handleComposerKeyDown(event, keyboard, input.onKeyDown)}
    />
  );
}

/**
 * A composer input on the engine its ChatComposer renders. `className` styles only the
 * textarea; the CodeMirror engine sizes and styles itself.
 */
export function ComposerEngineInput({
  input,
  keyboard,
}: {
  input: EngineComposerInput;
  keyboard: ComposerKeyboard;
}) {
  const engine = useContext(ComposerEngineContext);
  const load = useCodeMirrorComposerLoad();
  const {
    onKeyDown,
    ref,
    rows,
    heightMode,
    inputId,
    className,
    mentionTokens,
    commandToken,
    replyQuotes,
    autoFocus,
    ...rest
  } = input;
  // Only the first input mount may take focus. An engine switch remounts the input, and the
  // handoff already restores whichever input had focus.
  const inputMounted = useRef(false);
  useLayoutEffect(() => {
    inputMounted.current = true;
  }, []);
  const autoFocusOnMount = autoFocus && !inputMounted.current;
  const handleKeyDown = (event: ComposerKeyboardEvent) =>
    handleComposerKeyDown(event, keyboard, onKeyDown);
  const setTextarea = useMemo(() => composeRefs(ref), [ref]);
  if (engine === "codemirror" && load.status === "ready") {
    const CodeMirrorInput = load.Component;
    return (
      <CodeMirrorInput
        {...rest}
        ref={ref}
        inputId={inputId}
        heightMode={heightMode}
        mentionTokens={mentionTokens}
        commandToken={commandToken}
        replyQuotes={replyQuotes}
        autoFocus={autoFocusOnMount}
        onKeyDown={handleKeyDown}
      />
    );
  }
  return (
    <ComposerTextarea
      {...rest}
      rows={rows}
      {...(inputId ? { [COMPOSER_INPUT_ID_ATTRIBUTE]: inputId } : {})}
      className={className}
      autoFocus={autoFocusOnMount}
      ref={setTextarea}
      onKeyDown={handleKeyDown}
    />
  );
}

function composerListStartEdit(target: ComposerTextTarget) {
  const { value, selectionStart, selectionEnd } = target;
  if (selectionStart !== selectionEnd) return null;
  const lineStart = value.lastIndexOf("\n", selectionStart - 1) + 1;
  const prefix = value.slice(lineStart, selectionStart);
  const match = prefix.match(/^([ \t]*)([-*]|\d+[.)])$/);
  if (!match) return null;
  const [, indent, marker] = match;
  return {
    start: lineStart,
    end: selectionStart,
    text: `${indent || "  "}${marker} `,
  };
}

function composerListEdit(target: ComposerTextTarget) {
  const { value, selectionStart, selectionEnd } = target;
  const lineStart = value.lastIndexOf("\n", selectionStart - 1) + 1;
  const lineEndIndex = value.indexOf("\n", selectionEnd);
  const lineEnd = lineEndIndex < 0 ? value.length : lineEndIndex;
  const prefix = value.slice(lineStart, selectionStart);
  const match = prefix.match(/^([ \t]*)([-*•]|\d+[.)])([ \t]+)(.*)$/);
  if (!match) return null;
  const [, indent, marker, spacing, content] = match;
  const suffix = value.slice(selectionEnd, lineEnd);
  if (selectionStart === selectionEnd && !content.trim() && !suffix.trim()) {
    return { start: lineStart, end: lineEnd, text: "" };
  }
  // Keep the typed bullet so the draft stays valid Markdown.
  const nextMarker = /^\d/.test(marker)
    ? `${Number.parseInt(marker, 10) + 1}${marker.at(-1)}`
    : marker;
  return { start: selectionStart, end: selectionEnd, text: `\n${indent}${nextMarker}${spacing}` };
}

export function ComposerInputArea({ className, ...props }: ComponentPropsWithoutRef<"div">) {
  return (
    <div
      className={cn(
        "composer-input-text relative overflow-hidden pt-3 pb-1 text-ui",
        COMPOSER_CONTENT_INSET_CLASS,
        className,
      )}
      {...props}
    />
  );
}

/**
 * One wrapping row of chips (attachment tiles, mention chips) on the shared
 * inset line. Chips are measured through their own boxes, so the row pads
 * rather than margins; the chip type picks its gap via ``className``.
 * Past three tile rows the row scrolls, so many chips cannot push the input
 * and Send off screen; ``-mt-1 pt-1`` keeps corner remove buttons unclipped.
 */
export function ComposerChipRow({ className, ...props }: ComponentPropsWithoutRef<"div">) {
  return (
    <div
      className={cn(
        "-mt-1 flex max-h-[208px] flex-wrap items-start gap-2 overflow-y-auto pt-1 pb-2",
        COMPOSER_CONTENT_INSET_CLASS,
        className,
      )}
      {...props}
    />
  );
}

/**
 * One feedback line under the input (rejected attachments, slash-command
 * errors and /help output). The row's own border box sits on the shared
 * inset line, so it margins rather than pads.
 */
export function ComposerFeedbackRow({
  tone = "muted",
  className,
  ...props
}: ComponentPropsWithoutRef<"div"> & { tone?: "muted" | "error" }) {
  return (
    <div
      className={cn(
        "pb-2 text-sm whitespace-pre-wrap",
        COMPOSER_BLOCK_INSET_CLASS,
        tone === "error" ? "text-destructive" : "text-muted-foreground",
        className,
      )}
      {...props}
    />
  );
}

export const ComposerTextarea = forwardRef<
  HTMLTextAreaElement,
  ComponentPropsWithoutRef<"textarea">
>(function ComposerTextarea(
  { className, onKeyDown, onCompositionStart, onCompositionEnd, ...props },
  ref,
) {
  const isComposingRef = useRef(false);
  return (
    <textarea
      ref={ref}
      className={cn(
        "composer-input-text relative max-h-[min(180px,var(--composer-editor-max-height,180px))] w-full resize-none overflow-y-auto border-none bg-transparent p-0 text-ui text-foreground outline-none [scrollbar-width:none] placeholder:text-muted-foreground disabled:opacity-60 md:min-h-[42px] md:select-text [&::-webkit-scrollbar]:hidden",
        className,
      )}
      {...props}
      {...COMPOSER_INPUT_MARKER}
      data-composer-engine="textarea"
      onCompositionStart={(event) => {
        isComposingRef.current = true;
        onCompositionStart?.(event);
      }}
      onCompositionEnd={(event) => {
        isComposingRef.current = false;
        onCompositionEnd?.(event);
      }}
      onKeyDown={(event) => {
        if (!isImeCompositionKeyEvent(event, isComposingRef.current)) onKeyDown?.(event);
      }}
    />
  );
});

export const ComposerActionRow = forwardRef<HTMLDivElement, ComponentPropsWithoutRef<"div">>(
  function ComposerActionRow({ className, ...props }, ref) {
    return (
      <div
        ref={ref}
        className={cn(
          "group/composer-actions relative flex min-w-0 flex-nowrap mobile-app:flex-wrap items-center justify-between gap-2 pt-1 pb-2",
          COMPOSER_CONTENT_INSET_CLASS,
          className,
        )}
        {...props}
      />
    );
  },
);

export const ComposerActionGroup = forwardRef<
  HTMLDivElement,
  ComponentPropsWithoutRef<"div"> & { side: "left" | "right" }
>(function ComposerActionGroup({ side, className, ...props }, ref) {
  return (
    <div
      ref={ref}
      data-composer-action-group={side}
      className={cn(
        "flex min-w-0 items-center gap-1 mobile-app:max-w-full",
        side === "left"
          ? "flex-none overflow-visible mobile-app:flex-wrap mobile-app:shrink"
          : "ml-auto max-w-full shrink",
        className,
      )}
      {...props}
    />
  );
});

function hasExpandedFocusWithin(root: HTMLDivElement | null, target: EventTarget | null): boolean {
  return (
    target instanceof Element &&
    Boolean(root?.contains(target)) &&
    !target.closest('[data-composer-action="add"], [data-composer-action="voice-conversation"]')
  );
}

/**
 * Keep mobile composer actions visible across iOS Safari's blur-before-click
 * sequence when tapping an action button moves focus off the input with a null
 * relatedTarget before click finishes.
 */
function useComposerActionPointerGuard(
  rootRef: RefObject<HTMLDivElement | null>,
  setFocusWithin: (next: boolean) => void,
) {
  const pointerActionActiveRef = useRef(false);
  const deferredSyncTimerRef = useRef<number | null>(null);
  const cleanupListenersRef = useRef<(() => void) | null>(null);

  const clearPending = useCallback(() => {
    if (deferredSyncTimerRef.current !== null) {
      window.clearTimeout(deferredSyncTimerRef.current);
      deferredSyncTimerRef.current = null;
    }
    cleanupListenersRef.current?.();
    cleanupListenersRef.current = null;
  }, []);

  useEffect(() => clearPending, [clearPending]);

  const armPointerAction = useCallback(() => {
    clearPending();
    pointerActionActiveRef.current = true;
    const finishPointerAction = () => {
      cleanupListenersRef.current?.();
      cleanupListenersRef.current = null;
      deferredSyncTimerRef.current = window.setTimeout(() => {
        deferredSyncTimerRef.current = null;
        pointerActionActiveRef.current = false;
        setFocusWithin(hasExpandedFocusWithin(rootRef.current, document.activeElement));
      }, 0);
    };
    window.addEventListener("pointerup", finishPointerAction, { once: true, capture: true });
    window.addEventListener("pointercancel", finishPointerAction, { once: true, capture: true });
    cleanupListenersRef.current = () => {
      window.removeEventListener("pointerup", finishPointerAction, true);
      window.removeEventListener("pointercancel", finishPointerAction, true);
    };
  }, [clearPending, rootRef, setFocusWithin]);

  return { pointerActionActiveRef, armPointerAction };
}

export const ComposerSendButton = forwardRef<
  HTMLButtonElement,
  Omit<ComponentPropsWithoutRef<typeof Button>, "children"> & {
    label: string;
    busy?: boolean;
    interrupt?: boolean;
  }
>(function ComposerSendButton(
  { label, busy = false, interrupt = false, className, ...props },
  ref,
) {
  return (
    <Button
      ref={ref}
      type="submit"
      size="icon"
      variant={interrupt ? "secondary" : "default"}
      className={cn(
        "size-8 mobile-touch-target shrink-0 rounded-lg transition-opacity md:size-7",
        !interrupt &&
          "hover:opacity-80 disabled:bg-muted disabled:text-muted-foreground disabled:opacity-100",
        className,
      )}
      aria-label={label}
      aria-busy={busy}
      data-composer-action="send"
      {...props}
    >
      {busy ? (
        <Loader2Icon className="size-4 animate-spin" />
      ) : interrupt ? (
        <SquareIcon className="size-4 scale-[0.6] fill-current" />
      ) : (
        <ArrowUpIcon className="size-4" viewBox="4 4 16 16" />
      )}
      <span className="sr-only">{label}</span>
    </Button>
  );
});
