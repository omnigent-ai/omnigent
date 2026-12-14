/** What the Chrome browser pane shows over a new tab, in place of Chrome's empty white page. */

import { MonitorPlayIcon } from "lucide-react";
import { CHROME_BROWSER_LABEL } from "./useChromeBrowserTab";

export function ChromeBrowserStartScreen({
  viewOnly,
}: {
  /** The viewer can't type an address, so the hint doesn't offer it. */
  viewOnly: boolean;
}) {
  return (
    // Clicks go through to the page underneath, so a blank tab with content is still usable.
    <div
      data-testid="chrome-browser-start-screen"
      className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center gap-2 bg-card p-6 text-center"
    >
      <MonitorPlayIcon className="size-8 text-muted-foreground/50" aria-hidden />
      <p className="font-medium text-foreground text-ui">{CHROME_BROWSER_LABEL}</p>
      <p className="max-w-xs text-muted-foreground text-ui">
        {viewOnly ? "Nothing is open in this tab yet." : "Enter a URL above to open a page."}
      </p>
    </div>
  );
}
