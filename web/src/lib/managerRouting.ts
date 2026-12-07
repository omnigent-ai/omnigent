import { authenticatedFetch } from "./identity";
import { SLICE_KEY_HEADER } from "./routingKey";

async function routingRefusal(
  response: Response,
  requireReplaySafe: boolean,
): Promise<{ slice_key: string | null; replay_safe?: boolean } | null> {
  if (response.status !== 400) return null;
  try {
    const error = (await response.clone().json()).error;
    return error?.code === "wrong_replica" &&
      (!requireReplaySafe || error.replay_safe === true) &&
      (typeof error.slice_key === "string" || error.slice_key === null)
      ? error
      : null;
  } catch {
    return null;
  }
}

/** Retry only an explicit refusal made before manager setup wrote anything. */
export async function managerSetupFetch(path: string, init: RequestInit): Promise<Response> {
  // Keep initial host affinity, but let this layer alone decide whether to replay.
  const request = { ...init, retryRouting: false };
  const response = await authenticatedFetch(path, request);
  const refusal = await routingRefusal(response, init.method === "PATCH");
  if (refusal === null) return response;
  init.signal?.throwIfAborted();
  const headers = new Headers(init.headers);
  // An explicit empty key prevents modal-host affinity from overriding a keyless retry.
  headers.set(SLICE_KEY_HEADER, refusal.slice_key ?? "");
  let retried = await authenticatedFetch(path, { ...request, headers });
  let repeated = await routingRefusal(retried, init.method === "PATCH");
  if (refusal.slice_key && repeated?.slice_key === null) {
    init.signal?.throwIfAborted();
    const keylessHeaders = new Headers(headers);
    keylessHeaders.set(SLICE_KEY_HEADER, "");
    retried = await authenticatedFetch(path, { ...request, headers: keylessHeaders });
    repeated = await routingRefusal(retried, init.method === "PATCH");
  }
  if (repeated !== null) {
    throw new Error("Your host just moved; try again.");
  }
  return retried;
}
