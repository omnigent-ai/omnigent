// PR author avatars: GitHub pictures where available, else initials colored so each
// person in a list stays recognizable.

import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { githubAvatarUrl } from "@/lib/githubAvatar";
import { cn } from "@/lib/utils";

/**
 * Space colors evenly and group shared suffixes without provider-specific rules.
 * The same author set keeps its colors; adding or removing authors can shift them.
 */
export function pullRequestAuthorHues(
  authors: readonly (string | null | undefined)[],
): Map<string, number> {
  const identities = authors.flatMap((author) => (author ? [author.toLowerCase()] : []));
  const unique = [...new Set(identities)].sort((a, b) => {
    const reversedA = [...a].reverse().join("");
    const reversedB = [...b].reverse().join("");
    return reversedA < reversedB ? -1 : reversedA > reversedB ? 1 : 0;
  });
  return new Map(unique.map((author, index) => [author, (index * 360) / unique.length]));
}

/** A person's GitHub picture on github.com, over their colored initial while it loads. */
export function PullRequestAuthorAvatar({
  author,
  hue,
  host,
}: {
  author: string | null | undefined;
  hue: number | undefined;
  /** The forge's host, e.g. `github.com`; other hosts show only the initial. */
  host?: string | null;
}) {
  const initial = author?.[0]?.toUpperCase() ?? "?";
  const className = cn(
    "inline-flex size-4 shrink-0 items-center justify-center rounded-full text-[9px] font-semibold",
    hue === undefined && "bg-muted text-muted-foreground",
  );
  // Uniform perceptual lightness keeps white initials legible across the hue wheel.
  const style =
    hue === undefined ? undefined : { backgroundColor: `oklch(0.48 0.13 ${hue})`, color: "#fff" };
  const source = author ? githubAvatarUrl(author, host) : undefined;
  if (!source) {
    return (
      <span aria-hidden className={className} style={style}>
        {initial}
      </span>
    );
  }
  return (
    <Avatar aria-hidden data-testid="pull-request-author-avatar" className="size-4">
      <AvatarImage src={source} alt="" loading="lazy" decoding="async" draggable={false} />
      <AvatarFallback className={className} style={style}>
        {initial}
      </AvatarFallback>
    </Avatar>
  );
}
