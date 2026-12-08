/**
 * User search/autocomplete hook for the permissions "add user" field.
 *
 * Inversion of control: the actual search logic is supplied by the host via
 * `OmnigentHostConfig.searchUsers` (see `lib/host.ts`). When no host searcher
 * is configured (standalone, or before the host wires it), this hook is inert —
 * it never fetches and returns no suggestions, so callers fall back to a plain
 * text input.
 */

import { useEffect, useRef, useState } from "react";
import { replaceEqualDeep, useQuery } from "@tanstack/react-query";
import { getOmnigentUserSearch, type UserSuggestion } from "@/lib/host";

const DEBOUNCE_MS = 300;

interface UseUserSearchResult {
  suggestions: UserSuggestion[];
  isLoading: boolean;
  /** The current text has no search to run, or its lookup completed successfully. */
  isSettled: boolean;
  hasError: boolean;
  retrySearch: () => void;
  /** True when a host searcher is configured (the combobox should be shown). */
  enabled: boolean;
}

export function useUserSearch(query: string): UseUserSearchResult {
  const searchUsers = getOmnigentUserSearch();

  // Debounce the typed query so we don't fire a request per keystroke.
  const [debouncedQuery, setDebouncedQuery] = useState(query);
  useEffect(() => {
    const id = setTimeout(() => setDebouncedQuery(query), DEBOUNCE_MS);
    return () => clearTimeout(id);
  }, [query]);

  const trimmed = debouncedQuery.trim();
  const enabled = !!searchUsers && trimmed.length > 0;

  const { data, isFetching, isSuccess, isError, refetch } = useQuery({
    queryKey: ["omnigentUserSearch", trimmed],
    queryFn: ({ signal }) => searchUsers!(trimmed, { signal }),
    enabled,
  });

  // Unchanged people must not reset keyboard selection when the debounce settles.
  const suggestions = useRef<UserSuggestion[]>([]);
  suggestions.current = replaceEqualDeep(suggestions.current, data ?? []);

  return {
    suggestions: suggestions.current,
    isLoading: enabled && isFetching,
    isSettled:
      !searchUsers ||
      query.trim().length === 0 ||
      (query === debouncedQuery && isSuccess && !isFetching),
    hasError: enabled && query === debouncedQuery && isError && !isFetching,
    retrySearch: () => {
      if (enabled && query === debouncedQuery) void refetch();
    },
    enabled: !!searchUsers,
  };
}
