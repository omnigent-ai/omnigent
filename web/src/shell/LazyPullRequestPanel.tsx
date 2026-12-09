import { Loader2Icon } from "lucide-react";
import { type ComponentProps, lazy, Suspense } from "react";

import { PanelMessage } from "./PullRequestPanelControls";

const PullRequestPanel = lazy(() =>
  import("./PullRequestPanel").then((module) => ({ default: module.PullRequestPanel })),
);

/** The Pull Requests panel, whose diff and Markdown code loads the first time it shows. */
export function LazyPullRequestPanel(props: ComponentProps<typeof PullRequestPanel>) {
  return (
    <Suspense
      fallback={
        <PanelMessage>
          <Loader2Icon className="size-5 animate-spin" />
          Loading pull requests…
        </PanelMessage>
      }
    >
      <PullRequestPanel {...props} />
    </Suspense>
  );
}
