import { GlobeIcon, Link2Icon, PinOffIcon, ServerIcon } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { followLinkWithPopupFallback } from "@/lib/openLinkInApp";
import { projectFileContentViewerUrl, projectViewerLinkWithoutSliceKey } from "@/lib/projectUrl";
import { useRebasePath } from "@/lib/routing";
import {
  isLoopbackUrl,
  normalizePinnableUrl,
  parsePinnableUrl,
  pinResultMessage,
  pinSessionLink,
  shortUrlLabel,
  unpinSessionLink,
  usePinnedSessionLinks,
} from "@/lib/pinnedSessionLinks";

export function ComposerSessionLinksMenu({
  conversationId,
}: {
  conversationId: string | null | undefined;
}) {
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  const pins = usePinnedSessionLinks(conversationId);
  const rebasePath = useRebasePath();

  useEffect(() => {
    setOpen(false);
    setDraft("");
    setMessage(null);
  }, [conversationId]);

  if (!conversationId) return null;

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
        {pins.length === 0 ? (
          <p className="px-1 py-2 text-sm text-muted-foreground">
            Nothing pinned yet. Pin a link from a message or paste an address above.
          </p>
        ) : (
          <ul aria-label="Pinned links" className="flex flex-col">
            {pins.map((pin) => {
              const href =
                projectViewerLinkWithoutSliceKey(pin.target) ??
                projectFileContentViewerUrl(pin.target, rebasePath)?.href ??
                pin.target;
              const url = normalizePinnableUrl(pin.target);
              const Icon = url && isLoopbackUrl(url) ? ServerIcon : GlobeIcon;
              return (
                <li
                  key={pin.target}
                  data-testid="session-links-pinned-row"
                  className="flex items-center gap-1"
                >
                  <a
                    href={href}
                    target="_blank"
                    rel="noopener noreferrer"
                    onClick={(event) => followLinkWithPopupFallback(event, href, conversationId)}
                    title={pin.target}
                    className="flex min-w-0 flex-1 items-start gap-2 rounded px-1 py-1 text-left hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
                  >
                    <Icon className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden />
                    <span className="flex min-w-0 flex-col">
                      <span className="truncate text-sm text-foreground">{pin.label}</span>
                      {pin.target !== pin.label ? (
                        <span className="truncate text-xs text-muted-foreground">{pin.target}</span>
                      ) : null}
                    </span>
                  </a>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    aria-label={`Unpin ${pin.label}`}
                    title={`Unpin ${pin.label}`}
                    onClick={() =>
                      setMessage(pinResultMessage(unpinSessionLink(conversationId, pin)))
                    }
                    className="shrink-0"
                  >
                    <PinOffIcon className="size-3.5" aria-hidden />
                  </Button>
                </li>
              );
            })}
          </ul>
        )}
      </PopoverContent>
    </Popover>
  );
}
