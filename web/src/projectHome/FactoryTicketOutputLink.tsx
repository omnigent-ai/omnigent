import { useRebasePath } from "@/lib/routing";
import { ExternalLinkIcon, LinkIcon } from "lucide-react";
import { parseHttpUrl } from "@/lib/openLinkInApp";
import { projectLinkHref } from "@/lib/projectLinkUrl";
import { projectFileContentViewerUrl } from "@/lib/projectUrl";
import { TicketPullRequestLink } from "./TicketPullRequestLink";
import { FactoryTicketMedia } from "./FactoryTicketMedia";
import { FactoryTicketFileLink } from "./FactoryTicketFileLink";

/** Output payloads remain untrusted even when an older server served them. */
export function FactoryTicketOutputLink({
  payload,
  projectId,
}: {
  payload: Record<string, unknown>;
  projectId?: string;
}) {
  const rebasePath = useRebasePath();
  if (
    projectId &&
    payload.type === "file" &&
    payload.kind === "artifact" &&
    typeof payload.file_id === "string" &&
    /^[0-9a-f]{32}$/.test(payload.file_id) &&
    ["image/png", "image/jpeg", "image/gif", "image/webp"].includes(String(payload.content_type))
  ) {
    return (
      <FactoryTicketMedia
        projectId={projectId}
        fileId={payload.file_id}
        alt={typeof payload.filename === "string" ? payload.filename : "Image"}
      />
    );
  }
  if (
    projectId &&
    payload.type === "file" &&
    typeof payload.file_id === "string" &&
    /^[0-9a-f]{32}$/.test(payload.file_id)
  ) {
    // Saved links carry their title; files fall back to their filename.
    const label = [payload.title, payload.filename].find(
      (value): value is string => typeof value === "string" && value.trim() !== "",
    );
    return (
      <FactoryTicketFileLink projectId={projectId} fileId={payload.file_id}>
        {label ?? "File"}
      </FactoryTicketFileLink>
    );
  }
  if (typeof payload.url !== "string") return null;
  const url = payload.url;
  if (payload.type === "link") {
    const safe = projectLinkHref(url);
    if (!safe) return null;
    const destination = projectFileContentViewerUrl(safe, rebasePath)?.href ?? safe;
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
