import { ExternalLinkIcon, GitPullRequestIcon } from "lucide-react";
import type { TicketPullRequestRead } from "@/lib/factoryApi";
import { parseCodeHostPullRequestUrl } from "@/lib/codeHosts";
import { cn } from "@/lib/utils";
import { TicketPullRequestPills } from "./TicketPullRequestPills";

export const PULL_REQUEST_PATH =
  /^\/(.+?)(?:\/-)?\/(?:pull|pull-requests|merge_requests)\/(\d+)(?:\/|$)/;

export function TicketPullRequestLink({
  url,
  parsed,
  status,
  compact = false,
}: {
  url: string;
  parsed: URL;
  status?: TicketPullRequestRead;
  compact?: boolean;
}) {
  const known = parseCodeHostPullRequestUrl(url);
  const path = PULL_REQUEST_PATH.exec(parsed.pathname);
  const label = known
    ? `${known.repository} #${known.number}`
    : path
      ? `${path[1]} #${path[2]}`
      : `${parsed.host}${parsed.pathname}`;
  return (
    <a
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      title={url}
      className={cn(
        "flex min-w-0 items-center gap-3 text-foreground transition-colors hover:bg-muted/40 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none focus-visible:ring-inset",
        compact ? "rounded-md p-2" : "p-3",
      )}
    >
      <GitPullRequestIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
      <span className="min-w-0 flex-1">
        <span className={cn("block text-sm font-medium", compact ? "wrap-anywhere" : "truncate")}>
          {label}
        </span>
        {status?.availability === "unavailable" ? (
          <span className="block text-sm text-muted-foreground wrap-anywhere">
            {status.reason === "unsupported_host"
              ? "Unavailable: unsupported host"
              : status.reason === "inaccessible"
                ? "Unavailable: private or no access"
                : status.reason === "timeout"
                  ? "Status unavailable: timed out."
                  : status.reason === "provider_error"
                    ? "Status unavailable: provider error."
                    : "Status unavailable. Try again."}
          </span>
        ) : status ? (
          <span className="mt-1 flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
            <TicketPullRequestPills status={status} />
          </span>
        ) : (
          // No state is claimed until the provider shows it.
          <span className="block text-sm text-muted-foreground wrap-anywhere">
            Pull request on {parsed.host}
          </span>
        )}
      </span>
      <ExternalLinkIcon aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
    </a>
  );
}
