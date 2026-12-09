import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { subscribeUserBlocked, userBlocked } from "@/lib/throttleWindow";

/** Say an administrator blocked this user; the page sends nothing more until it is reloaded. */
export function UserBlockedBanner() {
  const [message, setMessage] = useState<string | null>(userBlocked);

  useEffect(() => {
    // The page may have been blocked between the first render and this effect.
    setMessage(userBlocked());
    return subscribeUserBlocked(setMessage);
  }, []);

  if (message === null) return null;
  return (
    <div
      role="status"
      className="fixed top-3 left-1/2 z-50 flex max-w-[calc(100vw-2rem)] -translate-x-1/2 items-center gap-3 rounded-lg border border-border bg-background py-2 pr-2 pl-4 text-sm shadow-md"
    >
      <span>{message}</span>
      <Button size="sm" variant="outline" onClick={() => window.location.reload()}>
        Reload
      </Button>
    </div>
  );
}
