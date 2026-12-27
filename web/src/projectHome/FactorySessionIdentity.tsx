import type { ReactNode } from "react";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { FactoryLeadGreeting, projectNeedsSetup } from "./FactorySetupProject";
import { PixelOmni } from "@/components/pixelAvatars";
import { otto } from "@/components/pixelAvatars/avatars/otto";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { useSession } from "@/hooks/useSession";
import { cn } from "@/lib/utils";
import { FactoryAvatar } from "./FactoryAvatar";
import { useFactoryFeature } from "./useFactoryProject";
import { useFactorySessionTeam } from "./useFactorySessionRole";

export function FactorySessionIdentity({
  sessionId,
  children,
  canGreetOwner,
}: {
  sessionId: string;
  canGreetOwner?: boolean;
  children?: ReactNode;
}) {
  const featureOn = useFactoryFeature();
  const info = useServerInfo();
  const { session } = useSession(featureOn ? sessionId : null);
  const team = useFactorySessionTeam({
    sessionId: session?.id,
    projectId: session?.projectId,
    labels: session?.labels,
  });
  if (!team || !session) return children;
  const { role, settings, identities } = team;
  return (
    <>
      <div className={cn("flex justify-center py-4", role.is_lead && "md:hidden")}>
        <span role="img" aria-label={`${role.name} agent`} className="relative inline-flex">
          <FactoryAvatar
            name={role.name}
            colorKey={role.id}
            className="size-20 shadow-sm ring-8 ring-muted/20 [&_[data-slot=avatar-fallback]]:text-2xl"
          />
          <span className="absolute -right-0.5 -bottom-0.5 grid size-7 place-items-center rounded-full border border-border/70 bg-background shadow-xs">
            <ComposerAgentIcon
              agent={{ name: session.agentName ?? "", harness: session.harness ?? null }}
              className="size-4"
            />
          </span>
        </span>
      </div>
      {children &&
      role.is_lead &&
      role.active_session_id === sessionId &&
      session.projectId &&
      session.agentId &&
      canGreetOwner &&
      isFeatureEnabled(info, "factory") &&
      projectNeedsSetup(settings.mandate, identities) ? (
        <FactoryLeadGreeting
          key={`${sessionId}:${settings.beta_available === true}`}
          sessionId={sessionId}
          projectId={session.projectId}
          agentId={session.agentId}
          betaAvailable={settings.beta_available === true}
        >
          {children}
        </FactoryLeadGreeting>
      ) : (
        children
      )}
    </>
  );
}

/** The confirmed Lead of the current session, centered on the header edge. */
export function FactoryLeadPortrait({
  name,
  agentName,
  harness,
}: {
  name: string;
  agentName?: string | null;
  harness?: string | null;
}) {
  return (
    <div
      data-factory-lead-avatar=""
      className="pointer-events-none absolute inset-x-0 top-full z-10 flex -translate-y-1/2 justify-center max-md:hidden"
    >
      <span
        role="img"
        aria-label={`${name} agent`}
        className="relative grid size-12 place-items-center rounded-xl border border-border/70 bg-background"
      >
        <PixelOmni avatar={otto} size={32} scene="default" background={false} decorative />
        <span className="absolute -right-1 -bottom-1 grid size-5 place-items-center rounded-full border border-border/70 bg-background shadow-xs">
          <ComposerAgentIcon
            agent={{ name: agentName ?? "", harness: harness ?? null }}
            className="size-3"
          />
        </span>
      </span>
    </div>
  );
}
