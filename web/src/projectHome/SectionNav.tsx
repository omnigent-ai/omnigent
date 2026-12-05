// Side navigation for a project page made of sections (Rules, Summary): the list picks
// one section and the page shows only that one. The URL names it, so links, reloads
// and Back keep the place.

import type { LucideIcon } from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { Link, useLocation } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { PROJECT_SECTION_PARAM } from "./projectHomeNavigation";
import { SectionHeaderTarget } from "./SummarySectionHeader";

export interface SectionNavItem<Key extends string> {
  key: Key;
  label: string;
  icon: LucideIcon;
  dividerAfter?: boolean;
  /** Marks a section that needs the viewer, read out after its label, e.g. "2 proposed changes". */
  attention?: string;
}

/** The section the URL names, or the first when it names none of *keys*. */
export function useSelectedSection<Key extends string>(keys: readonly Key[]): Key {
  const requested = new URLSearchParams(useLocation().search).get(PROJECT_SECTION_PARAM);
  return keys.find((key) => key === requested) ?? keys[0];
}

/** The current page's link to *key*, keeping its other parameters; the first section needs none. */
function sectionSearch(search: string, key: string, isFirst: boolean): string {
  const next = new URLSearchParams(search);
  if (isFirst) next.delete(PROJECT_SECTION_PARAM);
  else next.set(PROJECT_SECTION_PARAM, key);
  return next.size ? `?${next}` : "";
}

function SectionNav<Key extends string>({
  label,
  items,
  selected,
  testId,
}: {
  label: string;
  items: readonly SectionNavItem<Key>[];
  selected: Key;
  testId?: string;
}) {
  const { pathname, search } = useLocation();
  const list = useRef<HTMLUListElement>(null);
  // On phones the chips scroll sideways; keep the selected one in view, as when a link opens it.
  useEffect(() => {
    const row = list.current;
    const chip = row?.querySelector<HTMLElement>("[aria-current='page']");
    if (!row || !chip || row.scrollWidth <= row.clientWidth) return;
    const start = chip.offsetLeft;
    const end = start + chip.offsetWidth;
    if (start < row.scrollLeft) row.scrollLeft = start;
    else if (end > row.scrollLeft + row.clientWidth) row.scrollLeft = end - row.clientWidth;
  }, [selected]);
  return (
    <nav
      aria-label={label}
      className={cn(
        // Phones get a row of chips that stays in view; wider pages a list beside the section.
        "z-10 -mx-1 shrink-0 bg-background/95 px-1 py-2 backdrop-blur",
        "@min-[48rem]/sections:top-4 @min-[48rem]/sections:mx-0 @min-[48rem]/sections:self-start @min-[48rem]/sections:bg-transparent @min-[48rem]/sections:p-0 @min-[48rem]/sections:pt-2 @min-[48rem]/sections:backdrop-blur-none",
      )}
      data-testid={testId}
    >
      <ul
        ref={list}
        className="relative flex gap-1.5 overflow-x-auto @min-[48rem]/sections:flex-col @min-[48rem]/sections:gap-px @min-[48rem]/sections:overflow-visible"
      >
        {items.map((item, index) => {
          const current = item.key === selected;
          const Icon = item.icon;
          return (
            <li
              key={item.key}
              className={cn(
                "shrink-0",
                item.dividerAfter &&
                  "@min-[48rem]/sections:mb-2 @min-[48rem]/sections:border-b @min-[48rem]/sections:border-border/60 @min-[48rem]/sections:pb-2",
              )}
            >
              <Link
                to={`${pathname}${sectionSearch(search, item.key, index === 0)}`}
                aria-current={current ? "page" : undefined}
                data-testid={testId && `${testId}-${item.key}`}
                className={cn(
                  "flex items-center gap-2 rounded-full border px-3 py-1 text-xs whitespace-nowrap transition-colors",
                  "focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
                  "@min-[48rem]/sections:rounded-md @min-[48rem]/sections:border-0 @min-[48rem]/sections:px-2 @min-[48rem]/sections:py-1.5 @min-[48rem]/sections:text-sm",
                  current
                    ? "border-transparent bg-[var(--sidebar-active)] font-medium text-[var(--sidebar-active-foreground)]"
                    : "border-border text-muted-foreground hover:bg-muted hover:text-foreground dark:hover:bg-muted/50",
                )}
              >
                <Icon aria-hidden className="hidden size-4 shrink-0 @min-[48rem]/sections:block" />
                <span className="min-w-0 flex-1 @min-[48rem]/sections:whitespace-normal">
                  {item.label}
                </span>
                {item.attention && (
                  <>
                    <span aria-hidden className="size-2 shrink-0 rounded-full bg-brand-accent" />
                    <span className="sr-only">, {item.attention}</span>
                  </>
                )}
              </Link>
            </li>
          );
        })}
      </ul>
    </nav>
  );
}

/**
 * A page of sections with its navigation: a list beside the section on wide pages and a row
 * of chips above it on narrow ones. Only *children*, the selected section, is shown.
 */
export function SectionNavLayout<Key extends string>({
  label,
  items,
  selected,
  header,
  children,
  testId,
}: {
  /** Names the navigation for screen readers, e.g. "Rules sections". */
  label: string;
  items: readonly SectionNavItem<Key>[];
  selected: Key;
  /** Shown above both the navigation and the section. */
  header?: ReactNode;
  children: ReactNode;
  testId?: string;
}) {
  const content = useRef<HTMLDivElement>(null);
  const [headerTarget, setHeaderTarget] = useState<HTMLDivElement | null>(null);
  const shown = useRef(selected);
  // A new section starts at its top, not wherever the last one was scrolled to.
  useEffect(() => {
    if (shown.current === selected) return;
    shown.current = selected;
    if (content.current) content.current.scrollTop = 0;
  }, [selected]);
  return (
    <div className="@container/sections flex min-h-0 flex-1 flex-col overflow-hidden">
      {header}
      <div className="flex min-h-0 flex-1 flex-col overflow-hidden @min-[48rem]/sections:grid @min-[48rem]/sections:grid-cols-[12rem_minmax(0,1fr)] @min-[48rem]/sections:grid-rows-[minmax(0,1fr)] @min-[48rem]/sections:gap-10">
        <SectionNav label={label} items={items} selected={selected} testId={testId} />
        <div className="mt-4 flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden @min-[48rem]/sections:mt-0">
          <div
            ref={setHeaderTarget}
            data-testid={testId && `${testId}-header`}
            className="shrink-0 overflow-y-hidden pr-4 [scrollbar-gutter:stable]"
          />
          <div
            ref={content}
            data-testid={testId && `${testId}-content`}
            className="min-h-0 flex-1 overflow-y-auto overscroll-contain pr-4 pb-[calc(2rem+var(--omnigent-inset-bottom,0px))] [scrollbar-gutter:stable]"
          >
            <SectionHeaderTarget.Provider value={headerTarget}>
              {children}
            </SectionHeaderTarget.Provider>
          </div>
        </div>
      </div>
    </div>
  );
}
