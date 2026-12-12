import { PlusIcon, ShieldCheckIcon, XIcon } from "lucide-react";
import { useState } from "react";

import { AddPolicyDialog } from "@/components/AgentInfo";
import { usePolicyRegistry } from "@/hooks/usePolicies";
import { MAX_SCHEDULED_TASK_POLICIES, type ScheduledTaskPolicy } from "@/lib/scheduledTasksApi";

interface AutomationPoliciesFieldProps {
  policies: ScheduledTaskPolicy[];
  onPoliciesChange: (policies: ScheduledTaskPolicy[]) => void;
  /** Shown under the policies, e.g. to say a new automation starts with them. */
  hint?: string;
}

/**
 * Advanced-settings row for the policies every session a run starts is given, picked
 * from the same registry as a session's own policies.
 */
export function AutomationPoliciesField({
  policies,
  onPoliciesChange,
  hint,
}: AutomationPoliciesFieldProps) {
  const { data: registry = [], isError: registryFailed, refetch } = usePolicyRegistry();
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
            <PolicyChip
              key={policy.name}
              name={policy.name}
              title={registry.find((entry) => entry.handler === policy.handler)?.description}
              onRemove={() =>
                onPoliciesChange(policies.filter((other) => other.name !== policy.name))
              }
            />
          ))}
        </ul>
      ) : (
        <p className="text-sm text-muted-foreground">
          None. Each session a run starts, and each session it launches, gets the policies added
          here before its prompt is sent.
        </p>
      )}
      {registryFailed && (
        <p className="text-sm text-destructive" data-testid="task-policies-load-error">
          Couldn't load the policies.{" "}
          <button type="button" className="underline" onClick={() => void refetch()}>
            Retry
          </button>
        </p>
      )}
      {hint && policies.length > 0 && (
        <p className="text-sm text-muted-foreground" data-testid="task-policies-hint">
          {hint}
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

interface AutomationPoliciesClearFieldProps {
  policies: ScheduledTaskPolicy[];
  onClear: () => void;
}

/**
 * The policies row on a server where automation policies are turned off. An automation
 * that still has policies does not run there, and the server takes only an empty list,
 * so the row offers removing them all.
 */
export function AutomationPoliciesClearField({
  policies,
  onClear,
}: AutomationPoliciesClearFieldProps) {
  return (
    <div className="flex flex-col gap-1.5 py-px" data-testid="task-policies-field">
      <div className="flex min-h-9 items-center justify-between gap-4">
        <span className="text-ui text-muted-foreground">Policies</span>
        {policies.length > 0 && (
          <button
            type="button"
            onClick={onClear}
            className="rounded px-2 py-1 text-sm text-muted-foreground hover:bg-muted"
            data-testid="task-policies-clear"
          >
            Remove all
          </button>
        )}
      </div>
      {policies.length > 0 ? (
        <>
          <ul className="flex flex-wrap gap-1" data-testid="task-policies-list">
            {policies.map((policy) => (
              <PolicyChip key={policy.name} name={policy.name} />
            ))}
          </ul>
          <p className="text-sm text-muted-foreground">
            Automation policies are turned off on this server, so this automation does not run.
            Remove its policies to let it run without them.
          </p>
        </>
      ) : (
        <p className="text-sm text-muted-foreground">
          The automation's policies are removed when you save.
        </p>
      )}
    </div>
  );
}

function PolicyChip({
  name,
  title,
  onRemove,
}: {
  name: string;
  title?: string;
  onRemove?: () => void;
}) {
  return (
    <li
      className="flex items-center gap-1 rounded-full border border-border bg-muted py-0.5 pr-1 pl-2 font-mono text-xs text-muted-foreground"
      title={title}
    >
      <ShieldCheckIcon className="size-3 shrink-0" />
      {name}
      {onRemove ? (
        <button
          type="button"
          onClick={onRemove}
          className="rounded-full p-0.5 hover:bg-background"
          aria-label={`Remove policy ${name}`}
        >
          <XIcon className="size-3" />
        </button>
      ) : (
        <span className="w-1" />
      )}
    </li>
  );
}
