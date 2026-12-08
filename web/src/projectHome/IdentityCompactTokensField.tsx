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

/** Claude Code won't compact below 100k, so the smaller sizes only reach Codex roles. */
export const COMPACT_TOKENS_CLAUDE_NOTE =
  "Claude Code roles compact at 100k at the earliest; smaller sizes apply to Codex roles.";

/** A token count as people say it, e.g. 200000 → "200k" and 1000000 → "1M". */
export function compactTokensLabel(tokens: number): string {
  return tokens >= 1_000_000 && tokens % 1_000_000 === 0
    ? `${tokens / 1_000_000}M`
    : `${Math.round(tokens / 1_000)}k`;
}

/** The sizes to offer: the presets, plus a saved size outside them so it stays selectable. */
export function compactTokenSizes(value: string): number[] {
  const saved = Number(value);
  return value && !PRESETS.includes(saved) ? [...PRESETS, saved].sort((a, b) => a - b) : PRESETS;
}

/**
 * The context size at which a role's session compacts. An empty value is the
 * project's default.
 */
export function IdentityCompactTokensField({
  value,
  projectDefault,
  disabled,
  onChange,
}: {
  /** Tokens as a string, or "" for the project's default. */
  value: string;
  /** The project's own size for its roles, shown on the default choice. */
  projectDefault?: number;
  disabled: boolean;
  onChange: (next: string) => void;
}) {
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
          <SelectItem value={DEFAULT_CHOICE}>
            {projectDefault
              ? `Project default (${compactTokensLabel(projectDefault)})`
              : "Project default"}
          </SelectItem>
          {compactTokenSizes(value).map((tokens) => (
            <SelectItem key={tokens} value={String(tokens)}>
              {compactTokensLabel(tokens)} tokens
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <span
        className="text-[length:calc(var(--text-sm)-1px)] text-muted-foreground"
        data-testid="project-team-compact-tokens-hint"
      >
        Its session compacts its context once it grows past this size, from its next session.{" "}
        {COMPACT_TOKENS_CLAUDE_NOTE}
      </span>
    </label>
  );
}
