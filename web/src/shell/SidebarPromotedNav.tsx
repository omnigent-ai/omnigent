// The sidebar's promoted nav rows (New session, Inbox, ...) can be hidden per device:
// each row's context menu offers Edit sidebar…, and hidden rows move to a More menu.

import {
  createContext,
  useCallback,
  useContext,
  useRef,
  useState,
  type KeyboardEvent,
  type MouseEvent,
  type ReactElement,
  type ReactNode,
  type RefObject,
} from "react";
import {
  ExternalLinkIcon,
  LinkIcon,
  MoreHorizontalIcon,
  SlidersHorizontalIcon,
  type LucideIcon,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuSeparator,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Switch } from "@/components/ui/switch";
import { setSidebarNavItemHidden } from "@/lib/sidebarHiddenNavItems";
import { Link, useRebasePath } from "@/lib/routing";
import { getShareableAppLink } from "@/lib/shareLink";
import { cn } from "@/lib/utils";

import { copyLinkWithToast } from "./copyLinkWithToast";
import { SIDEBAR_HOVER_HIGHLIGHT, SIDEBAR_ROW } from "./sidebarStyles";

const EDIT_SIDEBAR_LABEL = "Edit sidebar…";
// Marks each promoted row, so focus can fall back to the first one still on screen.
const ROW_ATTRIBUTE = "data-promoted-nav-row";

/** A promoted nav row, as the edit dialog and the More menu show it. */
export interface PromotedNavItem {
  /** Stable ID the hidden set stores; never the label. */
  id: string;
  label: string;
  icon: LucideIcon;
  to: string;
  /** What the row's own click does besides navigating, such as closing the mobile drawer. */
  onClick?: (event: MouseEvent<HTMLAnchorElement>) => void;
  /** The row's count badge, such as Inbox's; More shows it on the item and a dot on itself. */
  badge?: ReactNode;
}

/** Opens the Edit sidebar dialog; focus goes back to `source` when it closes, if still shown. */
type OpenEditSidebar = (source: HTMLElement | null) => void;

const EditSidebarContext = createContext<OpenEditSidebar | null>(null);

/** The keys that ask for a context menu from the keyboard. */
function isKeyboardMenuKey(event: KeyboardEvent): boolean {
  return event.key === "ContextMenu" || (event.key === "F10" && event.shiftKey && !event.metaKey);
}

/**
 * Gives a promoted row its context menu: right-click, long-press on touch, or Shift+F10 and
 * the Menu key. A link row (`to`) keeps Copy link and Open in new tab, which the browser's own
 * menu offered, above Edit sidebar…. Outside {@link PromotedNavCustomization} the row is unchanged.
 */
export function PromotedNavItemMenu({ to, children }: { to?: string; children: ReactElement }) {
  const openEditSidebar = useContext(EditSidebarContext);
  const rebasePath = useRebasePath();
  // The row the menu opened from, read off the opening event: a `ref` on the trigger is
  // dropped on React 18, which the app ships.
  const sourceRef = useRef<HTMLElement | null>(null);
  const recordSource = (event: { currentTarget: HTMLElement }) => {
    sourceRef.current = event.currentTarget;
  };
  // Set when Edit sidebar… opens the dialog, which then owns focus instead of the row.
  const openedDialogRef = useRef(false);
  if (!openEditSidebar) return children;
  // Not every browser turns the keys into a contextmenu event, so the row sends its own.
  const onKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    if (!isKeyboardMenuKey(event)) return;
    event.preventDefault();
    const box = event.currentTarget.getBoundingClientRect();
    event.currentTarget.dispatchEvent(
      new globalThis.MouseEvent("contextmenu", {
        bubbles: true,
        cancelable: true,
        button: 2,
        clientX: box.left,
        clientY: box.bottom,
      }),
    );
  };
  const link = () => getShareableAppLink(to ?? "/", rebasePath);
  return (
    <ContextMenu onOpenChange={(open) => open && (openedDialogRef.current = false)}>
      <ContextMenuTrigger
        asChild
        onKeyDown={onKeyDown}
        // Right-click and the keys' contextmenu event, and the press a touch long-press starts.
        onContextMenu={recordSource}
        onPointerDown={recordSource}
        {...{ [ROW_ATTRIBUTE]: "" }}
      >
        {children}
      </ContextMenuTrigger>
      <ContextMenuContent
        data-testid="sidebar-nav-item-menu"
        onCloseAutoFocus={(event) => {
          if (openedDialogRef.current) event.preventDefault();
        }}
      >
        {to !== undefined && (
          <>
            <ContextMenuItem onSelect={() => copyLinkWithToast(link())}>
              <LinkIcon aria-hidden />
              Copy link
            </ContextMenuItem>
            <ContextMenuItem onSelect={() => window.open(link(), "_blank", "noopener,noreferrer")}>
              <ExternalLinkIcon aria-hidden />
              Open in new tab
            </ContextMenuItem>
            <ContextMenuSeparator />
          </>
        )}
        <ContextMenuItem
          onSelect={() => {
            openedDialogRef.current = true;
            openEditSidebar(sourceRef.current);
          }}
        >
          <SlidersHorizontalIcon aria-hidden />
          {EDIT_SIDEBAR_LABEL}
        </ContextMenuItem>
      </ContextMenuContent>
    </ContextMenu>
  );
}

/** Where focus goes when the dialog closes: its source if still shown, else More, else the first row. */
function focusAfterEditSidebar(source: HTMLElement | null, more: HTMLElement | null) {
  const target = [source, more].find((element) => element?.isConnected);
  const fallback = document.querySelector<HTMLElement>(`[${ROW_ATTRIBUTE}]`);
  (target ?? fallback)?.focus();
}

/**
 * Wraps the promoted rows: renders a More row after them when any available item is
 * hidden, and owns the Edit sidebar dialog. `items` lists only the items available now.
 */
export function PromotedNavCustomization({
  items,
  hidden,
  children,
}: {
  items: readonly PromotedNavItem[];
  hidden: ReadonlySet<string>;
  children: ReactNode;
}) {
  const [editing, setEditing] = useState(false);
  const sourceRef = useRef<HTMLElement | null>(null);
  const moreRef = useRef<HTMLButtonElement | null>(null);
  const openEditSidebar = useCallback<OpenEditSidebar>((source) => {
    sourceRef.current = source;
    setEditing(true);
  }, []);
  const hiddenItems = items.filter((item) => hidden.has(item.id));
  return (
    <EditSidebarContext.Provider value={openEditSidebar}>
      {children}
      {hiddenItems.length > 0 && (
        <MoreNavRow
          triggerRef={moreRef}
          hiddenItems={hiddenItems}
          onEditSidebar={openEditSidebar}
        />
      )}
      <EditSidebarDialog
        open={editing}
        onOpenChange={setEditing}
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          focusAfterEditSidebar(sourceRef.current, moreRef.current);
        }}
        items={items}
        hidden={hidden}
      />
    </EditSidebarContext.Provider>
  );
}

function MoreNavRow({
  triggerRef,
  hiddenItems,
  onEditSidebar,
}: {
  triggerRef: RefObject<HTMLButtonElement | null>;
  hiddenItems: readonly PromotedNavItem[];
  onEditSidebar: OpenEditSidebar;
}) {
  const openedDialogRef = useRef(false);
  const hasBadge = hiddenItems.some((item) => item.badge);
  return (
    <DropdownMenu onOpenChange={(open) => open && (openedDialogRef.current = false)}>
      {/* Its own right-click menu, like the other rows, instead of the browser's. */}
      <PromotedNavItemMenu>
        <DropdownMenuTrigger asChild>
          <Button
            ref={triggerRef}
            variant="ghost"
            aria-label={hasBadge ? "More sidebar items, new activity" : "More sidebar items"}
            className={cn(
              SIDEBAR_ROW,
              "w-full justify-start border-0 font-normal mobile-touch-target",
              SIDEBAR_HOVER_HIGHLIGHT,
            )}
            data-testid="sidebar-more-nav"
          >
            <MoreHorizontalIcon className="ui-icon text-muted-foreground" aria-hidden />
            More
            {hasBadge && (
              <span
                aria-hidden
                data-testid="sidebar-more-nav-dot"
                className="ml-auto size-1.5 shrink-0 rounded-full bg-[var(--sidebar-active-foreground)]"
              />
            )}
          </Button>
        </DropdownMenuTrigger>
      </PromotedNavItemMenu>
      <DropdownMenuContent
        align="start"
        data-testid="sidebar-more-nav-menu"
        onCloseAutoFocus={(event) => {
          if (openedDialogRef.current) event.preventDefault();
        }}
      >
        {hiddenItems.map(({ id, label, icon: Icon, to, onClick, badge }) => (
          <DropdownMenuItem key={id} asChild data-testid={`sidebar-more-nav-${id}`}>
            <Link to={to} onClick={onClick} componentId={`sidebar.more.${id}`}>
              <Icon aria-hidden />
              {label}
              {badge}
            </Link>
          </DropdownMenuItem>
        ))}
        <DropdownMenuSeparator />
        <DropdownMenuItem
          onSelect={() => {
            openedDialogRef.current = true;
            onEditSidebar(triggerRef.current);
          }}
        >
          <SlidersHorizontalIcon aria-hidden />
          {EDIT_SIDEBAR_LABEL}
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function EditSidebarDialog({
  open,
  onOpenChange,
  onCloseAutoFocus,
  items,
  hidden,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCloseAutoFocus: (event: Event) => void;
  items: readonly PromotedNavItem[];
  hidden: ReadonlySet<string>;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        aria-describedby={undefined}
        data-testid="edit-sidebar-dialog"
        onCloseAutoFocus={onCloseAutoFocus}
      >
        <DialogHeader>
          <DialogTitle>Edit sidebar</DialogTitle>
        </DialogHeader>
        <div aria-hidden className="-mx-6 border-t border-border" />
        <ul className="m-0 flex list-none flex-col gap-1 p-0">
          {items.map(({ id, label, icon: Icon }) => (
            <li key={id} className="flex items-center gap-2 py-1.5">
              <Icon aria-hidden className="ui-icon shrink-0 text-muted-foreground" />
              <span className="min-w-0 flex-1 truncate">{label}</span>
              <Switch
                aria-label={label}
                checked={!hidden.has(id)}
                onCheckedChange={(shown) => setSidebarNavItemHidden(id, !shown)}
                data-testid={`edit-sidebar-toggle-${id}`}
              />
            </li>
          ))}
        </ul>
      </DialogContent>
    </Dialog>
  );
}
