import { ExternalLinkIcon, LinkIcon } from "lucide-react";
import { parseHttpUrl } from "@/lib/openLinkInApp";
import { safeProjectLinkUrl } from "@/lib/projectLinkUrl";
import { TicketPullRequestLink } from "./TicketPullRequestLink";

/** Output payloads remain untrusted even when an older server served them. */
export function FactoryTicketOutputLink({ payload }: { payload: Record<string, unknown> }) {
  if (typeof payload.url !== "string") return null;
  const url = payload.url;
  if (payload.type === "link") {
    const destination = safeProjectLinkUrl(url);
    if (!destination) return null;
    const parsed = new URL(destination);
    return (
      <a
        href={destination}
        target="_blank"
        rel="noopener noreferrer"
        title={destination}
        className="flex min-w-0 items-center gap-3 rounded-md p-2 text-foreground transition-colors hover:bg-muted/40 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none focus-visible:ring-inset"
      >
        <LinkIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
        <span className="min-w-0 flex-1 wrap-anywhere">
          <span className="block text-sm font-medium">
            {parsed.host}
            {parsed.pathname}
          </span>
          <span className="block text-sm text-muted-foreground">External link</span>
        </span>
        <ExternalLinkIcon aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
      </a>
    );
  }
  if (payload.type !== "pull_request") return null;
  if (!/^https?:\/\//i.test(url) || /\s/.test(url)) return null;
  const parsed = parseHttpUrl(url);
  if (!parsed || parsed.username || parsed.password) return null;
  return <TicketPullRequestLink url={url} parsed={parsed} compact />;
}
