import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { useViewerId } from "@/hooks/useViewerId";
import { ApiError, apiErrorFromResponse } from "@/lib/apiError";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { CODEX_AUTO_APPROVE_HOOKS_ENTRY } from "@/pages/settings/search/catalog/general";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";

interface HookReviewPreference {
  enabled: boolean;
}

async function readPreference(response: Response): Promise<HookReviewPreference> {
  if (!response.ok) throw await apiErrorFromResponse(response);
  const body = (await response.json()) as HookReviewPreference;
  if (typeof body?.enabled !== "boolean") throw new Error("Invalid hook review setting");
  return body;
}

export function CodexAutoApproveHooksControl() {
  const viewer = useViewerId();
  const server = getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`;
  if (!viewer) return null;
  return (
    <HookReviewControl key={JSON.stringify([server, viewer])} server={server} viewer={viewer} />
  );
}

function HookReviewControl({ server, viewer }: { server: string; viewer: string }) {
  const client = useQueryClient();
  const [preferenceUnknown, setPreferenceUnknown] = useState(false);
  const preferenceKey = ["codex-auto-approve-hooks", server, viewer];
  const preference = useQuery({
    queryKey: preferenceKey,
    retry: (failures, error) =>
      client.getDefaultOptions().queries?.retry === false
        ? false
        : failures < 3 && isRetryableRequestError(error),
    queryFn: async ({ signal }) => {
      const response = await authenticatedFetch("/v1/settings/codex-auto-approve-hooks", {
        signal,
      });
      if (response.status === 404) return null;
      const current = await readPreference(response);
      if (!signal.aborted) setPreferenceUnknown(false);
      return current;
    },
  });
  const savePreference = useMutation({
    mutationFn: async (enabled: boolean) =>
      readPreference(
        await authenticatedFetch("/v1/settings/codex-auto-approve-hooks", {
          method: "PUT",
          retryRateLimited: false,
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled }),
        }),
      ),
    onSuccess: async (saved) => {
      await client.cancelQueries({ queryKey: preferenceKey, exact: true });
      client.setQueryData(preferenceKey, saved);
    },
    onError: async (error) => {
      if (error instanceof ApiError && error.status === 404) {
        setPreferenceUnknown(false);
        await client.cancelQueries({ queryKey: preferenceKey, exact: true });
        client.setQueryData(preferenceKey, null);
        return;
      }
      setPreferenceUnknown(true);
      await client.cancelQueries({ queryKey: preferenceKey, exact: true });
      await client.resetQueries({ queryKey: preferenceKey, exact: true });
    },
  });

  if (preference.isSuccess && preference.data === null) return null;

  return (
    <SettingsItem entry={CODEX_AUTO_APPROVE_HOOKS_ENTRY}>
      <div className="flex items-start justify-between gap-6">
        <SettingsEntryLabel entry={CODEX_AUTO_APPROVE_HOOKS_ENTRY} />
        {!preferenceUnknown && !preference.isError && (
          <Switch
            {...settingsControlProps(CODEX_AUTO_APPROVE_HOOKS_ENTRY, "toggle")}
            checked={preference.data?.enabled === true}
            disabled={!preference.data || preference.isFetching || savePreference.isPending}
            onCheckedChange={(enabled) => savePreference.mutate(enabled)}
            className="mt-0.5 shrink-0"
          />
        )}
      </div>
      {(preference.isError || (preferenceUnknown && !preference.isFetching)) && (
        <p role="alert" className="mt-3 text-sm">
          Could not load Codex hook review setting.{" "}
          <Button
            variant="ghost"
            size="sm"
            {...settingsControlProps(CODEX_AUTO_APPROVE_HOOKS_ENTRY, "retry")}
            disabled={preference.isFetching || savePreference.isPending}
            onClick={() => void preference.refetch()}
          >
            Retry
          </Button>
        </p>
      )}
      {savePreference.isError && (
        <p role="alert" className="mt-3 text-sm">
          Could not confirm the Codex hook review setting change. Check the current setting and try
          again.
        </p>
      )}
    </SettingsItem>
  );
}
