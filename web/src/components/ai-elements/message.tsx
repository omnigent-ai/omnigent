"use client";

import { Button, buttonVariants } from "@/components/ui/button";
import { ButtonGroup, ButtonGroupText } from "@/components/ui/button-group";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { copyText } from "@/lib/clipboard";
import { toggleCodeBlockWordWrap, useCodeBlockWordWrap } from "@/lib/codeWrapPreferences";
import { getEmbedRoot } from "@/lib/host";
import { useResolvedThemeMode } from "@/components/theme/useResolvedThemeMode";
import { cn } from "@/lib/utils";
import { ShellCommandContext } from "@/shell/ShellCommandContext";
import type { Comment } from "@/hooks/useComments";
import { useMarkFullscreenOverlayOpen } from "@/hooks/useMarkFullscreenOverlayOpen";
import { LOCAL_REVIEW_COMMENT_LANGUAGE, parseLocalReviewComment } from "@/lib/localReviewComments";
import type { UIMessage } from "ai";
import {
  CheckIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  CopyIcon,
  DownloadIcon,
  MaximizeIcon,
  PlayIcon,
  WrapTextIcon,
} from "lucide-react";
import type { ComponentProps, HTMLAttributes, ReactElement, ReactNode } from "react";
import {
  cloneElement,
  createContext,
  isValidElement,
  memo,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import {
  Block,
  CodeBlock,
  CodeBlockDownloadButton,
  Streamdown,
  StreamdownContext,
  TableCopyDropdown,
  TableDownloadDropdown,
  useIsCodeFenceIncomplete,
  type BlockProps,
  type ControlsConfig,
  type StreamdownProps,
  defaultRemarkPlugins,
} from "streamdown";

import { VegaLiteChart } from "@/components/charts/VegaLiteChart";
import { isVegaLiteLanguage } from "@/components/charts/vegaLiteSpec";
import {
  rehypeMarkUnclosedFences,
  remarkFindUnclosedFences,
  UNCLOSED_FENCE_PROP,
} from "@/components/charts/unclosedFences";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { MarkdownErrorBoundary } from "./MarkdownErrorBoundary";
import { mermaidOptionsForTheme } from "./MermaidError";
import { isMermaidPre, MermaidBlock, MERMAID_NO_FULLSCREEN } from "./MermaidBlock";

import {
  CHAT_LINK_SAFETY,
  FILE_LINK_STREAMDOWN_REHYPE_PLUGINS,
  GITHUB_ATTACHMENT_STREAMDOWN_REHYPE_PLUGINS,
  SECURE_STREAMDOWN_REHYPE_PLUGINS,
  useStreamdownPlugins,
  WORKSPACE_IMAGE_STREAMDOWN_REHYPE_PLUGINS,
} from "./streamdown-security";

export type MessageProps = HTMLAttributes<HTMLDivElement> & {
  from: UIMessage["role"];
};

export const Message = ({ className, from, ...props }: MessageProps) => (
  <div
    className={cn(
      // min-w-0 lets this flex item shrink below its content's intrinsic width instead of widening the column.
      "group flex w-full min-w-0 max-w-[95%] flex-col gap-2",
      from === "user" ? "is-user ml-auto justify-end" : "is-assistant",
      className,
    )}
    {...props}
  />
);

export type MessageContentProps = HTMLAttributes<HTMLDivElement>;

export const MessageContent = ({ children, className, ...props }: MessageContentProps) => (
  <div
    className={cn(
      // User and assistant prose share the settings-driven interface text
      // token, so their size and line-height stay in lockstep.
      "is-user:dark flex w-fit min-w-0 max-w-full flex-col gap-2 text-ui",
      "group-[.is-user]:ml-auto group-[.is-user]:overflow-hidden group-[.is-user]:rounded-2xl group-[.is-user]:bg-muted group-[.is-user]:px-3 group-[.is-user]:py-2 group-[.is-user]:text-foreground group-[.is-user]:ring-1 group-[.is-user]:ring-border/60",
      // Tighter than the user bubble's gap-2 so muted single-line tool
      // ("See N steps") / reasoning rows don't look orphaned between prose.
      "group-[.is-assistant]:gap-1.5 group-[.is-assistant]:text-foreground",
      className,
    )}
    {...props}
  >
    {children}
  </div>
);

export type MessageActionsProps = ComponentProps<"div">;

export const MessageActions = ({ className, children, ...props }: MessageActionsProps) => (
  <div className={cn("flex items-center gap-3 mobile-app:gap-0", className)} {...props}>
    {children}
  </div>
);

export type MessageActionProps = ComponentProps<typeof Button> & {
  tooltip?: string;
  label?: string;
};

export const MessageAction = ({
  tooltip,
  children,
  label,
  className,
  variant = "ghost",
  size = "icon-sm",
  ...props
}: MessageActionProps) => {
  const button = (
    <Button
      size={size}
      type="button"
      variant={variant}
      className={cn(
        // Full-height touch targets, narrowed so a row of actions sits closer together.
        "mobile-touch-target mobile-app:min-w-8! mobile-app:[&_svg]:size-4!",
        "text-muted-foreground hover:text-foreground",
        className,
      )}
      {...props}
    >
      {children}
      <span className="sr-only">{label || tooltip}</span>
    </Button>
  );

  if (tooltip) {
    return (
      <TooltipProvider>
        <Tooltip>
          <TooltipTrigger asChild>{button}</TooltipTrigger>
          <TooltipContent>
            <p>{tooltip}</p>
          </TooltipContent>
        </Tooltip>
      </TooltipProvider>
    );
  }

  return button;
};

interface MessageBranchContextType {
  currentBranch: number;
  totalBranches: number;
  goToPrevious: () => void;
  goToNext: () => void;
  branches: ReactElement[];
  setBranches: (branches: ReactElement[]) => void;
}

const MessageBranchContext = createContext<MessageBranchContextType | null>(null);

const useMessageBranch = () => {
  const context = useContext(MessageBranchContext);

  if (!context) {
    throw new Error("MessageBranch components must be used within MessageBranch");
  }

  return context;
};

export type MessageBranchProps = HTMLAttributes<HTMLDivElement> & {
  defaultBranch?: number;
  onBranchChange?: (branchIndex: number) => void;
};

export const MessageBranch = ({
  defaultBranch = 0,
  onBranchChange,
  className,
  ...props
}: MessageBranchProps) => {
  const [currentBranch, setCurrentBranch] = useState(defaultBranch);
  const [branches, setBranches] = useState<ReactElement[]>([]);

  const handleBranchChange = useCallback(
    (newBranch: number) => {
      setCurrentBranch(newBranch);
      onBranchChange?.(newBranch);
    },
    [onBranchChange],
  );

  const goToPrevious = useCallback(() => {
    const newBranch = currentBranch > 0 ? currentBranch - 1 : branches.length - 1;
    handleBranchChange(newBranch);
  }, [currentBranch, branches.length, handleBranchChange]);

  const goToNext = useCallback(() => {
    const newBranch = currentBranch < branches.length - 1 ? currentBranch + 1 : 0;
    handleBranchChange(newBranch);
  }, [currentBranch, branches.length, handleBranchChange]);

  const contextValue = useMemo<MessageBranchContextType>(
    () => ({
      branches,
      currentBranch,
      goToNext,
      goToPrevious,
      setBranches,
      totalBranches: branches.length,
    }),
    [branches, currentBranch, goToNext, goToPrevious],
  );

  return (
    <MessageBranchContext.Provider value={contextValue}>
      <div className={cn("grid w-full gap-2 [&>div]:pb-0", className)} {...props} />
    </MessageBranchContext.Provider>
  );
};

export type MessageBranchContentProps = HTMLAttributes<HTMLDivElement>;

export const MessageBranchContent = ({ children, ...props }: MessageBranchContentProps) => {
  const { currentBranch, setBranches, branches } = useMessageBranch();
  const childrenArray = useMemo(
    () => (Array.isArray(children) ? children : [children]),
    [children],
  );

  // Use useEffect to update branches when they change
  useEffect(() => {
    if (branches.length !== childrenArray.length) {
      setBranches(childrenArray);
    }
  }, [childrenArray, branches, setBranches]);

  return childrenArray.map((branch, index) => (
    <div
      className={cn(
        "grid gap-2 overflow-hidden [&>div]:pb-0",
        index === currentBranch ? "block" : "hidden",
      )}
      key={branch.key}
      {...props}
    >
      {branch}
    </div>
  ));
};

export type MessageBranchSelectorProps = ComponentProps<typeof ButtonGroup>;

export const MessageBranchSelector = ({ className, ...props }: MessageBranchSelectorProps) => {
  const { totalBranches } = useMessageBranch();

  // Don't render if there's only one branch
  if (totalBranches <= 1) {
    return null;
  }

  return (
    <ButtonGroup
      className={cn(
        "[&>*:not(:first-child)]:rounded-l-md [&>*:not(:last-child)]:rounded-r-md",
        className,
      )}
      orientation="horizontal"
      {...props}
    />
  );
};

export type MessageBranchPreviousProps = ComponentProps<typeof Button>;

export const MessageBranchPrevious = ({ children, ...props }: MessageBranchPreviousProps) => {
  const { goToPrevious, totalBranches } = useMessageBranch();

  return (
    <Button
      aria-label="Previous branch"
      disabled={totalBranches <= 1}
      onClick={goToPrevious}
      size="icon-sm"
      type="button"
      variant="ghost"
      {...props}
    >
      {children ?? <ChevronLeftIcon size={14} />}
    </Button>
  );
};

export type MessageBranchNextProps = ComponentProps<typeof Button>;

export const MessageBranchNext = ({ children, ...props }: MessageBranchNextProps) => {
  const { goToNext, totalBranches } = useMessageBranch();

  return (
    <Button
      aria-label="Next branch"
      disabled={totalBranches <= 1}
      onClick={goToNext}
      size="icon-sm"
      type="button"
      variant="ghost"
      {...props}
    >
      {children ?? <ChevronRightIcon size={14} />}
    </Button>
  );
};

export type MessageBranchPageProps = HTMLAttributes<HTMLSpanElement>;

export const MessageBranchPage = ({ className, ...props }: MessageBranchPageProps) => {
  const { currentBranch, totalBranches } = useMessageBranch();

  return (
    <ButtonGroupText
      className={cn("border-none bg-transparent text-muted-foreground shadow-none", className)}
      {...props}
    >
      {currentBranch + 1} of {totalBranches}
    </ButtonGroupText>
  );
};

export type MessageResponseProps = Omit<StreamdownProps, "rehypePlugins" | "mermaid"> & {
  /**
   * Hand file-path links to the `a` component override instead of letting the
   * harden pass turn them into app-origin navigations or " [blocked]" text.
   * Opt-in: only callers that supply that override may set it.
   */
  markFileLinks?: boolean;
  /** Show GitHub attachment images and videos, e.g. in a PR description; others stay blocked. */
  allowGitHubAttachmentImages?: boolean;
  /** Preserve workspace images for a session-aware, authenticated component override. */
  allowWorkspaceImages?: boolean;
  /** Allow shell drafts in assistant chat when a shell action is available. */
  allowShellCommands?: boolean;
  /** Draw `vega-lite` fences as charts when the `vega_lite_charts` feature is on. */
  allowCharts?: boolean;
  /** The text is still growing, so its last code fence may be open. */
  isStreaming?: boolean;
  /** Render sent review snapshots as cards; nested comment bodies remain ordinary Markdown. */
  renderLocalReviewComment?: (comment: Comment) => ReactNode;
  /**
   * Rehype plugins that run once sanitizing and hardening are done, for markup the caller's own
   * components draw, such as GitHub's alerts in a pull request comment. Their output isn't
   * sanitized or hardened again, so a plugin must vet any URL or attribute it takes from the
   * Markdown. Pass a stable array.
   */
  rehypePluginsAfterSanitizing?: NonNullable<StreamdownProps["rehypePlugins"]>;
};

const LocalReviewCommentRendererContext =
  createContext<MessageResponseProps["renderLocalReviewComment"]>(undefined);

// Up to three spaces of indent; a tab counts as four columns, so it never does.
const FENCE_LINE = /^ {0,3}(`{3,}|~{3,})(.*)/;

/**
 * Whether the text ends inside a code fence. A closing fence repeats the opening
 * character at least as many times, with only whitespace after it.
 */
export function hasOpenCodeFence(text: string): boolean {
  let open: string | null = null;
  for (const line of text.split("\n")) {
    const [, fence, rest = ""] = FENCE_LINE.exec(line) ?? [];
    if (fence === undefined) continue;
    if (open === null) open = fence;
    else if (fence[0] === open[0] && fence.length >= open.length && rest.trim() === "") open = null;
  }
  return open !== null;
}

const StreamingTextContext = createContext(false);

/** Whether the Markdown being rendered is still streaming in. */
export function useIsStreamingText(): boolean {
  return useContext(StreamingTextContext);
}
const ChartFenceContext = createContext(false);

/**
 * Draws a closed fenced block as a card, or returns `null` to keep it code. *fallback* is
 * the block as code, for a card that turns out to have nothing to show.
 */
export type FenceCardRenderer = (
  language: string,
  code: string,
  fallback: ReactNode,
) => ReactNode | null;

/** The fenced blocks a surface draws as cards, such as a Factory role's in its replies. */
export const FenceCardContext = createContext<FenceCardRenderer | null>(null);

// Streamdown marks a block's open fence only while `isAnimating`, which also
// disables its copy and download buttons, so mark it here for streaming text.
function StreamingTextBlock(props: BlockProps) {
  const isStreaming = useContext(StreamingTextContext);
  const isIncomplete = props.isIncomplete || (isStreaming && hasOpenCodeFence(props.content));
  return <Block {...props} isIncomplete={isIncomplete} />;
}

function getChatCodeControls(controls: StreamdownProps["controls"]): StreamdownProps["controls"] {
  if (typeof controls === "object" && controls !== null) {
    const codeControls = controls.code;
    const mermaidControls = controls.mermaid;
    return {
      ...controls,
      code: {
        ...(typeof codeControls === "object" && codeControls !== null ? codeControls : {}),
        copy: false,
        download: true,
      },
      mermaid: {
        ...(typeof mermaidControls === "object" && mermaidControls !== null ? mermaidControls : {}),
        ...MERMAID_NO_FULLSCREEN,
      },
    };
  }

  return { code: { copy: false, download: true }, mermaid: MERMAID_NO_FULLSCREEN };
}

function extractCodeText(children: ReactNode): string {
  if (typeof children === "string" || typeof children === "number") {
    return String(children);
  }

  if (Array.isArray(children)) {
    return children.map(extractCodeText).join("");
  }

  if (isValidElement(children)) {
    const props = children.props as { children?: ReactNode; code?: unknown };
    if (typeof props.code === "string") {
      return props.code;
    }
    return extractCodeText(props.children);
  }

  return "";
}

// Streamdown owns the export buttons and their menus. Its className prop styles the trigger.
const markdownAction = {
  variant: "ghost",
  size: "icon-xs",
  className: "text-muted-foreground",
} as const;
const exportButtonClass = buttonVariants(markdownAction);
const markdownIcons = { CheckIcon, CopyIcon, DownloadIcon };

function tableControlEnabled(
  controls: ControlsConfig,
  control: "copy" | "download" | "fullscreen",
): boolean {
  if (typeof controls === "boolean") return controls;
  if (controls.table === false) return false;
  if (controls.table === true || controls.table === undefined) return true;
  return controls.table[control] !== false;
}

type ChatTableProps = ComponentProps<"table"> & { node?: unknown };

function stackedTableLabels(table: HTMLTableElement) {
  const head = table.tHead;
  const body = table.tBodies[0];
  if (!head || head.rows.length !== 1 || !body || table.children.length !== 2) return null;
  const headers = head.rows[0].cells;
  if (headers.length < 4) return null;
  // Stacked labels are plain text and cannot stand in for an interactive header.
  if (
    head.querySelector("a, button, input, select, textarea, summary, [tabindex], [contenteditable]")
  )
    return null;

  const labels = [];
  for (const cell of headers) {
    if (cell.tagName !== "TH" || cell.colSpan !== 1 || cell.rowSpan !== 1) return null;
    const label = cell.textContent.trim();
    if (!label) return null;
    labels.push(label);
  }
  if (new Set(labels).size !== labels.length) return null;

  let hasProse = false;
  for (const row of body.rows) {
    if (row.cells.length !== labels.length) return null;
    for (const cell of row.cells) {
      if (cell.tagName !== "TD" || cell.colSpan !== 1 || cell.rowSpan !== 1) return null;
      if (!hasProse) {
        const text = cell.textContent.trim();
        hasProse = text.length >= 40 && /\p{L}\s+\p{L}/u.test(text);
      }
    }
  }
  return hasProse ? labels : null;
}

function ChatTable({ children, className, node: _node, ...props }: ChatTableProps) {
  const { controls, isAnimating } = useContext(StreamdownContext);
  const [fullscreen, setFullscreen] = useState(false);
  const inlineTable = useRef<HTMLTableElement>(null);
  const [narrow, setNarrow] = useState(false);

  useLayoutEffect(() => {
    const viewport = window.matchMedia("(width < 520px)");
    const update = () => setNarrow(viewport.matches);
    update();
    viewport.addEventListener("change", update);
    return () => viewport.removeEventListener("change", update);
  }, []);

  // Keep labels out of the text Streamdown copies and exports. Streaming can
  // reuse cells, so update their labels only when the header or eligibility changes.
  useLayoutEffect(() => {
    const table = inlineTable.current;
    if (!table) return;
    const labels = narrow ? stackedTableLabels(table) : null;
    if (!labels && !table.hasAttribute("data-chat-stackable")) return;
    table.toggleAttribute("data-chat-stackable", !!labels);
    for (const row of table.rows) {
      for (const cell of row.cells) {
        if (cell.tagName !== "TD") continue;
        if (!labels) delete cell.dataset.label;
        else if (cell.dataset.label !== labels[cell.cellIndex]) {
          cell.dataset.label = labels[cell.cellIndex];
        }
      }
    }
  }, [children, narrow]);

  const showCopy = tableControlEnabled(controls, "copy");
  const showDownload = tableControlEnabled(controls, "download");
  const showFullscreen = tableControlEnabled(controls, "fullscreen");
  const showControls = showCopy || showDownload || showFullscreen;
  const closeFullscreen = useCallback(() => setFullscreen(false), []);
  useMarkFullscreenOverlayOpen(fullscreen);

  useEffect(() => {
    if (!fullscreen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") closeFullscreen();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [closeFullscreen, fullscreen]);

  const exportButtons = (
    <>
      {showCopy && <TableCopyDropdown className={exportButtonClass} />}
      {showDownload && <TableDownloadDropdown className={exportButtonClass} />}
    </>
  );

  const fullscreenOverlay = fullscreen
    ? createPortal(
        <div
          aria-label="View fullscreen"
          aria-modal="true"
          className="fixed inset-0 z-50 flex flex-col bg-background"
          data-fullscreen-overlay=""
          data-streamdown="table-fullscreen"
          onClick={closeFullscreen}
          role="dialog"
        >
          <div
            className="flex h-full flex-col"
            data-streamdown="table-wrapper"
            onClick={(event) => event.stopPropagation()}
            role="presentation"
          >
            <div className="flex items-center justify-end gap-1 p-4">
              {exportButtons}
              <Button
                {...markdownAction}
                aria-label="Exit fullscreen"
                onClick={closeFullscreen}
                title="Exit fullscreen"
                type="button"
              >
                <MaximizeIcon aria-hidden="true" />
              </Button>
            </div>
            <div className="flex-1 overflow-auto p-4 pt-0 [&_thead]:sticky [&_thead]:top-0 [&_thead]:z-10">
              <table
                className="w-full border-collapse border border-border"
                data-streamdown="table"
              >
                {children}
              </table>
            </div>
          </div>
        </div>,
        getEmbedRoot() ?? document.body,
      )
    : null;

  return (
    <div className="my-4 flex flex-col" data-streamdown="table-wrapper">
      <div className="overflow-auto rounded-xl border border-border bg-background">
        <table
          className={cn("w-full divide-y divide-border", className)}
          data-streamdown="table"
          ref={inlineTable}
          {...props}
        >
          {children}
        </table>
      </div>
      {showControls && (
        <div className="chat-table-actions flex min-h-10 items-center justify-end gap-1 px-2 py-1">
          {exportButtons}
          {showFullscreen && (
            <Button
              {...markdownAction}
              aria-label="View fullscreen"
              disabled={isAnimating}
              onClick={() => setFullscreen(true)}
              title="View fullscreen"
              type="button"
            >
              <MaximizeIcon aria-hidden="true" />
            </Button>
          )}
        </div>
      )}
      {fullscreenOverlay}
    </div>
  );
}

function ChatCodeBlockCopyButton({ getCode }: { getCode: () => string }) {
  const [isCopied, setIsCopied] = useState(false);
  const timeoutRef = useRef<number>(0);

  const handleClick = useCallback(() => {
    if (isCopied) return;

    try {
      const copyResult = copyText(getCode());
      void copyResult.then(
        () => {
          setIsCopied(true);
          timeoutRef.current = window.setTimeout(() => setIsCopied(false), 2000);
        },
        (error) => {
          console.warn("Failed to copy code block", error);
        },
      );
    } catch (error) {
      console.warn("Failed to copy code block", error);
    }
  }, [getCode, isCopied]);

  useEffect(
    () => () => {
      window.clearTimeout(timeoutRef.current);
    },
    [],
  );

  const Icon = isCopied ? CheckIcon : CopyIcon;

  return (
    <Button
      aria-label="Copy Code"
      {...markdownAction}
      onClick={handleClick}
      title="Copy Code"
      type="button"
    >
      <Icon aria-hidden="true" />
    </Button>
  );
}

function ChatCodeBlockWrapToggle({ wrap, onToggle }: { wrap: boolean; onToggle: () => void }) {
  return (
    <Button
      aria-label="Toggle word wrap"
      // aria-pressed carries the on/off state; the icon stays muted like the
      // sibling buttons rather than brightening to foreground when active.
      aria-pressed={wrap}
      {...markdownAction}
      onClick={onToggle}
      title={wrap ? "Disable word wrap" : "Enable word wrap"}
      type="button"
    >
      <WrapTextIcon aria-hidden="true" />
    </Button>
  );
}

function isTextDiagram(code: string) {
  const lines = code.trim().split("\n");
  const first = lines[0];
  // Require both borders and a walled row. A Markdown separator or a run
  // of arrows alone isn't a box.
  if (/^\+-{2,}\+/.test(first) || /^[┌╭]─{2,}[┐╮]/.test(first)) {
    const ascii = first.startsWith("+");
    const side = ascii ? /^\|.*\|/ : /^│.*│/;
    const bottom = ascii ? /^\+-{2,}\+/ : /^[└╰]─{2,}[┘╯]/;
    return (
      side.test(lines[1]?.trimStart() ?? "") &&
      lines.slice(2).some((line) => bottom.test(line.trimStart()))
    );
  }

  // A tree may begin with a root name, followed by indented branches.
  const branch = /^[\s│|]*(?:[|+`]-{2,}|[├└]─{2,})\s+\S/;
  const start = branch.test(first) ? 0 : 1;
  return lines.length >= start + 2 && lines.slice(start).every((line) => branch.test(line));
}

export function ChatCodeBlockPre({
  children,
  [UNCLOSED_FENCE_PROP]: unclosedFence,
}: ComponentProps<"pre"> & { [UNCLOSED_FENCE_PROP]?: unknown }) {
  const code = extractCodeText(children);
  const renderLocalReviewComment = useContext(LocalReviewCommentRendererContext);
  const getCode = useCallback(() => code, [code]);
  const shellCommands = useContext(ShellCommandContext);
  const codeProps = isValidElement<{ language?: string; className?: string }>(children)
    ? children.props
    : undefined;
  const language = (
    codeProps?.language ??
    /\blanguage-(\S+)/.exec(codeProps?.className ?? "")?.[1] ??
    ""
  ).toLowerCase();
  const showShellAction = shellCommands && /^(bash|sh|zsh|fish|shell)$/.test(language);
  const chartFences = useContext(ChartFenceContext);
  const isChart = chartFences && isVegaLiteLanguage(language);
  const renderFenceCard = useContext(FenceCardContext);
  const preferredWrap = useCodeBlockWordWrap();
  // Diagram detection is a guess. Overriding it should not change how other blocks wrap.
  const [wrapDiagram, setWrapDiagram] = useState(false);
  const isMermaid = isMermaidPre(children);
  const fenceOpen = useIsCodeFenceIncomplete();
  const textDiagram =
    !fenceOpen &&
    !unclosedFence &&
    ["", "text", "txt", "plaintext", "ascii"].includes(language) &&
    isTextDiagram(code);
  const wrap = textDiagram ? wrapDiagram : preferredWrap;
  // A diagram drawn from a fence that is still streaming redraws on every update,
  // so in streaming text its source shows while the fence is open and stays until
  // the diagram draws. The fence's language can arrive after the fence opens.
  const isStreaming = useContext(StreamingTextContext);
  const [streamed, setStreamed] = useState(false);
  const [showsSource, setShowsSource] = useState(false);
  if (isMermaid && isStreaming && !streamed) {
    setStreamed(true);
    setShowsSource(true);
  }
  const hideSource = useCallback(() => setShowsSource(false), []);
  const streamdown = useContext(StreamdownContext);
  const { lineNumbers } = streamdown;
  // The chat toolbar supplies download. Keep the renderer and fence metadata intact.
  const bodyContext = useMemo(
    () => ({
      ...streamdown,
      controls: {
        ...(typeof streamdown.controls === "object" ? streamdown.controls : {}),
        code: false,
      },
    }),
    [streamdown],
  );
  const block = isValidElement(children)
    ? cloneElement(children, { "data-block": "true" } as Record<string, unknown>)
    : children;

  const codeBlock = (body: ReactNode) => (
    <div
      className={cn(
        "chat-code-block relative",
        textDiagram && "chat-code-diagram",
        wrap && "chat-code-wrap",
        showShellAction
          ? "[&_[data-streamdown=code-block-header]]:pr-32"
          : "[&_[data-streamdown=code-block-header]]:pr-24",
      )}
    >
      <StreamdownContext.Provider value={bodyContext}>{body}</StreamdownContext.Provider>
      <div className="absolute top-px right-2 z-10 flex h-10 items-center gap-1">
        <ChatCodeBlockWrapToggle
          onToggle={textDiagram ? () => setWrapDiagram((value) => !value) : toggleCodeBlockWordWrap}
          wrap={wrap}
        />
        {showShellAction && (
          <Button
            aria-label="Run in a new shell"
            {...markdownAction}
            disabled={shellCommands.disabled || isStreaming || fenceOpen || !code.trim()}
            onClick={() => shellCommands.open(code, language)}
            title="Run in a new shell"
            type="button"
          >
            <PlayIcon aria-hidden="true" />
          </Button>
        )}
        <ChatCodeBlockCopyButton getCode={getCode} />
        <CodeBlockDownloadButton className={exportButtonClass} code={code} language={language} />
      </div>
    </div>
  );

  if (
    renderLocalReviewComment &&
    isValidElement<{ className?: string }>(children) &&
    children.props.className?.split(/\s+/).includes(`language-${LOCAL_REVIEW_COMMENT_LANGUAGE}`)
  ) {
    const comment = parseLocalReviewComment(code);
    if (comment) return renderLocalReviewComment(comment);
  }

  // A card, like a chart, draws only after its closing fence.
  if (renderFenceCard && !fenceOpen && !unclosedFence) {
    const card = renderFenceCard(language, code, codeBlock(block));
    if (card !== null) return card;
  }

  // A chart draws only after its closing fence, so a reply that stops mid-spec stays code.
  if (isChart && !fenceOpen && !unclosedFence) {
    return <VegaLiteChart spec={code} source={codeBlock(block)} />;
  }

  if (!isMermaid) return codeBlock(block);

  // Mermaid renders its own toolbar (download/copy); we replace Streamdown's
  // broken fullscreen with our own button (portaled correctly), positioned as
  // the last item in that toolbar's row. Word-wrap/copy don't apply to a diagram.
  if (!streamed) return <MermaidBlock block={block} />;

  const drawing = showsSource && !fenceOpen;
  return (
    // Clip rather than hide the overflow, so the code block's margins still collapse.
    <div className={cn("relative", drawing && "overflow-clip")}>
      {showsSource &&
        codeBlock(
          <CodeBlock
            code={code}
            language="mermaid"
            isIncomplete={fenceOpen}
            lineNumbers={lineNumbers}
          />,
        )}
      {!fenceOpen && (
        <MermaidBlock
          block={block}
          // The diagram draws behind its source, clipped to it, then takes its place.
          className={drawing ? "invisible absolute inset-x-0 top-0" : undefined}
          onDrawn={drawing ? hideSource : undefined}
        />
      )}
    </div>
  );
}

export const MessageResponse = memo(
  ({
    className,
    components,
    controls,
    markFileLinks = false,
    allowGitHubAttachmentImages = false,
    allowWorkspaceImages = false,
    allowShellCommands = false,
    allowCharts = false,
    isStreaming = false,
    renderLocalReviewComment,
    rehypePluginsAfterSanitizing,
    ...props
  }: MessageResponseProps) => {
    const themeMode = useResolvedThemeMode();
    const streamdownPlugins = useStreamdownPlugins(props.children);
    const serverInfo = useServerInfo();
    const renderCharts = allowCharts && isFeatureEnabled(serverInfo, "vega_lite_charts");
    const shellCommands = useContext(ShellCommandContext);
    const shellAction = useMemo(
      () =>
        allowShellCommands && shellCommands
          ? {
              ...shellCommands,
              disabled: shellCommands.disabled || hasOpenCodeFence(props.children ?? ""),
            }
          : null,
      [allowShellCommands, shellCommands, props.children],
    );
    const messageComponents = useMemo(
      () => ({ ...components, pre: components?.pre ?? ChatCodeBlockPre, table: ChatTable }),
      [components],
    );

    // A stopped reply may still have an unclosed fence, even outside chart and card surfaces.
    const fenceCards = useContext(FenceCardContext) !== null;
    const markUnclosedFences = renderCharts || fenceCards || /```|~~~/.test(props.children ?? "");
    const messageControls = useMemo(() => getChatCodeControls(controls), [controls]);
    const mermaidOptions = useMemo(() => mermaidOptionsForTheme(themeMode), [themeMode]);
    const rehypePlugins = useMemo(() => {
      let secured = SECURE_STREAMDOWN_REHYPE_PLUGINS;
      if (allowWorkspaceImages) secured = WORKSPACE_IMAGE_STREAMDOWN_REHYPE_PLUGINS;
      else if (markFileLinks) secured = FILE_LINK_STREAMDOWN_REHYPE_PLUGINS;
      else if (allowGitHubAttachmentImages) secured = GITHUB_ATTACHMENT_STREAMDOWN_REHYPE_PLUGINS;
      const plugins = rehypePluginsAfterSanitizing?.length
        ? [...secured, ...rehypePluginsAfterSanitizing]
        : secured;
      return markUnclosedFences ? [...plugins, rehypeMarkUnclosedFences] : plugins;
    }, [
      markUnclosedFences,
      allowWorkspaceImages,
      markFileLinks,
      allowGitHubAttachmentImages,
      rehypePluginsAfterSanitizing,
    ]);
    const requestedRemarkPlugins = props.remarkPlugins;
    const remarkPlugins = useMemo(
      () =>
        markUnclosedFences
          ? [
              ...(requestedRemarkPlugins ?? Object.values(defaultRemarkPlugins)),
              remarkFindUnclosedFences,
            ]
          : requestedRemarkPlugins,
      [markUnclosedFences, requestedRemarkPlugins],
    );

    return (
      <MarkdownErrorBoundary source={props.children}>
        <ShellCommandContext.Provider value={shellAction}>
          <LocalReviewCommentRendererContext.Provider value={renderLocalReviewComment}>
            <StreamingTextContext.Provider value={isStreaming}>
              <ChartFenceContext.Provider value={renderCharts}>
                {/* Streamdown is memoized and its comparator ignores the mermaid prop,
              so remount on theme change to recolor already-rendered diagrams. */}
                <Streamdown
                  key={themeMode}
                  // wrap-anywhere is inherited, giving every prose descendant (including inline code) a break opportunity.
                  className={cn(
                    "message-markdown size-full wrap-anywhere [&>*:first-child]:mt-0 [&>*:last-child]:mb-0",
                    // Streamdown's memo ignores parseIncompleteMarkdown, so a settle with unchanged
                    // text re-renders only through a prop it compares, such as className.
                    isStreaming && "message-markdown-streaming",
                    className,
                  )}
                  plugins={streamdownPlugins}
                  // Let links open on a plain click (and cmd/ctrl-click in a new tab)
                  // instead of Streamdown's default "Open external link?" modal.
                  linkSafety={CHAT_LINK_SAFETY}
                  // Close unfinished emphasis only while text grows; a lone "__" in finished text stays as written.
                  parseIncompleteMarkdown={isStreaming}
                  icons={markdownIcons}
                  {...props}
                  BlockComponent={StreamingTextBlock}
                  components={messageComponents}
                  controls={messageControls}
                  mermaid={mermaidOptions}
                  remarkPlugins={remarkPlugins}
                  // Block remote image fetches that can exfiltrate data through URLs.
                  rehypePlugins={rehypePlugins}
                />
              </ChartFenceContext.Provider>
            </StreamingTextContext.Provider>
          </LocalReviewCommentRendererContext.Provider>
        </ShellCommandContext.Provider>
      </MarkdownErrorBoundary>
    );
  },
);

MessageResponse.displayName = "MessageResponse";

export type MessageToolbarProps = ComponentProps<"div">;

export const MessageToolbar = ({ className, children, ...props }: MessageToolbarProps) => (
  <div className={cn("mt-4 flex w-full items-center justify-between gap-4", className)} {...props}>
    {children}
  </div>
);
