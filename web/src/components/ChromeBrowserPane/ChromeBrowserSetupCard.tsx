/**
 * The card the Chrome browser pane shows over the page while the host's Chrome
 * profile can't open it: it needs signing in, setup is running, or setup failed.
 */

import { LoaderCircleIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import type { ChromeBrowserProfile, SignInWallReason } from "./chromeBrowserProtocol";
import type { SignInsPlace } from "./ChromeBrowserCopyFromChrome";

/** Shown when a host predates the setup routes. */
export const SETUP_NOT_SUPPORTED_TEXT =
  "This host's Omnigent is too old to set up the browser. Update Omnigent on the host, then try again.";

/** Shown when the server predates the setup routes. */
export const SERVER_SETUP_NOT_SUPPORTED_TEXT =
  "This server's Omnigent is too old to set up the browser. Update the server, then try again.";

/** Steps while setup ends on the deployment's done page. */
const DONE_PAGE_STEPS = [
  "Sign in to your work account.",
  "Accept when Chrome asks to make this a work profile.",
  "Keep going in the new window until the work page loads.",
];

/** Steps while setup ends when the signed-in window closes. */
const CLOSE_WINDOW_STEPS = [
  "Sign in to your account.",
  "If Chrome asks to make this a work profile, accept. It may move you to a new window.",
  "Close the Chrome window when you're done.",
];

/** Where the sign-in window opens: on the session's host, or on this Mac (its desktop's Chrome). */
const PLACE_TEXT: Record<SignInsPlace, { window: string; shared: string }> = {
  host: {
    window: "Finish signing in in the Chrome window on this session's host.",
    shared: "Every session on this host shares one Chrome.",
  },
  mac: {
    window: "Finish signing in in the Chrome window on this Mac.",
    shared: "Every session using this Mac's Chrome shares it.",
  },
};

/**
 * A sign-in the page can't finish in this Chrome profile: it refuses all but a managed one, or it
 * wants Okta Verify on a machine other than this one.
 */
export type SignInWall = SignInWallReason | "okta_verify_elsewhere";

const WALL_TEXT: Record<SignInWall, { title: string; body: string }> = {
  managed_profile: {
    title: "This site needs a managed work profile.",
    body: "Sign this browser in once, in a Chrome window, with your work account, and accept when Chrome asks to make it a work profile.",
  },
  okta_verify_elsewhere: {
    title: "This sign-in wants Okta Verify, which can't open from here.",
    body: "Sign this browser in once, in a Chrome window, with your work account instead, and accept when Chrome asks to make it a work profile.",
  },
};

export interface ChromeBrowserSetupCardProps {
  profile: ChromeBrowserProfile;
  /** Whose Chrome is signing in; a host's unless the pane shows this Mac's. */
  place?: SignInsPlace;
  /** The page's sign-in can't finish in this profile; the card offers a single "Sign in". */
  wall?: SignInWall | null;
  /** Whether setup was started from this pane's session. */
  startedHere: boolean;
  /** Title of the session that started a running setup, when it is another one. */
  startedByTitle: string | null;
  /** A setup, cancel or try-again call is in flight. */
  busy: boolean;
  /** Why setup can't run here, e.g. the host is too old; the card then offers none. */
  unsupportedText: string | null;
  /** Why the last call didn't work, to show on the card. */
  error: string | null;
  onStart: () => void;
  onDismiss: () => void;
  onCancel: () => void;
  /** Receives the card, so the pane can move focus off the page it covers. */
  focusRef?: React.Ref<HTMLElement>;
}

export function CardShell({
  children,
  label,
  focusRef,
}: {
  children: React.ReactNode;
  label: string;
  focusRef?: React.Ref<HTMLElement>;
}) {
  return (
    <div className="absolute inset-0 flex items-center justify-center bg-background/70 p-6 backdrop-blur-[2px]">
      <section
        ref={focusRef}
        tabIndex={-1}
        aria-label={label}
        className="max-w-sm rounded-xl outline-none border border-border bg-card p-5 text-card-foreground text-sm shadow-lg"
      >
        {children}
      </section>
    </div>
  );
}

function CardError({ error }: { error: string | null }) {
  if (error === null) return null;
  return (
    <p role="alert" className="mt-3 text-destructive text-xs">
      {error}
    </p>
  );
}

export function ChromeBrowserSetupCard({
  profile,
  place = "host",
  wall = null,
  startedHere,
  startedByTitle,
  busy,
  unsupportedText,
  error,
  onStart,
  onDismiss,
  onCancel,
  focusRef,
}: ChromeBrowserSetupCardProps) {
  if (profile.status === "setting_up" && !startedHere) {
    return (
      <CardShell label="Browser setup" focusRef={focusRef}>
        <p role="status" className="mb-1 font-semibold text-base">
          Browser setup is running (started from {startedByTitle ?? "another session"}).
        </p>
        <p className="text-muted-foreground">
          {PLACE_TEXT[place].shared} This tab comes back on its own page when setup finishes.
        </p>
      </CardShell>
    );
  }
  if (profile.status === "setting_up") {
    return (
      <CardShell label="Browser setup" focusRef={focusRef}>
        <p role="status" className="mb-1 flex items-center gap-2 font-semibold text-base">
          <LoaderCircleIcon aria-hidden className="size-4 shrink-0 animate-spin" />
          {profile.message ?? PLACE_TEXT[place].window}
        </p>
        <ol className="mt-2 list-decimal space-y-1 pl-5 text-muted-foreground">
          {(profile.closeWhenDone ? CLOSE_WINDOW_STEPS : DONE_PAGE_STEPS).map((step) => (
            <li key={step}>{step}</li>
          ))}
        </ol>
        <div className="mt-4 flex items-center gap-3">
          <span className="text-muted-foreground text-xs">
            This tab comes back by itself and reopens the page you asked for.
          </span>
          <Button variant="outline" size="sm" onClick={onCancel} disabled={busy}>
            Cancel
          </Button>
        </div>
        <CardError error={error} />
      </CardShell>
    );
  }
  if (wall !== null && profile.status === "needs_setup") {
    return (
      <CardShell label="Browser sign-in" focusRef={focusRef}>
        <p role="status" className="mb-1 font-semibold text-base">
          {WALL_TEXT[wall].title}
        </p>
        <p className="text-muted-foreground">{WALL_TEXT[wall].body}</p>
        <div className="mt-4 flex items-center gap-3">
          {unsupportedText === null && (
            <Button size="sm" onClick={onStart} disabled={busy}>
              Sign in
            </Button>
          )}
          <Button variant="ghost" size="sm" onClick={onDismiss}>
            Not now
          </Button>
        </div>
        <CardError error={unsupportedText ?? error} />
      </CardShell>
    );
  }
  const failed = profile.status === "setup_failed";
  return (
    <CardShell label="Browser sign-in" focusRef={focusRef}>
      <p role="status" className="mb-1 font-semibold text-base">
        {failed
          ? (profile.message ?? "Browser setup didn't finish.")
          : "This browser needs to be signed in to open this page."}
      </p>
      <p className="text-muted-foreground">
        {failed
          ? "Nothing changed; the browser is back to how it was."
          : "This site only opens in a Chrome profile signed in to your work account. Sign it in once and every session on this host can use it."}
      </p>
      <div className="mt-4 flex items-center gap-3">
        {unsupportedText === null && (
          <Button size="sm" onClick={onStart} disabled={busy}>
            {failed ? "Try again" : "Set up browser"}
          </Button>
        )}
        <Button variant="ghost" size="sm" onClick={onDismiss}>
          Not now
        </Button>
      </div>
      <CardError error={unsupportedText ?? error} />
      <p className="mt-3 text-muted-foreground text-xs">
        A Chrome window opens on the session's host. Your everyday Chrome isn't touched. Agents in
        your sessions will be able to use this signed-in browser.
      </p>
    </CardShell>
  );
}
