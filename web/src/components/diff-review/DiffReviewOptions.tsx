// The toolbar's "Diff options": the view settings (layout, file order, whitespace, wrapping) in
// one panel, each run through the same command ⌘K offers, so the two can't drift apart. A narrow
// review instead gathers its filters and view toggles into a menu here, so they leave the toolbar.

import {
  type ComponentPropsWithoutRef,
  Fragment,
  forwardRef,
  type ReactNode,
  type Ref,
  useId,
  useState,
} from "react";
import {
  ArrowDownAZIcon,
  ArrowDownWideNarrowIcon,
  Columns2Icon,
  type LucideIcon,
  PilcrowIcon,
  Rows2Icon,
  SlidersHorizontalIcon,
  WrapTextIcon,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { RadioGroupSegment, RadioGroupSegmented } from "@/components/ui/radio-group";
import { Separator } from "@/components/ui/separator";
import { Switch } from "@/components/ui/switch";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import {
  type DiffReviewCommand,
  type DiffReviewSetting,
  HIDE_WHITESPACE_SETTING_LABEL,
  WRAP_LINES_SETTING_LABEL,
} from "./diffReviewCommands";

export const DIFF_OPTIONS_LABEL = "Diff options";

const NO_VIEWS: readonly DiffReviewCommand[] = [];

/** The filter menu's rows, shown first; `open` opens the menu on them, as ⌘K's filter command asks. */
export interface DiffOptionsFilter {
  command: DiffReviewCommand;
  items: ReactNode;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

/** The view settings' panel, or a narrow review's menu of its filters, toggles and settings. */
export function DiffReviewOptions({
  layout,
  whitespace,
  sort,
  wrap,
  views = NO_VIEWS,
  filter,
  triggerRef,
  gathered = false,
}: {
  /** Unified or split; a gathered menu lists it among `views` instead. */
  layout?: DiffReviewCommand;
  /** Hiding whitespace changes; a gathered menu lists it among `views` instead. */
  whitespace?: DiffReviewCommand;
  sort: DiffReviewCommand | undefined;
  wrap: DiffReviewCommand | undefined;
  /** View toggles that have no button of their own; each keeps the menu open to show its state. */
  views?: readonly DiffReviewCommand[];
  filter?: DiffOptionsFilter;
  triggerRef?: Ref<HTMLButtonElement>;
  /** Holds a narrow toolbar's filters and toggles, so it lights up while one of them is on. */
  gathered?: boolean;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  if (!gathered) {
    return (
      <DiffOptionsPanel
        layout={layout}
        whitespace={whitespace}
        sort={sort}
        wrap={wrap}
        triggerRef={triggerRef}
      />
    );
  }
  const sorting = sort?.setting;
  const sections: { key: string; rows: ReactNode }[] = [];
  if (filter) sections.push({ key: "filter", rows: filter.items });
  if (views.length > 0) {
    sections.push({
      key: "views",
      rows: views.map((command) => (
        <DropdownMenuItem
          key={command.id}
          disabled={command.unavailableReason !== undefined}
          onSelect={(event) => {
            if (command.pressed !== undefined) event.preventDefault();
            command.run();
          }}
        >
          <command.icon />
          {command.label}
        </DropdownMenuItem>
      )),
    });
  }
  if (sorting) {
    sections.push({
      key: "sort",
      rows: (
        <>
          <DropdownMenuLabel>Sort files</DropdownMenuLabel>
          <DropdownMenuRadioGroup value={sorting.current} onValueChange={sorting.choose}>
            {sorting.choices.map((choice) => (
              <DropdownMenuRadioItem key={choice.value} value={choice.value}>
                {choice.label}
              </DropdownMenuRadioItem>
            ))}
          </DropdownMenuRadioGroup>
        </>
      ),
    });
  }
  if (wrap) {
    sections.push({
      key: "wrap",
      rows: (
        <DropdownMenuCheckboxItem
          checked={wrap.pressed ?? false}
          onCheckedChange={(checked) => {
            if (checked !== wrap.pressed) wrap.run();
          }}
        >
          {WRAP_LINES_SETTING_LABEL}
        </DropdownMenuCheckboxItem>
      ),
    });
  }
  if (sections.length === 0) return null;
  // Lit while a choice gathered here hides files or changes how they show.
  const active =
    filter?.command.pressed === true ||
    views.some((command) => command.pressed) ||
    wrap?.pressed === true;
  return (
    <DropdownMenu
      open={menuOpen || filter?.open === true}
      onOpenChange={(open) => {
        setMenuOpen(open);
        if (!open) filter?.onOpenChange(false);
      }}
    >
      <Tooltip>
        <TooltipTrigger asChild>
          <DropdownMenuTrigger asChild>
            <OptionsButton ref={triggerRef} active={active} />
          </DropdownMenuTrigger>
        </TooltipTrigger>
        <TooltipContent>{DIFF_OPTIONS_LABEL}</TooltipContent>
      </Tooltip>
      <DropdownMenuContent
        align="end"
        aria-label={DIFF_OPTIONS_LABEL}
        className={filter ? "w-64" : "w-56"}
      >
        {sections.map((section, index) => (
          <Fragment key={section.key}>
            {index > 0 && <DropdownMenuSeparator />}
            {section.rows}
          </Fragment>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

// forwardRef, as Button's: a tooltip or menu trigger passes its ref through `asChild`.
const OptionsButton = forwardRef<
  HTMLButtonElement,
  ComponentPropsWithoutRef<typeof Button> & { active?: boolean }
>(({ active = false, className, ...props }, ref) => (
  // The trigger's own open state stays off `data-state`, which marks an active choice here.
  <Button
    {...props}
    ref={ref}
    type="button"
    variant="ghost"
    size="icon-sm"
    aria-label={DIFF_OPTIONS_LABEL}
    data-state={active ? "on" : "off"}
    className={cn("data-[state=on]:bg-accent data-[state=on]:text-accent-foreground", className)}
  >
    <SlidersHorizontalIcon />
  </Button>
));
OptionsButton.displayName = "OptionsButton";

/** Each choice's icon in the panel's segmented controls, by setting value. */
const CHOICE_ICONS: Record<string, LucideIcon> = {
  unified: Rows2Icon,
  split: Columns2Icon,
  path: ArrowDownAZIcon,
  size: ArrowDownWideNarrowIcon,
};

/** The view settings as a panel: a segmented control per choice, a switch per toggle. */
function DiffOptionsPanel({
  layout,
  whitespace,
  sort,
  wrap,
  triggerRef,
}: {
  layout?: DiffReviewCommand;
  whitespace?: DiffReviewCommand;
  sort?: DiffReviewCommand;
  wrap?: DiffReviewCommand;
  triggerRef?: Ref<HTMLButtonElement>;
}) {
  const choices = [layout, sort].filter((command) => command?.setting !== undefined);
  const toggles = [
    whitespace && { command: whitespace, label: HIDE_WHITESPACE_SETTING_LABEL, icon: PilcrowIcon },
    wrap && { command: wrap, label: WRAP_LINES_SETTING_LABEL, icon: WrapTextIcon },
  ].filter((toggle) => toggle !== undefined);
  if (choices.length === 0 && toggles.length === 0) return null;
  return (
    <Popover>
      <Tooltip>
        <TooltipTrigger asChild>
          <PopoverTrigger asChild>
            <OptionsButton ref={triggerRef} />
          </PopoverTrigger>
        </TooltipTrigger>
        <TooltipContent>{DIFF_OPTIONS_LABEL}</TooltipContent>
      </Tooltip>
      <PopoverContent align="end" aria-label={DIFF_OPTIONS_LABEL} className="w-72 gap-3 p-3">
        {choices.map(
          (command) =>
            command?.setting && (
              <SegmentedSetting key={command.id} command={command} setting={command.setting} />
            ),
        )}
        {choices.length > 0 && toggles.length > 0 && <Separator className="-mx-3 w-auto!" />}
        {toggles.length > 0 && (
          <div className="flex flex-col gap-1">
            {toggles.map((toggle) => (
              <SwitchSetting key={toggle.command.id} {...toggle} />
            ))}
          </div>
        )}
      </PopoverContent>
    </Popover>
  );
}

function SegmentedSetting({
  command,
  setting,
}: {
  command: DiffReviewCommand;
  setting: DiffReviewSetting;
}) {
  const labelId = useId();
  return (
    <div className="flex flex-col gap-1.5">
      <span id={labelId} className="text-xs font-medium text-muted-foreground">
        {setting.label}
      </span>
      <RadioGroupSegmented
        aria-labelledby={labelId}
        value={setting.current}
        onValueChange={setting.choose}
        disabled={command.unavailableReason !== undefined}
      >
        {setting.choices.map((choice) => {
          const Icon = CHOICE_ICONS[choice.value];
          return (
            <RadioGroupSegment
              key={choice.value}
              value={choice.value}
              aria-label={choice.label}
              title={choice.shortLabel && choice.label}
            >
              {Icon && <Icon aria-hidden />}
              <span className="truncate">{choice.shortLabel ?? choice.label}</span>
            </RadioGroupSegment>
          );
        })}
      </RadioGroupSegmented>
      {command.unavailableReason && (
        <span className="text-xs text-muted-foreground">{command.unavailableReason}</span>
      )}
    </div>
  );
}

/** A toggle command as a switch: on while it's pressed, and running it flips it. */
function SwitchSetting({
  command,
  label,
  icon: Icon,
}: {
  command: DiffReviewCommand;
  label: string;
  icon: LucideIcon;
}) {
  const switchId = useId();
  const disabled = command.unavailableReason !== undefined;
  return (
    <label
      htmlFor={switchId}
      title={command.unavailableReason}
      className="-mx-1.5 flex cursor-pointer items-center gap-2.5 rounded-md px-1.5 py-1.5 hover:bg-muted/60 has-disabled:cursor-not-allowed has-disabled:opacity-50 has-disabled:hover:bg-transparent"
    >
      <Icon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
      <span className="flex-1">{label}</span>
      <Switch
        id={switchId}
        checked={command.pressed ?? false}
        disabled={disabled}
        onCheckedChange={(checked) => {
          if (checked !== (command.pressed ?? false)) command.run();
        }}
      />
    </label>
  );
}
