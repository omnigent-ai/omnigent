/** An absolute HTTP or HTTPS address, or null for anything a browser shouldn't open. */
export function externalUrl(href: string | null | undefined): URL | null {
  if (!href) return null;
  let url: URL;
  try {
    url = new URL(href);
  } catch {
    return null;
  }
  return (url.protocol === "http:" || url.protocol === "https:") && url.hostname ? url : null;
}

function within(host: string, domain: string): boolean {
  return host === domain || host.endsWith(`.${domain}`);
}

const KINDS: { matches: (host: string, path: string) => boolean; type: string }[] = [
  {
    matches: (host, path) => host === "docs.google.com" && path.startsWith("/document/"),
    type: "Google Doc",
  },
  {
    matches: (host, path) => host === "docs.google.com" && path.startsWith("/spreadsheets/"),
    type: "Google Sheet",
  },
  {
    matches: (host, path) => host === "docs.google.com" && path.startsWith("/presentation/"),
    type: "Google Slides",
  },
  { matches: (host) => host === "drive.google.com", type: "Google Drive" },
  {
    matches: (host, path) =>
      (within(host, "atlassian.net") && path.startsWith("/wiki/")) ||
      host.startsWith("confluence."),
    type: "Confluence page",
  },
  {
    matches: (host, path) => within(host, "atlassian.net") && path.startsWith("/browse/"),
    type: "Jira issue",
  },
  {
    matches: (host) => within(host, "notion.so") || within(host, "notion.site"),
    type: "Notion page",
  },
  { matches: (host) => within(host, "slack.com"), type: "Slack" },
  { matches: (host) => within(host, "databricksapps.com"), type: "Databricks app" },
  {
    matches: (host) => within(host, "databricks.com") || within(host, "azuredatabricks.net"),
    type: "Databricks",
  },
];

/** What a link points at when its site is a well-known kind, e.g. "Google Doc"; else null. */
export function linkType(url: URL): string | null {
  const host = url.hostname.toLowerCase();
  return KINDS.find((entry) => entry.matches(host, url.pathname))?.type ?? null;
}

/** Whether a link is a pull or merge request, which a ticket lists with its live status. */
export function isPullRequestLink(url: URL): boolean {
  return /\/(?:pull|pull-requests|merge_requests)\/[1-9][0-9]*(?:\/|$)/.test(url.pathname);
}

/** A short label for where a link goes: its kind, or its site when the kind isn't known. */
export function linkLabel(url: URL): string {
  return linkType(url) ?? url.host;
}
