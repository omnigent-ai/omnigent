// Typed client for the caller's saved session title instructions and default
// system prompt (`omnigent/server/routes/user_settings.py`). The server adds
// title instructions to the prompt it uses to name the caller's sessions, and
// the default system prompt to every new session's instructions.

import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

const SESSION_TITLE_INSTRUCTIONS_PATH = "/v1/settings/session-title-instructions";
const DEFAULT_SYSTEM_PROMPT_PATH = "/v1/settings/default-system-prompt";

export interface SessionTitleInstructions {
  /** Saved guidance, or null when only the server or default title prompt applies. */
  instructions: string | null;
  /** Longest guidance the server accepts, in characters. */
  max_chars: number;
}

async function readInstructions(path: string): Promise<SessionTitleInstructions> {
  const res = await authenticatedFetch(path);
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as SessionTitleInstructions;
}

/** Save the guidance; null or blank clears it. */
async function saveInstructions(
  path: string,
  instructions: string | null,
): Promise<SessionTitleInstructions> {
  const res = await authenticatedFetch(path, {
    method: "PUT",
    retryRateLimited: true,
    // A newer save of the same setting supersedes a refused one still retrying, which would
    // restore older text.
    replaces: `settings:${path}`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ instructions }),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as SessionTitleInstructions;
}

export const getSessionTitleInstructions = () => readInstructions(SESSION_TITLE_INSTRUCTIONS_PATH);
export const saveSessionTitleInstructions = (instructions: string | null) =>
  saveInstructions(SESSION_TITLE_INSTRUCTIONS_PATH, instructions);

export const getDefaultSystemPrompt = () => readInstructions(DEFAULT_SYSTEM_PROMPT_PATH);
export const saveDefaultSystemPrompt = (instructions: string | null) =>
  saveInstructions(DEFAULT_SYSTEM_PROMPT_PATH, instructions);
