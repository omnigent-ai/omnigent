export const LANE_DIVIDER_CLASS =
  "before:pointer-events-none before:absolute before:inset-y-0 before:-left-2 before:w-px before:bg-border first:before:hidden";

/** The round menu buttons in the board controls, such as Group and the ticket filters. */
export const BOARD_MENU_TRIGGER_CLASS =
  "inline-flex h-7 shrink-0 items-center gap-1.5 rounded-full px-3 text-[13px] font-medium whitespace-nowrap ring-1 transition-colors ring-inset focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none";
/** A board menu button whose setting is on. */
export const BOARD_MENU_TRIGGER_ON_CLASS = "bg-accent text-foreground ring-foreground/30";
/** A board menu button left at its default. */
export const BOARD_MENU_TRIGGER_OFF_CLASS =
  "text-muted-foreground ring-border hover:bg-accent hover:text-foreground";
