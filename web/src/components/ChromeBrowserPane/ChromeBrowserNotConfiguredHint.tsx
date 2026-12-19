/** Under "No Chrome browser is set up": how the host's owner gives the host one, when it can. */

import { useEffect, useState } from "react";
import { Link } from "@/lib/routing";
import { getSessionHost } from "@/lib/sessionHost";
import { getHostChrome, type HostChromeResult } from "@/pages/settings/chromeBrowserHostChromeApi";
import { CHROME_BROWSER_HOST_CHROME_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsItemPath } from "@/pages/settings/search/settingsControl";

/** The switch's Settings row, with this session's host picked under Machine. */
function settingsPathForHost(hostId: string): string {
  const [page, hash] = settingsItemPath(CHROME_BROWSER_HOST_CHROME_ENTRY).split("#");
  return `${page}?host=${encodeURIComponent(hostId)}#${hash}`;
}

const BUTTON = "rounded-md border border-input px-2 py-1 text-foreground text-xs hover:bg-card";

/** Asks the session's host once; shows nothing for a host that's too old, or another's host. */
export function ChromeBrowserNotConfiguredHint({
  sessionId,
  onRetry,
}: {
  sessionId: string;
  /** Dial the session's runner again. */
  onRetry: () => void;
}) {
  const hostId = getSessionHost(sessionId);
  const [result, setResult] = useState<HostChromeResult | null>(null);

  useEffect(() => {
    if (hostId === null) return;
    let current = true;
    void getHostChrome(hostId).then((answer) => {
      if (current) setResult(answer);
    });
    return () => {
      current = false;
    };
  }, [hostId]);

  if (hostId === null || result === null || result.status !== "ok" || result.external) {
    return null;
  }
  if (result.enabled) {
    // A runner started while it was off has no address for it until the session starts again.
    return (
      <>
        <p>
          This host&apos;s Chrome browser is on now. If Retry doesn&apos;t show it, it shows here
          the next time this session starts.
        </p>
        <button type="button" onClick={onRetry} className={BUTTON}>
          Retry
        </button>
      </>
    );
  }
  return (
    <>
      <p>
        Turn on <span className="text-foreground">Run a Chrome browser on this host</span> in
        Settings to give it one.
      </p>
      <Link to={settingsPathForHost(hostId)} className={BUTTON}>
        Open Settings
      </Link>
    </>
  );
}
