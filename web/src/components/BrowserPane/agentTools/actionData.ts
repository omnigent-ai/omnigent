/**
 * The `data` of an agent browser action's result, from main's JSON answer: its own `ok`
 * dropped, and nothing when that leaves nothing. Both the embedded browser's and the
 * desktop Mac Chrome's results are shaped by it, so the agent reads them the same.
 */
export function actionData(result: string | undefined): Record<string, unknown> | undefined {
  try {
    const parsed: unknown = JSON.parse(result ?? "");
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return undefined;
    const { ok: _ok, ...data } = parsed as Record<string, unknown>;
    return Object.keys(data).length > 0 ? data : undefined;
  } catch {
    return undefined;
  }
}
