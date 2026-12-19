/** The fetch both host Chrome browser clients share; `chrome_browser_setup.py` is its other end. */

import { errorText, UNREACHABLE } from "@/components/ChromeBrowserPane/chromeBrowserSetupApi";
import { authenticatedFetch } from "@/lib/identity";

export interface HostChromeBrowserAnswer {
  /**
   * The route's `status`; `forbidden` for anyone but the host's owner, `server_not_supported`
   * from a server without the route, `not_found` for any other 404, `error` when unreachable.
   */
  status: string;
  /** The JSON body's fields; empty when there was none. */
  fields: Record<string, unknown>;
  /** What to show when `status` isn't `ok`. */
  error?: string;
}

/** Call `/v1/hosts/{hostId}/chrome_browser/{route}`; *notOwner* is the text for a 403. */
export async function callHostChromeBrowserRoute(
  hostId: string,
  route: string,
  init: RequestInit,
  notOwner: string,
): Promise<HostChromeBrowserAnswer> {
  let response: Response;
  try {
    response = await authenticatedFetch(
      `/v1/hosts/${encodeURIComponent(hostId)}/chrome_browser/${route}`,
      init,
    );
  } catch {
    return { status: "error", fields: {}, error: UNREACHABLE };
  }
  const body: unknown = await response.json().catch(() => null);
  const fields = typeof body === "object" && body !== null ? (body as Record<string, unknown>) : {};
  // The host's owner, not the session's: errorText's own 403 text names sessions.
  if (response.status === 403) return { status: "forbidden", fields, error: notOwner };
  // FastAPI's own answer to a path it has no route for, as opposed to "host not found".
  if (response.status === 404 && fields.detail === "Not Found") {
    return { status: "server_not_supported", fields, error: errorText(fields, 404) };
  }
  // Any other 404, such as the feature turned off or an unknown host, says why itself.
  if (response.status === 404 && typeof fields.status !== "string") {
    return { status: "not_found", fields, error: errorText(fields, 404) };
  }
  const status = typeof fields.status === "string" ? fields.status : "error";
  return status === "ok"
    ? { status, fields }
    : { status, fields, error: errorText(fields, response.status) };
}
