// The message for a change that didn't reach the server, shown by actions that
// have no failure UI of their own (mark unread, pausing or deleting an
// automation, filing a session in a project).

import { showToast } from "@/components/ui/toast";

/**
 * The failure message for `action`. A rate limit is named: the request was
 * already retried on its own, so the user only needs to know to try later.
 *
 * @param action - What failed, completing "Couldn't …": "pause the automation".
 * @param error - The failure: an `ApiError`, a `Response`, or anything thrown.
 * @returns The message.
 */
export function actionFailedMessage(action: string, error: unknown): string {
  const status =
    typeof error === "object" && error !== null && "status" in error ? error.status : undefined;
  return status === 429
    ? `Couldn't ${action}: rate limited. Try again shortly.`
    : `Couldn't ${action}.`;
}

/**
 * Tell the user `action` didn't go through. Repeats of one message, as from a
 * bulk mark-read that runs into a rate limit, share one toast.
 *
 * @param action - What failed, completing "Couldn't …".
 * @param error - The failure, so a rate limit can be named.
 */
export function showActionFailed(action: string, error: unknown): void {
  const message = actionFailedMessage(action, error);
  showToast(message, { id: `action-failed:${message}` });
}
