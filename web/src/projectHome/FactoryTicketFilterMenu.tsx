import { forwardRef, type ComponentPropsWithoutRef } from "react";
import { FunnelIcon, HandIcon, UserRoundIcon } from "lucide-react";
import {
  FilterMenu,
  type FilterMenuCategory,
  type FilterMenuToggle,
} from "@/components/ui/filter-menu";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import type { TicketActions } from "@/lib/factoryApi";
import { cn } from "@/lib/utils";
import { FactoryAvatar } from "./FactoryAvatar";
import {
  BOARD_MENU_TRIGGER_CLASS,
  BOARD_MENU_TRIGGER_OFF_CLASS,
  BOARD_MENU_TRIGGER_ON_CLASS,
} from "./factoryBoardStyles";
import { personName } from "./factoryTicketLabels";

type TicketNeeds = NonNullable<TicketActions["needs"]>;

/** The board's ticket filters in one menu; with nothing checked, the board shows every ticket. */
export function TicketFilterMenu({
  viewerId,
  needs,
  onNeedsChange,
  yours,
  onYoursChange,
  ownerAvailable,
}: {
  viewerId: string;
  needs: TicketNeeds | undefined;
  onNeedsChange: (needs: TicketNeeds | undefined) => void;
  yours: boolean;
  onYoursChange: (yours: boolean) => void;
  /** Whether the server filters by owner; without it there's no Owner category. */
  ownerAvailable: boolean;
}) {
  const phone = useIsMobileViewport();
  const owner: FilterMenuCategory = {
    id: "owner",
    label: "Owner",
    icon: <UserRoundIcon aria-hidden />,
    options: [
      {
        id: "yours",
        label: "Yours",
        icon: <FactoryAvatar name={personName(viewerId)} colorKey={viewerId} />,
        checked: yours,
      },
    ],
  };
  const action: FilterMenuCategory = {
    id: "needs",
    label: "Ticket action",
    icon: <HandIcon aria-hidden />,
    options: [
      // The blank mark keeps both labels in line.
      { id: "you", label: "Needs you", icon: <Mark />, checked: needs === "you" },
      {
        id: "input",
        label: "Needs input",
        // The deeper edge keeps the dot clear on a highlighted row in light palettes.
        icon: <Mark className="bg-warning-mark ring-1 ring-warning-strong/50 ring-inset" />,
        checked: needs === "input",
        labelClassName: needs === "input" ? "text-warning-strong" : undefined,
      },
    ],
  };
  const toggle: FilterMenuToggle = (category, option) => {
    if (category === owner.id) onYoursChange(!yours);
    // The server takes one ask filter, so picking the other replaces it.
    else onNeedsChange(needs === option ? undefined : (option as TicketNeeds));
  };
  return (
    <FilterMenu
      categories={ownerAvailable ? [owner, action] : [action]}
      onToggle={toggle}
      // A phone has no room for a submenu beside the menu.
      inline={phone}
      onClear={() => {
        onNeedsChange(undefined);
        onYoursChange(false);
      }}
      trigger={<TicketFilterButton applied={(needs ? 1 : 0) + (yours ? 1 : 0)} />}
    />
  );
}

function Mark({ className }: { className?: string }) {
  return <span aria-hidden className={cn("size-2 shrink-0 rounded-full", className)} />;
}

/** A funnel, pressed with a count while any filter applies. */
const TicketFilterButton = forwardRef<
  HTMLButtonElement,
  ComponentPropsWithoutRef<"button"> & { applied: number }
>(function TicketFilterButton({ applied, className, ...props }, ref) {
  return (
    <button
      ref={ref}
      type="button"
      aria-label={applied ? `Filter tickets, ${applied} applied` : "Filter tickets"}
      title="Filter tickets"
      className={cn(
        BOARD_MENU_TRIGGER_CLASS,
        applied
          ? cn(BOARD_MENU_TRIGGER_ON_CLASS, "gap-1 px-2")
          : cn(BOARD_MENU_TRIGGER_OFF_CLASS, "w-7 justify-center px-0"),
        "data-[state=open]:bg-accent data-[state=open]:text-foreground",
        className,
      )}
      {...props}
    >
      <FunnelIcon className="size-3.5" aria-hidden />
      {applied > 0 && (
        <span
          aria-hidden
          className="flex h-4 min-w-4 items-center justify-center rounded-full bg-foreground px-1 text-[length:calc(var(--text-sm)-2px)] leading-none font-semibold text-background tabular-nums"
        >
          {applied}
        </span>
      )}
    </button>
  );
});
