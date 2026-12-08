import { useHostDiskStatus } from "@/hooks/useHostDiskStatus";
import { hostDiskWarning } from "@/lib/hostDiskStatus";
import { useEffect, useRef, useState } from "react";

import { useHosts } from "@/hooks/useHosts";
import type { Host } from "@/hooks/useHosts";
import { useSession } from "@/hooks/useSession";
import { useSessionActionRestrictions } from "@/hooks/useSessionActionRestrictions";
import { useSessionHostOnline } from "@/hooks/RunnerHealthProvider";
import { sandboxOptionLabel } from "@/lib/capabilities";
import { isSandboxLaunchStopped, SANDBOX_STAGE_LABELS } from "@/lib/sandboxStatus";
import type { SandboxStatus } from "@/lib/types";
import { useChatStore } from "@/store/chatStore";
import { DisabledActionTooltip } from "./DisabledActionTooltip";
import { SessionActionMenuItem } from "./SessionActionMenuItem";
import { SwitchHostDialog } from "@/shell/SwitchHostDialog";
import { cn } from "@/lib/utils";
import { COMPOSER_COLLAPSED_LABEL_CLASS } from "@/components/composer/ChatComposer";
import {
  ComposerConfigTooltipRows,
  ComposerHostTrigger,
  ComposerMenuTooltip,
  HostStatusDot,
} from "@/components/composer/ComposerControls";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";

export type HostBadgeStatus = "online" | "offline" | "unknown";

export interface HostBadgeInfo {
  label: string;
  status: HostBadgeStatus;
}

/**
 * Compute the host badge's label + status from a session's host binding.
 *
 * - Not host-bound (`hostId` null/absent) → `null` (render nothing).
 * - Sandbox-backed host → the provider label ("Databricks Sandbox").
 * - Connected host → its friendly `name`.
 * - Host-bound but record unresolved (shared session / not yet loaded)
 *   → the raw `hostId`, so the badge always answers "which host".
 *
 * `online` is tri-stated: `true`/`false` map to online/offline; `null`
 * (not-host-bound signal) and `undefined` (not yet observed) both map to
 * "unknown" so the circle never flashes red before liveness settles.
 */
export function resolveHostBadge(args: {
  hostId: string | null | undefined;
  host: Host | undefined;
  online: boolean | null | undefined;
}): HostBadgeInfo | null {
  const { hostId, host, online } = args;
  if (!hostId) return null;
  const label = host
    ? host.sandbox_provider
      ? sandboxOptionLabel(host.sandbox_provider)
      : host.name
    : hostId;
  const status: HostBadgeStatus =
    online === true ? "online" : online === false ? "offline" : "unknown";
  return { label, status };
}

const STATUS_DOT_CLASS: Record<HostBadgeStatus, string> = {
  online: "bg-success",
  offline: "bg-destructive",
  // Neutral while liveness is still settling — avoids a red flash.
  unknown: "bg-muted-foreground/50",
};

const STATUS_WORD: Record<HostBadgeStatus, string> = {
  online: "online",
  offline: "offline",
  unknown: "status unknown",
};

const RECONNECT_WORD = "offline — click to reconnect";

const CONNECTION_WORD: Record<HostBadgeStatus, string> = {
  online: "Connected",
  offline: "Disconnected",
  unknown: "Unknown",
};

/** Composer status for a sandbox that is still launching, or failed to launch. */
function launchStatusWord(launch: SandboxStatus): string {
  if (launch.stage === "failed") return "Sandbox launch failed";
  return SANDBOX_STAGE_LABELS[launch.stage] ?? "Launching sandbox";
}

/**
 * Session-bound host status with shared liveness, reconnect and switch behavior.
 * The composer variant uses the compact host menu; the default retains the
 * name-and-status badge. Managed sandbox placement remains server-owned.
 */
export function HostBadge({
  sessionId,
  onReconnect,
  starting = false,
  appearance = "status",
  readOnly = false,
  launch: sessionLaunch,
}: {
  sessionId: string;
  onReconnect?: () => void;
  /** The session's sandbox is being woken; the composer dot spins until it is online. */
  starting?: boolean;
  appearance?: "status" | "composer" | "header";
  readOnly?: boolean;
  /** A grid cell passes its own session's launch; defaults to the open session's. */
  launch?: SandboxStatus | null;
}) {
  const [switchOpen, setSwitchOpen] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const { session } = useSession(sessionId);
  const hostId = session?.hostId ?? null;
  // Keep sandbox hosts so managed sessions resolve to a provider label.
  // Skip the fetch when there's no current host; the picker loads available hosts when opened.
  const { data: hosts } = useHosts({ includeSandbox: true, enabled: Boolean(hostId) });
  const liveOnline = useSessionHostOnline(sessionId);

  const host = hostId ? hosts?.find((h) => h.host_id === hostId) : undefined;
  // The open session's sandbox launch, which its chat progress banners also show.
  const openLaunch = useChatStore((s) => (s.conversationId === sessionId ? s.sandboxStatus : null));
  const launch = sessionLaunch === undefined ? openLaunch : sessionLaunch;

  // Host liveness is keyed by SESSION, not by host, and comes from a ~10s
  // poll. A host switch repoints `hostId` as soon as the session snapshot
  // refetches, but the map still holds the value polled against the host we
  // just left — so moving off a dead host paints a red dot beside a machine
  // that is demonstrably up until the next tick. Treat the value as stale
  // from the moment the binding changes until the poll reports something
  // different, which can only be an observation of the new host.
  const bindingRef = useRef<{
    hostId: string | null;
    at: boolean | null | undefined;
    stale: boolean;
  }>({ hostId, at: liveOnline, stale: false });
  if (bindingRef.current.hostId !== hostId) {
    bindingRef.current = { hostId, at: liveOnline, stale: true };
  } else if (bindingRef.current.stale && bindingRef.current.at !== liveOnline) {
    bindingRef.current = { hostId, at: liveOnline, stale: false };
  }
  const livenessPredatesBinding = bindingRef.current.stale;

  // Prefer the live health signal. Both `false` (host down) and `null`
  // (the stream's "not host-bound" signal) are meaningful answers, so we
  // only fall back to the host record's stored status when liveness has
  // not been observed yet (`undefined`) or still describes the previous
  // binding. Falling back on `null` would let a stale record's "online"
  // flash a green dot for a session the stream says is unbound — `null`
  // must reach resolveHostBadge as "unknown".
  const online =
    liveOnline === undefined || livenessPredatesBinding
      ? host
        ? host.status === "online"
        : undefined
      : liveOnline;

  const { data: diskStatus } = useHostDiskStatus(hostId, host?.disk_status !== undefined);
  const diskWarning = hostDiskWarning(
    host
      ? { ...host, disk_status: diskStatus === undefined ? host.disk_status : diskStatus }
      : undefined,
  );
  const badge = resolveHostBadge({ hostId, host, online });
  const { switchHostDisabledReason } = useSessionActionRestrictions(sessionId);
  const canSwitch =
    (host !== undefined || (session !== null && hostId === null && launch === null)) &&
    !switchHostDisabledReason &&
    !readOnly;
  useEffect(() => {
    if (!canSwitch) setSwitchOpen(false);
  }, [canSwitch]);
  if (appearance === "composer" || appearance === "header") {
    // A launching sandbox has no host record yet: show the launch, not a missing host.
    const launchStatus = launch && !host ? launchStatusWord(launch) : null;
    // A wake, or a launch or resume the server reports by stage, spins the status
    // dot until the host itself is online. A launch waiting on the user isn't progress.
    const launchInProgress = launch !== null && !isSandboxLaunchStopped(launch);
    // The wake's owner ends `starting` when the launch reports a stop.
    const localWakeRunning = starting && !!badge;
    const hostStarting = (localWakeRunning || launchInProgress) && badge?.status !== "online";
    const startingWord = launch && launchInProgress ? launchStatusWord(launch) : "Starting";
    const dotStatus = hostStarting ? "starting" : (badge?.status ?? "unknown");
    // Only this tab's own wake hides Reconnect: a server-reported stage can go stale.
    const reconnectable =
      !launchStatus && !localWakeRunning && badge?.status === "offline" && !!onReconnect;
    const statusWord = hostStarting ? startingWord : STATUS_WORD[badge?.status ?? "unknown"];
    let label = badge ? `Host ${badge.label}, ${statusWord}` : "No host bound";
    // A dormant resumable host wakes on the next message; it isn't disconnected.
    const asleep = badge?.status === "offline" && !!session?.hostResumable;
    let connectionWord = CONNECTION_WORD[badge?.status ?? "unknown"];
    if (hostStarting) connectionWord = startingWord;
    else if (asleep) connectionWord = "Asleep — wakes on next message";
    let tooltipRows = badge
      ? [
          { label: "Host", value: badge.label },
          // An Arclet's host takes the Arclet's own name, e.g. "omnigent-arclet-1234",
          // which the provider label hides. Other providers' managed-<hex> names don't help.
          ...(host?.sandbox_provider === "arclet" ? [{ label: "Name", value: host.name }] : []),
          { label: "Status", value: connectionWord },
          ...(diskWarning ? [{ label: "Disk", value: diskWarning }] : []),
        ]
      : [{ label: "Host", value: "None" }];
    const launchHost = launch?.provider ? sandboxOptionLabel(launch.provider) : "Sandbox";
    if (launchStatus) {
      label = `Host ${launchHost}, ${launchStatus}`;
      tooltipRows = [
        { label: "Host", value: launchHost },
        { label: "Status", value: launchStatus },
      ];
    }
    // The composer trigger is icon-only, so a disconnected host the user can
    // reconnect also gets a visible label and a one-click Reconnect beside it.
    const showReconnect = reconnectable && !asleep && !hostStarting && !readOnly;
    const hostMenu = (
      <DropdownMenu modal={appearance !== "header"} onOpenChange={setMenuOpen}>
        <ComposerMenuTooltip
          menuOpen={menuOpen}
          content={<ComposerConfigTooltipRows rows={tooltipRows} />}
          testId="composer-host-tooltip"
          className="shrink-0"
        >
          <DropdownMenuTrigger asChild>
            <ComposerHostTrigger
              label={label}
              appearance={appearance}
              status={launchStatus && !hostStarting ? undefined : dotStatus}
              cloud={!!launchStatus || !!host?.sandbox_provider}
              data-testid="composer-host-select"
            />
          </DropdownMenuTrigger>
        </ComposerMenuTooltip>
        <DropdownMenuContent
          align={appearance === "header" ? "end" : "start"}
          side={appearance === "header" ? "bottom" : "top"}
          sideOffset={8}
          className="composer-host-menu w-max min-w-[220px]"
          data-testid="composer-host-menu"
        >
          <div className="px-2 py-1 text-xs text-muted-foreground">
            {launchStatus || host?.sandbox_provider ? "Cloud" : "My machines"}
          </div>
          <DropdownMenuItem disabled className="gap-2" data-selected="true">
            {(!launchStatus || hostStarting) && (
              <HostStatusDot status={dotStatus} testId="composer-host-menu-status" />
            )}
            <span>{launchStatus ? launchHost : (badge?.label ?? "No host bound")}</span>
          </DropdownMenuItem>
          {diskWarning && (
            <p role="status" className="px-2 py-1 text-xs text-amber-600 dark:text-amber-500">
              {diskWarning}
            </p>
          )}
          {reconnectable && (
            <DropdownMenuItem disabled={readOnly} onSelect={onReconnect}>
              Reconnect host
            </DropdownMenuItem>
          )}
          {!readOnly && (canSwitch || switchHostDisabledReason) && (
            <SessionActionMenuItem
              disabledReason={switchHostDisabledReason}
              onSelect={() => setSwitchOpen(true)}
            >
              Switch host…
            </SessionActionMenuItem>
          )}
          {(launchStatus || !badge) && (
            <p className="max-w-60 px-2 py-1 text-xs text-muted-foreground">
              {launchStatus ?? "This session has no host binding."}
            </p>
          )}
        </DropdownMenuContent>
      </DropdownMenu>
    );
    return (
      <>
        {appearance === "composer" ? (
          // One stable wrapper, so the menu and its trigger stay mounted as the label toggles.
          <div
            className={cn("flex shrink-0 items-center rounded-lg", showReconnect && "bg-muted")}
            data-testid={showReconnect ? "composer-host-offline" : undefined}
          >
            {hostMenu}
            {showReconnect && (
              <>
                <span
                  className={cn(
                    "text-ui leading-5 text-muted-foreground",
                    COMPOSER_COLLAPSED_LABEL_CLASS,
                  )}
                >
                  Offline<span aria-hidden> ·</span>
                </span>
                <button
                  type="button"
                  onClick={onReconnect}
                  aria-label="Reconnect host"
                  className="flex h-8 mobile-touch-target cursor-pointer items-center rounded-lg px-1.5 text-ui leading-5 font-medium text-foreground transition-colors hover:bg-muted md:h-7"
                  data-testid="composer-host-reconnect"
                >
                  Reconnect
                </button>
              </>
            )}
          </div>
        ) : (
          hostMenu
        )}
        {switchOpen && canSwitch && (
          <SwitchHostDialog
            open
            onOpenChange={setSwitchOpen}
            sessionId={sessionId}
            currentHostId={hostId}
          />
        )}
      </>
    );
  }
  if (!badge) return null;

  // An offline resumable managed host is resumed by the server on reconnect,
  // not by handing out `omnigent host`.
  const reconnectable = badge.status === "offline" && !!onReconnect;
  const statusWord = reconnectable ? RECONNECT_WORD : STATUS_WORD[badge.status];
  const title = `Host ${badge.label}, ${statusWord}`;
  // The dot is decorative (aria-hidden), so the status would otherwise be
  // conveyed by color alone. Restate it in sr-only text — read together with
  // the visible label, a screen reader announces "<host>, <status>". `title`
  // carries the same text for mouse hover.
  const content = (
    <>
      <span
        aria-hidden
        className={cn("size-2 shrink-0 rounded-full", STATUS_DOT_CLASS[badge.status])}
      />
      <span className="truncate">{badge.label}</span>
      {diskWarning && <span className="text-amber-600 dark:text-amber-500"> · {diskWarning}</span>}
      <span className="sr-only">, {statusWord}</span>
    </>
  );

  if (reconnectable) {
    return (
      <button
        type="button"
        data-testid="host-badge"
        onClick={onReconnect}
        className="flex min-w-0 items-center gap-1.5 text-sm text-muted-foreground underline-offset-2 hover:text-foreground hover:underline"
        title={title}
      >
        {content}
      </button>
    );
  }

  return (
    <>
      <DisabledActionTooltip
        reason={switchHostDisabledReason}
        label="Switch host"
        className="min-w-0"
      >
        {canSwitch ? (
          <button
            type="button"
            data-testid="host-badge"
            onClick={() => setSwitchOpen(true)}
            className="flex min-w-0 items-center gap-1.5 text-sm text-muted-foreground underline-offset-2 hover:text-foreground hover:underline"
            title={`${title} — click to switch`}
          >
            {content}
          </button>
        ) : (
          // Avoid a native title competing with the disabled-action tooltip.
          <div
            data-testid="host-badge"
            className="flex min-w-0 items-center gap-1.5 text-sm text-muted-foreground"
            title={switchHostDisabledReason ? undefined : title}
          >
            {content}
            {switchHostDisabledReason && (
              <button type="button" disabled className="pointer-events-none opacity-50">
                Switch host…
              </button>
            )}
          </div>
        )}
      </DisabledActionTooltip>
      {/* Mounted only while open: the badge renders on every session, and a
          closed dialog would still run its host query and workspace hooks. */}
      {switchOpen && canSwitch && (
        <SwitchHostDialog
          open
          onOpenChange={setSwitchOpen}
          sessionId={sessionId}
          currentHostId={hostId}
        />
      )}
    </>
  );
}
