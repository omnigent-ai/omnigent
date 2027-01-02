/** A settled prefetch counts as this opening's mount read, including a refusal. */
export function ticketSectionMountOptions(openedAt?: number) {
  if (openedAt === undefined) return {};
  const shouldFetch = (query: { state: { dataUpdatedAt: number; errorUpdatedAt: number } }) =>
    Math.max(query.state.dataUpdatedAt, query.state.errorUpdatedAt) < openedAt;
  return { refetchOnMount: shouldFetch, retryOnMount: shouldFetch };
}
