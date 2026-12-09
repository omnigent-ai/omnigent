import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState, type KeyboardEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { factoryKeys, updateMaxConcurrentHelpers, writeErrorMessage } from "@/lib/factoryApi";

/** The sanity ceiling the server also enforces on the limit. */
const MAX_CONCURRENT_HELPERS_CEILING = 20;

/**
 * The helper limit a Manager or the owner sets for each role. It has its own Save button and
 * saves nothing else; Enter in the field also saves only this value.
 */
export function FactoryHelperLimitField({
  projectId,
  limit,
}: {
  projectId: string;
  limit: number;
}) {
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState(String(limit));
  const parsed = Number(draft);
  const valid = Number.isInteger(parsed) && parsed >= 1 && parsed <= MAX_CONCURRENT_HELPERS_CEILING;
  const unsaved = !valid || parsed !== limit;
  const save = useMutation({
    mutationFn: () => updateMaxConcurrentHelpers(projectId, parsed),
    onSuccess: (next) => {
      queryClient.setQueryData(factoryKeys.settings(projectId), next);
      // A read that was already in flight could otherwise overwrite the saved value.
      void queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
    },
  });
  const submit = () => {
    if (valid && parsed !== limit && !save.isPending) save.mutate();
  };
  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Enter") {
      event.preventDefault();
      submit();
    }
  };
  return (
    <div className="flex flex-col gap-2 text-sm">
      <label className="flex items-center justify-between gap-3">
        <span>Helpers per role at once</span>
        <Input
          type="number"
          inputMode="numeric"
          min={1}
          max={MAX_CONCURRENT_HELPERS_CEILING}
          step={1}
          aria-invalid={!valid}
          aria-label="Helpers per role at once"
          className="w-24"
          value={draft}
          disabled={save.isPending}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={onKeyDown}
        />
      </label>
      <p className="text-muted-foreground">
        Roles are asked to keep to this and to re-read it before starting helpers. It isn't
        enforced. A lower limit in the mandate or a role's instructions still applies. Save with the
        button below; it saves only this value.
      </p>
      {!valid && (
        <p role="alert" className="text-destructive">
          Enter a whole number from 1 to {MAX_CONCURRENT_HELPERS_CEILING}.
        </p>
      )}
      {valid && unsaved && !save.isError && <p role="status">Not saved yet.</p>}
      {save.isError && (
        <p role="alert" className="text-destructive">
          Not saved: {writeErrorMessage(save.error)}
        </p>
      )}
      <Button
        type="button"
        size="sm"
        variant="outline"
        className="self-start"
        disabled={!valid || !unsaved || save.isPending}
        onClick={submit}
      >
        Save helper limit
      </Button>
    </div>
  );
}
