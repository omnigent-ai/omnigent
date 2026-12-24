import {
  LayoutDashboardIcon,
  PanelsTopLeftIcon,
  PuzzleIcon,
  SearchIcon,
  type LucideIcon,
} from "lucide-react";
import type { MouseEvent } from "react";
import { PrimaryNavLink } from "@/shell/PrimaryNavLink";
import { useExtensions } from "./ExtensionProvider";

const ICONS: Record<string, LucideIcon> = {
  dashboard: LayoutDashboardIcon,
  "panels-top-left": PanelsTopLeftIcon,
  puzzle: PuzzleIcon,
  search: SearchIcon,
};

/** A nav entry an installed extension adds to the sidebar's promoted rows. */
export interface ExtensionPrimaryNavEntry {
  /** Namespaced so it never collides with a core row's ID in the hidden set. */
  id: string;
  navigationId: string;
  pageId: string;
  to: string;
  label: string;
  icon: LucideIcon;
}

export function useExtensionPrimaryNavEntries(): ExtensionPrimaryNavEntry[] {
  // V1 owns one slot between Inbox and Usage. `order` is deterministic within
  // that extension-owned slot; it does not reorder core navigation rows.
  return useExtensions()
    .flatMap((extension) =>
      extension.primary_navigation.map((navigation) => ({ extension, navigation })),
    )
    .sort(
      (left, right) =>
        left.navigation.order - right.navigation.order ||
        left.navigation.id.localeCompare(right.navigation.id),
    )
    .flatMap(({ extension, navigation }) => {
      const page = extension.pages.find((item) => item.id === navigation.page);
      if (!page) return [];
      return [
        {
          id: `extension:${navigation.id}`,
          navigationId: navigation.id,
          pageId: page.id,
          to: `/extensions/${extension.id}/${page.route}`,
          label: navigation.label,
          icon: ICONS[navigation.icon ?? ""] ?? PuzzleIcon,
        },
      ];
    });
}

export function ExtensionPrimaryNavigation({
  activePageId,
  onNavigate,
  hidden,
}: {
  activePageId: string | null;
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
  /** Entry IDs the user hid from the sidebar. */
  hidden?: ReadonlySet<string>;
}) {
  const entries = useExtensionPrimaryNavEntries().filter((entry) => !hidden?.has(entry.id));
  return entries.map((entry) => (
    <PrimaryNavLink
      key={entry.navigationId}
      navItemId={entry.id}
      to={entry.to}
      label={entry.label}
      icon={entry.icon}
      active={activePageId === entry.pageId}
      onClick={onNavigate}
      componentId={`sidebar.extension.${entry.navigationId}`}
      testId={`extension-nav-${entry.navigationId}`}
    />
  ));
}
