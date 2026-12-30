import type { ComponentType, ReactNode, Ref } from "react";

import { getBasePath, withBasePath } from "./basePath.ts";
import { updatesRoutingKey } from "./sessionHost.ts";
import { clientRoutingKey, SLICE_KEY_HEADER, SLICE_KEY_PARAM } from "./routingKey.ts";

/**
 * Embed host integration seam.
 *
 * Standalone web talks to a same-origin server: API calls use relative
 * `/v1/...` paths and the terminal WebSocket is built from
 * `window.location`. When web is embedded as a component library inside
 * another app (e.g. the Databricks monolith), the host injects a config so
 * those calls are rebased onto the host's API surface and auth.
 *
 * Default (no config set) preserves the standalone behavior, so importing
 * this module is a no-op until `setOmnigentHostConfig` is called by the
 * embed entry (`embed.tsx`).
 */

/**
 * A user the host suggests for a permission grant. `userId` is the value
 * actually granted (e.g. an email); `displayName` is an optional human-readable
 * label shown alongside it.
 */
export interface UserSuggestion {
  userId: string;
  displayName?: string;
}

/**
 * The kind of UI element an analytics event came from. A small, closed set kept
 * intentionally host-agnostic — the host maps each value onto whatever its own
 * telemetry taxonomy uses. Omitted when the element doesn't fit any of these.
 */
export type OmnigentComponentKind =
  "button" | "link" | "input" | "textarea" | "checkbox" | "toggle" | "select" | "tabs";

/**
 * A multi-phase interaction whose *outcome* or *latency* matters — not just that a
 * control was clicked. Host-agnostic; the host maps each onto its own taxonomy.
 *   - `agent_run`      — one user prompt → model run.
 *   - `tool_call`      — a single tool / skill / MCP invocation within a run.
 *   - `approval`       — a human-in-the-loop permission decision.
 *   - `list_sessions`  — loading the session list (user-initiated; not background polls).
 *   - `get_session`    — loading a single session the user opened / switched to.
 *   - `create_session_sandbox` / `create_session_computer` — a brand-new chat from
 *     send to the first AI message, split by where the session runs (managed
 *     sandbox vs the user's computer host); host kind is baked into the kind so
 *     the host can name/segment the two without a queryable sub-dimension.
 */
export type OmnigentInteractionKind =
  | "agent_run"
  | "tool_call"
  | "approval"
  | "list_sessions"
  | "get_session"
  | "create_session_sandbox"
  | "create_session_computer"
  | "create_scheduled_task";

/** Terminal outcome of an interaction, set on the `complete` phase. */
export type OmnigentInteractionStatus = "success" | "failure" | "cancelled" | "timed_out";

/**
 * What started a unit of work the app runs on its own rather than in response
 * to a user action (see {@link OmnigentHostConfig.runBackgroundTask}):
 *   - `session_update` — a frame pushed on the session-updates stream.
 *   - `poll` — a timer-driven refresh (a react-query `refetchInterval` tick or
 *     one of the app's own refresh intervals).
 *   - `focus_refresh` — the window regaining focus or the tab becoming visible.
 *   - `reconnect_refresh` — the browser coming back online.
 */
export type OmnigentBackgroundTaskKind =
  "session_update" | "poll" | "focus_refresh" | "reconnect_refresh";

/**
 * A product-analytics event forwarded to the host. Each carries a stable,
 * caller-chosen `componentId` / `pageId` so the host can attribute the action.
 *
 * PII: `value` on a value-change is only ever set when the emitting call site
 * explicitly declares the value PII-free (see `useOmnigentAnalytics` in
 * `lib/analytics.ts`). Free-form field text is never forwarded. Likewise
 * `interaction_phase.name` must be a bounded, non-PII label (e.g. a tool name
 * from a fixed set), never user content.
 */
export type OmnigentAnalyticsEvent =
  | { type: "click"; componentId: string; componentKind?: OmnigentComponentKind }
  | {
      type: "value_change";
      componentId: string;
      componentKind?: OmnigentComponentKind;
      value?: string | number | boolean;
    }
  | { type: "page_view"; pageId: string }
  | {
      /**
       * Start or end of a timed interaction whose outcome or latency matters
       * (see `OmnigentInteractionKind`). `interactionId` correlates the `start`
       * and `complete` of one interaction; `status` and `durationMs` are set on
       * `complete`.
       */
      type: "interaction_phase";
      interactionId: string;
      interactionKind: OmnigentInteractionKind;
      phase: "start" | "complete";
      status?: OmnigentInteractionStatus;
      name?: string;
      durationMs?: number;
    };

/**
 * Trusted host renderer for untrusted HTML. Before executing any supplied HTML,
 * enforce sandboxing and an opaque or separate, unprivileged origin that prevents
 * access to the host app. Expose the content iframe before forwarding every load.
 */
export interface HtmlPreviewFrameProps {
  /** Prepared HTML includes an inline comment bridge; the frame's CSP must allow it. */
  htmlContent: string;
  iframeRef: Ref<HTMLIFrameElement>;
  onLoad: () => void;
}

/** Props of a host-provided space frame (see `OmnigentHostConfig.spaceFrame`). */
export interface SpaceFrameHostProps {
  /** The space's document: a CSP meta tag, the SDK bootstrap script, then the space's HTML. */
  htmlContent: string;
  /** The same policy as the meta tag, for hosts that also send it as a response header. */
  contentSecurityPolicy: string;
  /** Accessible title of the frame. */
  title: string;
  /**
   * The ID this mount's SDK names in every message it posts, as in its first greeting. A host
   * that checks which frame a message came from can use it as its frame's ID.
   */
  frameId: string;
  /**
   * Call with each message the space document posts to its parent window. Pass only messages
   * whose source is that document's window; the SDK greets its host this way.
   */
  onMessage: (data: unknown) => void;
  /**
   * Call with the space document's window once it has loaded, and again after each later load;
   * the SDK's connect message and port are posted to that window.
   */
  onLoad: (frameWindow: Window) => void;
}

export interface OmnigentHostConfig {
  /**
   * Install before the app mounts and keep the component identity stable for that
   * mount. Omitted by older hosts, which retain the sandboxed srcdoc preview.
   */
  htmlPreviewFrame?: ComponentType<HtmlPreviewFrameProps>;
  /**
   * Runs a space's published HTML, for hosts that serve spaces from an isolated origin.
   * Without it the web app runs the HTML in a sandboxed `srcdoc` iframe with an opaque origin.
   * Install before the app mounts and keep the component identity stable for that mount.
   */
  spaceFrame?: ComponentType<SpaceFrameHostProps>;
  /**
   * Stable server/workspace identity for browser storage and goal ownership.
   * Embedded hosts must change this when switching backends.
   */
  serverIdentity?: string;
  /**
   * Whether the sidebar keeps a copy of the viewer's session list in browser
   * storage, shown after a reload while the list can't be loaded. Saved and
   * read only when `serverIdentity` (or the standalone origin) and the viewer
   * are known. The viewer comes from `GET /v1/me`, so the copy covers a failing
   * session list, not a server that can't answer that request either.
   * Only an explicit `false` disables it, which also removes any saved copy.
   */
  persistSessionList?: boolean;
  /**
   * Maps an web API path (always starting with `/v1`, `/health`, or
   * `/api/...`) to a `Response`. The host implementation is responsible for
   * prefixing the real API base and attaching auth (e.g. the monolith's
   * `workspaceFetch` against `/ajax-api/2.0/omnigent`). When omitted, the
   * native `fetch` is used with the path unchanged.
   */
  fetcher?: (path: string, init?: RequestInit) => Promise<Response>;
  /**
   * Optional user search/autocomplete provider. When supplied by the host, the
   * permissions "add user" field becomes a suggestion combobox; when omitted
   * (standalone, or before the host wires it), that field stays a plain text
   * input and this feature is fully inert. The host owns the actual search
   * logic and returns the suggestions to display.
   */
  searchUsers?: (query: string, options?: { signal?: AbortSignal }) => Promise<UserSuggestion[]>;
  /**
   * Optional product-analytics sink. When supplied by the host, the app's
   * instrumented components forward clicks, field value-changes, and page views
   * here (see `lib/analytics.ts`); when omitted (standalone, or before the host
   * wires it) every emit is a no-op — the app records nothing on its own. The
   * host owns transport, batching, and any PII policy beyond the app's default
   * value redaction.
   */
  analytics?: (event: OmnigentAnalyticsEvent) => void;
  /**
   * Maps an web WS path (e.g.
   * `/v1/sessions/{id}/resources/terminals/{tid}/attach`) to a fully
   * qualified `ws(s)://` URL. When omitted, the URL is built from
   * `window.location`.
   */
  resolveWebSocketUrl?: (path: string) => string;
  /**
   * Maps a web API path (e.g. a workspace file with `?download=true`) to a URL
   * the browser can load directly as `<video src>`, carrying in the URL any
   * auth the host's `fetcher` would add as headers. Set it when the host page's
   * CSP blocks `blob:` media. When omitted, media is fetched through `fetcher`
   * and played from an object URL.
   */
  resolveMediaUrl?: (path: string) => string;
  /**
   * Turns a relative share-link path (basename already included, e.g.
   * `<basename>/c/:id`) into the full absolute share URL — the host prepends
   * its origin and adds any query params it needs. When omitted (standalone),
   * web prepends `window.location.origin` itself.
   */
  transformShareLink?: (relativePath: string) => string;
  /**
   * Path suffix appended to the origin in CLI `--server` instructions shown
   * in the UI (e.g. `"/api/2.0/omnigent"`). When the host proxies the
   * Omnigent API behind a path prefix, CLI users need the full URL
   * (`https://host/api/2.0/omnigent`) — this suffix supplies the
   * non-origin part.
   */
  cliServerUrlSuffix?: string;
  /**
   * Optional embed-only "connect a host" command (e.g. `"mycli omni"`). Some
   * deployments hand users a wrapper CLI that already targets their server and
   * runs first-use login itself, so the generic `omnigent host --server <url>`
   * snippet would point them at an entry point they don't have. The UI shows
   * this whole command as is and appends nothing, not even `--server`, so the
   * command itself must connect the machine to this deployment. When omitted
   * (standalone/OSS, or a workspace with no wrapper), the UI builds
   * `omnigent host --server <url>` from {@link getCliServerUrl} itself.
   */
  connectHostCommand?: string;
  /**
   * Optional embed-only command that replaces the leading `omnigent` in the
   * resume command for a session with no host, e.g. `"mycli omni"` gives
   * `mycli omni claude --resume <id> --server <url>`. Separate from
   * {@link connectHostCommand}, which is a whole command and may already have a
   * subcommand and options. The wrapper must pass what follows on to Omnigent.
   */
  resumeCommandPrefix?: string;
  /**
   * Optional URL to the host's appearance settings, linked beside the browser
   * embed's automatic theme option. Omitted standalone and hidden in Electron.
   */
  themeSettingsUrl?: string;
  /**
   * Optional documentation links for embed-only UX hints.
   *
   * Standalone web ignores these values. Embedded hosts can pass one object
   * instead of adding many top-level props as docs surfaces grow.
   */
  docsLinks?: {
    /**
     * Full tooltip content shown for the disabled New Sandbox help icon.
     */
    newSandbox?: ReactNode;
    /**
     * Full tooltip content shown for the Databricks git-credentials help icon
     * in the sandbox repository popover.
     */
    databricksGitCredentials?: ReactNode;
  };
  /**
   * Optional embed-only keep-alive window (in seconds) for rows the sidebar has
   * just added: sessions created in this tab, rows that arrive over the live
   * update stream, and rows restored by undoing an archive. The sidebar keeps
   * such a row in its list fetches for this long, so a deployment whose session
   * list lags the write (e.g. behind a search index) doesn't drop the row before
   * the list catches up. When omitted (or negative/non-finite), the window is 60
   * seconds, and values above an hour are capped there. It's read as each row is
   * added: `0` turns the keep-alive off for new rows, not for rows already kept.
   */
  sidebarCacheTtlSeconds?: number;
  /**
   * Optional embed-only overrides (in seconds) for the SPA's fixed-cadence
   * polls. An embedding host can inject them so the cadences can be tuned
   * (e.g. to relieve read-quota pressure on its backend) without a host
   * release. When omitted (standalone, or a field left unset), each poll keeps
   * its built-in default. Any non-positive/absent value is ignored by
   * the consumer in favor of that default.
   */
  pollIntervals?: {
    /** Execution-logs panel `GET /v1/sessions/{id}/items` refetch cadence. */
    items?: number;
    /** Subagents-panel `GET /v1/sessions/{id}/child_sessions` refetch cadence. */
    childSessions?: number;
    /** Host picker / chat-header badge `GET /v1/hosts` refetch cadence. */
    hosts?: number;
    /** Canvas `GET /v1/sessions` refresh cadence. */
    canvasSessions?: number;
    /** Canvas pull-request lookup refresh cadence. */
    canvasPullRequests?: number;
    /** Canvas failed pull-request lookup retry cadence. */
    canvasPullRequestRetry?: number;
  };
  /**
   * Runs `task` synchronously as one unit of background work, which the app
   * starts on its own when a session-updates frame arrives, a refresh timer
   * ticks, or the tab regains focus or connectivity. A host that traces
   * requests can attribute everything the task does, notably the requests it
   * sends through `fetcher`, to that cause. Otherwise that work would run with
   * no caller context, or with a stale one inherited from whatever armed the
   * timer. Work the task schedules asynchronously, such as a batched refetch,
   * belongs to that cause only when the host carries its context across async
   * boundaries, for example with a zone. When omitted, the task runs directly.
   */
  runBackgroundTask?: (kind: OmnigentBackgroundTaskKind, task: () => void) => void;
}

let hostConfig: OmnigentHostConfig = {};
let hostConfigGeneration = 0;
let embedRoot: HTMLElement | null = null;
let embedScopeRoot: HTMLElement | null = null;

export function getOmnigentHtmlPreviewFrame(): OmnigentHostConfig["htmlPreviewFrame"] {
  return hostConfig.htmlPreviewFrame;
}

export function getOmnigentSpaceFrame(): OmnigentHostConfig["spaceFrame"] {
  return hostConfig.spaceFrame;
}

export function getOmnigentServerIdentity(): string | null {
  if (hostConfig.serverIdentity?.trim()) return hostConfig.serverIdentity.trim();
  // Standalone has one same-origin server. Embedded hosts can proxy many
  // backends behind one origin and must provide an explicit stable identity.
  if (hostConfig.fetcher) return null;
  return typeof window === "undefined" ? "server" : window.location.origin;
}

/** Whether the session list may be saved in browser storage (see `persistSessionList`). */
export function getOmnigentPersistSessionList(): boolean {
  return hostConfig.persistSessionList !== false;
}

export function setOmnigentHostConfig(config: OmnigentHostConfig): void {
  // Guard: never clobber an already-installed fetcher with an empty config.
  // `OmnigentApp` installs config during render and React may re-invoke it with
  // default/empty props on concurrent or Suspense renders; without this guard
  // such a render would wipe the host transport and API calls would fall back
  // to bare same-origin paths.
  if (!config?.fetcher && hostConfig.fetcher) return;
  hostConfig = config ?? {};
  hostConfigGeneration += 1;
}

export function getOmnigentHostConfig(): OmnigentHostConfig {
  return hostConfig;
}

export function getOmnigentHostGeneration(): number {
  return hostConfigGeneration;
}

/**
 * True when host-scoped traffic must carry the host_id slice key: either the
 * embed host fetcher is installed (managed UI) or the standalone dev bundle
 * was pointed at a Databricks workspace via `npm run dev` (vite.config.ts sets
 * `VITE_DATABRICKS_WORKSPACE=true`). No fetcher is installed in the dev case,
 * so the flag is the signal. False for a bare local / self-hosted server
 * (single replica, no sharding), where emitting the key would just dirty the log.
 */
export function isDatabricksWorkspace(): boolean {
  return hostConfig.fetcher != null || import.meta.env.VITE_DATABRICKS_WORKSPACE === "true";
}

/** Whether the deployment routes host and runner traffic by host ID. */
export function isHostRoutingEnabled(): boolean {
  return isDatabricksWorkspace() || import.meta.env.VITE_OMNIGENT_HOST_ROUTING === "true";
}

/**
 * The host-provided user search function, or `undefined` when none is
 * configured. Consumers use the absence to stay inert (plain text input).
 */
export function getOmnigentUserSearch(): OmnigentHostConfig["searchUsers"] {
  return hostConfig.searchUsers;
}

/**
 * The host-provided poll-interval overrides (seconds), or `undefined` when none
 * are configured (standalone). Consumers apply an individual value only
 * when it's a positive number, else keep their built-in default.
 */
export function getOmnigentPollIntervals(): OmnigentHostConfig["pollIntervals"] {
  return hostConfig.pollIntervals;
}

/**
 * The host-provided connect-a-host command, or `undefined` when none is
 * configured. Absence means the UI builds `omnigent host --server <url>` itself.
 */
export function getOmnigentConnectHostCommand(): OmnigentHostConfig["connectHostCommand"] {
  return hostConfig.connectHostCommand;
}

/** What a suggested resume command starts with: the host-provided wrapper, else `omnigent`. */
export function getOmnigentResumeCommandPrefix(): string {
  return hostConfig.resumeCommandPrefix?.trim() || "omnigent";
}

/**
 * The host-provided analytics sink, or `undefined` when none is configured.
 * Consumers use the absence to stay inert (emit nothing).
 */
export function getOmnigentAnalytics(): OmnigentHostConfig["analytics"] {
  return hostConfig.analytics;
}

/**
 * Runs `task` through the host's {@link OmnigentHostConfig.runBackgroundTask},
 * or directly when none is configured. The config is read on every call, so
 * dispatchers armed before the host installed its config still reach it.
 */
export function runHostBackgroundTask(kind: OmnigentBackgroundTaskKind, task: () => void): void {
  const runBackgroundTask = hostConfig.runBackgroundTask;
  if (runBackgroundTask) runBackgroundTask(kind, task);
  else task();
}

/**
 * Wraps an event or timer handler so each call runs as a host background task
 * of `kind`. Keep the returned function to pass to `removeEventListener`.
 */
export function withHostBackgroundTask<TArgs extends unknown[]>(
  kind: OmnigentBackgroundTaskKind,
  handler: (...args: TArgs) => void,
): (...args: TArgs) => void {
  return (...args) => runHostBackgroundTask(kind, () => handler(...args));
}

/**
 * The host-provided share-link transform, or `undefined` when none is
 * configured. Absence means the relative URL is used unchanged.
 */
export function getOmnigentTransformShareLink(): OmnigentHostConfig["transformShareLink"] {
  return hostConfig.transformShareLink;
}

/**
 * The host-provided URL to its own theme/appearance settings, or `undefined`
 * standalone. The settings screen links here when the host owns light/dark.
 */
export function getOmnigentThemeSettingsUrl(): OmnigentHostConfig["themeSettingsUrl"] {
  return hostConfig.themeSettingsUrl;
}

/**
 * The host-provided keep-alive window (seconds) for just-created sidebar rows,
 * or `undefined` when none is configured (standalone). The consumer applies
 * its own default when the value is absent or invalid; `0` turns it off.
 */
export function getOmnigentSidebarCacheTtlSeconds(): OmnigentHostConfig["sidebarCacheTtlSeconds"] {
  return hostConfig.sidebarCacheTtlSeconds;
}

/**
 * The DOM node the embed is mounted into. Used as the portal container for
 * Radix overlays so portaled content (dialogs, popovers, tooltips, menus)
 * lands inside the scoped `.omnigent-app` subtree and inherits its styles.
 * Returns null in standalone mode, where Radix falls back to `document.body`.
 */
export function setEmbedRoot(el: HTMLElement | null): void {
  embedRoot = el;
}

export function getEmbedRoot(): HTMLElement | null {
  return embedRoot;
}

/**
 * The embed's scope element (`.omnigent-app`) — the outer wrapper the scoped
 * stylesheet collapses `:root` / `html` / `body` onto. Per-device preference DOM
 * mutations (UI font size, `--custom-*` theme variables, the `data-theme`
 * palette attribute) must land here (or a descendant) rather than on
 * `document.documentElement`: the scoped `.omnigent-app` tokens shadow anything
 * set on the real document root. Null standalone (falls back to the document
 * root), where the scoped stylesheet isn't in play.
 */
export function setEmbedScopeRoot(el: HTMLElement | null): void {
  embedScopeRoot = el;
}

export function getEmbedScopeRoot(): HTMLElement | null {
  return embedScopeRoot;
}

/**
 * The element preference CSS custom properties are set on (UI font size/family,
 * `--custom-*` theme variables): the embed scope root when embedded, else the
 * document root.
 */
export function getStyleRoot(): HTMLElement | null {
  if (embedScopeRoot) return embedScopeRoot;
  return typeof document !== "undefined" ? document.documentElement : null;
}

/**
 * The elements theme *attributes* are stamped onto (`data-theme` palette,
 * `data-custom-translucent-sidebar`). Embedded, both the scope root (matched by
 * the light `:root[data-theme]` selectors) and the inner `.dark` root (matched
 * by the dark `.dark[data-theme]` selectors) need them; standalone it's just the
 * document root.
 */
export function getThemeRoots(): HTMLElement[] {
  if (embedScopeRoot) {
    return embedRoot ? [embedScopeRoot, embedRoot] : [embedScopeRoot];
  }
  return typeof document !== "undefined" ? [document.documentElement] : [];
}

/** Routing options for a request to the Omnigent server. */
export interface RoutingOptions {
  /** Send no slice key, to reach a host whose tunnels connected without one. */
  unkeyed?: boolean;
  /** The request names no host: key it by the modal host, else this client's key. */
  hostless?: boolean;
}

/** The fallback key for a request that names no host of its own. */
function fallbackRoutingKey(options?: RoutingOptions): string {
  return options?.hostless ? updatesRoutingKey() : clientRoutingKey();
}

/**
 * `init` with the fallback slice key added when host routing is on and the
 * request carries no key yet, so every request names a replica.
 */
export function withRoutingKey(
  init?: RequestInit,
  options?: RoutingOptions,
): RequestInit | undefined {
  if (options?.unkeyed || !isHostRoutingEnabled()) return init;
  const headers = new Headers(init?.headers);
  if (headers.has(SLICE_KEY_HEADER)) return init;
  headers.set(SLICE_KEY_HEADER, fallbackRoutingKey(options));
  return { ...init, headers };
}

/** `path` with the fallback slice key as a query parameter when it carries none. */
export function withRoutingKeyParam(path: string, options?: RoutingOptions): string {
  if (options?.unkeyed || !isHostRoutingEnabled()) return path;
  const [base, query = ""] = path.split("?", 2);
  const params = new URLSearchParams(query);
  if (params.has(SLICE_KEY_PARAM)) return path;
  params.set(SLICE_KEY_PARAM, fallbackRoutingKey(options));
  return `${base}?${params}`;
}

/** Told how many bytes of a request body have been sent; `total` is null when unknown. */
export type UploadProgressListener = (loaded: number, total: number | null) => void;

/**
 * Single network choke point. Delegates to the host fetcher when embedded,
 * otherwise calls native `fetch` with the path unchanged (standalone).
 */
export function hostFetch(
  path: string,
  init?: RequestInit,
  options?: RoutingOptions & { onUploadProgress?: UploadProgressListener },
): Promise<Response> {
  const routedInit = withRoutingKey(init, options);
  if (hostConfig.fetcher) {
    // The host owns path rebasing (it proxies onto its own API surface), so
    // the path is passed through untouched — `withBasePath` is standalone-only.
    // An embedding's fetcher reports no upload progress, so callers show it as indeterminate.
    return hostConfig.fetcher(path, routedInit);
  }
  if (options?.onUploadProgress) {
    return fetchReportingUpload(withBasePath(path), routedInit, options.onUploadProgress);
  }
  return fetch(withBasePath(path), routedInit);
}

/**
 * `fetch` for a request whose upload progress matters. XMLHttpRequest is the only way to see
 * it, so this answers with a `Response` like `fetch` and rejects the same way.
 */
function fetchReportingUpload(
  url: string,
  init: RequestInit | undefined,
  onUploadProgress: UploadProgressListener,
): Promise<Response> {
  const signal = init?.signal ?? undefined;
  if (signal?.aborted) return Promise.reject(abortReason(signal));
  // XMLHttpRequest would send a stream's text as "[object ReadableStream]"; refuse it as a network failure.
  if (typeof ReadableStream !== "undefined" && init?.body instanceof ReadableStream) {
    return Promise.reject(new TypeError("Failed to fetch"));
  }
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    const onAbort = () => request.abort();
    signal?.addEventListener("abort", onAbort, { once: true });
    const settle = () => signal?.removeEventListener("abort", onAbort);
    request.upload.onprogress = (event) =>
      onUploadProgress(event.loaded, event.lengthComputable ? event.total : null);
    request.onload = () => {
      settle();
      // A Response can't carry a body with a null-body status.
      const nullBody = [101, 204, 205, 304].includes(request.status);
      try {
        const headers = new Headers();
        for (const line of request
          .getAllResponseHeaders()
          .trim()
          .split(/[\r\n]+/)) {
          const at = line.indexOf(":");
          if (at > 0) headers.append(line.slice(0, at).trim(), line.slice(at + 1).trim());
        }
        resolve(
          new Response(nullBody ? null : (request.response as ArrayBuffer), {
            status: request.status,
            statusText: request.statusText,
            headers,
          }),
        );
      } catch {
        // `new Response` throws for a status outside 200–599; reject as a network failure does.
        reject(new TypeError("Failed to fetch"));
      }
    };
    request.onerror = () => {
      settle();
      reject(new TypeError("Failed to fetch"));
    };
    request.onabort = () => {
      settle();
      reject(abortReason(signal));
    };
    try {
      request.open(init?.method ?? "GET", url);
      request.responseType = "arraybuffer";
      request.withCredentials = init?.credentials === "include";
      new Headers(init?.headers).forEach((value, name) => request.setRequestHeader(name, value));
      request.send((init?.body ?? null) as XMLHttpRequestBodyInit | null);
    } catch {
      // `open`, a header, or `send` can throw (e.g. an invalid header); fail as `fetch` would.
      settle();
      reject(new TypeError("Failed to fetch"));
    }
  });
}

/** What an aborted request rejects with, as `fetch` does: the signal's reason when it has one. */
function abortReason(signal: AbortSignal | undefined): unknown {
  return signal?.reason ?? new DOMException("The operation was aborted.", "AbortError");
}

export function resolveWebSocketUrl(path: string, options?: RoutingOptions): string {
  const routedPath = withRoutingKeyParam(path, options);
  if (hostConfig.resolveWebSocketUrl) {
    return hostConfig.resolveWebSocketUrl(routedPath);
  }
  const scheme = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${scheme}//${window.location.host}${withBasePath(routedPath)}`;
}

/** The host's directly loadable media URL for an API path, or null to fetch through `fetcher`. */
export function resolveMediaUrl(path: string): string | null {
  return hostConfig.resolveMediaUrl ? hostConfig.resolveMediaUrl(path) : null;
}

/**
 * Full server URL for CLI `--server` flags shown in in-product docs.
 * Returns `window.location.origin` plus the configured base path plus the
 * optional {@link OmnigentHostConfig.cliServerUrlSuffix}.
 */
export function getCliServerUrl(): string {
  const origin = typeof window !== "undefined" ? window.location.origin : "";
  return origin + getBasePath() + (hostConfig.cliServerUrlSuffix ?? "");
}
