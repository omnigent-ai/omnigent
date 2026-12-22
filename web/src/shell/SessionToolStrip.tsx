import {
  type DragEvent,
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
} from "react";
import { GripVerticalIcon, MoreHorizontalIcon, PinIcon } from "lucide-react";

import { workspaceTabShortcutKeys } from "@/components/KeyboardShortcut";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Toolbar, ToolbarButton } from "@/components/ui/toolbar";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { SuppressBrowserView } from "@/hooks/useSuppressBrowserView";
import { type MenuCloseHandOff, useMenuCloseHandOff } from "@/hooks/useMenuCloseHandOff";
import { cn } from "@/lib/utils";
import { isStorageEventFor } from "@/lib/storedChoicePreference";

export interface SessionTool {
  id: string;
  label: string;
  icon: ReactNode;
  disabled?: boolean;
  ariaKeyShortcuts?: string;
  tooltipShortcut?: string | readonly string[];
  badge?: string | number;
}

interface SessionToolStripProps {
  tools: readonly SessionTool[];
  activeId: string | null;
  onSelect: (id: string, menu?: MenuCloseHandOff) => void;
  onCollapse: () => void;
}

interface ToolPreferences {
  pinned: string[];
  order: string[];
}

const STORAGE_KEY = "omnigent:session-tool-strip";
const CHANGE_EVENT = "omnigent:session-tool-strip-change";
const DEFAULT_PINNED = ["files", "changes", "github", "subagents", "browser"];
const HOVER_DELAY_MS = 180;
const SELECTED_CLASS = "bg-muted text-foreground";

function unique(ids: readonly string[]): string[] {
  return [...new Set(ids)];
}

function isStringArray(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((id) => typeof id === "string");
}

function readPreferences(): ToolPreferences {
  try {
    const stored: unknown = JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? "null");
    if (
      stored &&
      typeof stored === "object" &&
      "pinned" in stored &&
      "order" in stored &&
      isStringArray(stored.pinned) &&
      isStringArray(stored.order)
    ) {
      return { pinned: unique(stored.pinned), order: unique(stored.order) };
    }
  } catch {
    // Storage can be unavailable or contain preferences from an older client.
  }
  return { pinned: [...DEFAULT_PINNED], order: [...DEFAULT_PINNED] };
}

function useToolPreferences() {
  const [preferences, setPreferences] = useState(readPreferences);
  const current = useRef(preferences);

  useEffect(() => {
    const receive = (event: Event) => {
      if (event instanceof StorageEvent && !isStorageEventFor(event, STORAGE_KEY)) return;
      const next =
        event instanceof CustomEvent ? (event.detail as ToolPreferences) : readPreferences();
      current.current = next;
      setPreferences(next);
    };
    window.addEventListener("storage", receive);
    window.addEventListener(CHANGE_EVENT, receive);
    return () => {
      window.removeEventListener("storage", receive);
      window.removeEventListener(CHANGE_EVENT, receive);
    };
  }, []);

  const update = useCallback((change: (previous: ToolPreferences) => ToolPreferences) => {
    const next = change(current.current);
    current.current = next;
    setPreferences(next);
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    } catch {
      // Keep controls usable for this window when persistence is blocked.
    }
    window.dispatchEvent(new CustomEvent(CHANGE_EVENT, { detail: next }));
  }, []);

  return [preferences, update] as const;
}

function moveTool(
  order: readonly string[],
  id: string,
  targetId: string,
  after: boolean,
): string[] {
  if (id === targetId) return [...order];
  const next = order.filter((item) => item !== id);
  const targetIndex = next.indexOf(targetId);
  if (targetIndex < 0) return [...order];
  next.splice(targetIndex + Number(after), 0, id);
  return next;
}

/** Shared desktop rail. Pass a null activeId while the workspace panel is closed. */
export function SessionToolStrip({ tools, activeId, onSelect, onCollapse }: SessionToolStripProps) {
  const [preferences, updatePreferences] = useToolPreferences();
  const [open, setOpen] = useState(false);
  const menu = useMenuCloseHandOff();
  const [draftOrder, setDraftOrder] = useState<string[] | null>(null);
  const [dropTarget, setDropTarget] = useState<{ id: string; after: boolean } | null>(null);
  const [announcement, setAnnouncement] = useState("");
  const instructionsId = useId();
  const contentRef = useRef<HTMLDivElement>(null);
  const openRef = useRef(false);
  const intentRef = useRef<"hover" | "interactive">("interactive");
  const openTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const closeTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const dragRef = useRef<{
    id: string;
    baseOrder: string[];
    order: string[];
    lastTarget: string;
  } | null>(null);

  // The browser preference follows the available implementation across workspace designs.
  const browserFallback = !tools.some((tool) => tool.id === "browser");
  const preferenceId = (id: string) =>
    browserFallback && id === "chrome-browser" ? "browser" : id;
  const available = new Map(
    tools.map((tool) => [
      preferenceId(tool.id),
      browserFallback && tool.id === "chrome-browser" ? { ...tool, label: "Browser" } : tool,
    ]),
  );
  const fullOrder = unique([...preferences.order, ...available.keys()]);
  const resolveOrder = (order: readonly string[]) =>
    order.flatMap((id) => {
      const tool = available.get(id);
      return tool ? [{ ...tool, preferenceId: id }] : [];
    });
  const orderedTools = resolveOrder(draftOrder ?? fullOrder);
  const menuTools = resolveOrder(fullOrder);
  const pinnedTools = orderedTools.filter((tool) => preferences.pinned.includes(tool.preferenceId));
  const unpinnedActive = orderedTools.find(
    (tool) => tool.id === activeId && !preferences.pinned.includes(tool.preferenceId),
  );

  const cancelClose = useCallback(() => {
    if (closeTimer.current !== null) clearTimeout(closeTimer.current);
    closeTimer.current = null;
  }, []);

  const cancelOpen = useCallback(() => {
    if (openTimer.current !== null) clearTimeout(openTimer.current);
    openTimer.current = null;
  }, []);

  useEffect(
    () => () => {
      cancelOpen();
      cancelClose();
    },
    [cancelOpen, cancelClose],
  );

  const changeOpen = (next: boolean) => {
    cancelOpen();
    cancelClose();
    openRef.current = next;
    setOpen(next);
    if (!next) {
      dragRef.current = null;
      setDraftOrder(null);
      setDropTarget(null);
    }
  };

  const scheduleClose = () => {
    cancelClose();
    closeTimer.current = setTimeout(() => {
      closeTimer.current = null;
      if (
        intentRef.current === "hover" &&
        !dragRef.current &&
        !contentRef.current?.contains(document.activeElement)
      ) {
        changeOpen(false);
      }
    }, HOVER_DELAY_MS);
  };

  const focusFirstTool = () => {
    contentRef.current
      ?.querySelector<HTMLButtonElement>("[data-tool-open]:not(:disabled)")
      ?.focus();
  };

  const previewDrop = (event: DragEvent<HTMLLIElement>, targetId: string) => {
    const drag = dragRef.current;
    if (!drag) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    const bounds = event.currentTarget.getBoundingClientRect();
    const after = event.clientY >= bounds.top + bounds.height / 2;
    const target = `${targetId}:${after}`;
    if (drag.lastTarget === target) return;
    drag.lastTarget = target;
    drag.order = moveTool(drag.baseOrder, drag.id, targetId, after);
    setDraftOrder(drag.order);
    setDropTarget(drag.id === targetId ? null : { id: targetId, after });
  };

  return (
    <TooltipProvider delayDuration={HOVER_DELAY_MS}>
      <Toolbar
        orientation="vertical"
        aria-label="Session tools"
        className="flex min-h-0 w-12 shrink-0 flex-col items-center gap-2 overflow-y-auto border-l border-border bg-background pt-2 pb-3"
      >
        {pinnedTools.map((tool) => (
          <Tooltip key={tool.id}>
            <TooltipTrigger asChild>
              <span className="inline-flex">
                <ToolbarButton asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className={cn("size-8", tool.id === activeId && SELECTED_CLASS)}
                    aria-label={tool.label}
                    aria-keyshortcuts={tool.ariaKeyShortcuts}
                    aria-description={tool.badge === undefined ? undefined : String(tool.badge)}
                    aria-pressed={tool.id === activeId}
                    disabled={tool.disabled}
                    onClick={() => (tool.id === activeId ? onCollapse() : onSelect(tool.id))}
                  >
                    <span
                      aria-hidden="true"
                      className="flex size-4 items-center justify-center [&_svg]:size-4"
                    >
                      {tool.icon}
                    </span>
                    {tool.badge !== undefined && <span className="sr-only">{tool.badge}</span>}
                  </Button>
                </ToolbarButton>
              </span>
            </TooltipTrigger>
            <TooltipContent
              side="left"
              shortcut={
                typeof tool.tooltipShortcut === "string"
                  ? workspaceTabShortcutKeys(tool.tooltipShortcut)
                  : tool.tooltipShortcut
              }
            >
              {tool.label}
            </TooltipContent>
          </Tooltip>
        ))}
        <Popover
          open={open}
          onOpenChange={(next) => {
            if (next) intentRef.current = "interactive";
            changeOpen(next);
          }}
        >
          <Tooltip open={open ? false : undefined}>
            <PopoverTrigger asChild>
              <TooltipTrigger asChild>
                <ToolbarButton asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    aria-label="More tools"
                    aria-pressed={Boolean(unpinnedActive)}
                    className={cn("size-8", unpinnedActive && SELECTED_CLASS)}
                    onPointerEnter={(event) => {
                      if (event.pointerType === "touch") return;
                      cancelClose();
                      if (!openRef.current) {
                        cancelOpen();
                        openTimer.current = setTimeout(() => {
                          intentRef.current = "hover";
                          changeOpen(true);
                        }, HOVER_DELAY_MS);
                      }
                    }}
                    onPointerLeave={() => {
                      cancelOpen();
                      scheduleClose();
                    }}
                    onClick={(event) => {
                      // A click on an already-hovered trigger makes the popover stay open.
                      if (openRef.current && intentRef.current === "hover") {
                        event.preventDefault();
                        intentRef.current = "interactive";
                        cancelClose();
                        focusFirstTool();
                      }
                    }}
                    onKeyDown={(event) => {
                      if (event.key !== "ArrowLeft") return;
                      event.preventDefault();
                      intentRef.current = "interactive";
                      changeOpen(true);
                      focusFirstTool();
                    }}
                  >
                    <MoreHorizontalIcon aria-hidden="true" className="size-4" />
                  </Button>
                </ToolbarButton>
              </TooltipTrigger>
            </PopoverTrigger>
            <TooltipContent side="left">
              {unpinnedActive ? `${unpinnedActive.label} · More tools` : "More tools"}
            </TooltipContent>
          </Tooltip>
          <PopoverContent
            side="left"
            align="start"
            sideOffset={8}
            collisionPadding={8}
            aria-label="Session tool preferences"
            className="w-[220px] gap-0 overflow-hidden p-1"
            onOpenAutoFocus={(event) => {
              event.preventDefault();
              if (intentRef.current === "interactive") focusFirstTool();
            }}
            onCloseAutoFocus={(event) => {
              menu.onCloseAutoFocus(event);
              if (intentRef.current === "hover") event.preventDefault();
            }}
            onPointerEnter={cancelClose}
            onPointerLeave={scheduleClose}
            onPointerDownCapture={() => {
              intentRef.current = "interactive";
              cancelClose();
            }}
            onFocusCapture={() => {
              intentRef.current = "interactive";
              cancelClose();
            }}
          >
            <SuppressBrowserView />
            <div ref={contentRef} className="flex min-h-0 flex-col">
              <p id={instructionsId} className="sr-only">
                Pin tools to the rail. Drag a reorder handle before or after a tool, or focus it and
                use the arrow keys to move the tool.
              </p>
              <ul
                aria-label="Available tools"
                className="m-0 max-h-[min(32rem,calc(var(--radix-popover-content-available-height)-0.5rem))] list-none overflow-y-auto p-0"
              >
                {menuTools.map((tool, index) => {
                  const pinned = preferences.pinned.includes(tool.preferenceId);
                  return (
                    <li
                      key={tool.id}
                      className={cn(
                        "group/tool relative flex items-center gap-0.5 rounded-md p-0.5 hover:bg-muted hover:text-foreground",
                        "[&>button:hover]:bg-transparent dark:[&>button:hover]:bg-transparent",
                        tool.id === activeId && SELECTED_CLASS,
                        dragRef.current?.id === tool.preferenceId && "opacity-50",
                      )}
                      onDragOver={(event) => previewDrop(event, tool.preferenceId)}
                      onDrop={(event) => {
                        previewDrop(event, tool.preferenceId);
                        const drag = dragRef.current;
                        if (!drag) return;
                        updatePreferences((previous) => ({ ...previous, order: drag.order }));
                        setAnnouncement("Tool order saved.");
                        dragRef.current = null;
                        setDraftOrder(null);
                        setDropTarget(null);
                      }}
                    >
                      {dropTarget?.id === tool.preferenceId && (
                        <span
                          aria-hidden="true"
                          data-drop-position={dropTarget.after ? "after" : "before"}
                          className={cn(
                            "pointer-events-none absolute inset-x-0 z-10 h-0.5 rounded-full bg-ring",
                            dropTarget.after ? "bottom-0" : "top-0",
                          )}
                        />
                      )}
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        className="cursor-grab text-muted-foreground active:cursor-grabbing"
                        aria-label={`Reorder ${tool.label}`}
                        aria-describedby={instructionsId}
                        draggable
                        onDragStart={(event) => {
                          cancelClose();
                          intentRef.current = "interactive";
                          dragRef.current = {
                            id: tool.preferenceId,
                            baseOrder: fullOrder,
                            order: fullOrder,
                            lastTarget: "",
                          };
                          event.dataTransfer.effectAllowed = "move";
                          event.dataTransfer.setData("text/plain", tool.id);
                          setDraftOrder(fullOrder);
                        }}
                        onDragEnd={() => {
                          dragRef.current = null;
                          setDraftOrder(null);
                          setDropTarget(null);
                        }}
                        onKeyDown={(event) => {
                          const direction =
                            event.key === "ArrowUp" || event.key === "ArrowLeft"
                              ? -1
                              : event.key === "ArrowDown" || event.key === "ArrowRight"
                                ? 1
                                : 0;
                          if (!direction) return;
                          event.preventDefault();
                          const neighbor = menuTools[index + direction];
                          if (!neighbor) return;
                          updatePreferences((previous) => ({
                            ...previous,
                            order: moveTool(
                              fullOrder,
                              tool.preferenceId,
                              neighbor.preferenceId,
                              direction > 0,
                            ),
                          }));
                          setAnnouncement(
                            `${tool.label} moved to position ${index + direction + 1} of ${menuTools.length}.`,
                          );
                        }}
                      >
                        <GripVerticalIcon aria-hidden="true" className="size-4" />
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        className="h-7 min-w-0 flex-1 justify-start gap-2 px-1.5"
                        aria-label={`Open ${tool.label}`}
                        aria-pressed={tool.id === activeId}
                        disabled={tool.disabled}
                        data-tool-open=""
                        onClick={() => {
                          changeOpen(false);
                          onSelect(tool.id, menu);
                        }}
                      >
                        <span
                          aria-hidden="true"
                          className="flex size-4 shrink-0 items-center justify-center [&_svg]:size-4"
                        >
                          {tool.icon}
                        </span>
                        <span className="truncate">{tool.label}</span>
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        aria-label={`${pinned ? "Unpin" : "Pin"} ${tool.label}`}
                        aria-pressed={pinned}
                        title={`${pinned ? "Unpin" : "Pin"} ${tool.label}`}
                        className={cn(
                          "text-muted-foreground",
                          pinned
                            ? "text-foreground"
                            : "opacity-0 group-hover/tool:opacity-100 group-focus-within/tool:opacity-100",
                        )}
                        onClick={() => {
                          updatePreferences((previous) => ({
                            ...previous,
                            pinned: pinned
                              ? previous.pinned.filter((id) => id !== tool.preferenceId)
                              : unique([...previous.pinned, tool.preferenceId]),
                          }));
                        }}
                      >
                        <PinIcon
                          aria-hidden="true"
                          className={cn("size-3.5", pinned && "fill-current")}
                        />
                      </Button>
                    </li>
                  );
                })}
              </ul>
            </div>
          </PopoverContent>
        </Popover>
      </Toolbar>
      <span className="sr-only" role="status" aria-live="polite" aria-atomic="true">
        {announcement}
      </span>
    </TooltipProvider>
  );
}
