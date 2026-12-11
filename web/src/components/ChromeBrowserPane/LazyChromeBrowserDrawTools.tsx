import { Suspense } from "react";
import { closeTool } from "@/components/BrowserPane/designTools/core/designToolsStore";
import { retryingChunk } from "@/components/BrowserPane/designTools/retryingChunk";
import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";
import type { ChromeBrowserDrawToolsProps } from "./ChromeBrowserDrawTools";

// Draw, its layer and the outbox load in their own chunk, as the Browser pane's tools do.
const tools = retryingChunk<ChromeBrowserDrawToolsProps>(() =>
  import("./ChromeBrowserDrawTools").then((module) => module.ChromeBrowserDrawTools),
);

/** Draw for the Chrome browser tab; nothing while its chunk can't load, or once it failed. */
export function ChromeBrowserDrawTools(props: ChromeBrowserDrawToolsProps) {
  const Tools = tools.useComponent();
  return (
    // A failed Draw closes, so the page it held still takes input again.
    <RenderErrorBoundary
      name="the draw tool"
      fallback={null}
      onError={() => closeTool(props.tabId)}
    >
      <Suspense fallback={null}>
        <Tools {...props} />
      </Suspense>
    </RenderErrorBoundary>
  );
}
