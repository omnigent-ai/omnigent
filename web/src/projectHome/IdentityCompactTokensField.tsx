import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

// Radix Select can't use an empty value, so "Project default" gets a sentinel.
const DEFAULT_CHOICE = "__default__";
const PRESETS = [50_000, 100_000, 150_000, 200_000, 300_000, 500_000, 1_000_000];

/** A token count as people say it, e.g. 200000 → "200k" and 1000000 → "1M". */
export function compactTokensLabel(tokens: number): string {
  return tokens >= 1_000_000 && tokens % 1_000_000 === 0
    ? `${tokens / 1_000_000}M`
    : `${Math.round(tokens / 1_000)}k`;
}

/**
 * The context size at which a role's session compacts. An empty value is the
 * project's default; a saved size outside the presets stays selectable.
 */
export function IdentityCompactTokensField({
  value,
  disabled,
  onChange,
}: {
  /** Tokens as a string, or "" for the project's default. */
  value: string;
  disabled: boolean;
  onChange: (next: string) => void;
}) {
  const saved = Number(value);
  const sizes =
    value && !PRESETS.includes(saved) ? [...PRESETS, saved].sort((a, b) => a - b) : PRESETS;
  return (
    <label className="flex flex-col gap-1 text-sm">
      Compact context at
      <Select
        value={value || DEFAULT_CHOICE}
        onValueChange={(next) => onChange(next === DEFAULT_CHOICE ? "" : next)}
        disabled={disabled}
      >
        <SelectTrigger data-testid="project-team-compact-tokens">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={DEFAULT_CHOICE}>Project default</SelectItem>
          {sizes.map((tokens) => (
            <SelectItem key={tokens} value={String(tokens)}>
              {compactTokensLabel(tokens)} tokens
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <span className="text-xs text-muted-foreground">
        Its session compacts its context once it grows past this size, from its next session.
      </span>
    </label>
  );
}
