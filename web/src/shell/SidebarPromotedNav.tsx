// The sidebar's promoted nav rows (New session, Inbox, ...) can be hidden per device:
// each row's context menu offers Edit sidebar…, and hidden rows move to a More menu.

import {
  createContext,
  useContext,
  useMemo,
  useState,
  type KeyboardEvent,
  type MouseEvent,
  type ReactElement,
  type ReactNode,
} from "react";
import { MoreHorizontalIcon, SlidersHorizontalIcon, type LucideIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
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
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";

import { SIDEBAR_HOVER_HIGHLIGHT, SIDEBAR_ROW } from "./sidebarStyles";

const EDIT_SIDEBAR_LABEL = "Edit sidebar…";

/** A promoted nav row, as the edit dialog and the More menu show it. */
export interface PromotedNavItem {
  /** Stable ID the hidden set stores; never the label. */
  id: string;
  label: string;
  icon: LucideIcon;
  to: string;
  /** What the row's own click does besides navigating, such as closing the mobile drawer. */
  onClick?: (event: MouseEvent<HTMLAnchorElement>) => void;
}

const EditSidebarContext = createContext<(() => void) | null>(null);

/** The keys that ask for a context menu from the keyboard. */
function isKeyboardMenuKey(event: KeyboardEvent): boolean {
  return event.key === "ContextMenu" || (event.key === "F10" && event.shiftKey && !event.metaKey);
}

/**
 * Gives a promoted row the Edit sidebar… context menu: right-click, long-press on touch,
 * or Shift+F10 and the Menu key. Outside {@link PromotedNavCustomization} the row is unchanged.
 */
export function PromotedNavItemMenu({ children }: { children: ReactElement }) {
  const openEditSidebar = useContext(EditSidebarContext);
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
  return (
    <ContextMenu>
      <ContextMenuTrigger asChild onKeyDown={onKeyDown}>
        {children}
      </ContextMenuTrigger>
      <ContextMenuContent data-testid="sidebar-nav-item-menu">
        <ContextMenuItem onSelect={openEditSidebar}>
          <SlidersHorizontalIcon aria-hidden />
          {EDIT_SIDEBAR_LABEL}
        </ContextMenuItem>
      </ContextMenuContent>
    </ContextMenu>
  );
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
  const openEditSidebar = useMemo(() => () => setEditing(true), []);
  const hiddenItems = items.filter((item) => hidden.has(item.id));
  return (
    <EditSidebarContext.Provider value={openEditSidebar}>
      {children}
      {hiddenItems.length > 0 && (
        <MoreNavRow hiddenItems={hiddenItems} onEditSidebar={openEditSidebar} />
      )}
      <EditSidebarDialog open={editing} onOpenChange={setEditing} items={items} hidden={hidden} />
    </EditSidebarContext.Provider>
  );
}

function MoreNavRow({
  hiddenItems,
  onEditSidebar,
}: {
  hiddenItems: readonly PromotedNavItem[];
  onEditSidebar: () => void;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          variant="ghost"
          className={cn(
            SIDEBAR_ROW,
            "w-full justify-start border-0 font-normal mobile-touch-target",
            SIDEBAR_HOVER_HIGHLIGHT,
          )}
          data-testid="sidebar-more-nav"
        >
          <MoreHorizontalIcon className="ui-icon text-muted-foreground" aria-hidden />
          More
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" data-testid="sidebar-more-nav-menu">
        {hiddenItems.map(({ id, label, icon: Icon, to, onClick }) => (
          <DropdownMenuItem key={id} asChild data-testid={`sidebar-more-nav-${id}`}>
            <Link to={to} onClick={onClick} componentId={`sidebar.more.${id}`}>
              <Icon aria-hidden />
              {label}
            </Link>
          </DropdownMenuItem>
        ))}
        <DropdownMenuSeparator />
        <DropdownMenuItem onSelect={onEditSidebar}>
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
  items,
  hidden,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  items: readonly PromotedNavItem[];
  hidden: ReadonlySet<string>;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent aria-describedby={undefined} data-testid="edit-sidebar-dialog">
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
