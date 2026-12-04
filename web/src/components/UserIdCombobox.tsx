import { useEffect, useId, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { Input } from "@/components/ui/input";
import { useUserSearch } from "@/hooks/useUserSearch";
import { getOmnigentUserSearch, type UserSuggestion } from "@/lib/host";
import { cn } from "@/lib/utils";

/** At most this many of the caller's own people are suggested at once. */
const MAX_KNOWN_MATCHES = 8;
const NOBODY: readonly UserSuggestion[] = [];
const NO_IDS: readonly string[] = [];

/**
 * The people in `known` whose sign-in ID or name contains `query`, those starting with it
 * first, leaving out `exclude`. Matching ignores case; an empty query matches nobody.
 */
export function matchKnownPeople(
  known: readonly UserSuggestion[],
  query: string,
  exclude: readonly string[] = [],
): UserSuggestion[] {
  const wanted = query.trim().toLowerCase();
  if (!wanted) return [];
  const excluded = new Set(exclude.map((userId) => userId.toLowerCase()));
  const starts = (text: string) =>
    text.startsWith(wanted) || text.split(/[\s._\-+@]+/).some((word) => word.startsWith(wanted));
  return known
    .filter((person) => !excluded.has(person.userId.toLowerCase()))
    .map((person) => {
      const id = person.userId.toLowerCase();
      const name = (person.displayName ?? "").toLowerCase();
      const rank =
        starts(id) || starts(name) ? 0 : id.includes(wanted) || name.includes(wanted) ? 1 : -1;
      return { person, rank };
    })
    .filter(({ rank }) => rank >= 0)
    .sort((a, b) => a.rank - b.rank || a.person.userId.localeCompare(b.person.userId))
    .slice(0, MAX_KNOWN_MATCHES)
    .map(({ person }) => person);
}

interface UserIdComboboxProps {
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  id?: string;
  placeholder?: string;
  /** Classes for the text field. */
  className?: string;
  /** Classes for the wrapper that positions the suggestion list. */
  wrapperClassName?: string;
  "aria-label"?: string;
  "data-testid"?: string;
  /** The caller's own people to suggest, before the host's directory search when there is one. */
  knownPeople?: readonly UserSuggestion[];
  /** Sign-in IDs never to suggest, such as people who already have access. */
  exclude?: readonly string[];
  /** Called when the field is first focused or typed in, to start loading `knownPeople`. */
  onActivate?: () => void;
}

/**
 * A sign-in ID field that suggests people as you type: the caller's `knownPeople`, then the
 * host's directory search when the host provides one (see `lib/host.ts`). Free typing is always
 * allowed; suggestions are an aid, not a constraint.
 *
 * The list renders inline, not in a portaled Popover: the field is the form's own input, and
 * inside a Radix Dialog a portaled list falls outside the scroll lock, so it couldn't be wheeled.
 */
export function UserIdCombobox({
  value,
  onChange,
  disabled,
  id,
  placeholder,
  className,
  wrapperClassName,
  "aria-label": ariaLabel,
  "data-testid": testId,
  knownPeople = NOBODY,
  exclude = NO_IDS,
  onActivate,
}: UserIdComboboxProps) {
  const [open, setOpen] = useState(false);
  const [activeIndex, setActiveIndex] = useState(-1);
  const hostSearch = useUserSearch(value);
  const hasHostSearch = getOmnigentUserSearch() !== undefined;
  const suggestions = useMemo(() => {
    const known = matchKnownPeople(knownPeople, value, exclude);
    const seen = new Set(
      [...known, ...exclude.map((userId) => ({ userId }))].map((person) =>
        person.userId.toLowerCase(),
      ),
    );
    const fromHost = hostSearch.suggestions.filter((person) => {
      const key = person.userId.toLowerCase();
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
    return [...known, ...fromHost];
  }, [knownPeople, value, exclude, hostSearch.suggestions]);
  const hasQuery = value.trim().length > 0;
  // With only the caller's own people to offer, the list shows just when something matches;
  // a directory search also says when it is searching or found nobody.
  const hasContent = suggestions.length > 0 || hasHostSearch;
  // `disabled` can flip on while the list is open (a sharing policy resolving after mount),
  // so close it rather than leave it clickable.
  const isOpen = open && hasQuery && !disabled && hasContent;

  const listId = useId();
  const listRef = useRef<HTMLDivElement>(null);

  // Reset the active option whenever the result set changes.
  useEffect(() => {
    setActiveIndex(-1);
  }, [suggestions]);

  // Keep the active option scrolled into view during keyboard navigation.
  useEffect(() => {
    if (activeIndex < 0) return;
    const option = listRef.current?.children[activeIndex] as HTMLElement | undefined;
    option?.scrollIntoView({ block: "nearest" });
  }, [activeIndex]);

  const optionId = (index: number) => `${listId}-opt-${index}`;
  const activeId = isOpen && activeIndex >= 0 ? optionId(activeIndex) : undefined;

  function commit(index: number) {
    const suggestion = suggestions[index];
    if (!suggestion) return;
    onChange(suggestion.userId);
    setOpen(false);
  }

  function handleKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      if (!isOpen) {
        setOpen(true);
        return;
      }
      setActiveIndex((index) => Math.min(index + 1, suggestions.length - 1));
    } else if (event.key === "ArrowUp") {
      if (!isOpen) return;
      event.preventDefault();
      setActiveIndex((index) => Math.max(index - 1, 0));
    } else if (event.key === "Enter") {
      // Enter picks a highlighted suggestion; otherwise it submits the form with what's typed.
      if (isOpen && activeIndex >= 0) {
        event.preventDefault();
        commit(activeIndex);
      }
    } else if (event.key === "Escape") {
      // Closes only the suggestions, not an enclosing dialog in the same keystroke.
      if (isOpen) {
        event.preventDefault();
        event.stopPropagation();
        setOpen(false);
      }
    }
  }

  return (
    <div className={cn("relative", wrapperClassName)}>
      <Input
        id={id}
        role="combobox"
        aria-label={ariaLabel}
        aria-expanded={isOpen}
        aria-controls={listId}
        aria-autocomplete="list"
        aria-activedescendant={activeId}
        data-testid={testId}
        value={value}
        onChange={(event) => {
          onChange(event.target.value);
          setOpen(true);
          onActivate?.();
        }}
        onFocus={() => {
          setOpen(true);
          onActivate?.();
        }}
        // Closes when focus leaves the field. Options commit on `mousedown` with
        // preventDefault, so picking one doesn't blur the field first.
        onBlur={() => setOpen(false)}
        onKeyDown={handleKeyDown}
        placeholder={placeholder}
        className={className}
        autoComplete="off"
        disabled={disabled}
      />
      {isOpen && (
        // Wider than a narrow field so suggested emails aren't cut off.
        <div className="absolute left-0 top-full z-50 mt-1 w-96 max-w-[calc(100vw-2rem)] rounded-[12px] border border-border bg-popover p-2 text-popover-foreground shadow-menu">
          {suggestions.length === 0 ? (
            <div className="py-6 text-center text-ui text-muted-foreground">
              {hostSearch.isLoading ? "Searching…" : "No matches"}
            </div>
          ) : (
            <div ref={listRef} id={listId} role="listbox" className="max-h-72 overflow-y-auto">
              {suggestions.map((suggestion, index) => (
                <div
                  key={suggestion.userId}
                  id={optionId(index)}
                  role="option"
                  aria-selected={index === activeIndex}
                  onMouseEnter={() => setActiveIndex(index)}
                  onMouseDown={(event) => {
                    event.preventDefault();
                    commit(index);
                  }}
                  className={cn(
                    "flex cursor-pointer items-center gap-2 rounded-md px-1.5 py-1 text-ui",
                    index === activeIndex && "bg-muted dark:bg-muted/50",
                  )}
                >
                  {/* The name fills the row; the sign-in ID follows it, muted, when they differ. */}
                  <span className="min-w-0 flex-1 truncate">
                    {suggestion.displayName ?? suggestion.userId}
                  </span>
                  {suggestion.displayName && suggestion.displayName !== suggestion.userId && (
                    <span className="ml-2 shrink-0 truncate text-sm text-muted-foreground">
                      {suggestion.userId}
                    </span>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
