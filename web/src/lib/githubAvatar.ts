const GITHUB_LOGIN = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$/;

/**
 * GitHub's public avatar for a github.com login, read without credentials. Other hosts'
 * logins name other people, and bot or team names have no picture, so they get none.
 */
export function githubAvatarUrl(
  login: string,
  host: string | null | undefined,
): string | undefined {
  if (host !== "github.com" || !GITHUB_LOGIN.test(login)) return undefined;
  return `https://avatars.githubusercontent.com/${encodeURIComponent(login)}?s=64`;
}
