import { parseHttpUrl } from "@/lib/openLinkInApp";
import { TicketPullRequestLink } from "./TicketPullRequestLink";

/** Output payloads remain untrusted even when an older server served them. */
export function FactoryTicketOutputLink({ payload }: { payload: Record<string, unknown> }) {
  if (payload.type !== "pull_request" || typeof payload.url !== "string") return null;
  const url = payload.url;
  if (!/^https?:\/\//i.test(url) || /\s/.test(url)) return null;
  const parsed = parseHttpUrl(url);
  if (!parsed || parsed.username || parsed.password) return null;
  return <TicketPullRequestLink url={url} parsed={parsed} compact />;
}
