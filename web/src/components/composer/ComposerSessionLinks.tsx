import {
  FileTextIcon,
  GitPullRequestIcon,
  GlobeIcon,
  Link2Icon,
  PinIcon,
  PinOffIcon,
  ServerIcon,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState, type FormEvent, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import type { AnyBlock } from "@/lib/blocks";
import type { ComposerPullRequest } from "@/hooks/useComposerGitStatus";
import { resolveChatFilePath } from "@/hooks/useWorkspaceChangedFiles";
import { gitProviderCopy } from "@/lib/gitProviders";
import { followLinkWithPopupFallback, parseHttpUrl } from "@/lib/openLinkInApp";
import {
  isPinned,
  MAX_PINNED_SESSION_LINKS,
  parsePinnableUrl,
  pinSessionLink,
  unpinSessionLink,
  usePinnedSessionLinks,
  type FileIdentity,
  type PinnedSessionLink,
  type PinResult,
  type UnpinResult,
} from "@/lib/pinnedSessionLinks";
import {
  collectSessionArtifacts,
  isLoopbackUrl,
  normalizeArtifactUrl,
  shortUrlLabel,
} from "@/lib/sessionArtifacts";
import { cn } from "@/lib/utils";
import { useFileViewer, useWorkspacePaths } from "@/shell/FileViewerContext";
import { useChatStore } from "@/store/chatStore";
import { COMPOSER_WORKSPACE_COLLAPSED_LABEL_CLASS } from "./ChatComposer";

const NO_BLOCKS: readonly AnyBlock[] = [];
const NO_PULL_REQUESTS: readonly ComposerPullRequest[] = [];
const TERMINAL_PULL_REQUEST_STATES = new Set(["MERGED", "CLOSED"]);

/** Opens a pinned or listed file in the session's file viewer, or null when it can't. */
function useFileOpener(): (path: string) => (() => void) | null {
  const openFile = useFileViewer();
  const { root, home } = useWorkspacePaths();
  return useMemo(
    () => (path: string) => {
      const resolved = openFile ? resolveChatFilePath(path, root, home) : null;
      return openFile && resolved ? () => openFile(resolved.path) : null;
    },
    [openFile, root, home],
  );
}

function PinIconFor({ link, className }: { link: PinnedSessionLink; className?: string }) {
  if (link.kind === "file") return <FileTextIcon className={className} aria-hidden />;
  const url = normalizeArtifactUrl(link.target);
  return url && isLoopbackUrl(url) ? (
    <ServerIcon className={className} aria-hidden />
  ) : (
    <GlobeIcon className={className} aria-hidden />
  );
}

const CHIP_CLASS =
  "flex h-6 shrink-0 items-center gap-1 rounded-md px-1 text-sm text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 disabled:cursor-default disabled:opacity-50";

/**
 * The session's pinned links and files as chips in the composer workspace bar, in pin order.
 * A link opens where links open; a file opens in the file viewer. Labels give way to icons
 * when the bar runs out of room.
 */
export function ComposerPinnedLinks({
  conversationId,
  className,
}: {
  conversationId: string | null | undefined;
  className?: string;
}) {
  const pins = usePinnedSessionLinks(conversationId);
  const fileOpener = useFileOpener();
  if (!conversationId || pins.length === 0) return null;
  return (
    <ul
      aria-label="Pinned links"
      data-testid="composer-pinned-links"
      className={cn("flex min-w-0 items-center gap-0.5", className)}
    >
      {pins.map((pin) => {
        const content = (
          <>
            <PinIconFor link={pin} className="size-3.5 shrink-0" />
            <span className={cn("max-w-40 truncate", COMPOSER_WORKSPACE_COLLAPSED_LABEL_CLASS)}>
              {pin.label}
            </span>
          </>
        );
        if (pin.kind === "url") {
          return (
            <li key={`url:${pin.target}`} className="flex shrink-0">
              <a
                href={pin.target}
                target="_blank"
                rel="noopener noreferrer"
                onClick={(event) => followLinkWithPopupFallback(event, pin.target, conversationId)}
                data-testid="composer-pinned-link"
                aria-label={pin.label}
                title={pin.target}
                className={CHIP_CLASS}
              >
                {content}
              </a>
            </li>
          );
        }
        const open = fileOpener(pin.target);
        return (
          <li key={`file:${pin.target}`} className="flex shrink-0">
            <button
              type="button"
              data-testid="composer-pinned-link"
              aria-label={pin.label}
              title={open ? pin.target : `${pin.target} can't be opened here`}
              disabled={!open}
              onClick={open ?? undefined}
              className={CHIP_CLASS}
            >
              {content}
            </button>
          </li>
        );
      })}
    </ul>
  );
}

/** What to tell the user after a pin or unpin, or null when it took effect. */
function pinResultMessage(result: PinResult | UnpinResult): string | null {
  if (result === "full")
    return `Unpin a link to pin another (${MAX_PINNED_SESSION_LINKS} at most).`;
  if (result === "invalid") return "That link is too long to pin.";
  if (result === "unavailable") return "Pins are saved once you're signed in.";
  if (result === "unsaved")
    return "This browser couldn't save the change. Check its storage settings.";
  return null;
}

function PinToggle({
  conversationId,
  link,
  pinned,
  full,
  fileIdentity,
  onResult,
}: {
  conversationId: string;
  link: PinnedSessionLink;
  pinned: boolean;
  full: boolean;
  fileIdentity: FileIdentity;
  onResult: (message: string | null) => void;
}) {
  const label = `${pinned ? "Unpin" : "Pin"} ${link.label}`;
  return (
    <Button
      type="button"
      variant="ghost"
      size="icon-xs"
      aria-label={label}
      aria-pressed={pinned}
      title={!pinned && full ? `Unpin a link to pin another` : label}
      disabled={!pinned && full}
      onClick={() => {
        const result = pinned
          ? unpinSessionLink(conversationId, link, fileIdentity)
          : pinSessionLink(conversationId, link, fileIdentity);
        onResult(pinResultMessage(result));
      }}
      className={cn("shrink-0", pinned ? "text-foreground" : "text-muted-foreground")}
    >
      {pinned ? <PinOffIcon className="size-3.5" aria-hidden /> : <PinIcon className="size-3.5" />}
    </Button>
  );
}

function Row({
  icon,
  title,
  detail,
  open,
  trailing,
  testId,
}: {
  icon: ReactNode;
  title: string;
  detail: string | null;
  /** An http(s) URL opens as a link; a callback opens in the app; null shows plain text. */
  open: { href: string; conversationId: string } | (() => void) | null;
  trailing?: ReactNode;
  testId: string;
}) {
  const body = (
    <>
      <span className="flex h-5 w-4 shrink-0 items-center justify-center text-muted-foreground">
        {icon}
      </span>
      <span className="flex min-w-0 flex-1 flex-col">
        <span className="truncate text-sm text-foreground">{title}</span>
        {detail && detail !== title ? (
          <span className="truncate text-xs text-muted-foreground">{detail}</span>
        ) : null}
      </span>
    </>
  );
  const bodyClass =
    "flex min-w-0 flex-1 items-start gap-2 rounded px-1 py-1 text-left hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50";
  let opener: ReactNode;
  if (open === null) {
    opener = <span className={cn(bodyClass, "hover:bg-transparent")}>{body}</span>;
  } else if (typeof open === "function") {
    opener = (
      <button type="button" onClick={open} className={bodyClass} title={detail ?? title}>
        {body}
      </button>
    );
  } else {
    opener = (
      <a
        href={open.href}
        target="_blank"
        rel="noopener noreferrer"
        onClick={(event) => followLinkWithPopupFallback(event, open.href, open.conversationId)}
        className={bodyClass}
        title={open.href}
      >
        {body}
      </a>
    );
  }
  return (
    <li data-testid={testId} className="flex items-center gap-1">
      {opener}
      {trailing}
    </li>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section aria-label={title} className="flex flex-col gap-0.5">
      <h3 className="px-1 pt-1 text-xs font-medium text-muted-foreground">{title}</h3>
      <ul className="flex flex-col">{children}</ul>
    </section>
  );
}

/**
 * Lists what this session produced, from the loaded transcript: links the agent shared, local
 * servers its tools started, files it wrote, and its pull requests. Any link or file can be
 * pinned above the composer, and a pasted address can be pinned directly.
 */
export function ComposerSessionLinksMenu({
  conversationId,
  pullRequests = NO_PULL_REQUESTS,
}: {
  conversationId: string | null | undefined;
  pullRequests?: readonly ComposerPullRequest[];
}) {
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  const pins = usePinnedSessionLinks(conversationId);
  // The transcript is only scanned while the menu is open, and only once it is this session's.
  const blocks = useChatStore((s) =>
    open && s.conversationId === conversationId ? s.blocks : NO_BLOCKS,
  );
  const hasMoreHistory = useChatStore(
    (s) => s.conversationId === conversationId && s.hasMoreHistory,
  );
  const { root, home } = useWorkspacePaths();
  const fileIdentity = useCallback(
    (path: string) => resolveChatFilePath(path, root, home)?.path ?? path,
    [root, home],
  );
  const artifacts = useMemo(
    () => collectSessionArtifacts(blocks, fileIdentity),
    [blocks, fileIdentity],
  );
  // The PR chip already shows a closed or merged PR; the menu lists the open ones.
  const openPullRequests = useMemo(
    () =>
      pullRequests.filter((pr) => !TERMINAL_PULL_REQUEST_STATES.has(pr.state?.toUpperCase() ?? "")),
    [pullRequests],
  );
  const fileOpener = useFileOpener();

  useEffect(() => {
    setOpen(false);
    setDraft("");
    setMessage(null);
  }, [conversationId]);

  if (!conversationId) return null;
  const full = pins.length >= MAX_PINNED_SESSION_LINKS;

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const url = parsePinnableUrl(draft);
    if (!url) {
      setMessage("Enter a web address, like localhost:3000 or example.com/dashboard.");
      return;
    }
    const problem = pinResultMessage(
      pinSessionLink(conversationId, { kind: "url", target: url.href, label: shortUrlLabel(url) }),
    );
    setMessage(problem);
    if (problem === null) setDraft("");
  };

  const toggle = (link: PinnedSessionLink) => (
    <PinToggle
      conversationId={conversationId}
      link={link}
      pinned={isPinned(pins, link, fileIdentity)}
      full={full}
      fileIdentity={fileIdentity}
      onResult={setMessage}
    />
  );
  const linkOpener = (href: string) => (parseHttpUrl(href) ? { href, conversationId } : null);
  // Pins whose source isn't listed (a typed address, or one whose message scrolled out) still
  // need a row to unpin from, so they lead their category, newest pin first.
  const pinRecency = [...pins].reverse();
  const unlistedUrlPins = pinRecency.filter(
    (pin) => pin.kind === "url" && !artifacts.links.some((link) => link.url === pin.target),
  );
  const unlistedFilePins = pinRecency.filter(
    (pin) =>
      pin.kind === "file" &&
      !artifacts.files.some((file) => fileIdentity(file.path) === fileIdentity(pin.target)),
  );
  const hasEntries =
    unlistedUrlPins.length +
      unlistedFilePins.length +
      artifacts.links.length +
      artifacts.files.length +
      openPullRequests.length >
    0;

  return (
    <Popover modal={false} open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="xs"
          data-testid="composer-session-links"
          aria-label="Session links"
          title="Session links"
          className="shrink-0 gap-1 px-1 font-normal tabular-nums text-muted-foreground md:px-2"
        >
          <Link2Icon className="size-3.5" aria-hidden />
          {pins.length > 0 ? <span aria-hidden>{pins.length}</span> : null}
        </Button>
      </PopoverTrigger>
      <PopoverContent
        side="top"
        align="end"
        collisionPadding={8}
        aria-label="Session links"
        data-testid="composer-session-links-menu"
        className="flex max-h-[min(32rem,var(--radix-popover-content-available-height))] w-[min(26rem,calc(100vw-2rem))] flex-col gap-2 overflow-y-auto p-2"
      >
        <form onSubmit={submit} className="flex items-center gap-1">
          <Input
            value={draft}
            onChange={(event) => {
              setDraft(event.target.value);
              setMessage(null);
            }}
            placeholder="Paste a link to pin"
            aria-label="Link to pin"
            aria-invalid={message !== null && draft !== "" ? true : undefined}
            className="h-7"
          />
          <Button type="submit" size="sm" variant="secondary" disabled={!draft.trim()}>
            Pin
          </Button>
        </form>
        {message ? (
          <p role="status" className="px-1 text-xs text-muted-foreground">
            {message}
          </p>
        ) : null}
        {artifacts.links.length > 0 || unlistedUrlPins.length > 0 ? (
          <Section title="Links">
            {unlistedUrlPins.map((pin) => (
              <Row
                key={`pin:${pin.target}`}
                testId="session-links-pinned-row"
                icon={<PinIconFor link={pin} className="size-4" />}
                title={pin.label}
                detail={pin.target}
                open={linkOpener(pin.target)}
                trailing={toggle(pin)}
              />
            ))}
            {artifacts.links.map((link) => (
              <Row
                key={link.url}
                testId="session-links-link-row"
                icon={
                  link.local ? (
                    <ServerIcon className="size-4" aria-hidden />
                  ) : (
                    <GlobeIcon className="size-4" aria-hidden />
                  )
                }
                title={link.label}
                detail={link.url}
                open={linkOpener(link.url)}
                trailing={toggle({ kind: "url", target: link.url, label: link.label })}
              />
            ))}
          </Section>
        ) : null}
        {artifacts.files.length > 0 || unlistedFilePins.length > 0 ? (
          <Section title="Files">
            {unlistedFilePins.map((pin) => (
              <Row
                key={`pin:${pin.target}`}
                testId="session-links-pinned-row"
                icon={<PinIconFor link={pin} className="size-4" />}
                title={pin.label}
                detail={pin.target}
                open={fileOpener(pin.target)}
                trailing={toggle(pin)}
              />
            ))}
            {artifacts.files.map((file) => (
              <Row
                key={file.path}
                testId="session-links-file-row"
                icon={<FileTextIcon className="size-4" aria-hidden />}
                title={file.label}
                detail={file.path}
                open={fileOpener(file.path)}
                trailing={toggle({ kind: "file", target: file.path, label: file.label })}
              />
            ))}
          </Section>
        ) : null}
        {openPullRequests.length > 0 ? (
          <Section title="Pull requests">
            {openPullRequests.map((pr) => {
              const copy = gitProviderCopy(pr.provider, undefined, pr.provider_display);
              const identity = `${pr.repository} ${copy.prNumberPrefix}${pr.number}`.trim();
              return (
                <Row
                  key={pr.url}
                  testId="session-links-pr-row"
                  icon={<GitPullRequestIcon className="size-4" aria-hidden />}
                  title={pr.title?.trim() || identity}
                  detail={identity}
                  open={linkOpener(pr.url)}
                />
              );
            })}
          </Section>
        ) : null}
        {!hasEntries ? (
          <p className="px-1 py-2 text-sm text-muted-foreground">
            Links and files the agent shares in this session show up here.
          </p>
        ) : null}
        {hasMoreHistory ? (
          <p className="border-t border-border/60 px-1 pt-2 text-xs text-muted-foreground">
            Only loaded messages are listed. Scroll up in the chat to load older ones.
          </p>
        ) : null}
      </PopoverContent>
    </Popover>
  );
}
