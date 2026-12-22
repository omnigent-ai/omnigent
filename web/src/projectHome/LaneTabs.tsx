// A board on a phone: one lane at a time, picked from highlighted tabs with counts.

import { useLayoutEffect, useRef, type ReactNode } from "react";
import { Badge } from "@/components/ui/badge";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { cn } from "@/lib/utils";

// Room left between a lane tab scrolled into view and the strip's edge, matching its padding.
const LANE_TAB_EDGE_PX = 16;

export interface LaneTab {
  id: string;
  label: ReactNode;
  /** The lane's count; left out, the tab shows none. */
  count?: ReactNode;
}

export function LaneTabs({
  lanes,
  value,
  onValueChange,
  renderLane,
  componentId,
  testIdPrefix,
}: {
  lanes: readonly LaneTab[];
  value: string;
  onValueChange: (lane: string) => void;
  renderLane: (lane: string) => ReactNode;
  componentId: string;
  /** Each tab's test id is this prefix and the lane's id. */
  testIdPrefix: string;
}) {
  const stripRef = useRef<HTMLDivElement>(null);
  // Scroll the selected tab into view, on load included, clear of the strip's edge.
  useLayoutEffect(() => {
    const strip = stripRef.current;
    const tab = strip?.querySelector<HTMLElement>('[role="tab"][data-state="active"]');
    if (!strip || !tab) return;
    const stripBox = strip.getBoundingClientRect();
    const tabBox = tab.getBoundingClientRect();
    if (tabBox.left < stripBox.left) {
      strip.scrollLeft -= stripBox.left - tabBox.left + LANE_TAB_EDGE_PX;
    } else if (tabBox.right > stripBox.right) {
      strip.scrollLeft += tabBox.right - stripBox.right + LANE_TAB_EDGE_PX;
    }
  }, [value]);
  return (
    <Tabs
      value={value}
      onValueChange={onValueChange}
      componentId={componentId}
      className="min-h-0 flex-1 flex-col gap-0"
    >
      <div
        ref={stripRef}
        className="no-scrollbar shrink-0 overflow-x-auto overflow-y-hidden border-b border-border"
      >
        <TabsList
          variant="line"
          aria-label="Lanes"
          className="h-10 w-max min-w-full justify-start gap-5 rounded-none px-4 py-0"
        >
          {lanes.map((lane) => (
            // The scrolling strip would clip a focus ring, so a focused tab draws its own bottom
            // border. Focus follows selection, so the selected tab's muted fill marks focus instead;
            // its negative margin keeps tabs in place.
            <TabsTrigger
              key={lane.id}
              value={lane.id}
              data-testid={`${testIdPrefix}${lane.id}`}
              className={cn(
                "h-full flex-none rounded-none border-0 border-b-2 border-transparent px-0 after:hidden focus-visible:border-foreground focus-visible:ring-0 focus-visible:outline-none data-[state=active]:text-foreground dark:data-[state=active]:text-foreground",
                value === lane.id &&
                  "-mx-3 h-7 rounded-md border-b-0 px-3 group-data-[variant=line]/tabs-list:data-active:bg-muted dark:group-data-[variant=line]/tabs-list:data-active:bg-muted",
              )}
            >
              {lane.label}
              {lane.count !== undefined && (
                <Badge
                  className={cn(
                    "border-transparent bg-muted text-muted-foreground tabular-nums",
                    value === lane.id && "bg-background",
                  )}
                >
                  {lane.count}
                </Badge>
              )}
            </TabsTrigger>
          ))}
        </TabsList>
      </div>
      {lanes.map((lane) => (
        <TabsContent key={lane.id} value={lane.id} className="flex min-h-0 flex-col">
          {renderLane(lane.id)}
        </TabsContent>
      ))}
    </Tabs>
  );
}
