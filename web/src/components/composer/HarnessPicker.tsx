import {
  type ComponentProps,
  type KeyboardEvent,
  type ReactElement,
  type ReactNode,
  type SyntheticEvent,
  createContext,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { ChevronLeftIcon, ChevronRightIcon } from "lucide-react";
import { ComposerHarnessTrigger, ComposerMenuTooltip } from "./ComposerControls";
import {
  COMPOSER_HARNESS_MENU_SIZE,
  HARNESS_MENU_CLASS_NAME,
  HARNESS_MENU_ROW_CLASS_NAME,
  HarnessMenuRowContent,
} from "./HarnessMenuRow";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useFlyoutBoundary } from "@/hooks/useFlyoutBoundary";
import { cn } from "@/lib/utils";
import { ComposerConfigSections, type ComposerConfigSection } from "./ComposerConfigSections";

type TriggerProps = ComponentProps<typeof ComposerHarnessTrigger> & { "data-testid"?: string };
const ConfigFlyoutAlign = createContext<"start" | "end">("start");
const PickerInteractionContext = createContext<{
  pointerInteraction: boolean;
  showInitialSelection: boolean;
  onPointerInteraction: () => void;
  onKeyboardInteraction: () => void;
  closeMenu: () => void;
  flyoutBoundary: HTMLElement | undefined;
} | null>(null);

function usePickerInteraction() {
  const context = useContext(PickerInteractionContext);
  if (!context) throw new Error("Harness picker menus require a HarnessPicker");
  return context;
}

function useMenuInteractionProps(configOpen = false) {
  const interaction = usePickerInteraction();
  return {
    "data-input-method": interaction.pointerInteraction ? "pointer" : "keyboard",
    "data-initial-selection": interaction.showInitialSelection || undefined,
    onPointerEnter: interaction.onPointerInteraction,
    onPointerLeave: interaction.onPointerInteraction,
    onPointerOutCapture: (event: SyntheticEvent<HTMLElement>) => {
      if (event.currentTarget.dataset.state === "closed") event.preventDefault();
    },
    onPointerDownCapture: interaction.onPointerInteraction,
    onPointerMoveCapture: (event: SyntheticEvent<HTMLElement>) => {
      if (event.currentTarget.dataset.state === "closed") return event.preventDefault();
      interaction.onPointerInteraction();
      if (configOpen && event.currentTarget.contains(event.target as Node)) event.preventDefault();
    },
    onKeyDownCapture: (event: KeyboardEvent<HTMLElement>) => {
      interaction.onKeyboardInteraction();
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        interaction.closeMenu();
      }
    },
  };
}

function HarnessPickerContent({
  configOpen,
  menuOpen,
  onInitialSelectionFocus,
  onFocus,
  children,
  ...props
}: ComponentProps<typeof DropdownMenuContent> & {
  configOpen: boolean;
  menuOpen: boolean;
  onInitialSelectionFocus?: () => void;
  // ponytail: Radix forwards this callback but omits it from its dropdown types.
  onOpenAutoFocus?: (event: Event) => void;
}) {
  const interactionProps = useMenuInteractionProps(configOpen);
  const initialFocusHandled = useRef(false);
  const [menu, setMenu] = useState<HTMLDivElement | null>(null);
  const [opensAbove, setOpensAbove] = useState(props.side === "top");
  useLayoutEffect(() => {
    if (!menu) return;
    // Radix can flip the parent when the composer moves or the viewport resizes.
    const syncSide = () => setOpensAbove(menu.dataset.side === "top");
    syncSide();
    const observer = new MutationObserver(syncSide);
    observer.observe(menu, { attributes: true, attributeFilter: ["data-side"] });
    return () => observer.disconnect();
  }, [menu]);
  useEffect(() => {
    if (!menuOpen) initialFocusHandled.current = false;
  }, [menuOpen]);
  return (
    <DropdownMenuContent
      ref={setMenu}
      {...props}
      {...interactionProps}
      onFocus={(event) => {
        onFocus?.(event);
        if (
          event.defaultPrevented ||
          !menuOpen ||
          initialFocusHandled.current ||
          (event.target !== event.currentTarget && onInitialSelectionFocus == null)
        )
          return;
        initialFocusHandled.current = true;
        const content = event.currentTarget;
        const selected = Array.from(
          content.querySelectorAll<HTMLElement>(
            '[role="menuitem"][data-active="true"]:not([data-disabled]):not([aria-disabled="true"])',
          ),
        ).find((item) => item.closest('[role="menu"]') === content);
        if (!selected) return;
        selected.focus();
        // Keep Radix's entry-focus fallback from replacing the selected row.
        if (content.ownerDocument.activeElement === selected) event.preventDefault();
        onInitialSelectionFocus?.();
      }}
    >
      <ConfigFlyoutAlign.Provider value={opensAbove ? "end" : "start"}>
        {children}
      </ConfigFlyoutAlign.Provider>
    </DropdownMenuContent>
  );
}

function focusSelectedMenuItem(content: HTMLElement): void {
  const items = Array.from(
    content.querySelectorAll<HTMLElement>(
      '[role="menuitemcheckbox"]:not([data-disabled]), [role="menuitem"]:not([data-disabled]):not([aria-disabled="true"])',
    ),
  ).filter((item) => item.closest('[role="menu"]') === content);
  const selected =
    items.find(
      (item) => item.getAttribute("aria-checked") === "true" || item.dataset.active === "true",
    ) ?? items[0];
  selected?.focus();
}

export function HarnessPickerSubTrigger({
  onPointerLeave,
  ...props
}: ComponentProps<typeof DropdownMenuSubTrigger>) {
  return (
    <DropdownMenuSubTrigger
      {...props}
      onPointerLeave={(event) => {
        onPointerLeave?.(event);
        const target = event.relatedTarget;
        // Entering this trigger's own flyout is not leaving it, even when no grace area applies.
        if (
          target instanceof Element &&
          target.closest('[role="menu"]')?.getAttribute("aria-labelledby") ===
            event.currentTarget.id
        ) {
          event.preventDefault();
        }
      }}
    />
  );
}

export function HarnessPickerSubContent({
  focusSelected = false,
  onSelectedFocus,
  className,
  ...props
}: ComponentProps<typeof DropdownMenuSubContent> & {
  focusSelected?: boolean;
  onSelectedFocus?: () => void;
}) {
  const { flyoutBoundary } = usePickerInteraction();
  const interactionProps = useMenuInteractionProps();
  const [content, setContent] = useState<HTMLDivElement | null>(null);
  useLayoutEffect(() => {
    if (!focusSelected || !content) return;
    focusSelectedMenuItem(content);
    if (content.contains(content.ownerDocument.activeElement)) onSelectedFocus?.();
  }, [content, focusSelected, onSelectedFocus]);
  return (
    <DropdownMenuSubContent
      collisionBoundary={flyoutBoundary}
      // When neither side has room, slide back over the parent menu to stay inside the boundary.
      className={cn(
        "data-[side=left]:translate-x-[max(0px,calc(100%-var(--radix-dropdown-menu-content-available-width)))] data-[side=right]:translate-x-[min(0px,calc(var(--radix-dropdown-menu-content-available-width)-100%))]",
        className,
      )}
      {...props}
      {...interactionProps}
      ref={setContent}
    />
  );
}

function HarnessConfigFlyout(props: ComponentProps<typeof HarnessPickerSubContent>) {
  const align = useContext(ConfigFlyoutAlign);
  return (
    <HarnessPickerSubContent
      align={align}
      // The trigger row sits 9px inside the parent surface (8px padding and 1px border).
      alignOffset={-9}
      sideOffset={12}
      className="composer-agent-menu composer-agent-config-menu max-h-[min(clamp(20rem,40vh,36rem),var(--radix-dropdown-menu-content-available-height))] w-[13.75rem] max-w-[calc(100vw-2rem)] overflow-y-auto p-2"
      onFocusOutside={(event) => {
        if (event.target instanceof Element && event.target.getAttribute("role") === "menu")
          event.preventDefault();
      }}
      {...props}
    />
  );
}

function CyclePreview({ section, hint }: { section: ComposerConfigSection; hint?: string }) {
  const content = useRef<HTMLDivElement>(null);
  const selected = section.choices.find((choice) => choice.checked);
  useEffect(() => {
    content.current?.querySelector('[aria-checked="true"]')?.scrollIntoView?.({ block: "nearest" });
  }, [selected?.key]);
  return (
    <div ref={content} data-cycle-preview className="[&_[aria-checked=true]]:bg-muted">
      <span role="status" className="sr-only">
        {section.header}: {selected?.label}
      </span>
      <ComposerConfigSections models={section} browseModels={false} />
      {hint && (
        <div className="whitespace-normal px-2 py-1.5 text-xs text-muted-foreground">{hint}</div>
      )}
    </div>
  );
}

export function HarnessPicker({
  open,
  onOpenChange,
  modal = false,
  trigger,
  tooltip,
  tooltipTestId,
  tooltipVariant = "default",
  contentClassName,
  contentAlign = "end",
  contentSide = "top",
  contentSideOffset,
  testId,
  configOpen = false,
  onInitialSelectionFocus,
  cyclePreview,
  cyclePreviewHint,
  onDismissCyclePreview,
  children,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  modal?: boolean;
  trigger: TriggerProps;
  tooltip?: ReactNode;
  tooltipTestId?: string;
  tooltipVariant?: "default" | "session-info";
  contentClassName?: string;
  contentAlign?: "start" | "center" | "end";
  contentSide?: "top" | "bottom";
  contentSideOffset?: number;
  testId?: string;
  configOpen?: boolean;
  onInitialSelectionFocus?: () => void;
  cyclePreview?: ComposerConfigSection;
  cyclePreviewHint?: string;
  onDismissCyclePreview?: () => void;
  children: ReactNode;
}) {
  const previewOnly = cyclePreview !== undefined && !open;
  const menuOpen = open || previewOnly;
  const previewFocus = useRef<HTMLElement | null>(null);
  const previewActive = useRef(previewOnly);
  previewActive.current = previewOnly;
  const [setTriggerNode, flyoutBoundary] = useFlyoutBoundary();
  // Programmatic focus can retain :focus-visible during pointer-only interaction.
  const [pointerInteraction, setPointerInteraction] = useState(false);
  const [hasMenuInteraction, setHasMenuInteraction] = useState(false);
  useEffect(() => {
    if (!open) setHasMenuInteraction(false);
  }, [open]);
  useEffect(() => {
    if (open || !pointerInteraction) return;
    // Outside dismissal can leave focus elsewhere before Tab returns to the trigger.
    const onKeyDown = () => setPointerInteraction(false);
    document.addEventListener("keydown", onKeyDown, true);
    return () => document.removeEventListener("keydown", onKeyDown, true);
  }, [open, pointerInteraction]);
  const interaction = useMemo(
    () => ({
      pointerInteraction,
      showInitialSelection: open && pointerInteraction && !hasMenuInteraction,
      onPointerInteraction: () => {
        setPointerInteraction(true);
        setHasMenuInteraction(true);
      },
      onKeyboardInteraction: () => {
        setPointerInteraction(false);
        setHasMenuInteraction(true);
      },
      closeMenu: () => {
        onDismissCyclePreview?.();
        onOpenChange(false);
      },
      flyoutBoundary,
    }),
    [
      open,
      pointerInteraction,
      hasMenuInteraction,
      onOpenChange,
      onDismissCyclePreview,
      flyoutBoundary,
    ],
  );
  const menuTrigger = (
    <DropdownMenuTrigger asChild>
      <ComposerHarnessTrigger
        {...trigger}
        ref={setTriggerNode}
        data-pointer-interaction={pointerInteraction || undefined}
        className={cn("data-[pointer-interaction=true]:focus-visible:ring-0", trigger.className)}
        onPointerDownCapture={(event) => {
          setPointerInteraction(true);
          trigger.onPointerDownCapture?.(event);
          if (previewOnly && !trigger.disabled && event.button === 0 && !event.ctrlKey) {
            event.preventDefault();
            onDismissCyclePreview?.();
            onOpenChange(true);
          }
        }}
        onPointerMoveCapture={(event) => {
          if (open) setPointerInteraction(true);
          trigger.onPointerMoveCapture?.(event);
        }}
        onKeyDownCapture={(event) => {
          setPointerInteraction(false);
          trigger.onKeyDownCapture?.(event);
          if (previewOnly && !trigger.disabled && ["Enter", " ", "ArrowDown"].includes(event.key)) {
            event.preventDefault();
            onDismissCyclePreview?.();
            onOpenChange(true);
          }
        }}
        onBlur={(event) => {
          if (!open) setPointerInteraction(false);
          trigger.onBlur?.(event);
        }}
      />
    </DropdownMenuTrigger>
  );
  return (
    <PickerInteractionContext.Provider value={interaction}>
      <DropdownMenu
        open={menuOpen}
        onOpenChange={(next) => {
          onDismissCyclePreview?.();
          if (!next || !trigger.disabled) {
            if (next) setHasMenuInteraction(false);
            onOpenChange(next);
          }
        }}
        modal={previewOnly ? false : modal}
      >
        {tooltip == null ? (
          menuTrigger
        ) : (
          <ComposerMenuTooltip
            menuOpen={menuOpen}
            content={tooltip}
            variant={tooltipVariant}
            testId={tooltipTestId}
          >
            {menuTrigger}
          </ComposerMenuTooltip>
        )}
        <HarnessPickerContent
          key={previewOnly ? "preview" : "menu"}
          configOpen={configOpen}
          menuOpen={menuOpen}
          side={contentSide}
          sideOffset={contentSideOffset}
          align={contentAlign}
          collisionPadding={12}
          avoidCollisions
          className={cn(HARNESS_MENU_CLASS_NAME, COMPOSER_HARNESS_MENU_SIZE, contentClassName)}
          data-testid={testId}
          onPointerDownOutside={interaction.onPointerInteraction}
          onInitialSelectionFocus={previewOnly ? undefined : onInitialSelectionFocus}
          onOpenAutoFocus={(event) => {
            if (!previewOnly) return;
            previewFocus.current =
              document.activeElement instanceof HTMLElement ? document.activeElement : null;
            event.preventDefault();
          }}
          onCloseAutoFocus={(event) => {
            // A previous menu's delayed cleanup must not steal preview focus.
            if (!previewOnly) {
              if (previewActive.current) event.preventDefault();
              return;
            }
            event.preventDefault();
            if (
              document.activeElement === document.body ||
              document.activeElement?.closest("[data-cycle-preview]")
            )
              previewFocus.current?.focus();
          }}
          onEscapeKeyDown={(event) => {
            if (!previewOnly) return;
            event.preventDefault();
            event.stopPropagation();
            onDismissCyclePreview?.();
          }}
        >
          {previewOnly ? <CyclePreview section={cyclePreview} hint={cyclePreviewHint} /> : children}
        </HarnessPickerContent>
      </DropdownMenu>
    </PickerInteractionContext.Provider>
  );
}

export function HarnessPickerEntry({
  open,
  onOpenChange,
  onSelect,
  configContent,
  editable = true,
  isMobile = false,
  disabled,
  tooltip,
  tooltipTestId,
  testId,
  configTestId,
  editTestId,
  focusConfig = false,
  onConfigFocused,
  ...row
}: ComponentProps<typeof HarnessMenuRowContent> & {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSelect?: () => void;
  configContent?: ReactNode;
  editable?: boolean;
  isMobile?: boolean;
  disabled?: boolean;
  tooltip?: ReactNode;
  tooltipTestId?: string;
  testId?: string;
  configTestId?: string;
  editTestId?: string;
  focusConfig?: boolean;
  onConfigFocused?: () => void;
}) {
  const { pointerInteraction, showInitialSelection, closeMenu } = usePickerInteraction();
  const allowConfigOpen = useRef(false);
  const showDetails = open || (showInitialSelection && row.active);
  const selectAndClose = () => {
    onSelect?.();
    closeMenu();
  };
  const isEditTarget = (target: EventTarget) =>
    target instanceof Element && target.closest("[data-harness-edit]") !== null;
  const rowProps = {
    className: cn(
      "composer-agent-select mobile-touch-target min-w-0 flex-1 [&>svg]:hidden",
      disabled && "cursor-not-allowed opacity-60",
    ),
    "data-testid": testId,
    "data-active": row.active ? "true" : undefined,
    "aria-label": row.label,
    "aria-disabled": disabled || undefined,
    "aria-description": editable
      ? "Enter to select; Right Arrow to edit configuration."
      : undefined,
    textValue: row.label,
  };
  const content = (
    <>
      <HarnessMenuRowContent
        {...row}
        showDetails={showDetails}
        keyboardNavigation={!pointerInteraction}
      />
      {editable && (
        <span
          data-harness-edit=""
          data-testid={editTestId}
          aria-hidden="true"
          className={cn(
            "composer-agent-edit mobile-touch-target mobile-app:justify-center flex h-8 shrink-0 cursor-pointer items-center text-xs text-muted-foreground underline-offset-2 hover:text-foreground hover:underline",
            row.active || showDetails || isMobile
              ? "opacity-100"
              : cn(
                  "opacity-0",
                  pointerInteraction
                    ? "group-hover/agent:opacity-100"
                    : "group-focus-within/agent:opacity-100",
                ),
          )}
        >
          Edit
        </span>
      )}
    </>
  );
  const withTooltip = (trigger: ReactElement) =>
    disabled && tooltip != null ? (
      <Tooltip>
        <TooltipTrigger asChild>
          <span className="flex min-w-0 flex-1">{trigger}</span>
        </TooltipTrigger>
        <TooltipContent
          className="w-64 max-w-[calc(100vw-2rem)] flex-col items-stretch rounded-lg bg-popover p-2.5 text-popover-foreground whitespace-normal shadow-menu ring-1 ring-foreground/10"
          data-testid={tooltipTestId}
        >
          <span className="text-xs leading-5 text-popover-foreground">{tooltip}</span>
        </TooltipContent>
      </Tooltip>
    ) : (
      trigger
    );
  return (
    <div
      className={HARNESS_MENU_ROW_CLASS_NAME}
      data-harness-menu-row=""
      data-active={row.active ? "true" : undefined}
      data-disabled={disabled ? "" : undefined}
    >
      {editable && !isMobile ? (
        <DropdownMenuSub
          open={open}
          onOpenChange={(next) => {
            // Let Radix handle grace-aware hover focus, but open config only on explicit intent.
            if (!next || allowConfigOpen.current) onOpenChange(next);
            allowConfigOpen.current = false;
          }}
        >
          {withTooltip(
            <DropdownMenuSubTrigger
              {...rowProps}
              onPointerMove={() => {
                allowConfigOpen.current = false;
              }}
              onClick={(event) => {
                if (disabled) {
                  event.preventDefault();
                } else if (isEditTarget(event.target)) {
                  if (open) {
                    event.preventDefault();
                    onOpenChange(false);
                  } else {
                    allowConfigOpen.current = true;
                  }
                } else {
                  event.preventDefault();
                  selectAndClose();
                }
              }}
              onKeyDown={(event) => {
                if (event.target !== event.currentTarget) return;
                if (disabled) event.preventDefault();
                else if (event.key === "Enter" || event.key === " ") {
                  event.preventDefault();
                  selectAndClose();
                } else if (event.key === "ArrowRight") {
                  allowConfigOpen.current = !open;
                }
              }}
            >
              {content}
            </DropdownMenuSubTrigger>,
          )}
          <HarnessConfigFlyout
            focusSelected={focusConfig}
            onSelectedFocus={onConfigFocused}
            data-testid={configTestId}
          >
            {configContent}
          </HarnessConfigFlyout>
        </DropdownMenuSub>
      ) : (
        withTooltip(
          <DropdownMenuItem
            {...rowProps}
            onSelect={(event) => {
              if (disabled) event.preventDefault();
              else onSelect?.();
            }}
            onClick={(event) => {
              if (disabled) {
                event.preventDefault();
              } else if (editable && isEditTarget(event.target)) {
                event.preventDefault();
                onOpenChange(true);
              }
            }}
            onKeyDown={(event) => {
              if (
                editable &&
                !disabled &&
                event.target === event.currentTarget &&
                event.key === "ArrowRight"
              ) {
                event.preventDefault();
                onOpenChange(true);
              }
            }}
          >
            {content}
          </DropdownMenuItem>,
        )
      )}
    </div>
  );
}

export function HarnessPickerConfigRow({
  label,
  value,
  open,
  onOpenChange,
  isMobile,
  disabled,
  testId,
  valueTestId,
  configTestId,
  children,
}: {
  label: string;
  value: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  isMobile: boolean;
  disabled?: boolean;
  testId: string;
  valueTestId?: string;
  configTestId: string;
  children: ReactNode;
}) {
  const content = (
    <>
      <span className="flex-1">{label}</span>
      <span
        className="truncate text-right text-muted-foreground"
        data-testid={valueTestId}
        title={value}
      >
        {value}
      </span>
    </>
  );
  const rowProps = {
    className:
      "mobile-touch-target min-h-8 cursor-pointer rounded-lg px-2 text-13 data-disabled:pointer-events-none data-disabled:cursor-default data-disabled:opacity-50",
    "data-testid": testId,
    "aria-label": `${label}: ${value}`,
    textValue: label,
    disabled,
  };
  if (isMobile) {
    return (
      <DropdownMenuItem
        {...rowProps}
        onSelect={(event) => {
          event.preventDefault();
          onOpenChange(true);
        }}
      >
        {content}
        <ChevronRightIcon className="size-4" />
      </DropdownMenuItem>
    );
  }
  return (
    <DropdownMenuSub open={open} onOpenChange={onOpenChange}>
      <DropdownMenuSubTrigger
        {...rowProps}
        onPointerEnter={(event) => {
          if (event.pointerType !== "mouse" || disabled) return;
          // Direct row hover takes precedence over the previous submenu's pointer-grace area.
          event.currentTarget.focus();
          onOpenChange(true);
        }}
      >
        {content}
      </DropdownMenuSubTrigger>
      <HarnessConfigFlyout data-testid={configTestId}>{children}</HarnessConfigFlyout>
    </DropdownMenuSub>
  );
}

export function HarnessPickerConfigPage({
  onBack,
  backTestId,
  testId,
  children,
}: {
  onBack: () => void;
  backTestId?: string;
  testId?: string;
  children: ReactNode;
}) {
  return (
    <div className="flex min-h-0 flex-col animate-in fade-in-0 slide-in-from-right-2 duration-150">
      <DropdownMenuItem
        data-testid={backTestId}
        className="mobile-touch-target items-center font-medium"
        onSelect={(event) => {
          event.preventDefault();
          onBack();
        }}
      >
        <ChevronLeftIcon className="size-4 shrink-0 opacity-70" /> Back
      </DropdownMenuItem>
      <DropdownMenuSeparator />
      <div className="flex min-h-0 flex-col" data-testid={testId}>
        {children}
      </div>
    </div>
  );
}
