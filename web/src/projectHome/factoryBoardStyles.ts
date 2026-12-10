import { cn } from "@/lib/utils";

export const LANE_DIVIDER_CLASS =
  "before:pointer-events-none before:absolute before:inset-y-0 before:-left-2 before:w-px before:bg-border first:before:hidden";

/** The pill shape the board's filter chips and Group menu share. */
export const FILTER_CHIP_CLASS =
  "inline-flex h-7 shrink-0 cursor-pointer items-center gap-1.5 rounded-full px-3 text-[13px] font-medium whitespace-nowrap ring-1 ring-inset transition-colors focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none disabled:pointer-events-none disabled:opacity-50";

const FILTER_CHIP_OFF_CLASS = "text-foreground ring-border hover:bg-accent hover:text-foreground";

/** A board view chip: one view shows at a time, and the chosen one takes the brand accent. */
export function filterViewChipClass(selected: boolean): string {
  return cn(
    FILTER_CHIP_CLASS,
    selected ? "bg-brand-accent/10 text-foreground ring-brand-accent/35" : FILTER_CHIP_OFF_CLASS,
  );
}

/** A chip that narrows the view rather than replacing it, such as Yours: neutral when on. */
export function filterToggleChipClass(on: boolean): string {
  return cn(
    FILTER_CHIP_CLASS,
    on ? "bg-accent text-foreground ring-foreground/30" : FILTER_CHIP_OFF_CLASS,
  );
}
