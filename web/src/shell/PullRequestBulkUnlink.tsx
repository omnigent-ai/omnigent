// The Pull Requests list's selection mode: pick linked PRs and unlink them together.

import { Trash2Icon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";

/** Acts only on the rows the list shows, so a status filter never hides a selected PR. */
export function PullRequestBulkUnlinkBar({
  urls,
  finishedUrls,
  selectedUrls,
  onChange,
  onUnlink,
  onCancel,
  pending,
}: {
  /** The shown rows' PR URLs, in list order. */
  urls: readonly string[];
  /** The shown rows that are merged or closed. */
  finishedUrls: readonly string[];
  selectedUrls: ReadonlySet<string>;
  onChange: (urls: ReadonlySet<string>) => void;
  onUnlink: (urls: string[]) => void;
  onCancel: () => void;
  pending: boolean;
}) {
  const selected = urls.filter((url) => selectedUrls.has(url));
  const allSelected = urls.length > 0 && selected.length === urls.length;
  return (
    <div
      role="toolbar"
      aria-label="Unlink pull requests"
      className="flex shrink-0 flex-wrap items-center gap-2 border-b border-border px-3 py-1.5 text-ui"
    >
      <Checkbox
        aria-label="Select all pull requests"
        checked={allSelected ? true : selected.length > 0 ? "indeterminate" : false}
        disabled={pending}
        onCheckedChange={() => onChange(new Set(allSelected ? [] : urls))}
      />
      <span className="text-muted-foreground tabular-nums">{selected.length} selected</span>
      <Button
        variant="ghost"
        size="sm"
        disabled={pending || finishedUrls.length === 0}
        onClick={() => onChange(new Set(finishedUrls))}
      >
        Merged &amp; closed
      </Button>
      <div className="ml-auto flex items-center gap-1">
        <Button variant="ghost" size="sm" disabled={pending} onClick={onCancel}>
          Cancel
        </Button>
        <Button
          variant="destructive"
          size="sm"
          disabled={pending || selected.length === 0}
          onClick={() => onUnlink(selected)}
        >
          <Trash2Icon aria-hidden className="size-3.5" />
          {pending ? "Unlinking…" : `Unlink ${selected.length}`}
        </Button>
      </div>
    </div>
  );
}
