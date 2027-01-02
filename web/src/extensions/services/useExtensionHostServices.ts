import { useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useResolvedThemeMode } from "@/components/theme/useResolvedThemeMode";
import { resolveIdentity } from "@/lib/identity";
import { getOmnigentServerIdentity } from "@/lib/host";
import { fetchPullRequestInfo, type PullRequest } from "@/hooks/usePullRequests";
import {
  fetchSessionPullRequests,
  sessionPullRequestsKey,
  storesSessionPullRequests,
  type StoredPullRequests,
} from "@/hooks/useSessionPullRequests";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useOptionalSessionAgents, type AvailableAgent } from "@/hooks/useAvailableAgents";
import { RunnerOfflineError } from "@/hooks/useWorkspaceChangedFiles";
import { useNavigate } from "@/lib/routing";
import type { ExtensionCatalogItem, ExtensionPullRequest } from "../types";
import { ExtensionHostServiceError } from "./errors";
import { grantedHostMethods } from "./registry";
import {
  cachedProjectSummaries,
  createProjectSummary,
  listProjectSummaries,
  parseCreateProjectParams,
} from "./projects";
import { listNewSessionAgents, listSandboxProviders } from "./newSessionOptions";
import { cachedSessionSummaries, listSessionPage, SessionReadLimiter } from "./sessions";
import {
  ExtensionStorageError,
  ExtensionStorageWriteLimiter,
  ExtensionUserStorage,
} from "./storage";

function objectParams(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new ExtensionHostServiceError("InvalidParams", "Expected an object");
  }
  return value as Record<string, unknown>;
}

function throwIfAborted(signal: AbortSignal): void {
  if (signal.aborted) throw new DOMException("Host operation cancelled", "AbortError");
}

async function mapStorageErrors<T>(operation: () => Promise<T>): Promise<T> {
  try {
    return await operation();
  } catch (error) {
    if (error instanceof ExtensionStorageError) {
      throw new ExtensionHostServiceError(error.code, error.message);
    }
    throw error;
  }
}

async function storageFor(extensionId: string): Promise<ExtensionUserStorage> {
  const [userId, serverIdentity] = await Promise.all([
    resolveIdentity(),
    Promise.resolve(getOmnigentServerIdentity()),
  ]);
  if (!userId || !serverIdentity) {
    throw new ExtensionHostServiceError(
      "Unavailable",
      "Extension storage requires resolved user and server identities",
    );
  }
  return new ExtensionUserStorage(serverIdentity, userId, extensionId);
}

// Long enough for a templated playbook prompt while keeping the composer URL bounded.
const MAX_NEW_SESSION_PROMPT_LENGTH = 16_000;
const MAX_NEW_SESSION_ID_LENGTH = 256;

/** An optional non-blank string param, or `undefined` when it is absent. */
function optionalText(
  params: Record<string, unknown>,
  key: string,
  maxLength: number,
): string | undefined {
  const value = params[key];
  if (value === undefined) return undefined;
  if (typeof value !== "string" || !value.trim() || value.length > maxLength) {
    throw new ExtensionHostServiceError("InvalidParams", `${key} is invalid`);
  }
  return value;
}

function pageSearch(value: unknown): string {
  if (value === undefined) return "";
  const params = objectParams(value);
  const search = new URLSearchParams();
  for (const key of Object.keys(params).sort()) {
    const item = params[key];
    if (typeof item !== "string" && typeof item !== "number" && typeof item !== "boolean") {
      throw new ExtensionHostServiceError("InvalidParams", `Page parameter ${key} is invalid`);
    }
    search.set(key, String(item));
  }
  const serialized = search.toString();
  return serialized ? `?${serialized}` : "";
}

export function useExtensionHostServices(extension: ExtensionCatalogItem) {
  const navigate = useNavigate();
  const theme = useResolvedThemeMode();
  const queryClient = useQueryClient();
  const info = useServerInfo();
  const sessionAgents = useOptionalSessionAgents();
  // agents.list waits here for the first Mine load, as New Chat's picker does.
  const [sessionAgentsLoaded] = useState(() => {
    let resolve: (agents: AvailableAgent[]) => void = () => {};
    const promise = new Promise<AvailableAgent[]>((settle) => {
      resolve = settle;
    });
    return { promise, resolve };
  });
  useEffect(() => {
    if (sessionAgents !== undefined) sessionAgentsLoaded.resolve(sessionAgents);
  }, [sessionAgents, sessionAgentsLoaded]);
  const storedPullRequests = storesSessionPullRequests(info);
  const writeLimiter = useMemo(() => new ExtensionStorageWriteLimiter(), []);
  const sessionListLimiter = useMemo(() => new SessionReadLimiter(), []);
  const pullRequestLimiter = useMemo(() => new SessionReadLimiter(), []);
  // External URLs the host has handed to this extension; the only ones it may open.
  const externalUrlsRef = useRef(new Set<string>());

  const methods = useMemo(() => {
    const implementations = {
      "navigation.openPage": (params: unknown, signal: AbortSignal) => {
        throwIfAborted(signal);
        const input = objectParams(params);
        const pageId = input.pageId;
        if (typeof pageId !== "string") {
          throw new ExtensionHostServiceError("InvalidParams", "pageId is required");
        }
        const page = extension.pages.find((item) => item.id === pageId);
        if (!page) {
          throw new ExtensionHostServiceError("PermissionDenied", "Page is not owned by extension");
        }
        navigate({
          pathname: `/extensions/${extension.id}/${page.route}`,
          search: pageSearch(input.params),
        });
        return null;
      },
      "navigation.openSession": (params: unknown, signal: AbortSignal) => {
        throwIfAborted(signal);
        const sessionId = objectParams(params).sessionId;
        if (typeof sessionId !== "string" || !sessionId || sessionId.length > 256) {
          throw new ExtensionHostServiceError("InvalidParams", "sessionId is invalid");
        }
        navigate(`/c/${encodeURIComponent(sessionId)}`);
        return null;
      },
      "navigation.openExternal": async (params: unknown, signal: AbortSignal) => {
        throwIfAborted(signal);
        const url = objectParams(params).url;
        if (typeof url !== "string" || !externalUrlsRef.current.has(url)) {
          throw new ExtensionHostServiceError(
            "PermissionDenied",
            "URL was not provided by the host",
          );
        }
        window.open(url, "_blank", "noopener,noreferrer");
        return null;
      },
      "navigation.openNewSession": async (params: unknown, signal: AbortSignal) => {
        throwIfAborted(signal);
        const input = params === undefined ? {} : objectParams(params);
        const projectId = optionalText(input, "projectId", MAX_NEW_SESSION_ID_LENGTH);
        const prompt = optionalText(input, "prompt", MAX_NEW_SESSION_PROMPT_LENGTH);
        const agent = optionalText(input, "agent", MAX_NEW_SESSION_ID_LENGTH);
        const harness = optionalText(input, "harness", MAX_NEW_SESSION_ID_LENGTH);
        const sandboxProvider = optionalText(input, "sandboxProvider", MAX_NEW_SESSION_ID_LENGTH);
        // The composer reads these as a draft and never submits on its own.
        const search = new URLSearchParams();
        if (projectId !== undefined) {
          // The composer takes the project by name (`?project=`), so resolve it here.
          const project = (await listProjectSummaries()).find((item) => item.id === projectId);
          throwIfAborted(signal);
          if (!project) throw new ExtensionHostServiceError("InvalidParams", "Project not found");
          search.set("project", project.name);
        }
        if (prompt !== undefined) search.set("prompt", prompt);
        if (agent !== undefined) search.set("agent", agent);
        if (harness !== undefined) search.set("harness", harness);
        if (sandboxProvider !== undefined) search.set("sandbox_provider", sandboxProvider);
        const serialized = search.toString();
        navigate(serialized ? { pathname: "/", search: `?${serialized}` } : "/");
        return null;
      },
      "theme.getCurrent": (_params: unknown, signal: AbortSignal) => {
        throwIfAborted(signal);
        return { theme };
      },
      "theme.subscribe": (_params: unknown, signal: AbortSignal) => {
        throwIfAborted(signal);
        return { theme };
      },
      "storage.user.get": async (params: unknown, signal: AbortSignal) => {
        const storage = await storageFor(extension.id);
        return mapStorageErrors(() => storage.get(objectParams(params).key, signal));
      },
      "storage.user.set": async (params: unknown, signal: AbortSignal) => {
        const input = objectParams(params);
        return writeLimiter.run(signal, async () => {
          const storage = await storageFor(extension.id);
          await mapStorageErrors(() => storage.set(input.key, input.value, signal));
          return null;
        });
      },
      "storage.user.delete": async (params: unknown, signal: AbortSignal) =>
        writeLimiter.run(signal, async () => {
          const storage = await storageFor(extension.id);
          await mapStorageErrors(() => storage.delete(objectParams(params).key, signal));
          return null;
        }),
      "sessions.getCached": (params: unknown, signal: AbortSignal) => {
        throwIfAborted(signal);
        return cachedSessionSummaries(queryClient, params);
      },
      "sessions.listPage": (params: unknown, signal: AbortSignal) =>
        sessionListLimiter.run(signal, () => listSessionPage(params, signal)),
      "sessions.pullRequest": (params: unknown, signal: AbortSignal) =>
        pullRequestLimiter.run(signal, async (): Promise<ExtensionPullRequest | null> => {
          const sessionId = objectParams(params).sessionId;
          if (typeof sessionId !== "string" || !sessionId || sessionId.length > 256) {
            throw new ExtensionHostServiceError("InvalidParams", "sessionId is invalid");
          }
          let pr: Pick<PullRequest, "number" | "title" | "state" | "url"> | null | undefined;
          try {
            // Shares the GitHub panel's cache so the runner is asked at most every 30s per session.
            const githubInfo = await queryClient.fetchQuery({
              queryKey: ["github-info", sessionId],
              queryFn: () => fetchPullRequestInfo(sessionId),
              staleTime: 30_000,
            });
            pr = githubInfo.available ? githubInfo.pr : null;
          } catch (error) {
            // The host is offline; answer with the state the server last stored, if it does.
            if (!(error instanceof RunnerOfflineError) || !storedPullRequests) throw error;
            let stored: StoredPullRequests;
            try {
              stored = await queryClient.fetchQuery({
                queryKey: sessionPullRequestsKey(sessionId),
                queryFn: () => fetchSessionPullRequests(sessionId),
                staleTime: 30_000,
              });
            } catch (fallbackError) {
              throw Object.assign(error, { cause: fallbackError });
            }
            const [first] = stored.prs;
            // A linked PR answers once it has a state, imported or not; an empty list
            // means "no PR" only once the server has imported the session's PRs.
            if (first ? !first.state : !stored.synced) throw error;
            pr = first?.state
              ? {
                  number: first.number,
                  title: first.title ?? "",
                  state: first.state,
                  url: first.url,
                }
              : null;
          }
          // A cancelled call must not grant the extension a URL it never received.
          throwIfAborted(signal);
          if (!pr || !/^https:\/\//.test(pr.url)) return null;
          externalUrlsRef.current.add(pr.url);
          return { number: pr.number, title: pr.title.slice(0, 256), state: pr.state, url: pr.url };
        }),
      "projects.list": (_params: unknown, signal: AbortSignal) => {
        throwIfAborted(signal);
        return cachedProjectSummaries(queryClient) ?? listProjectSummaries();
      },
      "projects.create": async (params: unknown, signal: AbortSignal) => {
        const name = parseCreateProjectParams(params);
        throwIfAborted(signal);
        const project = await createProjectSummary(name);
        // The sidebar caches its project list; refresh it so the new project shows there too.
        void queryClient.invalidateQueries({ queryKey: ["projects"] });
        return project;
      },
      "agents.list": async (_params: unknown, signal: AbortSignal) => {
        throwIfAborted(signal);
        const agents = sessionAgents ?? (await sessionAgentsLoaded.promise);
        throwIfAborted(signal);
        return listNewSessionAgents(queryClient, info, agents);
      },
      "sandboxes.listProviders": (_params: unknown, signal: AbortSignal) => {
        throwIfAborted(signal);
        return listSandboxProviders(info);
      },
    };
    return grantedHostMethods(extension, implementations);
  }, [
    extension,
    info,
    navigate,
    pullRequestLimiter,
    queryClient,
    sessionAgents,
    sessionAgentsLoaded,
    sessionListLimiter,
    storedPullRequests,
    theme,
    writeLimiter,
  ]);
  const events = useMemo(() => ({ "theme.changed": { theme } }), [theme]);
  return { methods, events };
}
