/** Pull requests page (`/pull-requests`): every PR linked to the viewer's sessions. */

import { PageScroll } from "@/components/PageScroll";
import { PullRequestsList } from "@/components/pullRequests/PullRequestsList";

export function PullRequestsPage() {
  return (
    <PageScroll maxWidthClassName="max-w-[960px]" contentClassName="px-4 md:px-10">
      <h1 className="mb-4 text-2xl font-normal">Pull requests</h1>
      <PullRequestsList />
    </PageScroll>
  );
}
