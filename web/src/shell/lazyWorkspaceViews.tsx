import { type ComponentProps, lazy, Suspense } from "react";
import { PaneLoading } from "@/components/PageLoading";

const LazyChromeBrowserPane = lazy(() =>
  import("@/components/ChromeBrowserPane/ChromeBrowserPane").then((m) => ({
    default: m.ChromeBrowserPane,
  })),
);
const LazyFileViewer = lazy(() => import("./FileViewer").then((m) => ({ default: m.FileViewer })));
const LazyPullRequestPanel = lazy(() =>
  import("./PullRequestPanel").then((m) => ({ default: m.PullRequestPanel })),
);
const LazySessionDescendantRuns = lazy(() =>
  import("@/components/workflows/WorkflowRunRow").then((m) => ({
    default: m.SessionDescendantRuns,
  })),
);

export function FileViewer(props: ComponentProps<typeof LazyFileViewer>) {
  return (
    <Suspense fallback={<PaneLoading />}>
      <LazyFileViewer {...props} />
    </Suspense>
  );
}

export function PullRequestPanel(props: ComponentProps<typeof LazyPullRequestPanel>) {
  return (
    <Suspense fallback={<PaneLoading />}>
      <LazyPullRequestPanel {...props} />
    </Suspense>
  );
}

export function SessionDescendantRuns(props: ComponentProps<typeof LazySessionDescendantRuns>) {
  return (
    <Suspense fallback={null}>
      <LazySessionDescendantRuns {...props} />
    </Suspense>
  );
}

export function ChromeBrowserPane(props: ComponentProps<typeof LazyChromeBrowserPane>) {
  return (
    <Suspense fallback={<PaneLoading />}>
      <LazyChromeBrowserPane {...props} />
    </Suspense>
  );
}
