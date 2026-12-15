import { revealHiddenCharacters } from "@/lib/hiddenCharacters";
import { textLineDiff } from "@/lib/toolEditDiff";
import { cn } from "@/lib/utils";

/**
 * Removed and added lines between two texts, for reviewing a proposed replacement. Hidden
 * characters show as their code points, so nothing a model would read stays invisible.
 */
export function TextLineDiff({
  before,
  after,
  testId,
}: {
  before: string;
  after: string;
  testId?: string;
}) {
  // Kind and text plus a running repeat count keep keys unique and stable.
  const seen = new Map<string, number>();
  const lines = textLineDiff(before, after).map((line) => {
    const base = `${line.kind}:${line.text}`;
    const repeat = seen.get(base) ?? 0;
    seen.set(base, repeat + 1);
    return { ...line, key: `${base}#${repeat}` };
  });
  return (
    <pre
      className="max-h-64 overflow-auto rounded-md border border-border bg-muted/40 py-1 font-mono text-xs leading-relaxed"
      data-testid={testId}
    >
      {lines.map((line) => (
        <div
          key={line.key}
          data-kind={line.kind}
          className={cn(
            "whitespace-pre-wrap px-2",
            line.kind === "added" && "bg-emerald-500/15 text-emerald-800 dark:text-emerald-300",
            line.kind === "removed" &&
              "bg-red-500/15 text-red-800 line-through decoration-red-500/40 dark:text-red-300",
            line.kind === "gap" && "text-muted-foreground",
          )}
        >
          {line.kind === "gap"
            ? "⋯"
            : `${line.kind === "added" ? "+" : line.kind === "removed" ? "−" : " "} ${revealHiddenCharacters(line.text)}`}
        </div>
      ))}
    </pre>
  );
}
