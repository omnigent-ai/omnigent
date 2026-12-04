/** The one cache key for a project's record, so all its readers share one request. */
export const projectQueryKey = (projectId: string | null) => ["project", projectId] as const;
