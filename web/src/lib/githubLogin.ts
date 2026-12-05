// What a GitHub login looks like, for showing and finding logins in text. Display and filtering
// only: what may run as an account is for the host, which knows the logins gh is signed in to.

/** GitHub's cap on a login's length, a managed user's `_` and enterprise code included. */
export const GITHUB_LOGIN_MAX_LENGTH = 39;

/**
 * A login, unanchored, to build other patterns from: letters, digits and single inner hyphens,
 * then a managed user's `_` and enterprise code, as in `mona-cat_octo`. ASCII only. Pair it
 * with {@link looksLikeGitHubLogin}, which also holds the length cap.
 */
export const GITHUB_LOGIN_PATTERN = "[A-Za-z0-9](?:-?[A-Za-z0-9])*(?:_[A-Za-z0-9]+)?";

const WHOLE_LOGIN = new RegExp(`^${GITHUB_LOGIN_PATTERN}$`);

/** Whether `text` has the shape of a GitHub login, so it can be shown or linked as one. */
export function looksLikeGitHubLogin(text: string): boolean {
  return text.length <= GITHUB_LOGIN_MAX_LENGTH && WHOLE_LOGIN.test(text);
}
