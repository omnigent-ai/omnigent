# UI slots

The web app has two slots where a build of it can add its own components. Both
live in one module, `web/src/shell/extensionSlots.tsx`. By default they render
nothing, so the app looks and lays out the same as without them.

To fill the slots, replace that module in your web build: put your own file at
that path before `vite build`. It must export the same names with the same
types. `vite build` doesn't check types, so also run the web package's
`type-check` script (`tsc -b`); it reports a mismatch.

| Export | Where it renders | Default |
| --- | --- | --- |
| `AppShellExtensionOverlays()` | Once in the app shell. For app-wide overlays, such as a toast. | `null` |
| `useTranscriptBanners({ conversationId })` | Returns `{ floating }`, shown in the transcript's floating banner stack after the built-in banners. `conversationId` is the session in view, or `null` before one is open. | `{ floating: null }` |

`useTranscriptBanners` is a hook, so a replacement can call other hooks. The
floating banner sits over the transcript and doesn't move its content. The
stack ignores pointer events, so give the banner `pointer-events-auto` if it
has buttons.

A minimal replacement:

```tsx
import type { ReactNode } from "react";

export function AppShellExtensionOverlays(): ReactNode {
  return null;
}

export interface TranscriptBanners {
  floating: ReactNode | null;
}

export function useTranscriptBanners({
  conversationId,
}: {
  conversationId: string | null;
}): TranscriptBanners {
  return {
    floating: conversationId ? (
      <div className="pointer-events-auto rounded-xl border bg-background px-3.5 py-2 text-ui shadow-lg">
        Maintenance tonight from 22:00 UTC; sessions may pause briefly.
      </div>
    ) : null,
  };
}
```

The slots are separate from [extensions](extensions.md): extension pages come
from packages installed on the server and run in a sandboxed iframe. A slot
replacement is part of the web build and runs in the app itself, with the app's
components and styles.
