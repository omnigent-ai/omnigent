// The Overview's branch line, as GitHub shows it: `base ← head`, with the head branch's name a
// click away, and the change's size beside it. The file count is the Changes tab's pill.

import { ArrowLeftIcon, CopyIcon } from "lucide-react";
import { toast } from "sonner";

import { copyText } from "@/lib/clipboard";
import { cn } from "@/lib/utils";
import { IconButton } from "@/shell/PullRequestPanelControls";

import { pullRequestBranchLabels } from "./pullRequestBranches";

export const COPY_BRANCH_NAME_LABEL = "Copy branch name";

function BranchChip({
  name,
  title,
  className,
}: {
  name: string;
  title?: string;
  className?: string;
}) {
  return (
    <code
      title={title ?? name}
      className={cn(
        "min-w-0 truncate rounded-md bg-muted px-1.5 py-0.5 font-mono text-xs text-foreground",
        className,
      )}
    >
      {name}
    </code>
  );
}

export function PullRequestBranchRow({
  repository,
  headRef,
  baseRef,
  headRepositoryUrl,
  lineTotals,
}: {
  repository: string;
  headRef?: string | null;
  baseRef?: string | null;
  headRepositoryUrl?: string | null;
  lineTotals?: { added: number; removed: number };
}) {
  const branches = pullRequestBranchLabels({ repository, headRef, baseRef, headRepositoryUrl });
  if (!branches && !lineTotals) return null;
  const copyBranchName = (name: string) =>
    void copyText(name).then(
      () => toast.success("Copied the branch name"),
      () => toast.error("Couldn’t copy the branch name"),
    );
  return (
    <p className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 pt-1 text-xs text-muted-foreground">
      {branches && (
        <span
          role="group"
          aria-label={`Merges ${branches.head} into ${branches.base}`}
          className="flex max-w-full min-w-0 items-center gap-1"
        >
          {/* A long head name truncates before the base, which is usually short. */}
          <BranchChip
            name={branches.base}
            title={branches.baseKnown ? branches.base : undefined}
            className="max-w-[40%] shrink-0"
          />
          <ArrowLeftIcon aria-hidden className="size-3.5 shrink-0" />
          <BranchChip name={branches.head} />
          <IconButton
            label={COPY_BRANCH_NAME_LABEL}
            onClick={() => copyBranchName(branches.headName)}
            className="size-5 text-muted-foreground"
          >
            <CopyIcon className="size-3" />
          </IconButton>
        </span>
      )}
      {lineTotals && (
        <span className="flex shrink-0 items-center gap-1.5 font-semibold tabular-nums">
          <span className="text-status-green">+{lineTotals.added}</span>
          <span className="text-status-red">−{lineTotals.removed}</span>
        </span>
      )}
    </p>
  );
}
