import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState, type KeyboardEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { factoryKeys, updateMaxConcurrentHelpers, writeErrorMessage } from "@/lib/factoryApi";

/** The sanity ceiling the server also enforces on the limit. */
const MAX_CONCURRENT_HELPERS_CEILING = 1000;

/**
 * The helper limit a Manager or the owner sets for each role. Enter and Save both save only
 * this value. A saved value that changes elsewhere replaces the draft, unless the draft is
 * unsaved; then the draft stays and a notice says what changed.
 */
export function FactoryHelperLimitField({
  projectId,
  limit,
}: {
  projectId: string;
  limit: number;
}) {
  const queryClient = useQueryClient();
  // The saved value the draft was last reconciled with.
  const [known, setKnown] = useState(limit);
  const [draft, setDraft] = useState(String(limit));
  const [notice, setNotice] = useState<string | null>(null);
  const parsed = Number(draft);
  const valid = Number.isInteger(parsed) && parsed >= 1 && parsed <= MAX_CONCURRENT_HELPERS_CEILING;
  if (limit !== known) {
    setKnown(limit);
    // A valid draft equal to the previously saved value is untouched, so it follows the new value.
    if (valid && parsed === known) setDraft(String(limit));
    else setNotice(parsed === limit ? null : `Changed to ${limit} by someone else.`);
  }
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
          onChange={(event) => {
            setDraft(event.target.value);
            setNotice(null);
            // Editing again means the refused value is no longer the one on screen.
            if (save.isError) save.reset();
          }}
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
      {notice && <p role="status">{notice}</p>}
      {valid && unsaved && !save.isError && <p role="status">Not saved yet.</p>}
      {save.isError && unsaved && (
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
