import { forwardRef, useState, type ComponentPropsWithoutRef } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { ListFilterIcon, HandIcon, UserRoundIcon, ShapesIcon } from "lucide-react";
import { DropdownMenuItem } from "@/components/ui/dropdown-menu";
import {
  FilterMenu,
  type FilterMenuCategory,
  type FilterMenuToggle,
} from "@/components/ui/filter-menu";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  factoryKeys,
  listTicketOwnerCandidates,
  writeErrorMessage,
  type TicketActions,
  type FactoryWorkRules,
} from "@/lib/factoryApi";
import { cn } from "@/lib/utils";
import { FactoryAvatar } from "./FactoryAvatar";
import {
  BOARD_MENU_TRIGGER_CLASS,
  BOARD_MENU_TRIGGER_OFF_CLASS,
  BOARD_MENU_TRIGGER_ON_CLASS,
} from "./factoryBoardStyles";
import { personName } from "./factoryTicketLabels";
import { ticketLaneLabel, ticketLanes } from "./factoryTicketLanes";
import type { ticketFilterRestrictions } from "./factoryTicketFilters";

import { TicketPriorityIcon, TICKET_PRIORITY_NAMES } from "./FactoryTicketPriority";

type TicketNeeds = NonNullable<TicketActions["needs"]>;

/** The board's ticket filters in one menu; with nothing checked, the board shows every ticket. */
export function TicketFilterMenu({
  projectId,
  viewerId,
  needs,
  onNeedsChange,
  ownerIds,
  onOwnerChange,
  ownerAvailable,
  ownerCandidatesAvailable,
  kind,
  kinds,
  onKindChange,
  kindAvailable,
  restrictions,
  priorities,
  onPriorityChange,
}: {
  priorities?: number[];
  onPriorityChange: (priorities: number[] | undefined) => void;
  kind?: string;
  kinds?: FactoryWorkRules["kinds"];
  onKindChange: (kind: string | undefined) => void;
  kindAvailable: boolean;
  restrictions: ReturnType<typeof ticketFilterRestrictions>;
  projectId: string;
  viewerId: string;
  needs: TicketNeeds | undefined;
  onNeedsChange: (needs: TicketNeeds | undefined) => void;
  ownerIds: readonly string[];
  onOwnerChange: (ownerIds: string[]) => void;
  /** Whether the server filters by owner; without it there's no Owner category. */
  ownerAvailable: boolean;
  ownerCandidatesAvailable: boolean;
}) {
  const phone = useIsMobileViewport();
  const [open, setOpen] = useState(false);
  const people = useInfiniteQuery({
    queryKey: factoryKeys.ownerFilterCandidates(projectId, viewerId),
    queryFn: ({ pageParam }) => listTicketOwnerCandidates(projectId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    enabled: false,
    retry: false,
  });
  const configuredKinds = kinds ?? (kind ? [{ id: kind, name: kind }] : []);
  const kindCategory: FilterMenuCategory = {
    id: "kind",
    label: "Kind",
    icon: <ShapesIcon aria-hidden />,
    disabledReason: restrictions.kind,
    options: ticketLanes("kind", [
      {
        lanes: [
          ...configuredKinds.map((configured) => ({
            value: configured.id,
            label: configured.name,
          })),
          { value: "", no_value: true },
        ],
      },
    ]).map((lane) => ({
      id: lane.value,
      label: ticketLaneLabel("kind", lane),
      checked: kind === lane.value,
    })),
  };
  const priorityCategory: FilterMenuCategory = {
    id: "priority",
    label: "Priority",
    icon: <TicketPriorityIcon priority={2} />,
    disabledReason: restrictions.priority,
    options: [1, 2, 3, 4, 0].map((level) => ({
      id: String(level),
      label: TICKET_PRIORITY_NAMES[level],
      icon: <TicketPriorityIcon priority={level} />,
      checked: priorities?.includes(level) ?? false,
    })),
  };
  const owners = [
    ...new Set([
      viewerId,
      ...(ownerCandidatesAvailable
        ? (people.data?.pages.flatMap((page) => page.data.map((person) => person.user_id)) ?? [])
        : []),
      ...ownerIds,
      "",
    ]),
  ];
  const owner: FilterMenuCategory = {
    id: "owner",
    disabledReason: restrictions.owner,
    label: "Owner",
    icon: <UserRoundIcon aria-hidden />,
    options: owners.map((id) => ({
      id,
      label: id === "" ? "No owner" : id === viewerId ? "Yours" : personName(id),
      ariaLabel: id === viewerId || id === "" ? undefined : `${personName(id)} ${id}`,
      icon:
        id === "" ? (
          <UserRoundIcon aria-hidden />
        ) : (
          <FactoryAvatar name={personName(id)} colorKey={id} />
        ),
      checked: ownerIds.includes(id),
      disabled: ownerIds.length >= 100 && !ownerIds.includes(id),
    })),
    note: ownerCandidatesAvailable &&
      (people.isFetching || people.isError || people.hasNextPage) && (
        <>
          {people.isFetching && <span role="status">Loading owners…</span>}
          {people.isError ? (
            <>
              <p role="alert">Couldn’t load owners: {writeErrorMessage(people.error)}</p>
              <DropdownMenuItem
                disabled={people.isFetching}
                onSelect={(event) => {
                  event.preventDefault();
                  void (people.isFetchNextPageError ? people.fetchNextPage() : people.refetch());
                }}
              >
                Retry owners
              </DropdownMenuItem>
            </>
          ) : (
            people.hasNextPage && (
              <DropdownMenuItem
                disabled={people.isFetching}
                onSelect={(event) => {
                  event.preventDefault();
                  void people.fetchNextPage();
                }}
              >
                More owners
              </DropdownMenuItem>
            )
          )}
        </>
      ),
  };
  const action: FilterMenuCategory = {
    id: "needs",
    label: "Ticket action",
    icon: <HandIcon aria-hidden />,
    options: [
      { id: "you", label: "Needs you", checked: needs === "you" },
      {
        id: "input",
        label: "Needs input",
        checked: needs === "input",
        labelClassName: needs === "input" ? "text-warning-strong" : undefined,
      },
    ],
  };
  const toggle: FilterMenuToggle = (category, option) => {
    if (category === owner.id)
      onOwnerChange(
        ownerIds.includes(option) ? ownerIds.filter((id) => id !== option) : [...ownerIds, option],
      );
    else if (category === "priority") {
      const level = Number(option);
      const selected = priorities?.includes(level)
        ? priorities.filter((item) => item !== level)
        : [...(priorities ?? []), level];
      onPriorityChange(selected.length > 0 ? selected.toSorted() : undefined);
    } else if (category === "kind") onKindChange(kind === option ? undefined : option);
    // The server takes one ask filter, so picking the other replaces it.
    else onNeedsChange(needs === option ? undefined : (option as TicketNeeds));
  };
  return (
    <FilterMenu
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (
          next &&
          ownerAvailable &&
          !restrictions.owner &&
          ownerCandidatesAvailable &&
          !people.data &&
          !people.isFetching
        ) {
          void people.refetch();
        }
      }}
      categories={[
        ...(ownerAvailable ? [owner] : []),
        action,
        priorityCategory,
        ...(kindAvailable ? [kindCategory] : []),
      ]}
      onToggle={toggle}
      // A phone has no room for a submenu beside the menu.
      inline={phone}
      onClear={() => {
        onNeedsChange(undefined);
        onOwnerChange([]);
        onKindChange(undefined);
        onPriorityChange(undefined);
      }}
      trigger={
        <TicketFilterButton
          applied={
            (needs ? 1 : 0) +
            ownerIds.length +
            (kind !== undefined ? 1 : 0) +
            (priorities?.length ?? 0)
          }
        />
      }
    />
  );
}

/** Pressed with a count while any filter applies. */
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
        applied ? BOARD_MENU_TRIGGER_ON_CLASS : BOARD_MENU_TRIGGER_OFF_CLASS,
        "cursor-pointer data-[state=open]:bg-accent data-[state=open]:text-foreground",
        className,
      )}
      {...props}
    >
      <ListFilterIcon className="size-3.5" aria-hidden />
      <span>Filter</span>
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
