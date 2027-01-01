import {
  forwardRef,
  useEffect,
  useId,
  useRef,
  useState,
  type ComponentPropsWithoutRef,
  type ReactNode,
} from "react";
import {
  ChevronDownIcon,
  FolderIcon,
  GitForkIcon,
  HandIcon,
  LaptopIcon,
  Loader2Icon,
  MonitorCloudIcon,
} from "lucide-react";
import { KeyboardShortcutTooltip } from "@/components/KeyboardShortcut";
import { Button } from "@/components/ui/button";
import { MobileHeaderButton } from "@/shell/MobileHeaderButton";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { useMenuGuardedTooltip } from "@/hooks/useMenuGuardedTooltip";
import { cn } from "@/lib/utils";
import { permissionModeConcept } from "@/lib/nativeHarnessModes";
import {
  COMPOSER_COLLAPSED_LABEL_CLASS,
  COMPOSER_CONTENT_INSET_CLASS,
  COMPOSER_TRAY_INSET_CLASS,
  COMPOSER_WORKSPACE_COLLAPSED_LABEL_CLASS,
  useCollapsedWorkspaceLabels,
} from "./ChatComposer";

/**
 * The workspace tray docked above the composer card. A tray nests inside the
 * card's outer edges by the shared inset rather than sharing its border box
 * (see the layout contract in ChatComposer); its chips sit on the card's
 * content inset line via the shared content inset; a chip's box starts there, and its
 * own px-1 keeps the glyph off the edge.
 */
export function ComposerWorkspaceBar({
  className,
  children,
  trailingContent,
  ...props
}: ComponentPropsWithoutRef<"div"> & { trailingContent?: ReactNode }) {
  const barRef = useRef<HTMLDivElement>(null);
  useCollapsedWorkspaceLabels(barRef);
  return (
    <div
      ref={barRef}
      className={cn(
        "composer-context-bar group/composer-workspace relative z-0 -mb-px flex h-7 mobile-app:h-auto mobile-app:flex-wrap min-w-0 items-center gap-0.5 rounded-t-2xl border border-b-0 border-border py-0.5 md:h-[37px] md:gap-2 md:py-1.5",
        COMPOSER_CONTENT_INSET_CLASS,
        COMPOSER_TRAY_INSET_CLASS,
        className,
      )}
      {...props}
    >
      {children}
      {trailingContent}
    </div>
  );
}

/**
 * Tooltip text only reaches assistive tech while the tooltip is open, so text
 * that adds to the accessible name also gets a persistent hidden description.
 */
export function useTooltipDescription(name: string | undefined, details: ReactNode) {
  const id = useId();
  if (typeof details !== "string" || details === name) {
    return { describedBy: undefined, description: null };
  }
  return {
    describedBy: id,
    description: (
      <span id={id} className="sr-only">
        {details}
      </span>
    ),
  };
}

export const ComposerWorkspaceTrigger = forwardRef<
  HTMLButtonElement,
  ComponentPropsWithoutRef<"button"> & {
    kind: "directory" | "worktree";
    label: string;
    icon?: ReactNode;
    /** Hide the visible label; it stays the accessible name. */
    iconOnly?: boolean;
    /** Hover details, e.g. the full path; hidden while its menu is open. */
    tooltip: ReactNode;
    menuOpen: boolean;
  }
>(function ComposerWorkspaceTrigger(
  { kind, label, icon, iconOnly = false, tooltip, menuOpen, className, ...props },
  ref,
) {
  const Icon = kind === "directory" ? FolderIcon : GitForkIcon;
  const { describedBy, description } = useTooltipDescription(props["aria-label"] ?? label, tooltip);
  return (
    <ComposerMenuTooltip
      menuOpen={menuOpen}
      content={tooltip}
      // The wrapper is the bar's flex item, so it carries the width cap.
      className="max-w-[calc(50%-0.25rem)]"
      contentClassName="max-w-[min(36rem,calc(100vw-2rem))] break-all max-md:hidden"
    >
      <button
        ref={ref}
        type="button"
        // Icon-only while the bar is collapsed, so the label is the name.
        aria-label={label}
        aria-describedby={describedBy}
        className={cn(
          "relative inline-flex h-6 min-w-10 mobile-touch-target mobile-app:h-auto max-w-full cursor-pointer items-center gap-1 rounded-md border border-transparent bg-transparent px-1 text-xs leading-4 font-normal text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:cursor-default disabled:opacity-50 md:min-w-11",
          className,
        )}
        {...props}
      >
        {icon ?? <Icon className="size-3.5 shrink-0" />}
        {!iconOnly && (
          <span
            data-workspace-collapse-label=""
            className={cn("min-w-0 truncate text-left", COMPOSER_WORKSPACE_COLLAPSED_LABEL_CLASS)}
          >
            {label}
          </span>
        )}
        <ChevronDownIcon className="size-3 shrink-0 opacity-60" />
      </button>
      {description}
    </ComposerMenuTooltip>
  );
});

export type HostStatusDotStatus = "online" | "offline" | "unknown" | "starting";

const HOST_RING_CLASS = "border-[1.5px] border-muted-foreground";

const HOST_STATUS_DOT_CLASS: Record<HostStatusDotStatus, string> = {
  online: "bg-success",
  offline: HOST_RING_CLASS,
  unknown: HOST_RING_CLASS,
  // The ring's gap keeps "starting" distinct when motion is reduced.
  starting: `${HOST_RING_CLASS} border-t-transparent animate-spin motion-reduce:animate-none`,
};

/**
 * Host liveness dot shared by the composer's host chip and its host menu, so
 * the two agree: a ring while not running, a spinning ring while starting,
 * and a filled green dot once online.
 */
export function HostStatusDot({
  status,
  testId,
}: {
  status: HostStatusDotStatus;
  testId?: string;
}) {
  return (
    <span
      aria-hidden
      data-status={status}
      className={cn("size-2 shrink-0 rounded-full", HOST_STATUS_DOT_CLASS[status])}
      data-testid={testId}
    />
  );
}

export const ComposerHostTrigger = forwardRef<
  HTMLButtonElement,
  ComponentPropsWithoutRef<"button"> & {
    label: string;
    status?: HostStatusDotStatus;
    cloud?: boolean;
    appearance?: "composer" | "header";
    testIdPrefix?: string;
  }
>(function ComposerHostTrigger(
  {
    label,
    status,
    cloud = false,
    appearance = "composer",
    testIdPrefix = "composer",
    className,
    ...props
  },
  ref,
) {
  const Icon = cloud ? MonitorCloudIcon : LaptopIcon;
  const Trigger = appearance === "header" ? MobileHeaderButton : "button";
  return (
    <Trigger
      {...(appearance === "header" ? { glass: false } : {})}
      ref={ref}
      type="button"
      aria-label={label}
      className={cn(
        "flex h-8 mobile-touch-target w-11 shrink-0 cursor-pointer items-center justify-center gap-0.5 rounded-lg bg-transparent pl-1 pr-2 text-muted-foreground transition-colors data-[state=open]:bg-muted data-[state=open]:text-foreground disabled:cursor-default disabled:opacity-50 md:h-7",
        appearance === "composer" &&
          "enabled:hover:bg-muted/70 enabled:hover:text-foreground dark:enabled:hover:bg-muted/50",
        // Plain hover here, so the mobile header button's transparent hover still wins.
        appearance === "header" &&
          "hover:bg-muted/70 hover:text-foreground dark:hover:bg-muted/50 max-md:data-[state=open]:bg-transparent max-md:focus:bg-transparent max-md:focus-visible:ring-0",
        className,
      )}
      {...props}
    >
      <span className="flex items-center">
        {status && (
          <span className="flex size-4 shrink-0 items-center justify-center">
            <HostStatusDot status={status} testId={`${testIdPrefix}-host-status`} />
          </span>
        )}
        <Icon
          className={cn("size-4 shrink-0", appearance === "header" && "size-5")}
          data-testid={`${testIdPrefix}-host-icon`}
        />
      </span>
    </Trigger>
  );
});

export function ComposerPermissionPicker({
  label,
  value,
  harness,
  selectedValue,
  options,
  disabled = false,
  disabledReason,
  iconOnly = false,
  loading = false,
  interactiveWhileLoading = false,
  shortcut,
  onSelect,
  testIdPrefix = "composer",
  openNonce = 0,
}: {
  label: string;
  value: string;
  harness?: string | null;
  selectedValue?: string | null;
  /** A disabled option is greyed out, with its description shown as the reason. */
  options: readonly { value: string; label: string; disabled?: boolean; description?: string }[];
  disabled?: boolean;
  /** Hover text explaining why the picker is disabled. */
  disabledReason?: string;
  /** Hide the visible value; it stays in the accessible name. */
  iconOnly?: boolean;
  loading?: boolean;
  interactiveWhileLoading?: boolean;
  /** Key chord shown in the hover tooltip; omit when the chord is unbound. */
  shortcut?: readonly string[];
  onSelect: (value: string) => void;
  testIdPrefix?: string;
  /** Opens the menu each time this changes to a new nonzero value. */
  openNonce?: number;
}) {
  const inert = disabled || (loading && !interactiveWhileLoading);
  const [open, setOpen] = useState(false);
  const appliedOpenNonce = useRef(openNonce);
  useEffect(() => {
    if (!openNonce || openNonce === appliedOpenNonce.current) return;
    appliedOpenNonce.current = openNonce;
    if (!inert) setOpen(true);
  }, [openNonce, inert]);
  return (
    <DropdownMenu open={open} onOpenChange={setOpen}>
      {/* The wrapper takes the hover: a disabled button may not emit pointer events. */}
      <KeyboardShortcutTooltip
        label={disabled && disabledReason ? disabledReason : `${label}: ${value}`}
        keys={shortcut}
      >
        <span className="flex min-w-0">
          <DropdownMenuTrigger asChild disabled={inert}>
            <button
              type="button"
              disabled={inert}
              aria-busy={loading || undefined}
              className={cn(
                "flex h-8 mobile-touch-target mobile-app:h-auto min-w-0 w-auto cursor-pointer items-center justify-center gap-1 rounded-lg bg-transparent px-2 text-foreground transition-colors hover:bg-muted/70 dark:hover:bg-muted/50 disabled:pointer-events-none disabled:cursor-default disabled:opacity-50 md:h-7",
                loading && "disabled:opacity-100",
              )}
              aria-label={`${label}: ${value}`}
              data-testid={`${testIdPrefix}-permission-chip`}
              data-composer-action="permission"
              data-mobile-icon-button
              data-permission-concept={permissionModeConcept(harness, selectedValue)}
            >
              <HandIcon className="size-3 shrink-0" />
              {!iconOnly && (
                <span
                  data-composer-permission-label
                  className={cn(
                    "min-w-0 truncate text-ui font-normal",
                    COMPOSER_COLLAPSED_LABEL_CLASS,
                  )}
                >
                  {value}
                </span>
              )}
              <ChevronDownIcon className="size-4 shrink-0 opacity-60" />
            </button>
          </DropdownMenuTrigger>
        </span>
      </KeyboardShortcutTooltip>
      <DropdownMenuContent
        align="start"
        className="w-max min-w-[13.75rem] max-w-[calc(100vw-2rem)]"
        data-testid={`${testIdPrefix}-permission-menu`}
        onCloseAutoFocus={(event) => {
          // A closing animation must not steal focus from a newly opened menu.
          if (document.activeElement?.closest('[role="menu"][data-state="open"]')) {
            event.preventDefault();
          }
        }}
      >
        <div className="px-2 py-1 text-xs text-muted-foreground">{label}</div>
        <DropdownMenuRadioGroup value={selectedValue ?? undefined} onValueChange={onSelect}>
          {options.map((option) => (
            <DropdownMenuRadioItem
              key={option.value}
              value={option.value}
              data-testid={`${testIdPrefix}-permission-option-${option.value}`}
              data-permission-concept={permissionModeConcept(harness, option.value)}
              disabled={option.disabled}
              className="mobile-touch-target whitespace-normal break-words"
            >
              {option.disabled && option.description ? (
                <span className="flex flex-col">
                  <span>{option.label}</span>
                  <span className="text-xs text-muted-foreground">{option.description}</span>
                </span>
              ) : (
                option.label
              )}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/**
 * Label/value rows for a composer trigger's config tooltip. The bold key
 * separates each row's label from its value.
 */
export function ComposerConfigTooltipRows({
  rows,
}: {
  rows: readonly { label: string; value: string }[];
}) {
  return (
    <>
      {rows.map((row) => (
        <span key={row.label}>
          <span className="font-semibold">{row.label}:</span> {row.value}
        </span>
      ))}
    </>
  );
}

/**
 * Hover tooltip for a composer control that opens a menu. It stays hidden
 * while the menu is open and doesn't reopen as focus returns on close.
 */
export function ComposerMenuTooltip({
  menuOpen,
  content,
  variant = "default",
  testId,
  className,
  contentClassName,
  children,
}: {
  menuOpen: boolean;
  content: ReactNode;
  variant?: "default" | "session-info";
  testId?: string;
  /** Classes for the wrapper that receives the hover. */
  className?: string;
  /** Classes for the tooltip surface. */
  contentClassName?: string;
  children: ReactNode;
}) {
  const guardedTooltip = useMenuGuardedTooltip(menuOpen);
  return (
    <TooltipProvider>
      <Tooltip open={guardedTooltip.open} onOpenChange={guardedTooltip.onOpenChange}>
        <TooltipTrigger asChild>
          <span className={cn("flex min-w-0", className)} {...guardedTooltip.triggerProps}>
            {children}
          </span>
        </TooltipTrigger>
        <TooltipContent
          side="top"
          className={cn(
            "max-w-80 flex-col items-start gap-0.5 px-3 py-2",
            variant === "session-info" &&
              "w-64 max-w-[calc(100vw-2rem)] items-stretch rounded-lg bg-popover p-2.5 text-popover-foreground whitespace-normal shadow-menu ring-1 ring-foreground/10",
            contentClassName,
          )}
          data-testid={testId}
        >
          {content}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

export const ComposerHarnessTrigger = forwardRef<
  HTMLButtonElement,
  Omit<ComponentPropsWithoutRef<typeof Button>, "children"> & {
    label: string;
    model: string;
    /** Agent name shown before the model, for an agent that runs on a harness. */
    agent?: string;
    loading?: boolean;
    pending?: boolean;
    effort?: string;
    icon?: ReactNode;
    testIdPrefix?: string;
    labelClassName?: string;
    appearance?: "composer" | "header";
  }
>(function ComposerHarnessTrigger(
  {
    label,
    model,
    agent,
    effort,
    icon,
    loading = false,
    pending = false,
    testIdPrefix = "composer",
    labelClassName,
    appearance = "composer",
    className,
    ...props
  },
  ref,
) {
  const Trigger = appearance === "header" ? MobileHeaderButton : Button;
  return (
    <Trigger
      {...(appearance === "header" ? { glass: false } : {})}
      ref={ref}
      type="button"
      variant="ghost"
      size="sm"
      aria-label={label}
      aria-busy={loading || undefined}
      className={cn(
        "h-auto min-h-8 mobile-touch-target min-w-0 w-auto max-w-full shrink gap-1 rounded-lg border-0 px-2 py-0 text-ui leading-5 font-normal text-muted-foreground hover:text-foreground md:min-h-7",
        className,
      )}
      {...props}
    >
      {icon}
      {loading && (
        <Loader2Icon
          role="status"
          className="size-3 shrink-0 animate-spin"
          aria-label="Loading model"
          data-testid={`${testIdPrefix}-model-loading`}
        />
      )}
      {pending && !loading && (
        <Loader2Icon
          className="size-3 shrink-0 animate-spin"
          aria-label="Model change pending"
          data-testid={`${testIdPrefix}-model-pending`}
        />
      )}
      {/* Without an icon the text is the only identification, so it stays put
          when the row collapses. */}
      <span
        className={cn(
          "inline-flex min-w-0 flex-nowrap items-baseline gap-1",
          icon != null && COMPOSER_COLLAPSED_LABEL_CLASS,
          labelClassName,
          appearance === "header" && "sr-only",
        )}
        data-testid={`${testIdPrefix}-agent-config-value`}
      >
        {agent && (
          <span
            className="min-w-0 shrink truncate text-left text-ui leading-5 font-medium text-foreground"
            title={agent}
            data-testid={`${testIdPrefix}-agent-name-value`}
          >
            {agent}
          </span>
        )}
        {model && (
          <span
            className={cn(
              "min-w-0 truncate text-left text-ui leading-5",
              agent ? "font-normal text-muted-foreground" : "font-medium text-foreground",
            )}
            title={model}
            data-testid={`${testIdPrefix}-agent-model-value`}
          >
            {model}
          </span>
        )}
        {effort && (
          <span
            className="shrink-0 text-ui leading-5 font-normal text-muted-foreground"
            data-testid={`${testIdPrefix}-agent-effort-value`}
          >
            {effort}
          </span>
        )}
      </span>
      {appearance !== "header" && <ChevronDownIcon className="size-4 shrink-0 opacity-60" />}
    </Trigger>
  );
});
