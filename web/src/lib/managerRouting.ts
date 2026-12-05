import { authenticatedFetch } from "./identity";
import { SLICE_KEY_HEADER } from "./routingKey";

async function routingRefusal(response: Response): Promise<{ slice_key: string | null } | null> {
  if (response.status !== 400) return null;
  try {
    const error = (await response.clone().json()).error;
    return error?.code === "wrong_replica" &&
      (typeof error.slice_key === "string" || error.slice_key === null)
      ? error
      : null;
  } catch {
    return null;
  }
}

/** Retry only an explicit refusal made before manager setup wrote anything. */
export async function managerSetupFetch(path: string, init: RequestInit): Promise<Response> {
  const response = await authenticatedFetch(path, init);
  const refusal = await routingRefusal(response);
  if (refusal === null) return response;
  init.signal?.throwIfAborted();
  const headers = new Headers(init.headers);
  // An explicit empty key prevents modal-host affinity from overriding a keyless retry.
  headers.set(SLICE_KEY_HEADER, refusal.slice_key ?? "");
  let retried = await authenticatedFetch(path, { ...init, headers });
  let repeated = await routingRefusal(retried);
  if (refusal.slice_key && repeated?.slice_key === null) {
    init.signal?.throwIfAborted();
    const keylessHeaders = new Headers(headers);
    keylessHeaders.set(SLICE_KEY_HEADER, "");
    retried = await authenticatedFetch(path, { ...init, headers: keylessHeaders });
    repeated = await routingRefusal(retried);
  }
  if (repeated !== null) {
    throw new Error("Your host just moved; try again.");
  }
  return retried;
}
