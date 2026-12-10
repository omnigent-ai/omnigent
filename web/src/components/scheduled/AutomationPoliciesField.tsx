import { PlusIcon, ShieldCheckIcon, XIcon } from "lucide-react";
import { useState } from "react";

import { AddPolicyDialog } from "@/components/AgentInfo";
import { usePolicyRegistry } from "@/hooks/usePolicies";
import { MAX_SCHEDULED_TASK_POLICIES, type ScheduledTaskPolicy } from "@/lib/scheduledTasksApi";

interface AutomationPoliciesFieldProps {
  policies: ScheduledTaskPolicy[];
  onPoliciesChange: (policies: ScheduledTaskPolicy[]) => void;
}

/**
 * Advanced-settings row for the policies every session a run starts is given, picked
 * from the same registry as a session's own policies.
 */
export function AutomationPoliciesField({
  policies,
  onPoliciesChange,
}: AutomationPoliciesFieldProps) {
  const { data: registry = [] } = usePolicyRegistry();
  const [addOpen, setAddOpen] = useState(false);
  const [addError, setAddError] = useState<string | null>(null);
  const full = policies.length >= MAX_SCHEDULED_TASK_POLICIES;

  return (
    <div className="flex flex-col gap-1.5 py-px" data-testid="task-policies-field">
      <div className="flex min-h-9 items-center justify-between gap-4">
        <span className="text-ui text-muted-foreground">Policies</span>
        <button
          type="button"
          onClick={() => {
            setAddError(null);
            setAddOpen(true);
          }}
          disabled={full}
          className="rounded p-1.5 hover:bg-muted disabled:opacity-50"
          title={full ? `At most ${MAX_SCHEDULED_TASK_POLICIES} policies` : "Add policy"}
          aria-label="Add policy"
          data-testid="task-policies-add"
        >
          <PlusIcon className="size-4 text-muted-foreground" />
        </button>
      </div>
      {policies.length > 0 ? (
        <ul className="flex flex-wrap gap-1" data-testid="task-policies-list">
          {policies.map((policy) => (
            <li
              key={policy.name}
              className="flex items-center gap-1 rounded-full border border-border bg-muted py-0.5 pr-1 pl-2 font-mono text-xs text-muted-foreground"
              title={registry.find((entry) => entry.handler === policy.handler)?.description}
            >
              <ShieldCheckIcon className="size-3 shrink-0" />
              {policy.name}
              <button
                type="button"
                onClick={() =>
                  onPoliciesChange(policies.filter((other) => other.name !== policy.name))
                }
                className="rounded-full p-0.5 hover:bg-background"
                aria-label={`Remove policy ${policy.name}`}
              >
                <XIcon className="size-3" />
              </button>
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-sm text-muted-foreground">
          None. Each session a run starts, and each session it launches, gets the policies added
          here before its prompt is sent.
        </p>
      )}
      <AddPolicyDialog
        registry={registry}
        open={addOpen}
        onOpenChange={setAddOpen}
        description="Choose a policy for every session this automation's runs start."
        error={addError}
        onAdd={(policy, done) => {
          if (policies.some((other) => other.name === policy.name)) {
            setAddError(`This automation already has a policy named "${policy.name}".`);
            return;
          }
          setAddError(null);
          onPoliciesChange([
            ...policies,
            {
              name: policy.name,
              handler: policy.handler,
              ...(policy.factory_params !== undefined
                ? { factoryParams: policy.factory_params }
                : {}),
            },
          ]);
          done();
        }}
      />
    </div>
  );
}
