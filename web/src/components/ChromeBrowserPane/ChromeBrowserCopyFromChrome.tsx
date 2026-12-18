/**
 * The "Copy from my Chrome" choice of the Chrome browser's "Add sign-ins…" dialog, and what the
 * pane shows while and after it copies: the owner's cookies for chosen sites, from their everyday
 * Chrome on the host into this browser.
 */

import { LoaderCircleIcon, TriangleAlertIcon, XIcon } from "lucide-react";
import { type FormEvent, useId, useState } from "react";
import { Label } from "@/components/scheduled/Label";
import { Button } from "@/components/ui/button";
import { DialogFooter } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { CardShell } from "./ChromeBrowserSetupCard";
import { pageSite, signInSite } from "./chromeBrowserProtocol";
import type { CopySignInsResult } from "./chromeBrowserSetupApi";

const INVALID_SITE = "Enter a site like example.com, or paste its address.";

/** A footer that stays at the bottom of a scrolling dialog body, over the content it covers. */
export const PINNED_FOOTER_CLASS = "sticky bottom-0 -mx-1 mt-auto bg-popover px-1 pt-2";

/** The title of what says why cookies weren't copied. */
export function copyRefusalTitle(result: CopySignInsResult): string {
  if (result.status === "failed") return "Not every cookie was copied";
  switch (result.reason) {
    case "unsupported_platform":
      return "Copying from your Chrome isn't supported on this host yet";
    case "no_source":
      return "There's no Chrome to copy from on this host";
    case "source_not_owned":
      return "This Chrome belongs to another user";
    case "keychain_no_screen":
      return "No one is at the Mac to answer macOS";
    case "keychain_waiting":
    case "keychain_cooldown":
      return "Try again in a moment";
    case "keychain_denied":
    case "keychain_timeout":
    case "keychain_missing":
      return "macOS didn't share Chrome's cookie key";
    default:
      return "Cookies weren't copied";
  }
}

/** The host's reason, or a general one. */
export function copyRefusalText(result: CopySignInsResult): string {
  return result.error ?? "The host couldn't copy the cookies.";
}

/** Whether a preview means the choice shows a refusal instead of the sites. */
export function previewRefuses(preview: CopySignInsResult): boolean {
  return preview.status !== "ok" && preview.status !== "busy";
}

/** Where sign-ins go: the session host's Chrome, or the desktop's Mac Chrome. */
export type SignInsPlace = "host" | "mac";

/** The copy's wording, for the session host's Chrome or the desktop's Mac Chrome. */
const COPY_TEXT = {
  host: {
    looking: "Looking for your Chrome on this host…",
    configured: "Filled in from this host's profile setup. Add or remove sites for this copy only.",
    none: "No sites are set for this host.",
    keychain:
      'On the Mac, macOS asks each time whether the program running this host (usually "python3", not Omnigent) may use "Chrome Safe Storage" in your Keychain. That key decrypts all of Chrome\'s cookies and saved passwords.',
    allow:
      "Choose Allow. Always Allow would let any script that program runs, agents included, read the key without asking.",
    warning: "Every agent on this host can use these sign-ins.",
    shared:
      "All sessions on this host share this browser. After copying, any agent here can use these sites as you, and any program or user on this computer can read the cookies through the browser's local debugging port.",
  },
  mac: {
    looking: "Looking for your Chrome…",
    configured:
      "Filled in from this server's sign-in setting. Add or remove sites for this copy only.",
    none: "No sites are set on this server.",
    keychain:
      'macOS may ask whether Omnigent may use "Chrome Safe Storage" in your Keychain. That key decrypts Chrome\'s cookies and saved passwords; it stays in the desktop app.',
    allow: "Choose Allow to copy. Always Allow lets Omnigent read the key again without asking.",
    warning: "Every session you let use your Mac's Chrome can use these sign-ins.",
    shared:
      "All your sessions share this Mac's Chrome profile. After copying, any session you allowed can use these sites as you. That Chrome has no debugging port, so other programs can't reach it.",
  },
} as const;

export interface CopyFromChromeChoiceProps {
  /** What the host would copy from, or why it can't; null while it is asked. */
  preview: CopySignInsResult | null;
  /** The tab's current page, whose site is suggested when the host lists none. */
  currentUrl: string;
  onCancel: () => void;
  onCopy: (domains: string[]) => void;
  /** Switch to "Sign in in a Chrome window"; absent when the host can't open one. */
  onUseWindow?: () => void;
  /** Where the copy goes; the host's Chrome when absent. */
  place?: SignInsPlace;
}

export function CopyFromChromeChoice({
  preview,
  place = "host",
  currentUrl,
  onCancel,
  onCopy,
  onUseWindow,
}: CopyFromChromeChoiceProps) {
  if (preview === null) {
    return (
      <>
        <p role="status" className="flex items-center gap-2 text-sm">
          <LoaderCircleIcon aria-hidden className="size-4 animate-spin" />
          {COPY_TEXT[place].looking}
        </p>
        <DialogFooter className={PINNED_FOOTER_CLASS}>
          <Button type="button" variant="outline" onClick={onCancel}>
            Cancel
          </Button>
        </DialogFooter>
      </>
    );
  }
  if (previewRefuses(preview)) {
    return (
      <>
        <div role="alert" className="rounded-lg border border-border px-3 py-2 text-sm">
          <p className="font-medium">{copyRefusalTitle(preview)}</p>
          <p className="text-muted-foreground text-xs">{copyRefusalText(preview)}</p>
        </div>
        <DialogFooter className={PINNED_FOOTER_CLASS}>
          <Button type="button" variant="outline" onClick={onCancel}>
            Cancel
          </Button>
          {onUseWindow && (
            <Button type="button" onClick={onUseWindow}>
              Sign in in a Chrome window
            </Button>
          )}
        </DialogFooter>
      </>
    );
  }
  return (
    <CopyForm
      configured={preview.domains}
      sourceProfile={preview.sourceProfile ?? ""}
      suggested={pageSite(currentUrl)}
      error={preview.status === "busy" ? (preview.error ?? null) : null}
      text={COPY_TEXT[place]}
      onCancel={onCancel}
      onCopy={onCopy}
    />
  );
}

function CopyForm({
  configured,
  sourceProfile,
  suggested,
  error,
  text,
  onCancel,
  onCopy,
}: {
  configured: string[];
  sourceProfile: string;
  suggested: string | null;
  error: string | null;
  text: (typeof COPY_TEXT)[SignInsPlace];
  onCancel: () => void;
  onCopy: (domains: string[]) => void;
}) {
  const fieldId = useId();
  const hintId = useId();
  const errorId = useId();
  const [sites, setSites] = useState<string[]>(configured);
  const [entry, setEntry] = useState("");
  const [invalid, setInvalid] = useState(false);

  const addSite = (site: string) => {
    setSites((previous) => (previous.includes(site) ? previous : [...previous, site]));
  };
  const addEntry = () => {
    if (!entry.trim()) return;
    const site = signInSite(entry);
    setInvalid(site === null);
    if (site === null) return;
    addSite(site);
    setEntry("");
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    // A site typed but not yet added counts, as long as it is one.
    const pending = entry.trim() ? signInSite(entry) : null;
    if (entry.trim() && pending === null) {
      setInvalid(true);
      return;
    }
    const chosen = pending === null || sites.includes(pending) ? sites : [...sites, pending];
    if (chosen.length > 0) onCopy(chosen);
  };

  const shownError = invalid ? INVALID_SITE : error;
  const showSuggestion =
    configured.length === 0 && suggested !== null && !sites.includes(suggested);
  return (
    <form onSubmit={submit} noValidate className="flex flex-col gap-4">
      <p className="text-muted-foreground text-xs">
        Copies your cookies for these sites from your everyday Chrome into this browser. Your Chrome
        isn&apos;t changed, and this browser keeps running.
      </p>
      <div className="flex flex-col gap-1.5">
        <div className="flex items-baseline justify-between gap-2">
          <Label htmlFor={fieldId}>Sites</Label>
          <span className="text-muted-foreground text-xs">
            Each one includes its subdomains and its parent domain&apos;s cookies
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-1.5 rounded-md border border-input px-2 py-1.5">
          <ul aria-label="Sites to copy" className="contents">
            {sites.map((site) => (
              <li
                key={site}
                className="flex items-center gap-1 rounded bg-muted px-1.5 py-0.5 text-xs"
              >
                {site}
                <button
                  type="button"
                  aria-label={`Remove ${site}`}
                  onClick={() => setSites((previous) => previous.filter((item) => item !== site))}
                  className="rounded text-muted-foreground hover:text-foreground"
                >
                  <XIcon aria-hidden className="size-3" />
                </button>
              </li>
            ))}
          </ul>
          <Input
            id={fieldId}
            value={entry}
            onChange={(event) => {
              setEntry(event.currentTarget.value);
              setInvalid(false);
            }}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                addEntry();
              }
            }}
            onBlur={addEntry}
            placeholder="Add a site…"
            spellCheck={false}
            autoCorrect="off"
            autoCapitalize="off"
            autoFocus
            aria-invalid={invalid}
            aria-describedby={shownError === null ? hintId : `${hintId} ${errorId}`}
            className="h-6 min-w-32 flex-1 border-0 px-1 shadow-none focus-visible:ring-0 dark:bg-transparent"
          />
        </div>
        <p id={hintId} className="text-muted-foreground text-xs">
          {configured.length > 0 ? (
            text.configured
          ) : (
            <>
              {text.none}
              {showSuggestion && (
                <>
                  {" "}
                  Suggested:{" "}
                  <button
                    type="button"
                    onClick={() => addSite(suggested)}
                    className="font-medium text-foreground underline"
                  >
                    {suggested}
                  </button>{" "}
                  (this page).
                </>
              )}
            </>
          )}
        </p>
        {shownError !== null && (
          <p id={errorId} role="alert" className="text-destructive text-xs">
            {shownError}
          </p>
        )}
      </div>
      <p className="text-sm">
        From Google Chrome, profile <span className="font-medium">{sourceProfile}</span> (the one
        you used last)
      </p>
      <div className="text-muted-foreground text-xs">
        <p>{text.keychain}</p>
        <p className="mt-1">{text.allow}</p>
      </div>
      <div className="flex items-start gap-2 rounded-lg border border-warning/40 bg-warning/10 px-3 py-2 text-xs">
        <TriangleAlertIcon aria-hidden className="mt-px size-3.5 shrink-0 text-warning" />
        <div>
          <p className="font-medium">{text.warning}</p>
          <p className="text-muted-foreground">{text.shared}</p>
        </div>
      </div>
      <DialogFooter className={PINNED_FOOTER_CLASS}>
        <Button type="button" variant="outline" onClick={onCancel}>
          Cancel
        </Button>
        <Button type="submit" disabled={sites.length === 0 && signInSite(entry) === null}>
          Copy from my Chrome
        </Button>
      </DialogFooter>
    </form>
  );
}

function count(amount: number, noun: string): string {
  return `${amount} ${noun}${amount === 1 ? "" : "s"}`;
}

function siteList(sites: string[]): string {
  if (sites.length <= 1) return sites.join("");
  return `${sites.slice(0, -1).join(", ")} or ${sites[sites.length - 1]}`;
}

/** The result banner's lines for a finished copy. */
export function copyResultLines(result: CopySignInsResult): {
  summary: string;
  details: string[];
} {
  const missing = result.domainsWithoutCookies;
  const copiedSites = result.domainsCopied;
  const total = result.domains.length;
  let summary: string;
  if (result.copied === 0) summary = "No cookies were copied.";
  else if (copiedSites.length === total) {
    summary = `Copied ${count(result.copied, "cookie")} for ${count(total, "site")}.`;
  } else {
    summary = `Copied ${count(result.copied, "cookie")} for ${copiedSites.length} of ${count(total, "site")}.`;
  }
  const details: string[] = [];
  if (missing.length > 0) details.push(`No cookies for ${siteList(missing)} in your Chrome.`);
  if (result.domainsRejected.length > 0) {
    details.push(`Chrome didn't accept some cookies for ${siteList(result.domainsRejected)}.`);
  }
  if (result.skipped > 0) {
    details.push(
      `${count(result.skipped, "cookie")} couldn't be read and ${result.skipped === 1 ? "was" : "were"} skipped.`,
    );
  }
  if (details.length === 0 && result.copied > 0) details.push(copiedSites.join(", "));
  return { summary, details };
}

/** The banner under the toolbar after a copy; the user dismisses it. */
export function CopySignInsBanner({
  result,
  onDismiss,
}: {
  result: CopySignInsResult;
  onDismiss: () => void;
}) {
  const { summary, details } = copyResultLines(result);
  return (
    <div
      role="status"
      className="flex shrink-0 items-start gap-2 border-border border-b bg-card px-2 py-1.5 text-xs"
    >
      <div className="min-w-0 flex-1">
        <p className="font-medium">{summary}</p>
        {details.map((detail) => (
          <p key={detail} className="text-muted-foreground">
            {detail}
          </p>
        ))}
      </div>
      <button
        type="button"
        aria-label="Dismiss"
        onClick={onDismiss}
        className="rounded text-muted-foreground hover:text-foreground"
      >
        <XIcon aria-hidden className="size-3.5" />
      </button>
    </div>
  );
}

/** Over the page while cookies are copied; the browser keeps running. */
export function CopyingSignInsCard() {
  return (
    <CardShell label="Copying cookies">
      <p role="status" className="mb-1 flex items-center gap-2 font-semibold text-base">
        <LoaderCircleIcon aria-hidden className="size-4 shrink-0 animate-spin" />
        Copying cookies…
      </p>
      <p className="text-muted-foreground">
        If macOS asks on this host, allow access to Chrome&apos;s saved sign-ins. This browser keeps
        running and its pages stay open.
      </p>
    </CardShell>
  );
}

/** Over the page when a copy was refused or failed; OK puts it away. */
export function CopyRefusedCard({
  result,
  onDone,
  onUseWindow,
}: {
  result: CopySignInsResult;
  onDone: () => void;
  /** Open "Add sign-ins…" at "Sign in in a Chrome window"; absent when the host can't. */
  onUseWindow?: () => void;
}) {
  return (
    <CardShell label="Cookies weren't copied">
      <p role="alert" className="mb-1 font-semibold text-base">
        {copyRefusalTitle(result)}
      </p>
      <p className="text-muted-foreground">{copyRefusalText(result)}</p>
      <div className="mt-4 flex justify-end gap-2">
        {onUseWindow && (
          <Button size="sm" variant="outline" onClick={onUseWindow}>
            Sign in in a Chrome window
          </Button>
        )}
        <Button size="sm" onClick={onDone}>
          OK
        </Button>
      </div>
    </CardShell>
  );
}
