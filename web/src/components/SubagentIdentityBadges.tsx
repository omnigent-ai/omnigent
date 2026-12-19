import { Badge } from "@/components/ui/badge";
import { shortModelName } from "@/components/CostRoutingControl";
import { isSameModel, subagentIdentityText } from "@/lib/subagentIdentity";
import { cn } from "@/lib/utils";

const BADGE_CLASS =
  "h-[1.15rem] max-w-40 min-w-0 shrink rounded px-1 font-normal text-muted-foreground text-sm";

/**
 * Agent-type and model badges for a sub-agent. Each badge is hidden when its
 * value is unknown, and the model badge says "inherited" when it matches the
 * parent's model.
 */
export function SubagentIdentityBadges({
  agentType,
  model,
  parentModel,
  hideAgentType,
  requested = false,
  className,
}: {
  /** Agent type, e.g. `"general-purpose"`. */
  agentType: string | null | undefined;
  /** Model id or alias, e.g. `"claude-haiku-4-5"`. */
  model: string | null | undefined;
  /** The parent session's model, to mark an inherited model; omit when unknown. */
  parentModel?: string | null;
  /** Skip the type badge where the surrounding label already names it. */
  hideAgentType?: boolean;
  /** The values a spawn call asked for, not the ones the sub-agent reported. */
  requested?: boolean;
  className?: string;
}) {
  const showType = Boolean(agentType) && !hideAgentType;
  if (!showType && !model) return null;
  const inherited = isSameModel(model, parentModel);
  const typeTitle = requested ? "Requested agent type" : "Agent type";
  const modelTitle = requested ? "Requested model" : "Model";
  return (
    <span
      data-testid="subagent-identity-badges"
      className={cn("flex min-w-0 items-center gap-1", className)}
    >
      {showType && agentType && (
        <Badge
          variant="outline"
          data-testid="subagent-type-badge"
          title={`${typeTitle}: ${agentType}`}
          className={BADGE_CLASS}
        >
          <span className="truncate">{agentType}</span>
        </Badge>
      )}
      {model && (
        <Badge
          variant="outline"
          data-testid="subagent-model-badge"
          data-inherited={inherited ? "true" : undefined}
          title={`${modelTitle}: ${model}${inherited ? " (same as parent)" : ""}`}
          className={cn(BADGE_CLASS, "font-mono text-xs")}
        >
          <span className="truncate">{shortModelName(model)}</span>
          {inherited && <span className="font-sans opacity-70">inherited</span>}
        </Badge>
      )}
    </span>
  );
}

/**
 * One line of secondary text naming a sub-agent's type and model, for the
 * sub-agent header and composer, e.g. `"general-purpose · haiku (inherited)"`.
 *
 * @param options.name - The sub-agent name shown just before; a type that repeats it is dropped.
 * @param options.leading - Vendor text included first, e.g. `"Claude Code"`; a
 *   type that repeats it is dropped.
 * @returns The text, or null when neither type nor model is known.
 */
export function subagentIdentitySummary({
  name,
  leading,
  agentType: reportedType,
  model,
  parentModel,
}: {
  name?: string | null;
  leading?: string | null;
  agentType: string | null | undefined;
  model: string | null | undefined;
  parentModel?: string | null;
}): string | null {
  const typeText = reportedType?.trim().toLowerCase();
  const repeatsLabel = [name, leading].some((label) => label?.trim().toLowerCase() === typeText);
  const agentType = typeText && !repeatsLabel ? reportedType : null;
  if (!agentType && !model) return null;
  const modelText = model
    ? `${shortModelName(model)}${isSameModel(model, parentModel) ? " (inherited)" : ""}`
    : null;
  return subagentIdentityText([leading, agentType, modelText]);
}
