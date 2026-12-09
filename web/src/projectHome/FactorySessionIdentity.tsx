import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { useSession } from "@/hooks/useSession";
import { FactoryAvatar } from "./FactoryAvatar";
import { useFactoryFeature } from "./useFactoryProject";
import { useFactorySessionRole } from "./useFactorySessionRole";

export function FactorySessionIdentity({ sessionId }: { sessionId: string }) {
  const featureOn = useFactoryFeature();
  const { session } = useSession(featureOn ? sessionId : null);
  const role = useFactorySessionRole({
    sessionId: session?.id,
    projectId: session?.projectId,
    labels: session?.labels,
  });
  if (!role || !session) return null;
  return (
    <div className="flex justify-center py-4">
      <span role="img" aria-label={`${role.name} agent`} className="relative inline-flex">
        <FactoryAvatar
          name={role.name}
          colorKey={role.id}
          className="shadow-sm ring-8 ring-muted/20 data-[size=sm]:size-20 [&_[data-slot=avatar-fallback]]:text-2xl"
        />
        <span className="absolute -right-0.5 -bottom-0.5 grid size-7 place-items-center rounded-full border border-border/70 bg-background shadow-xs">
          <ComposerAgentIcon
            agent={{ name: session.agentName ?? "", harness: session.harness ?? null }}
            className="size-4"
          />
        </span>
      </span>
    </div>
  );
}
