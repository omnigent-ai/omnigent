import { useEffect, useState } from "react";
import { flushSync } from "react-dom";

import type * as CodeViewerExports from "./CodeViewer";
import type { CodeViewerProps } from "./CodeViewer";
import { CodeViewerLoading } from "./CodeViewerLoading";

type CodeViewerModule = typeof CodeViewerExports;

let loadedModule: CodeViewerModule | null = null;
let pendingLoad: Promise<CodeViewerModule> | null = null;

/** The viewer's module, loaded once; a failed load is tried again by the next viewer that mounts. */
export function loadCodeViewer(
  load: () => Promise<CodeViewerModule> = () => import("./CodeViewer"),
): Promise<CodeViewerModule> {
  pendingLoad ??= load().then(
    (module) => (loadedModule = module),
    (error: unknown) => {
      pendingLoad = null;
      throw error;
    },
  );
  return pendingLoad;
}

/** Forgets the loaded module, so a test can load it again. */
export function resetCodeViewerLoad(): void {
  loadedModule = null;
  pendingLoad = null;
}

/**
 * The file viewer, whose code loads with the first file opened. Its Markdown view mounts a
 * TipTap editor, which destroys itself unless React commits it right after rendering it, and
 * React may pause a `lazy` component's first render partway through. So this loads the module
 * itself and shows the viewer in one synchronous render.
 */
export function LazyCodeViewer(props: CodeViewerProps) {
  const [module, setModule] = useState(loadedModule);
  const [loadError, setLoadError] = useState<{ error: unknown } | null>(null);
  useEffect(() => {
    if (module) return;
    let mounted = true;
    loadCodeViewer().then(
      (loaded) => {
        if (mounted) flushSync(() => setModule(loaded));
      },
      (error: unknown) => {
        if (mounted) setLoadError({ error });
      },
    );
    return () => {
      mounted = false;
    };
  }, [module]);
  // The surrounding error boundaries handle a failed load as they do any lazy chunk's.
  if (loadError) throw loadError.error;
  if (!module) return <CodeViewerLoading />;
  return <module.CodeViewer {...props} />;
}
