import { useEffect, useState } from "react";

import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { DisabledActionTooltip } from "@/components/DisabledActionTooltip";
import { useSessionActionRestrictions } from "@/hooks/useSessionActionRestrictions";
import { SESSION_ACTIONS_LOADING } from "@/lib/sessionCapabilities";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { getOmnigentConnectHostCommand, getOmnigentResumeCommandPrefix } from "@/lib/host";
import { quoteShellArgument } from "@/lib/shell";
import { CliCommandBlock } from "./CliCommandBlock";
import { ForkSessionForm } from "./ForkSessionDialog";
import { SwitchHostDialog } from "./SwitchHostDialog";

import { nativeCodingAgentForHarness, nativeCodingAgentForWrapper } from "@/lib/nativeCodingAgents";

const HOST_OWNER_DESCRIPTION =
  "This session's host is offline. Run the command below from the host machine to reconnect.";

const HOST_OWNER_THIS_MACHINE_DESCRIPTION =
  "This session's host is this machine. Reconnect it below, or run the command from a terminal.";

const HOST_OWNER_ARCA_DESCRIPTION =
  "This session's Arca host is offline. Reconnect it below, or run the command from a terminal.";

const HOST_VIEWER_DESCRIPTION =
  "This session's host machine is offline and only its owner can reconnect it.";

/** What a session that isn't host-bound and whose runner stopped says, here and in its shell tabs. */
export const LOCAL_RECONNECT_TITLE = "Agent disconnected";
export const LOCAL_RECONNECT_DESCRIPTION =
  "Run the command below from the machine where you started this session to reconnect.";

/**
 * The liveness state this dialog reconnects from. Maps to the
 * {@link SessionLiveness} variants that leave the session unreachable:
 *
 * - `host_offline` — the session is host-bound and the host tunnel is
 *   down. The owner reconnects the host (`omnigent host`); a
 *   non-owner can't reach that machine, so cloning is their only path.
 * - `local_stranded` — not host-bound and the runner is down. Whoever
 *   started it relaunches from their machine via the wrapper's resume
 *   form.
 */
export type ReconnectState = "host_offline" | "local_stranded";

/**
 * Build the CLI command the user pastes to bring an unreachable session
 * back. Two forms, picked by `state`:
 *
 * 1. `host_offline` — `omnigent host` re-registers the host
 *    machine; the server relaunches the session's runner on demand once
 *    it's back. No `--resume` and no agent YAML (the host launches
 *    whatever the session was bound to), regardless of wrapper. A
 *    host-configured `connectHostCommand` replaces this command whole.
 * 2. `local_stranded` — the session isn't host-bound, so the user
 *    relaunches a runner directly. claude-native sessions
 *    (`wrapper === "claude-code-native-ui"`) use `omnigent claude
 *    --resume <id>`; everything else uses the generic `omnigent run
 *    path/to/agent.yaml --resume <id>`. A host-configured
 *    `resumeCommandPrefix` replaces the leading `omnigent`.
 *
 * The native wrapper is resolved from the `omnigent.wrapper` label, then
 * the canonical `harness` — a pre-native session (e.g. a legacy `devin-acp`
 * row) can carry no wrapper label yet still be a native harness, and the
 * generic `omnigent run` form cannot resume it.
 *
 * The Databricks profile stays a placeholder in every form — it's
 * per-deployment and not knowable from the browser.
 */
export function buildReconnectCommand({
  conversationId,
  serverUrl,
  wrapper,
  harness,
  state,
  connectHostCommand,
}: {
  conversationId: string;
  serverUrl: string;
  wrapper?: string | null;
  harness?: string | null;
  state: ReconnectState;
  /** The host-configured connect command, shown as is for `host_offline`. */
  connectHostCommand?: string | null;
}): string {
  // Backslash-continued so the command stays readable inside a narrow
  // dialog AND remains valid when pasted into a shell.
  const quotedServerUrl = quoteShellArgument(serverUrl);
  if (state === "host_offline") {
    return (
      connectHostCommand?.trim() || ["omnigent host \\", `  --server ${quotedServerUrl}`].join("\n")
    );
  }
  // Every native TUI wrapper resumes through its own verb (`omnigent devin
  // --resume …`), and the verb is the registry key — the generic
  // `omnigent run <agent.yaml>` below cannot resume one at all, so it was wrong
  // for every native harness except claude. Fall back to the canonical harness
  // when there's no wrapper label (a label-less pre-native session).
  const nativeAgent = nativeCodingAgentForWrapper(wrapper) ?? nativeCodingAgentForHarness(harness);
  const commandPrefix = getOmnigentResumeCommandPrefix();
  if (nativeAgent !== undefined) {
    return [
      `${commandPrefix} ${nativeAgent.key} \\`,
      `  --resume ${conversationId} \\`,
      `  --server ${quotedServerUrl}`,
    ].join("\n");
  }
  return [
    `${commandPrefix} run path/to/agent.yaml \\`,
    `  --resume ${conversationId} \\`,
    `  --server ${quotedServerUrl}`,
  ].join("\n");
}

/**
 * Dialog surfaced when the open session is unreachable — the host is
 * offline (`host_offline`) or it isn't host-bound and the runner is down
 * (`local_stranded`). It is NOT shown when the runner is merely asleep
 * but the host is up: there the composer stays open and typing silently
 * relaunches the runner (see `useSessionLiveness`).
 *
 * Two tabs:
 * - **Reconnect** — a one-line instruction plus the CLI command. For a
 *   non-owner of a `host_offline` session — who can't reach the host
 *   machine — the command is dropped and the text explains that only
 *   the owner can reconnect. If an in-app reconnect failed, the owner
 *   can retry it here or use the terminal command.
 * - **Clone** — the same {@link ForkSessionForm} the header-menu Clone
 *   dialog uses (one fork implementation, two entry points), so the
 *   user can continue in a copy they own without leaving the dialog.
 *
 * The default tab is Reconnect, except for the non-owner `host_offline`
 * case where reconnecting is impossible and Clone is the only action.
 *
 * @param wrapper - The conversation's `omnigent.wrapper` label
 *   (`"claude-code-native-ui"` for `omnigent claude` sessions). Picks
 *   the `local_stranded` command form.
 * @param harness - The conversation's canonical harness, used to pick the
 *   `local_stranded` command form when no wrapper label is present.
 * @param state - Which unreachable state we're reconnecting from.
 * @param isOwner - Whether the viewer owns the session. Gates the
 *   reconnect command for `host_offline`.
 * @param sourceTitle - Source title for the Clone tab's name prefill.
 * @param sourceWorkspace - Source workspace; marks a coding source for
 *   the Clone tab (host/directory pickers).
 * @param sourceHostId - Source host for the Clone tab's host prefill.
 * @param sourceGitBranch - Source git branch for the Clone tab's
 *   worktree base-ref prefill.
 */
export function ReconnectSessionDialog({
  open,
  onOpenChange,
  conversationId,
  serverUrl,
  wrapper,
  harness,
  state,
  isOwner,
  sourceTitle,
  sourceWorkspace,
  sourceHostId,
  sourceGitBranch,
  localReconnect,
  arcaReconnect,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  conversationId: string;
  serverUrl: string;
  wrapper?: string | null;
  harness?: string | null;
  state: ReconnectState;
  isOwner: boolean;
  sourceTitle?: string | null;
  sourceWorkspace?: string | null;
  sourceHostId?: string | null;
  sourceGitBranch?: string | null;
  localReconnect?: {
    reconnecting: boolean;
    error: string | null;
    onReconnect: () => void;
  };
  arcaReconnect?: {
    reconnecting: boolean;
    error: string | null;
    onReconnect: () => void;
  };
}) {
  const [switchOpen, setSwitchOpen] = useState(false);
  const [selectedTab, setSelectedTab] = useState<string>();
  const { forkDisabledReason, switchHostDisabledReason } = useSessionActionRestrictions(
    conversationId,
    { hostId: sourceHostId },
  );
  // Loading never disables Clone: a disabled trigger would hand initial focus
  // to Reconnect and activate it before the capability check finishes.
  const forkRestriction =
    forkDisabledReason === SESSION_ACTIONS_LOADING ? undefined : forkDisabledReason;
  useEffect(() => {
    if (!open) setSelectedTab(undefined);
    else if (forkRestriction) setSelectedTab("reconnect");
  }, [open, forkRestriction]);
  // Loading stays out of the guidance, but the disabled action's tooltip explains the wait.
  const switchHostRestriction =
    switchHostDisabledReason === SESSION_ACTIONS_LOADING ? undefined : switchHostDisabledReason;
  const isHostReconnect = state === "host_offline";
  const canReconnectThisMachine = isHostReconnect && isOwner && localReconnect != null;
  const canReconnectArca = isHostReconnect && isOwner && arcaReconnect != null;

  // A non-owner can't reach the host machine to reconnect it, so the
  // CLI command is useless to them. Owners of both states, and anyone
  // on a local_stranded session, get a command.
  const showCommand = isOwner || !isHostReconnect;
  const defaultTab = showCommand ? "reconnect" : "clone";
  const resolvedTab = forkRestriction ? "reconnect" : (selectedTab ?? defaultTab);
  const command = buildReconnectCommand({
    conversationId,
    serverUrl,
    wrapper,
    harness,
    state,
    connectHostCommand: getOmnigentConnectHostCommand(),
  });
  // Titles mirror the unreachable banner's wording ("Host is offline —
  // click to reconnect" / "Agent disconnected — click to reconnect").
  const title = isHostReconnect ? "Host is offline" : LOCAL_RECONNECT_TITLE;
  const description = isHostReconnect
    ? isOwner
      ? canReconnectArca
        ? HOST_OWNER_ARCA_DESCRIPTION
        : canReconnectThisMachine
          ? HOST_OWNER_THIS_MACHINE_DESCRIPTION
          : HOST_OWNER_DESCRIPTION
      : `${HOST_VIEWER_DESCRIPTION} ${forkRestriction ?? "Clone the session to continue in a copy you own."}`
    : LOCAL_RECONNECT_DESCRIPTION;
  return (
    <>
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent
          data-testid="reconnect-session-dialog"
          className="flex max-h-[85vh] flex-col gap-4 sm:max-w-lg"
        >
          <DialogHeader>
            <DialogTitle>{title}</DialogTitle>
            {/* The visible per-tab text lives inside the tab panels; this
              keeps the dialog described for screen readers. */}
            <DialogDescription className="sr-only">{description}</DialogDescription>
          </DialogHeader>
          {/* Restrictions can arrive after opening Clone; preserve the form
            while moving the user to Reconnect. Closing resets the selection. */}
          <Tabs
            value={resolvedTab}
            onValueChange={setSelectedTab}
            className="flex min-h-0 flex-1 flex-col gap-4"
            componentId="reconnect.tabs"
          >
            <TabsList className="w-full">
              <TabsTrigger value="reconnect" data-testid="reconnect-session-tab-reconnect">
                Reconnect
              </TabsTrigger>
              <DisabledActionTooltip
                reason={forkRestriction}
                label="Clone session"
                className="h-full flex-1 items-center"
              >
                <TabsTrigger
                  value="clone"
                  data-testid="reconnect-session-tab-clone"
                  disabled={!!forkRestriction}
                >
                  Clone
                </TabsTrigger>
              </DisabledActionTooltip>
            </TabsList>
            <TabsContent value="reconnect" className="flex flex-col gap-4">
              <p
                className="text-ui text-muted-foreground"
                data-testid="reconnect-session-description"
              >
                {description}
              </p>
              {canReconnectThisMachine && localReconnect && (
                <div className="flex flex-col gap-2">
                  <Button
                    className="self-start"
                    data-testid="reconnect-session-this-machine"
                    disabled={localReconnect.reconnecting}
                    aria-busy={localReconnect.reconnecting}
                    onClick={localReconnect.onReconnect}
                  >
                    {localReconnect.reconnecting ? "Reconnecting this machine…" : "Retry reconnect"}
                  </Button>
                  {localReconnect.error && (
                    <p
                      className="text-sm text-destructive select-text"
                      role="alert"
                      data-testid="reconnect-session-reconnect-error"
                    >
                      {localReconnect.error}
                    </p>
                  )}
                </div>
              )}
              {canReconnectArca && arcaReconnect && (
                <div className="flex flex-col gap-2">
                  <Button
                    className="self-start"
                    data-testid="reconnect-session-arca"
                    disabled={arcaReconnect.reconnecting}
                    aria-busy={arcaReconnect.reconnecting}
                    onClick={arcaReconnect.onReconnect}
                  >
                    {arcaReconnect.reconnecting ? "Reconnecting Arca…" : "Reconnect Arca"}
                  </Button>
                  {arcaReconnect.error && (
                    <p
                      className="text-sm text-destructive select-text"
                      role="alert"
                      data-testid="reconnect-session-arca-error"
                    >
                      {arcaReconnect.error}
                    </p>
                  )}
                </div>
              )}
              {showCommand && (
                <CliCommandBlock command={command} testIdPrefix="reconnect-session" />
              )}
              {/* Waiting on a machine that may not come back is a dead end, so
                offer the move as the way out. Owners only — binding a runner
                elsewhere is not something a viewer can do. */}
              {isHostReconnect && isOwner && (
                <div className="flex flex-col gap-2 border-t pt-4">
                  <p className="text-ui text-muted-foreground">
                    {switchHostRestriction ??
                      "Can't bring that machine back? Move the session to another one instead."}
                  </p>
                  <DisabledActionTooltip
                    reason={switchHostDisabledReason}
                    label="Switch host"
                    className="self-start"
                  >
                    <Button
                      variant="outline"
                      className="self-start"
                      data-testid="reconnect-session-switch-host"
                      disabled={!!switchHostDisabledReason}
                      onClick={() => {
                        setSwitchOpen(true);
                        onOpenChange(false);
                      }}
                    >
                      Switch host
                    </Button>
                  </DisabledActionTooltip>
                </div>
              )}
            </TabsContent>
            {/* forceMount keeps the fork form and its running clone across tab
              switches. The hidden class is required: `flex` would otherwise
              override the [hidden] display:none Radix puts on inactive panels. */}
            <TabsContent
              value="clone"
              forceMount
              className="flex min-h-0 flex-1 flex-col gap-4 data-[state=inactive]:hidden"
            >
              <ForkSessionForm
                sourceSessionId={conversationId}
                sourceTitle={sourceTitle}
                sourceWorkspace={sourceWorkspace}
                sourceHostId={sourceHostId}
                sourceGitBranch={sourceGitBranch}
                visible={open && resolvedTab === "clone"}
                onClose={() => onOpenChange(false)}
              />
            </TabsContent>
          </Tabs>
        </DialogContent>
      </Dialog>
      {/* Sibling of the dialog above, not a child: the switch opens as the
          reconnect dialog closes, and a child would unmount with it. */}
      {switchOpen && (
        <SwitchHostDialog
          open
          onOpenChange={setSwitchOpen}
          sessionId={conversationId}
          currentHostId={sourceHostId ?? null}
        />
      )}
    </>
  );
}
