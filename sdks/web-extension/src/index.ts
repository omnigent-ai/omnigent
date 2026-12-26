import {
  EXTENSION_RPC_SOURCE,
  EXTENSION_RPC_VERSION,
  type ExtensionCancelMessage,
  type ExtensionDisposeMessage,
  type ExtensionErrorMessage,
  type ExtensionEventMessage,
  type ExtensionIdentity,
  type ExtensionIncompatibleMessage,
  type ExtensionInitMessage,
  type ExtensionReadyMessage,
  type ExtensionRequestMessage,
  type ExtensionResponseMessage,
} from "./protocol";
import {
  drainSessionPages,
  type ExtensionSessionPage,
  validateSessionPageLimit,
  type ExtensionSessionSummary,
} from "./sessions";

export interface Disposable {
  dispose(): void;
}

export interface ThemeInfo {
  theme: "light" | "dark";
}

export interface ExtensionPullRequest {
  number: number;
  title: string;
  state: string;
  url: string;
}

export interface ExtensionProjectSummary {
  id: string;
  name: string;
  icon: string | null;
}

/** A harness an agent can run on, as the composer's Agent Harness menu shows it. */
export interface ExtensionHarnessOption {
  id: string;
  label: string;
}

/** An agent from the deployment-curated catalog, as `agents.list` returns it. */
export interface ExtensionAgentOption {
  /** The id `navigation.openNewSession` takes as `agent`. */
  name: string;
  /** Display label for the agent. */
  label: string;
  /** Which picker group it sits in: a harness such as Claude Code, or an agent. */
  kind: "harness" | "agent";
  /** The harness the agent runs on by default, if it names one. */
  harness: string | null;
  /** Harnesses the user may switch it to; empty when the composer offers no choice. */
  harnesses: ExtensionHarnessOption[];
}

interface ExtensionAgentWireOption {
  name: string;
  label: string;
  kind: "harness" | "agent";
  harness: string | null;
  supportsHarnessChoice: boolean;
}

interface ExtensionAgentsWireResponse {
  agents: ExtensionAgentWireOption[];
  harnesses: ExtensionHarnessOption[];
}

/** A managed sandbox provider the composer's host menu offers. */
export interface ExtensionSandboxProvider {
  /** The id `navigation.openNewSession` takes as `sandboxProvider`. */
  id: string;
  label: string;
}

export class ExtensionApiError extends Error {
  readonly code: string;

  constructor(code: string, message: string) {
    super(message);
    this.code = code;
    this.name = "ExtensionApiError";
  }
}

/** Fields `navigation.openNewSession` prefills in the new-session composer. */
export interface NewSessionOptions {
  /** Files the new session under this project, as `projects.list` returns it. */
  projectId?: string;
  /** Draft message text; multiline text is kept as written. */
  prompt?: string;
  /** Picks this agent, by `name` as `agents.list` returns it. */
  agent?: string;
  /** Picks one of that agent's `harnesses` by `id`; ignored without `agent`. */
  harness?: string;
  /** Runs in a new managed sandbox from this provider, by `id` as `sandboxes.listProviders` returns it. */
  sandboxProvider?: string;
}

export interface ExtensionContext {
  extensionId: string;
  pageId: string;
  view: string;
  apiVersion: number;
  capabilities: readonly string[];
  navigation: {
    openPage(
      pageId: string,
      params?: Record<string, string | number | boolean>,
    ): Promise<void>;
    openSession(sessionId: string): Promise<void>;
    /**
     * Opens the new-session composer with any given fields prefilled as an editable draft.
     * The user still reviews and starts the session; nothing is submitted.
     */
    openNewSession(options?: NewSessionOptions): Promise<void>;
    /** Opens an https URL the host handed out (e.g. a pull request) in a new tab. */
    openExternal(url: string): Promise<void>;
  };
  theme: {
    getCurrent(): Promise<ThemeInfo>;
    subscribe(listener: (theme: ThemeInfo) => void): Promise<Disposable>;
  };
  storage: {
    user: {
      get<T = unknown>(key: string): Promise<T | null>;
      set(key: string, value: unknown): Promise<void>;
      delete(key: string): Promise<void>;
    };
  };
  sessions: {
    /** Optional, incomplete preview; start authoritative pagination with listPage(). */
    getCached(options?: {
      limit?: number;
    }): Promise<ExtensionSessionSummary[] | null>;
    listPage(options?: {
      after?: string | null;
      limit?: number;
    }): Promise<ExtensionSessionPage>;
    listAll(options?: {
      pageLimit?: number;
    }): Promise<ExtensionSessionSummary[]>;
    /** The pull request filed from a session's branch, if any. */
    pullRequest(sessionId: string): Promise<ExtensionPullRequest | null>;
  };
  projects: {
    list(): Promise<ExtensionProjectSummary[]>;
    create(options: { name: string }): Promise<ExtensionProjectSummary>;
  };
  agents: {
    /** The agents the new-session composer offers, in its order. Needs `agents.read`. */
    list(): Promise<ExtensionAgentOption[]>;
  };
  sandboxes: {
    /** Managed sandbox providers; empty when the server runs none. Needs `sandboxes.read`. */
    listProviders(): Promise<ExtensionSandboxProvider[]>;
  };
}

export interface ExtensionLifecycle {
  activate(context: ExtensionContext): void | Promise<void>;
  deactivate?(): void | Promise<void>;
}

interface PendingRequest {
  resolve(value: unknown): void;
  reject(reason: unknown): void;
  timeout: ReturnType<typeof setTimeout>;
}

declare global {
  var __OMNIGENT_EXTENSION__: ExtensionIdentity | undefined;
}

function matchesIdentity(
  message: Partial<ExtensionIdentity>,
  identity: ExtensionIdentity,
): boolean {
  return (
    message.extensionId === identity.extensionId &&
    message.pageId === identity.pageId &&
    message.view === identity.view &&
    message.nonce === identity.nonce &&
    message.apiVersion === identity.apiVersion
  );
}

export function defineExtension(lifecycle: ExtensionLifecycle): void {
  const identity = globalThis.__OMNIGENT_EXTENSION__;
  if (!identity) throw new Error("Omnigent extension bootstrap is missing");
  let active = false;
  let port: MessagePort | null = null;
  let requestSequence = 0;
  const pending = new Map<string, PendingRequest>();
  const listeners = new Map<string, Set<(value: unknown) => void>>();
  let grantedCapabilities = new Set<string>();

  const rejectPending = () => {
    for (const request of pending.values()) {
      clearTimeout(request.timeout);
      request.reject(
        new ExtensionApiError("Disposed", "Extension host was disposed"),
      );
    }
    pending.clear();
  };

  const deactivate = () => {
    if (!active) return;
    active = false;
    rejectPending();
    void lifecycle.deactivate?.();
    port?.close();
    port = null;
  };

  const request = <T>(method: string, params: unknown): Promise<T> => {
    if (!active || !port) {
      return Promise.reject(
        new ExtensionApiError("NotActive", "Extension is not active"),
      );
    }
    if (!grantedCapabilities.has(method)) {
      return Promise.reject(
        new ExtensionApiError(
          "Unsupported",
          `Host method ${method} is not granted`,
        ),
      );
    }
    const requestId = `${identity.nonce}-${++requestSequence}`;
    const message: ExtensionRequestMessage = {
      ...identity,
      source: EXTENSION_RPC_SOURCE,
      type: "request",
      requestId,
      method,
      params,
    };
    return new Promise<T>((resolve, reject) => {
      const timeout = setTimeout(() => {
        if (!pending.delete(requestId)) return;
        const cancel: ExtensionCancelMessage = {
          ...identity,
          source: EXTENSION_RPC_SOURCE,
          type: "cancel",
          requestId,
        };
        port?.postMessage(cancel);
        reject(
          new ExtensionApiError("Timeout", `Host method ${method} timed out`),
        );
      }, 10_000);
      pending.set(requestId, {
        resolve: (value) => resolve(value as T),
        reject,
        timeout,
      });
      port?.postMessage(message);
    });
  };

  const createContext = (): ExtensionContext => ({
    extensionId: identity.extensionId,
    pageId: identity.pageId,
    view: identity.view,
    apiVersion: identity.apiVersion,
    capabilities: [...grantedCapabilities].sort(),
    navigation: {
      async openPage(pageId, params) {
        await request("navigation.openPage", { pageId, params });
      },
      async openSession(sessionId) {
        await request("navigation.openSession", { sessionId });
      },
      async openNewSession(options = {}) {
        const { projectId, prompt, agent, harness, sandboxProvider } = options;
        // The host rejects messages holding `undefined`, so send only the given fields.
        const params = Object.fromEntries(
          Object.entries({
            projectId,
            prompt,
            agent,
            harness,
            sandboxProvider,
          }).filter(
            ([, value]) => value !== undefined,
          ),
        );
        await request("navigation.openNewSession", params);
      },
      async openExternal(url) {
        await request("navigation.openExternal", { url });
      },
    },
    theme: {
      getCurrent: () => request<ThemeInfo>("theme.getCurrent", {}),
      async subscribe(listener) {
        const initial = await request<ThemeInfo>("theme.subscribe", {});
        let handlers = listeners.get("theme.changed");
        if (!handlers) {
          handlers = new Set();
          listeners.set("theme.changed", handlers);
        }
        const handler = listener as (value: unknown) => void;
        handlers.add(handler);
        listener(initial);
        return { dispose: () => handlers?.delete(handler) };
      },
    },
    storage: {
      user: {
        get: <T>(key: string) => request<T | null>("storage.user.get", { key }),
        async set(key, value) {
          await request("storage.user.set", { key, value });
        },
        async delete(key) {
          await request("storage.user.delete", { key });
        },
      },
    },
    sessions: {
      getCached(options) {
        const limit = validateSessionPageLimit(
          options?.limit,
          (code, message) => new ExtensionApiError(code, message),
        );
        return request<ExtensionSessionSummary[] | null>("sessions.getCached", {
          limit,
        });
      },
      listPage(options) {
        const limit = validateSessionPageLimit(
          options?.limit,
          (code, message) => new ExtensionApiError(code, message),
        );
        return request<ExtensionSessionPage>("sessions.listPage", {
          after: options?.after ?? null,
          limit,
        });
      },
      listAll(options) {
        const limit = validateSessionPageLimit(
          options?.pageLimit,
          (code, message) => new ExtensionApiError(code, message),
        );
        return drainSessionPages(
          (after) =>
            request<ExtensionSessionPage>("sessions.listPage", {
              after,
              limit,
            }),
          (code, message) => new ExtensionApiError(code, message),
        );
      },
      pullRequest: (sessionId) =>
        request<ExtensionPullRequest | null>("sessions.pullRequest", {
          sessionId,
        }),
    },
    projects: {
      list: () => request<ExtensionProjectSummary[]>("projects.list", {}),
      create: (options) =>
        request<ExtensionProjectSummary>("projects.create", {
          name: options.name,
        }),
    },
    agents: {
      list: async () => {
        const response = await request<ExtensionAgentsWireResponse>("agents.list", {});
        return response.agents.map(({ supportsHarnessChoice, ...agent }) => ({
          ...agent,
          harnesses: supportsHarnessChoice
            ? response.harnesses.map((option) => ({ ...option }))
            : [],
        }));
      },
    },
    sandboxes: {
      listProviders: () =>
        request<ExtensionSandboxProvider[]>("sandboxes.listProviders", {}),
    },
  });

  const handleInit = (event: MessageEvent<unknown>) => {
    if (active || event.source !== window.parent || event.ports.length !== 1)
      return;
    if (!event.data || typeof event.data !== "object") return;
    const init = event.data as ExtensionInitMessage;
    if (
      init.source !== EXTENSION_RPC_SOURCE ||
      init.type !== "init" ||
      !matchesIdentity(init, identity) ||
      !Array.isArray(init.capabilities) ||
      !init.capabilities.every((item) => typeof item === "string")
    ) {
      return;
    }
    port = event.ports[0];
    grantedCapabilities = new Set(init.capabilities);
    active = true;
    window.removeEventListener("message", handleInit);
    port.onmessage = (portEvent: MessageEvent<unknown>) => {
      if (!portEvent.data || typeof portEvent.data !== "object") return;
      const message = portEvent.data as
        | ExtensionDisposeMessage
        | ExtensionResponseMessage
        | ExtensionEventMessage;
      if (
        message.source !== EXTENSION_RPC_SOURCE ||
        !matchesIdentity(message, identity)
      )
        return;
      if (message.type === "dispose") {
        deactivate();
        return;
      }
      if (message.type === "response") {
        const requestState = pending.get(message.requestId);
        if (!requestState) return;
        pending.delete(message.requestId);
        clearTimeout(requestState.timeout);
        if (message.error) {
          requestState.reject(
            new ExtensionApiError(message.error.code, message.error.message),
          );
        } else {
          requestState.resolve(message.result);
        }
        return;
      }
      if (message.type === "event") {
        for (const listener of listeners.get(message.event) ?? [])
          listener(message.value);
      }
    };
    port.start();
    if (identity.apiVersion !== EXTENSION_RPC_VERSION) {
      const incompatible: ExtensionIncompatibleMessage = {
        ...identity,
        source: EXTENSION_RPC_SOURCE,
        type: "incompatible",
        sdkApiVersion: EXTENSION_RPC_VERSION,
      };
      port.postMessage(incompatible);
      return;
    }
    void Promise.resolve(lifecycle.activate(createContext())).then(
      () => {
        const ready: ExtensionReadyMessage = {
          ...identity,
          source: EXTENSION_RPC_SOURCE,
          type: "ready",
        };
        port?.postMessage(ready);
      },
      (reason: unknown) => {
        const failed: ExtensionErrorMessage = {
          ...identity,
          source: EXTENSION_RPC_SOURCE,
          type: "error",
          message:
            reason instanceof Error
              ? reason.message.slice(0, 512)
              : "Activation failed",
        };
        port?.postMessage(failed);
      },
    );
  };
  window.addEventListener("message", handleInit);
  window.addEventListener("pagehide", deactivate, { once: true });
}

export { EXTENSION_RPC_VERSION } from "./protocol";
export type { ExtensionSessionPage, ExtensionSessionSummary } from "./sessions";
