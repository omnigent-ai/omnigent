import { RateLimitBanner } from "@/components/RateLimitBanner";
import { ServerRestartBanner } from "@/components/ServerRestartBanner";
import { applyMobileAppTargetAttribute } from "./lib/mobileAppTargets";
import { appConfig, type SidebarConfig } from "./appConfig";
import { IdentityAwareSidebarDataProvider } from "./hooks/useSidebarData";
// Embed entry point.
//
// Exposes `OmnigentApp` — a plain React component (app-specific providers +
// routes, NO React root, NO router) — for a host (e.g. the Databricks monolith)
// to render the full web experience directly inside its own React tree and
// its own router. web's `<Routes>` match the absolute host pathname (route
// paths are prefixed with `basename`) and its routing hooks (useNavigate/Link)
// rebase absolute targets under `basename`. This is the same-root path.
//
// The embed:
//   - injects the host transport config (API fetcher + WebSocket URL),
//   - tags a root element with `.omnigent-app` so the scoped stylesheet
//     applies and Radix overlays portal back into this subtree,
//   - follows the host color scheme by default, with per-device overrides,
//   - owns its OWN QueryClient (react-query is bundled, not shared).
//
// Only react, react-dom, react-dom/client, react/jsx-runtime, and
// react-router(-dom) are BARE externals in the intermediate build. The host's
// rspack resolves them to its own copies, so the island shares its React and
// react-router instances.
// Everything else (react-query, monaco, shiki, xterm, …) is bundled by Vite;
// rspack then ingests the single intermediate module and emits the final chunks.

import { QueryClient, QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import { APP_QUERY_DEFAULTS } from "./lib/queryRetry";
import { ThemeProvider } from "./components/theme/ThemeProvider";
import { useResolvedThemeMode } from "./components/theme/useResolvedThemeMode";
import { type ReactNode, useCallback, useEffect, useMemo, useState } from "react";
import App from "./App";
import { TooltipProvider } from "./components/ui/tooltip";
import { ImageLightboxProvider } from "./components/ImageLightbox";
import { RunnerHealthProvider } from "./hooks/RunnerHealthProvider";
import { CapabilitiesContext } from "./lib/CapabilitiesContext";
import { createBootServerInfo, followServerInfo } from "./lib/bootCapabilities";
import { isFeatureEnabled, resolveServerInfo, type ServerInfo } from "./lib/capabilities";
import { EmbeddedProvider } from "./lib/embedded";
import {
  type OmnigentHostConfig,
  setEmbedRoot,
  setEmbedScopeRoot,
  setOmnigentHostConfig,
} from "./lib/host";
import { prefetchSessionHostChain } from "./hooks/useSession";
import { routeQueryBackgroundWorkThroughHost } from "./lib/queryBackgroundTasks";
import { resolveIdentity, setSessionHostResolver } from "./lib/identity";
import { keepsDesktopLayout } from "./lib/desktopAppLayout";
import { markMissingHighlightInheritance } from "./lib/highlightInheritance";
import { isMacElectronShell, isNativeShell } from "./lib/nativeBridge";
import {
  applyStoredUiFontSize,
  applyUiFontFamily,
  readUiFontFamily,
} from "./lib/uiFontPreferences";
import { applyThemePalette, readThemePalette } from "./lib/themePalette";
import { applyCustomTheme, readCustomTheme } from "./lib/customTheme";
import {
  type RoutingApi,
  RoutingProvider,
  basenamedRouting,
  reactRouterRouting,
} from "./lib/routing";
import { initChatStore } from "./store/chatStore";
import { cn } from "./lib/utils";
import "katex/dist/katex.min.css";
import "streamdown/styles.css";
import "./index.css";
import { QueueFlushProvider } from "./hooks/QueueFlushProvider";
import { ExtensionProvider } from "./extensions/ExtensionProvider";
import { SessionUpdatesProvider } from "./hooks/SessionUpdatesProvider";
import { restoreFontPreferences } from "./lib/restoreFontPreferences";
import { setWebFontsEnabled } from "./lib/webFontLoader";

// Restore saved font CSS when the embed module loads. Downloadable fonts wait
// for the server capability probe. The UI/code font controls stay visible when
// embedded (per-device readability prefs that don't conflict with host theming),
// so a chosen font must be applied + fetched here just as standalone does in
// main.tsx — otherwise the selection would only take effect on the next Settings
// change. Guarded for SSR by the apply/load helpers.
restoreFontPreferences();

export type { HtmlPreviewFrameProps, OmnigentHostConfig } from "./lib/host";
export type { RoutingApi } from "./lib/routing";

// Re-export the host-config setter so the host can install transport config
// EAGERLY (before first render), independent of React render/prop timing. The
// config is a module-level singleton in `host.ts`, shared across all chunks.
export { setOmnigentHostConfig } from "./lib/host";

// The embed owns its QueryClient (react-query is bundled, not shared with the
// host). One client at module scope, shared across the whole embed — mirrors
// `main.tsx`'s standalone client (chat-tuned: 30s stale, no window-focus
// refetch, which is noisy for chat).
routeQueryBackgroundWorkThroughHost();
const queryClient = new QueryClient({
  defaultOptions: {
    queries: APP_QUERY_DEFAULTS,
  },
});

export type { SidebarConfig } from "./appConfig";

export interface OmnigentAppProps extends OmnigentHostConfig {
  /** Runtime consumer policy, display pagination, and polling, resolved by the host. */
  sidebarConfig?: Partial<SidebarConfig>;
  /**
   * Router basename, e.g. `/ml/omnigent-embed`. web's routes + navigation
   * use absolute paths (`/`, `/c/:conversationId`), so the app must be nested
   * under the host mount path.
   *
   * No nested `<Router>` is rendered; route matching is relative (descendant
   * routes), and `navigate()`/`<Link to>` are rebased under `basename` via
   * `basenamedRouting`.
   */
  basename?: string;
  /**
   * Optional routing inversion-of-control override. Merged over the default
   * react-router-dom implementation. In the same-root path react-router-dom is
   * already the host's instance (externalized), so this is rarely needed.
   */
  routing?: Partial<RoutingApi>;
  /**
   * Host color scheme used by automatic mode in a browser. Explicit light/dark
   * overrides it; Electron automatic mode follows the OS. Defaults to light.
   */
  isDarkMode?: boolean;
}

/**
 * Shared provider stack + `<App/>` route table. Expects a router context to
 * already be present — the host (universe) supplies it; the embed renders in
 * the host's same React tree (shared react-router). The embed brings its OWN
 * `<QueryClientProvider>` (react-query is bundled, not shared). Self-contained
 * for styling: renders its own `.omnigent-app` scope wrapper and registers it
 * as the Radix portal root, so the host only renders this — no class/portal
 * wiring needed.
 */
/**
 * Runs `main.tsx`'s boot-time `/v1/info` probe inside the embed tree.
 *
 * Standalone resolves the probe BEFORE its first render and renders the whole
 * app under `<CapabilitiesProvider>`. The embed is rendered synchronously by
 * the host, so there's no "await then render" seam — instead we hold the
 * context at the default `"loading"` and flip it once the probe resolves.
 *
 * WITHOUT this provider, `useServerInfo()` returns the context default
 * (`"loading"`) forever, so `App` hits its `if (info === "loading") return
 * null` guard and the embed renders a permanently blank `.omnigent-app` div.
 */
function EmbedCapabilitiesProvider({ children }: { children: ReactNode }) {
  const [info, setInfo] = useState<ServerInfo | "loading">("loading");
  useEffect(() => {
    let alive = true;
    const boot = createBootServerInfo(resolveServerInfo());
    function applyCapabilities(resolved: ServerInfo): void {
      const webfontsEnabled = isFeatureEnabled(resolved, "webfonts");
      setWebFontsEnabled(webfontsEnabled);
      if (webfontsEnabled) restoreFontPreferences();
      setInfo(resolved);
    }
    void boot.initial.then((resolved) => {
      if (alive) applyCapabilities(resolved);
    });
    // A throttled boot read renders on the fallback until a retry answers.
    const stopFollowing = followServerInfo(boot.settled, applyCapabilities);
    return () => {
      alive = false;
      stopFollowing();
    };
  }, []);
  return <CapabilitiesContext.Provider value={info}>{children}</CapabilitiesContext.Provider>;
}

function OmnigentProviders({
  sidebarConfig: sidebarOverrides,
  routing,
  basename,
}: {
  sidebarConfig?: Partial<SidebarConfig>;
  routing: RoutingApi;
  basename?: string;
}) {
  const isDarkMode = useResolvedThemeMode() === "dark";
  // Reuse the host's QueryClient (read from the ambient provider) and run the
  // one-time side effects (wire the chat store to that client + resolve
  // identity). `initChatStore` only stashes the client for later cache
  // invalidation, so doing this in a mount-once initializer is fine.
  const hostQueryClient = useQueryClient();
  useState(() => {
    initChatStore(hostQueryClient);
    // Resolve a session's routing host on demand (a hostless sub-agent child
    // walks up to its host-bound ancestor) before host-scoped requests key.
    setSessionHostResolver((sessionId, options) =>
      prefetchSessionHostChain(hostQueryClient, sessionId, options),
    );
    void resolveIdentity();
    return null;
  });

  // Register the theme wrapper as the Radix portal container so overlays land
  // inside the themed subtree (and clear it on unmount). It's the inner div —
  // not the `.omnigent-app` scope root — so portaled overlays inherit the
  // `.dark` token overrides too.
  const scopeRef = useCallback((el: HTMLDivElement | null) => {
    setEmbedRoot(el);
  }, []);

  // The outer `.omnigent-app` scope root is where the scoped `:root` tokens
  // live, so per-device preferences (UI font, color palette, custom theme) must
  // be applied here — standalone main.tsx applies them to <html> at boot; the
  // embed applies them once the scope root mounts. The inner `scopeRef` runs
  // first (child refs fire before parent refs), so `getEmbedRoot()` is already
  // set for the palette's dark-mode attribute stamping.
  const scopeRootRef = useCallback((el: HTMLDivElement | null) => {
    setEmbedScopeRoot(el);
    if (el) {
      applyMobileAppTargetAttribute();
      markMissingHighlightInheritance(el);
      applyStoredUiFontSize();
      applyUiFontFamily(readUiFontFamily());
      applyThemePalette(readThemePalette());
      applyCustomTheme(readCustomTheme());
    }
  }, []);

  return (
    // Two nested wrappers on purpose:
    //   - `.omnigent-app` (outer) is the scope anchor. The scoped stylesheet
    //     rewrites `:root` → `.omnigent-app` (light tokens) and `.dark` →
    //     `.omnigent-app .dark`, so the dark class must be a DESCENDANT of the
    //     scope root, not the root itself.
    //   - the inner div carries the selected `dark` class (when dark) and is
    //     the Radix portal root, so both the app and its overlays read the dark
    //     token overrides. Light mode = no `dark` class → inherits the scope
    //     root's light tokens. It re-applies `text-foreground` because the scope
    //     root resolves `color` from the light tokens, and overlays without
    //     their own text color would inherit that value.
    <div
      ref={scopeRootRef}
      className="omnigent-app"
      data-electron-mac={isMacElectronShell() ? "true" : undefined}
      data-desktop-app={keepsDesktopLayout() ? "true" : undefined}
      style={{ height: "100%", width: "100%" }}
    >
      <div
        ref={scopeRef}
        tabIndex={isNativeShell() ? undefined : -1}
        className={cn(isDarkMode && "dark", "text-foreground")}
        style={{ height: "100%", width: "100%", colorScheme: isDarkMode ? "dark" : "light" }}
      >
        <ServerRestartBanner />
        <RateLimitBanner />
        <TooltipProvider>
          <ImageLightboxProvider>
            <RoutingProvider value={routing}>
              <EmbedCapabilitiesProvider>
                <IdentityAwareSidebarDataProvider
                  config={{ ...appConfig.sidebar, ...sidebarOverrides }}
                >
                  <SessionUpdatesProvider>
                    <RunnerHealthProvider>
                      <QueueFlushProvider>
                        <App basename={basename} />
                      </QueueFlushProvider>
                    </RunnerHealthProvider>
                  </SessionUpdatesProvider>
                </IdentityAwareSidebarDataProvider>
              </EmbedCapabilitiesProvider>
            </RoutingProvider>
          </ImageLightboxProvider>
        </TooltipProvider>
      </div>
    </div>
  );
}

/**
 * The Omnigent app for the SAME-ROOT path: a plain component the host renders
 * directly inside its OWN React tree + router. Renders NO `<Router>` (that
 * would throw "Router inside a Router").
 *
 * Routing under `basename` is handled on BOTH sides:
 *   - route MATCHING: `App` declares absolute paths (`${basename}/c/:id`) so it
 *     matches the full host pathname directly — no reliance on the host's
 *     route-match context (whose react-router instance may differ from ours).
 *   - NAVIGATION/links: `navigate()`/`<Link to>` absolute targets are rebased
 *     under `basename` via `basenamedRouting` (the routing IoC).
 */
export function OmnigentApp({
  sidebarConfig,
  basename,
  routing,
  isDarkMode,
  ...hostConfig
}: OmnigentAppProps = {}) {
  // Install transport config ONCE per mount (not on every render). Setting it in
  // the render body re-ran on every (re)render, and concurrent/Suspense renders
  // could re-invoke with empty props — clobbering the good config with `{}`.
  // The host also sets this eagerly at load (see `loadOmnigentApp`); this is a
  // belt-and-suspenders that captures the first non-empty props.
  useState(() => {
    setOmnigentHostConfig(hostConfig);
    return null;
  });

  const routingApi = useMemo<RoutingApi>(() => {
    // Host overrides compose UNDER the basename wrapper: merge the host's
    // primitives over the react-router defaults FIRST, then wrap the result in
    // `basenamedRouting` so navigate()/<Link> rebasing still applies to the
    // host's implementations. (Merging AFTER `basenamedRouting` — `{ ...base,
    // ...routing }` — would clobber its rebased navigate/Link with the host's
    // un-rebased ones, so absolute targets would land at the host root instead
    // of under the mount path.)
    const merged: RoutingApi = { ...reactRouterRouting, ...routing };
    return basename ? basenamedRouting(basename, merged) : merged;
  }, [basename, routing]);

  // The embed owns its QueryClient (bundled react-query); `OmnigentProviders`
  // reads it back via `useQueryClient()` under this provider.
  return (
    <QueryClientProvider client={queryClient}>
      <ExtensionProvider>
        <EmbeddedProvider isDarkMode={isDarkMode}>
          <ThemeProvider embedded>
            <OmnigentProviders
              routing={routingApi}
              basename={basename}
              sidebarConfig={sidebarConfig}
            />
          </ThemeProvider>
        </EmbeddedProvider>
      </ExtensionProvider>
    </QueryClientProvider>
  );
}
