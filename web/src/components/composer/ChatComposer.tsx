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
  type MutableRefObject,
  type ReactNode,
  type Ref,
  type RefObject,
} from "react";
import { ArrowUpIcon, Loader2Icon, SquareIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { OmniGlassSurface } from "@/components/OmniGlassSurface";
import { cn } from "@/lib/utils";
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
  markerRevealRanges,
  normalizeLineBreaks,
  plainComposerMarkdown,
  tokenizeComposerMarkdown,
  tokenizeComposerMarkdownWithLiterals,
  type ComposerMarkdown,
  type RevealRange,
} from "@/lib/composerMarkdown";
import {
  ComposerCompactView,
  ComposerHighlightLayer,
  type ComposerAccentRange,
  type ScrollAnchor,
} from "./ComposerHighlightLayer";
import { compactLayout } from "@/lib/composerCompact";
import {
  isComposerAltNewlineKey,
  isComposerSendKey,
  isComposerSteerAllKey,
} from "@/lib/composerSendShortcutPreferences";
import { fenceArrowDown, fenceEnter, fenceNewline, type ComposerEdit } from "@/lib/composerEditing";
import {
  NO_PAIRS,
  editAfterKeystroke,
  editBeforeKeystroke,
  emptyPairAt,
  followKeystroke,
  isPairChar,
  pairsAround,
  type PairState,
} from "@/lib/composerAutoPair";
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
}

/** What the textarea's Markdown highlight layer takes; other engines ignore it. */
interface ComposerLayerInput {
  /** Draft range to tint as a command, skill or shell token. */
  accentRange?: ComposerAccentRange | null;
  /** Draft ranges of tagged @ mention tokens, drawn as pills. */
  mentionRanges?: readonly ComposerAccentRange[];
  /** Called when the compact preview changes the input's height. */
  onCompactChange?: () => void;
}

/** Input props for a composer that only ever renders today's textarea. */
type TextareaComposerInput = Omit<ComponentPropsWithRef<"textarea">, "onKeyDown"> &
  ComposerLayerInput & {
    onKeyDown?: (event: KeyboardEvent<HTMLTextAreaElement>, intent: ComposerKeyIntent) => void;
    "data-testid"?: string;
    "data-slash-command"?: string;
    "data-shell-command"?: string;
    "data-has-draft"?: string;
  };

/** Input props for a composer that can run any input engine. */
export type EngineComposerInput = Omit<ComposerInputProps, "onKeyDown"> &
  ComposerLayerInput & {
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
    onFocusCapture,
    onBlurCapture,
    ...props
  },
  ref,
) {
  const rootRef = useRef<HTMLDivElement | null>(null);
  const setRoot = useCallback(
    (element: HTMLDivElement | null) => {
      rootRef.current = element;
      assignRef(ref, element);
    },
    [ref],
  );
  const isMobile = useIsMobileViewport();
  // The editor renders only once its chunk has loaded; until then the textarea stays.
  const chunkReady = useCodeMirrorComposerLoad().status === "ready";
  const renderedEngine = useComposerEngineHandoff(
    engine === "codemirror" && chunkReady ? "codemirror" : "textarea",
    rootRef,
    { dictating, draftKey, activeInputId, onActiveInputChange, onRenderedEngineChange },
  );
  const [focusWithin, setFocusWithin] = useState(false);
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
  const bindInput = useCallback(
    (element: ComposerTextTarget | null) => {
      inputHandle.current = element;
      assignRef(input.ref, element);
    },
    [input.ref],
  );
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
      onFocusCapture={(event) => {
        // Header controls bubble through React portals outside this card.
        if (
          event.currentTarget.contains(event.target) &&
          !event.target.closest('[data-composer-action="add"]')
        ) {
          setFocusWithin(true);
        }
        onFocusCapture?.(event);
      }}
      onBlurCapture={(event) => {
        if (event.currentTarget.contains(event.target)) {
          setFocusWithin(event.currentTarget.contains(event.relatedTarget));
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
 * send intent handed to `onKeyDown`. On the textarea they also edit fenced code blocks.
 */
function handleComposerKeyDown<Event extends ComposerKeyboardEvent>(
  event: Event,
  keyboard: ComposerKeyboard,
  onKeyDown: ((event: Event, intent: ComposerKeyIntent) => void) | undefined,
  parsedRef?: RefObject<ComposerParse | null>,
  typingRef?: RefObject<ComposerTyping | null>,
) {
  const target = event.currentTarget;
  const textarea = target instanceof HTMLTextAreaElement ? target : null;
  // Keys reuse the textarea draft's current parse; one that's stale or missing
  // (a draft past the parse cap) skips code-block handling, never re-tokenizes.
  const parse = textarea ? parsedRef?.current : null;
  const markdown = textarea && parse?.text === textarea.value ? parse.markdown : null;
  const keyEvent = { ...event, isComposing: event.nativeEvent.isComposing };
  // A newline in every mode and on touch devices; completion menus never
  // see it. In a quoted or listed code block it keeps the block going.
  if (isComposerAltNewlineKey(keyEvent)) {
    event.preventDefault();
    const continued =
      textarea &&
      markdown &&
      fenceNewline(textarea.value, textarea.selectionStart, textarea.selectionEnd, markdown);
    if (textarea && continued) applyComposerEdit(textarea, continued);
    else insertComposerText(target, "\n");
    return;
  }
  const plain = !event.shiftKey && !event.altKey && !event.metaKey && !event.ctrlKey;
  // Enter inside a fenced block makes a newline, and exits from its
  // empty last line; Cmd/Ctrl+Enter and the send button still send.
  const inFence =
    textarea && markdown && event.key === "Enter" && plain && !event.nativeEvent.isComposing
      ? fenceEnter(textarea.value, textarea.selectionStart, textarea.selectionEnd, markdown)
      : null;
  const editFence = () => {
    if (!textarea || inFence?.kind !== "edit" || event.defaultPrevented) return;
    event.preventDefault();
    applyComposerEdit(textarea, inFence.edit);
  };
  if (keyboard.preventsKeyboardSubmit && event.key === "Enter") {
    editFence();
    return;
  }
  // List continuation leaves Enter inside a fenced block to the fence.
  const insertNewline =
    inFence === null &&
    event.key === "Enter" &&
    (event.shiftKey || keyboard.submitWithModEnter) &&
    !event.altKey &&
    !event.metaKey &&
    !event.ctrlKey;
  const listEdit = insertNewline ? composerListEdit(target) : null;
  const listStartEdit =
    event.key === " " && plain
      ? composerListStartEdit(target, textarea ? (typingRef?.current ?? null) : null)
      : null;
  const shouldSubmitFromKeyboard =
    inFence === null &&
    isComposerSendKey(keyEvent, keyboard.submitWithModEnter, keyboard.preventsKeyboardSubmit);
  const shouldSteerAllFromKeyboard = isComposerSteerAllKey(
    keyEvent,
    keyboard.submitWithModEnter,
    keyboard.preventsKeyboardSubmit,
  );
  // Menus (slash commands, mentions) see the key first and may claim it.
  onKeyDown?.(event, {
    shouldSubmitFromKeyboard,
    shouldPreferSendOverCompletion: keyboard.submitWithModEnter && shouldSubmitFromKeyboard,
    shouldSteerAllFromKeyboard,
  });
  editFence();
  const edit = listStartEdit ?? listEdit;
  if (edit && !event.defaultPrevented) {
    event.preventDefault();
    insertComposerText(target, edit.text, edit.start, edit.end);
    return;
  }
  if (textarea && markdown && event.key === "ArrowDown" && plain && !event.defaultPrevented) {
    const down = fenceArrowDown(
      textarea.value,
      textarea.selectionStart,
      textarea.selectionEnd,
      markdown,
    );
    if (!down) return;
    event.preventDefault();
    if ("edit" in down) applyComposerEdit(textarea, down.edit);
    else textarea.setSelectionRange(down.move, down.move);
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
  const parsedRef = useRef<ComposerParse | null>(null);
  const typingRef = useRef<ComposerTyping | null>(null);
  return (
    <ComposerTextarea
      {...input}
      parsedRef={parsedRef}
      typingRef={typingRef}
      onKeyDown={(event) =>
        handleComposerKeyDown(event, keyboard, input.onKeyDown, parsedRef, typingRef)
      }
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
    accentRange,
    mentionRanges,
    onCompactChange,
    ...rest
  } = input;
  const parsedRef = useRef<ComposerParse | null>(null);
  const typingRef = useRef<ComposerTyping | null>(null);
  // Only the first input mount may take focus. An engine switch remounts the input, and the
  // handoff already restores whichever input had focus.
  const inputMounted = useRef(false);
  useLayoutEffect(() => {
    inputMounted.current = true;
  }, []);
  const autoFocusOnMount = autoFocus && !inputMounted.current;
  const handleKeyDown = (event: ComposerKeyboardEvent) =>
    handleComposerKeyDown(event, keyboard, onKeyDown, parsedRef, typingRef);
  const setTextarea = useCallback(
    (element: HTMLTextAreaElement | null) => assignRef(ref, element),
    [ref],
  );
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
      accentRange={accentRange}
      mentionRanges={mentionRanges}
      onCompactChange={onCompactChange}
      parsedRef={parsedRef}
      typingRef={typingRef}
      ref={setTextarea}
      onKeyDown={handleKeyDown}
    />
  );
}

function assignRef<T>(ref: Ref<T> | undefined, value: T | null) {
  if (typeof ref === "function") ref(value);
  else if (ref) (ref as { current: T | null }).current = value;
}

function composerListStartEdit(target: ComposerTextTarget, typing: ComposerTyping | null) {
  const { value, selectionStart, selectionEnd } = target;
  if (selectionStart !== selectionEnd) return null;
  const lineStart = value.lastIndexOf("\n", selectionStart - 1) + 1;
  const prefix = value.slice(lineStart, selectionStart);
  const match = prefix.match(/^([ \t]*)([-*]|\d+[.)])$/);
  if (!match) return null;
  const [, indent, marker] = match;
  return {
    start: lineStart,
    // A `*` that was auto-paired loses its inserted closer with the conversion.
    end: selectionStart + (typing?.emptyPairCloser(selectionStart) ?? 0),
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

/**
 * Apply an edit the composer makes for the user as one undoable change: the
 * browser's own insertText command keeps it on the textarea's undo stack.
 * Where that command isn't available the value is set directly (not undoable).
 */
export function applyComposerEdit(textarea: HTMLTextAreaElement, edit: ComposerEdit) {
  textarea.focus();
  textarea.setSelectionRange(edit.start, edit.end);
  let applied: boolean;
  try {
    applied =
      typeof document.execCommand === "function" &&
      document.execCommand("insertText", false, edit.insert);
  } catch {
    applied = false;
  }
  if (!applied) {
    const value =
      textarea.value.slice(0, edit.start) + edit.insert + textarea.value.slice(edit.end);
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set?.call(
      textarea,
      value,
    );
    textarea.dispatchEvent(
      new InputEvent("input", { bubbles: true, inputType: "insertReplacementText" }),
    );
  }
  textarea.setSelectionRange(edit.caret, edit.caret);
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

/**
 * A safety cap far above a several-thousand-line paste: past this many
 * characters Markdown is not parsed, though a command token is still tinted.
 */
export const MAX_HIGHLIGHTED_DRAFT_LENGTH = 1_000_000;

/** The draft's current parse, and the text it's of. */
export interface ComposerParse {
  text: string;
  /** Null when the draft isn't parsed (past the parse cap). */
  markdown: ComposerMarkdown | null;
}

/** What the typing edits track, for key handling. */
export interface ComposerTyping {
  /** The size of the inserted closer of an empty pair the caret is in (`*|*`), else 0. */
  emptyPairCloser: (caret: number) => number;
}

type ComposerTextareaProps = ComponentPropsWithoutRef<"textarea"> & {
  /** Receives the draft's current parse after each render, for key handling. */
  parsedRef?: MutableRefObject<ComposerParse | null>;
  /** Receives the typing edits' tracked closers while mounted, for key handling. */
  typingRef?: MutableRefObject<ComposerTyping | null>;
  /** Draft range to tint as a slash command or skill token. */
  accentRange?: ComposerAccentRange | null;
  /** Draft ranges of tagged `@` mention tokens, drawn as pills. */
  mentionRanges?: readonly ComposerAccentRange[];
  /**
   * Called in the same task as the switch to or from the compact preview,
   * whose height differs, so a transcript can re-pin before the next paint.
   */
  onCompactChange?: () => void;
};

/**
 * The draft input. Markdown in the draft is styled live by an aria-hidden
 * highlight layer painted behind the textarea: while the layer is shown, the
 * textarea's glyphs are transparent but it keeps the caret, selection, IME and
 * every input behavior. The layer mirrors the textarea's box and typography so
 * each glyph lands exactly under the one it replaces, and follows its height
 * and scroll. It steps aside during IME composition so the native composition
 * text and underline show. Markdown markers are hidden except those of the
 * tokens the focused textarea's caret or selection touches; blur hides them all.
 *
 * Hidden markers keep their width while editing, since the caret must line up.
 * Once the textarea has lost focus (and no press is still in progress), a
 * compact preview takes its place: markers take no space and code fences
 * collapse. The textarea stays mounted, focusable and in the accessibility
 * tree, just out of the flow and not painted; a click on the preview focuses
 * it with the caret on the character clicked, and keyboard focus keeps its
 * previous selection.
 */
export const ComposerTextarea = forwardRef<HTMLTextAreaElement, ComposerTextareaProps>(
  function ComposerTextarea(
    {
      className,
      onKeyDown,
      onCompositionStart,
      onCompositionEnd,
      onScroll,
      onFocus,
      onBlur,
      onSelect,
      onInput,
      onKeyUp,
      onMouseUp,
      accentRange,
      mentionRanges,
      parsedRef,
      typingRef,
      onCompactChange,
      value,
      ...props
    },
    ref,
  ) {
    const isComposingRef = useRef(false);
    // Set once the textarea has settled out of focus; the preview needs it.
    const [unfocused, setUnfocused] = useState(false);
    const [composing, setComposing] = useState(false);
    const [selection, setSelection] = useState<{ start: number; end: number } | null>(null);
    const textareaRef = useRef<HTMLTextAreaElement | null>(null);
    const layerRef = useRef<HTMLDivElement>(null);
    const setTextareaRef = useCallback(
      (node: HTMLTextAreaElement | null) => {
        textareaRef.current = node;
        if (typeof ref === "function") ref(node);
        else if (ref) ref.current = node;
      },
      [ref],
    );
    // The textarea shows every line break as LF; the layer lays out that text.
    const shown = useMemo(
      () => (typeof value === "string" ? normalizeLineBreaks(value) : null),
      [value],
    );
    const accent = useMemo(() => {
      if (!shown || !accentRange || accentRange.end <= accentRange.start) return null;
      return { start: shown.offset(accentRange.start), end: shown.offset(accentRange.end) };
    }, [shown, accentRange]);
    const mentions = useMemo(() => {
      if (!shown || !mentionRanges?.length) return NO_ACCENTS;
      return mentionRanges.map(({ start, end }) => ({
        start: shown.offset(start),
        end: shown.offset(end),
      }));
    }, [shown, mentionRanges]);
    const parsed = shown !== null && shown.text.length <= MAX_HIGHLIGHTED_DRAFT_LENGTH;
    const accented = accent !== null || mentions.length > 0;
    const needsPlain = !parsed && accented;
    const markdown = useMemo(() => {
      if (!shown) return null;
      // Tagged mention tokens are names, not Markdown (`@__init__.py`).
      if (parsed)
        return mentions.length > 0
          ? tokenizeComposerMarkdownWithLiterals(shown.text, mentions)
          : tokenizeComposerMarkdown(shown.text);
      return needsPlain ? plainComposerMarkdown(shown.text) : null;
    }, [shown, parsed, needsPlain, mentions]);
    const highlighted = !composing && markdown !== null && (markdown.styled || accented);
    const revealRanges = useStableRanges(
      useMemo(
        () =>
          parsed && markdown && selection
            ? markerRevealRanges(markdown, selection.start, selection.end)
            : NO_RANGES,
        [parsed, markdown, selection],
      ),
    );
    // Composition text is not the draft yet; its caret is read once it commits.
    const readSelection = useCallback(() => {
      const textarea = textareaRef.current;
      if (!textarea || isComposingRef.current) return;
      if (textarea.ownerDocument.activeElement !== textarea) {
        setSelection(null);
        return;
      }
      const { selectionStart: start, selectionEnd: end } = textarea;
      setSelection((previous) =>
        previous?.start === start && previous.end === end ? previous : { start, end },
      );
    }, []);
    useEffect(() => {
      if (!highlighted) return;
      // Arrow keys, drag selection and programmatic moves all fire this.
      document.addEventListener("selectionchange", readSelection);
      return () => document.removeEventListener("selectionchange", readSelection);
    }, [highlighted, readSelection]);
    useTypingEdits(textareaRef, isComposingRef, typingRef);
    useHighlightLayerSync(textareaRef, layerRef, highlighted, shown?.text);
    const scheduleUnfocused = useSettledBlur(textareaRef, setUnfocused);
    const compact = useMemo(
      () => (unfocused && highlighted && parsed && markdown ? compactLayout(markdown) : null),
      [unfocused, highlighted, parsed, markdown],
    );
    const compacted = compact?.collapsed === true;
    const onCompactChangeRef = useRef(onCompactChange);
    useLayoutEffect(() => {
      onCompactChangeRef.current = onCompactChange;
    });
    const wasCompactedRef = useRef(compacted);
    useLayoutEffect(() => {
      if (wasCompactedRef.current === compacted) return;
      wasCompactedRef.current = compacted;
      onCompactChangeRef.current?.();
    }, [compacted]);
    useOutOfFlow(textareaRef, compacted);
    // The layer's lookup of the draft line at the textarea's scroll position.
    const anchorRef = useRef<((top: number) => ScrollAnchor | null) | null>(null);
    const readAnchor = useCallback(() => {
      const textarea = textareaRef.current;
      return textarea ? (anchorRef.current?.(textarea.scrollTop) ?? null) : null;
    }, []);
    const placeCaret = useCallback((at: number) => {
      const textarea = textareaRef.current;
      if (!textarea || textarea.disabled) return;
      textarea.focus({ preventScroll: true });
      textarea.setSelectionRange(at, at);
    }, []);
    useLayoutEffect(() => {
      if (parsedRef)
        parsedRef.current = { text: shown?.text ?? "", markdown: parsed ? markdown : null };
    });
    return (
      <div
        className="composer-input-text relative text-ui"
        data-composer-field=""
        data-compact={compacted ? "" : undefined}
        // The textarea below the preview adds no height or scroll (nor its
        // line box's strut); a quote's bar still reaches into the left gutter.
        // Inline styles here and below: a class change on these restyles
        // every span of the draft.
        style={compacted ? { overflowY: "clip", lineHeight: 0 } : undefined}
      >
        {highlighted && markdown && (
          <ComposerHighlightLayer
            ref={layerRef}
            markdown={markdown}
            accentRange={accent}
            mentionRanges={mentions}
            revealRanges={revealRanges}
            disabled={props.disabled}
            hidden={compacted}
            anchorRef={anchorRef}
          />
        )}
        {compact && compacted && (
          <ComposerCompactView
            layout={compact}
            accentRange={accent}
            mentionRanges={mentions}
            disabled={props.disabled}
            textareaRef={textareaRef}
            readAnchor={readAnchor}
            onPlaceCaret={placeCaret}
          />
        )}
        <textarea
          ref={setTextareaRef}
          value={value}
          className={cn(
            "composer-input-text relative max-h-[min(180px,var(--composer-editor-max-height,180px))] w-full resize-none overflow-y-auto border-none bg-transparent p-0 text-ui text-foreground outline-none [scrollbar-width:none] placeholder:text-muted-foreground disabled:opacity-60 md:min-h-[42px] md:select-text [&::-webkit-scrollbar]:hidden",
            // The layer paints the glyphs; selected text must not repaint over it.
            highlighted &&
              "text-transparent caret-foreground [-webkit-text-fill-color:transparent] selection:text-transparent selection:[-webkit-text-fill-color:transparent]",
            className,
          )}
          {...props}
          {...COMPOSER_INPUT_MARKER}
          data-composer-engine="textarea"
          // Under the preview, unpainted but focusable. A negative margin (see
          // useOutOfFlow) keeps its box and scroll; repositioning it would re-lay
          // out all its text.
          style={
            compacted
              ? { ...props.style, opacity: 0, pointerEvents: "none", verticalAlign: "top" }
              : props.style
          }
          onScroll={(event) => {
            if (layerRef.current) layerRef.current.scrollTop = event.currentTarget.scrollTop;
            onScroll?.(event);
          }}
          onFocus={(event) => {
            setUnfocused(false);
            readSelection();
            onFocus?.(event);
          }}
          onBlur={(event) => {
            setSelection(null);
            scheduleUnfocused();
            onBlur?.(event);
          }}
          onSelect={(event) => {
            readSelection();
            onSelect?.(event);
          }}
          onInput={(event) => {
            readSelection();
            onInput?.(event);
          }}
          onKeyUp={(event) => {
            readSelection();
            onKeyUp?.(event);
          }}
          onMouseUp={(event) => {
            readSelection();
            onMouseUp?.(event);
          }}
          onCompositionStart={(event) => {
            isComposingRef.current = true;
            setComposing(true);
            onCompositionStart?.(event);
          }}
          onCompositionEnd={(event) => {
            isComposingRef.current = false;
            setComposing(false);
            readSelection();
            onCompositionEnd?.(event);
          }}
          onKeyDown={(event) => {
            if (!isImeCompositionKeyEvent(event, isComposingRef.current)) onKeyDown?.(event);
          }}
        />
      </div>
    );
  },
);

const NO_RANGES: readonly RevealRange[] = [];
const NO_ACCENTS: readonly ComposerAccentRange[] = [];

/**
 * While `active`, the textarea takes no height in the flow: a negative bottom
 * margin as tall as it is, kept current as it auto-grows (dictation can add
 * text while the preview shows).
 */
function useOutOfFlow(textareaRef: RefObject<HTMLTextAreaElement | null>, active: boolean) {
  useLayoutEffect(() => {
    const textarea = textareaRef.current;
    if (!active || !textarea) return;
    const sync = () => {
      textarea.style.marginBottom = `-${textarea.getBoundingClientRect().height}px`;
    };
    sync();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(sync);
    observer?.observe(textarea);
    return () => {
      observer?.disconnect();
      textarea.style.marginBottom = "";
    };
  }, [textareaRef, active]);
}

/**
 * Report the textarea as unfocused once focus has settled elsewhere: after a
 * press that blurred it ends (so a click on a control lands before the
 * composer changes height), and not when focus comes straight back or the
 * window alone lost it. A textarea that starts unfocused is checked shortly
 * after mount, once the page has had its chance to focus it; a press or a
 * focus first cancels that check, which blur takes over from. Returns the
 * function to call on blur.
 */
function useSettledBlur(
  textareaRef: RefObject<HTMLTextAreaElement | null>,
  setUnfocused: (unfocused: boolean) => void,
): () => void {
  const pressedRef = useRef(false);
  const pendingRef = useRef<() => void>(() => {});
  const check = useCallback(() => {
    const textarea = textareaRef.current;
    if (textarea && textarea.ownerDocument.activeElement !== textarea) setUnfocused(true);
  }, [textareaRef, setUnfocused]);
  useEffect(() => {
    const textarea = textareaRef.current;
    const mount = window.setTimeout(check, 50);
    const cancelMount = () => window.clearTimeout(mount);
    const press = () => {
      pressedRef.current = true;
      cancelMount();
    };
    const release = () => {
      pressedRef.current = false;
    };
    document.addEventListener("pointerdown", press, true);
    document.addEventListener("pointerup", release, true);
    document.addEventListener("pointercancel", release, true);
    textarea?.addEventListener("focus", cancelMount);
    return () => {
      document.removeEventListener("pointerdown", press, true);
      document.removeEventListener("pointerup", release, true);
      document.removeEventListener("pointercancel", release, true);
      textarea?.removeEventListener("focus", cancelMount);
      cancelMount();
      pendingRef.current();
    };
  }, [check, textareaRef]);
  return useCallback(() => {
    pendingRef.current();
    let timer = 0;
    const later = () => {
      timer = window.setTimeout(check, 0);
    };
    pendingRef.current = () => {
      document.removeEventListener("pointerup", later, true);
      document.removeEventListener("pointercancel", later, true);
      window.clearTimeout(timer);
    };
    if (!pressedRef.current) {
      later();
      return;
    }
    // After the press ends and its click has run.
    document.addEventListener("pointerup", later, { capture: true, once: true });
    document.addEventListener("pointercancel", later, { capture: true, once: true });
  }, [check]);
}

/** Keep the previous array while the ranges are unchanged, so the layer skips re-rendering. */
function useStableRanges(ranges: readonly RevealRange[]): readonly RevealRange[] {
  const previousRef = useRef(ranges);
  const previous = previousRef.current;
  const same =
    previous.length === ranges.length &&
    previous.every((range, i) => range.start === ranges[i].start && range.end === ranges[i].end);
  if (!same) previousRef.current = ranges;
  return same ? previous : ranges;
}

/**
 * Edits made as the user types Markdown: an opening `` ` ``, `*` or `_` gets
 * its closer (see `composerAutoPair`), a closing marker tidies a stray space
 * inside its pair or completes an open `**`, and a third backtick on an empty
 * line makes a code block. Only a typed character triggers one (an
 * `insertText` input, not composing): never a paste, IME composition,
 * dictation, history recall or draft restore, which don't arrive as typed
 * input. Each is its own undoable change, applied after the keystroke lands,
 * so one undo restores exactly what was typed. Backspace in an empty inserted
 * pair and a marker typed over a selection replace the keystroke instead.
 */
function useTypingEdits(
  textareaRef: RefObject<HTMLTextAreaElement | null>,
  isComposingRef: RefObject<boolean>,
  typingRef?: MutableRefObject<ComposerTyping | null>,
) {
  useEffect(() => {
    const textarea = textareaRef.current;
    if (!textarea) return;
    let applying = false;
    // The closers inserted here, valid while the draft is `trackedValue`.
    let state: PairState = NO_PAIRS;
    let trackedValue = textarea.value;
    // The draft and selection before the next keystroke: refreshed after every
    // change, and at `beforeinput` when that fires (not for execCommand).
    let before = { value: textarea.value, start: 0, end: 0 };
    const snapshot = () => {
      const { value, selectionStart, selectionEnd } = textarea;
      // A change that didn't come as input (restore, dictation) ends tracking.
      if (value !== trackedValue) state = NO_PAIRS;
      trackedValue = value;
      before = { value, start: selectionStart, end: selectionEnd };
    };
    const apply = (edit: ComposerEdit) => {
      applying = true;
      try {
        applyComposerEdit(textarea, edit);
      } finally {
        applying = false;
      }
      trackedValue = textarea.value;
      snapshot();
    };
    const onBeforeInput = (event: Event) => {
      const input = event as InputEvent;
      if (applying || input.isComposing || isComposingRef.current) return;
      snapshot();
      const { value, selectionStart, selectionEnd } = textarea;
      const replaced = editBeforeKeystroke(
        value,
        selectionStart,
        selectionEnd,
        input.inputType,
        input.data,
        state,
      );
      if (!replaced) return;
      input.preventDefault();
      if (replaced.edit) apply(replaced.edit);
      if (replaced.selection) textarea.setSelectionRange(...replaced.selection);
      state = replaced.state;
      snapshot();
    };
    const onInput = (event: Event) => {
      const input = event as InputEvent;
      if (applying) return;
      const { value, selectionStart } = textarea;
      state = followKeystroke(state, input.inputType, before, value, selectionStart);
      trackedValue = value;
      snapshot();
      const typed = input.data;
      if (input.inputType !== "insertText" || input.isComposing || isComposingRef.current) return;
      if (typed?.length !== 1 || (!isPairChar(typed) && typed !== " ")) {
        state = { ...state, swallow: null };
        return;
      }
      queueMicrotask(() => {
        const { value: text, selectionStart: caret, selectionEnd } = textarea;
        if (caret !== selectionEnd || text[caret - 1] !== typed) return;
        const result = editAfterKeystroke(text, caret, typed, state);
        state = result.state;
        if (result.edit) apply(result.edit);
        if (result.then) apply(result.then);
      });
    };
    // A caret moved out of a pair's text leaves its closer as plain text.
    const onSelection = () => {
      if (document.activeElement !== textarea || applying) return;
      const { selectionStart, selectionEnd } = textarea;
      state = {
        pairs: selectionStart === selectionEnd ? pairsAround(state.pairs, selectionStart) : [],
        swallow: state.swallow?.at === selectionStart ? state.swallow : null,
      };
      snapshot();
    };
    const typing: ComposerTyping = {
      emptyPairCloser: (caret) =>
        textarea.value === trackedValue
          ? (emptyPairAt(textarea.value, caret, state.pairs)?.size ?? 0)
          : 0,
    };
    if (typingRef) typingRef.current = typing;
    textarea.addEventListener("beforeinput", onBeforeInput);
    textarea.addEventListener("input", onInput);
    document.addEventListener("selectionchange", onSelection);
    return () => {
      if (typingRef?.current === typing) typingRef.current = null;
      textarea.removeEventListener("beforeinput", onBeforeInput);
      textarea.removeEventListener("input", onInput);
      document.removeEventListener("selectionchange", onSelection);
    };
  }, [textareaRef, isComposingRef, typingRef]);
}

/**
 * Keep the highlight layer on the textarea's box: its height follows the
 * textarea's (auto-grow, the max-height cap) and its scroll offset is copied on
 * mount, resize, scroll and the frame after each edit. That frame's layout is
 * already clean, so the copy never forces an extra layout per keystroke.
 */
function useHighlightLayerSync(
  textareaRef: RefObject<HTMLTextAreaElement | null>,
  layerRef: RefObject<HTMLDivElement | null>,
  highlighted: boolean,
  text: string | undefined,
) {
  useEffect(() => {
    if (!highlighted) return;
    const frame = requestAnimationFrame(() => {
      const textarea = textareaRef.current;
      const layer = layerRef.current;
      if (textarea && layer && layer.scrollTop !== textarea.scrollTop)
        layer.scrollTop = textarea.scrollTop;
    });
    return () => cancelAnimationFrame(frame);
  }, [textareaRef, layerRef, highlighted, text]);
  useLayoutEffect(() => {
    const textarea = textareaRef.current;
    const layer = layerRef.current;
    if (!highlighted || !textarea || !layer) return;
    const sync = () => {
      // The used height, fractions included (offsetHeight rounds). Not laid
      // out yet (hidden, or jsdom): keep the CSS full-height fallback.
      const height = parseFloat(getComputedStyle(textarea).height);
      if (height > 0) layer.style.height = `${height}px`;
      layer.scrollTop = textarea.scrollTop;
    };
    sync();
    if (typeof ResizeObserver === "undefined") return;
    const resizeObserver = new ResizeObserver(sync);
    resizeObserver.observe(textarea);
    return () => resizeObserver.disconnect();
  }, [textareaRef, layerRef, highlighted]);
}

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
