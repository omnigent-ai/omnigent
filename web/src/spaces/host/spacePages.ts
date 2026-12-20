// Omnigent pages a space can open through the navigation methods. The frame supplies only its
// own prompt text: it never sees URLs or routing parameters, so the host appends which space a
// session started from it works with.
//
// Every helper returns an app-absolute path with its query (`/c/<id>`, `/?prompt=...`). Pass it to
// the router's `navigate`, which places it under the app's mount; for a new tab, rebase it first
// (`useRebasePath`) and resolve it against `window.location.origin`.

import { SPACE_FULL_SCREEN_PARAM } from "@/lib/spaceRailTabs";
import { SPACE_SKILL_INSTRUCTION } from "./spaceBuild";

/**
 * The viewer's prompt followed by a note that names the space and points to the space skill,
 * so the session's `sys_space_*` tools reach its records.
 */
export function composeSpaceContextPrompt(
  prompt: string,
  app: { id: string; name: string },
): string {
  return [
    prompt.trim(),
    "",
    "---",
    `Omnigent added this note because the session was started from the space ${JSON.stringify(app.name)} (space_id ${app.id}). To work with its records: ${SPACE_SKILL_INSTRUCTION}`,
  ].join("\n");
}

/** A space's own page. New sessions started from it return under it. */
export function spaceBoardPath(appId: string): string {
  return `/space/${encodeURIComponent(appId)}`;
}

/**
 * The query parameter that marks New session as started from a space. The session then opens at
 * its usual path and the page adopts it there as the space's session.
 */
export const SPACE_START_PARAM = "space_start";

/**
 * The session ID in a path under `sessionPrefix` (`/c/` rebased), or null for any other page.
 * A segment that isn't valid percent-encoding is kept as written, as `useActiveConversationId`
 * does, so a malformed URL can't break rendering.
 */
export function sessionIdFromPath(pathname: string, sessionPrefix: string): string | null {
  if (!pathname.startsWith(sessionPrefix)) return null;
  const segment = pathname.slice(sessionPrefix.length).replace(/\/$/, "");
  try {
    return decodeURIComponent(segment);
  } catch {
    return segment;
  }
}

function withQuery(path: string, params: Record<string, string | undefined>): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value) {
      query.set(key, value);
    }
  }
  const search = query.toString();
  return search ? `${path}?${search}` : path;
}

/**
 * New session started from the space, with the composer prefilled. The created session is then
 * linked to the space (see `useAdoptStartedSpaceSession`). The space beside it fills the screen
 * only with `fullScreen`; a link with a prompt and without it shows the composer.
 */
export function spaceBoardNewSessionUrl(
  appId: string,
  prompt: string,
  { fullScreen = false, append }: { fullScreen?: boolean; append?: string } = {},
): string {
  return withQuery("/", {
    prompt,
    [PROMPT_APPEND_PARAM]: append,
    [SPACE_START_PARAM]: appId,
    [SPACE_FULL_SCREEN_PARAM]: fullScreen ? appId : undefined,
  });
}

/**
 * Text New session adds after the message it already holds; with none, it takes `prompt`. A
 * space's later Reply uses it so the viewer's edits to the message stay.
 */
export const PROMPT_APPEND_PARAM = "prompt_append";

/** New session with the composer prefilled; the viewer still chooses where it runs and starts it. */
export function spaceNewSessionUrl(prompt: string): string {
  return withQuery("/", { prompt });
}

export function spaceSessionUrl(sessionId: string): string {
  return `/c/${encodeURIComponent(sessionId)}`;
}
