// Opens the import modal for a requested host, such as the one desktop onboarding set up.

import { useEffect, useRef, useState } from "react";
import { ImportContextModal } from "@/components/onboarding/ImportContextModal";
import { useHarnessInventory, type HarnessInventory } from "@/hooks/useHarnessInventory";
import { useHosts, type Host } from "@/hooks/useHosts";
import { resolveRunnerHost, useLocalHostIdentity } from "@/hooks/useOnboardingRunnerHost";
import {
  clearImportReviewRequest,
  importsReviewed,
  markImportsReviewed,
  requestImportReview,
  useImportReviewRequest,
  type ImportReviewTarget,
} from "@/lib/importReviewState";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  isElectronShell,
  takeOnboardingCompletion,
  type OnboardingRunner,
} from "@/lib/nativeBridge";

function InventoryModal({
  hostId,
  hostName,
  inventory,
  open,
  onOpenChange,
  loadingMessage,
}: {
  /** Null while a requested host isn't identified yet; nothing is marked reviewed. */
  hostId: string | null;
  /** Shown when the user has several machines. */
  hostName?: string;
  loadingMessage?: string;
  inventory: HarnessInventory;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  return (
    <ImportContextModal
      open={open}
      onOpenChange={(next) => {
        // Confirm and dismiss both count as reviewed.
        if (!next && hostId !== null) markImportsReviewed(hostId);
        onOpenChange(next);
      }}
      onConfirm={() => {}}
      context={inventory.context}
      status={inventory.status}
      unavailable={inventory.unavailable}
      mcpUnsupported={inventory.mcpUnsupported}
      hostName={hostName}
      loadingMessage={loadingMessage}
    />
  );
}

/**
 * Opens the import modal only for the host passed to `requestImportReview`,
 * such as the one desktop onboarding just connected; never on its own.
 */
export function ImportReviewGate() {
  const info = useServerInfo();
  const target = useImportReviewRequest();
  if (!isFeatureEnabled(info, "import_review")) return null;
  return (
    <>
      <OnboardingImportReview />
      {target !== null && (
        <RequestedImportReview
          key={target.hostId ?? target.runner ?? "onboarding"}
          target={target}
        />
      )}
    </>
  );
}

function OnboardingImportReview() {
  const asked = useRef(false);
  useEffect(() => {
    if (asked.current || !isElectronShell()) return;
    asked.current = true;
    void takeOnboardingCompletion().then((handoff) => {
      if (handoff) {
        requestImportReview(handoff.runner ? { runner: handoff.runner } : { onboarding: true });
      }
    });
  }, []);
  return null;
}

type ReviewTargetResolution =
  | { status: "loading" }
  | { status: "waiting" }
  | { status: "found"; hostId: string }
  | { status: "abandoned"; reason: "no_identity" | "no_host_id" | "ambiguous" };

function resolveReviewTarget(
  runner: OnboardingRunner | undefined,
  identity: { hostId: string | null } | null | undefined,
  hosts: Host[] | undefined,
): ReviewTargetResolution {
  if (identity === undefined || hosts === undefined) return { status: "loading" };
  if (!runner) {
    const online = hosts.filter((host) => host.status === "online");
    const host = online.find((candidate) => candidate.host_id === identity?.hostId) ?? online[0];
    return host ? { status: "found", hostId: host.host_id } : { status: "waiting" };
  }
  // Without this machine's identity, "remote" could mistake it for the other host.
  if (identity === null) return { status: "abandoned", reason: "no_identity" };
  // "local" names this machine even before it's online, so the review can wait for it.
  if (runner === "local") {
    return identity.hostId
      ? { status: "found", hostId: identity.hostId }
      : { status: "abandoned", reason: "no_host_id" };
  }
  // The shell hands "remote" over once Arca reports online, so a lone other host is Arca.
  const resolved = resolveRunnerHost("remote", identity.hostId, hosts);
  if (resolved.ambiguous) return { status: "abandoned", reason: "ambiguous" };
  return resolved.hostId ? { status: "found", hostId: resolved.hostId } : { status: "waiting" };
}

/** Loading copy while the target isn't online; the default once it's fetching inventory. */
function connectingMessage(host: Host | null, runner: ImportReviewTarget["runner"]) {
  if (host?.status === "online") return undefined;
  if (host) return `Connecting to ${host.name}…`;
  if (runner === "remote") return "Connecting to Arca…";
  if (runner === "local") return "Connecting this Mac…";
  return "Connecting…";
}

/**
 * Pins one host per request. Without a runner, stays hidden until a host is
 * online and its inventory has loaded.
 */
function RequestedImportReview({ target }: { target: ImportReviewTarget }) {
  const { data: hosts } = useHosts();
  const identity = useLocalHostIdentity(target.hostId === undefined);
  // The runner's host once found; it stays put even if more hosts come online.
  const [found, setFound] = useState<{ hostId: string; reviewed: boolean } | null>(null);
  const resolution =
    target.hostId === undefined && found === null
      ? resolveReviewTarget(target.runner, identity, hosts)
      : null;
  const resolvedHostId = resolution?.status === "found" ? resolution.hostId : null;
  useEffect(() => {
    if (resolvedHostId !== null) {
      setFound({ hostId: resolvedHostId, reviewed: importsReviewed(resolvedHostId) });
    }
  }, [resolvedHostId]);
  const giveUpReason = found?.reviewed
    ? "already_reviewed"
    : resolution?.status === "abandoned"
      ? resolution.reason
      : null;
  useEffect(() => {
    if (!giveUpReason) return;
    console.info("[import_review] skipped", giveUpReason);
    clearImportReviewRequest();
  }, [giveUpReason]);

  const hostId = target.hostId ?? found?.hostId ?? null;
  const host = hosts?.find((candidate) => candidate.host_id === hostId) ?? null;
  const runnerless = !target.runner && target.hostId === undefined;
  const [ready, setReady] = useState(false);
  const inventory = useHarnessInventory(giveUpReason ? null : host, {
    awaitConnection: !runnerless || !ready,
  });
  useEffect(() => {
    if (runnerless && inventory.status === "ready") setReady(true);
  }, [runnerless, inventory.status]);
  let unresolvedReason: string | null = null;
  if (resolution?.status === "loading" || resolution?.status === "waiting") {
    unresolvedReason =
      identity == null ? "no_identity" : identity.hostId === null ? "no_host_id" : "no_online_host";
  } else if (runnerless && !ready && !giveUpReason && hostId !== null) {
    unresolvedReason = host?.status === "online" ? "inventory_pending" : "no_online_host";
  }
  useEffect(() => {
    if (!unresolvedReason) return;
    const onPageHide = () => console.info("[import_review] skipped", unresolvedReason);
    window.addEventListener("pagehide", onPageHide);
    return () => window.removeEventListener("pagehide", onPageHide);
  }, [unresolvedReason]);

  if (runnerless && !ready) return null;
  // Opens once the host is settled or still connecting, so an ambiguous or
  // already reviewed host never flashes open.
  if (giveUpReason || resolution?.status === "loading" || resolution?.status === "found")
    return null;
  return (
    <InventoryModal
      hostId={hostId}
      hostName={host?.name}
      loadingMessage={connectingMessage(host, target.runner)}
      inventory={inventory}
      open
      onOpenChange={(next) => {
        if (!next) clearImportReviewRequest();
      }}
    />
  );
}
