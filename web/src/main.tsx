import { RateLimitBanner } from "@/components/RateLimitBanner";
import { ServerRestartBanner } from "@/components/ServerRestartBanner";
import { appConfig } from "./appConfig";
import { IdentityAwareSidebarDataProvider } from "./hooks/useSidebarData";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { APP_QUERY_DEFAULTS } from "./lib/queryRetry";
import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import App from "./App.tsx";
import { PageLoading } from "./components/PageLoading";
import { ThemeProvider } from "./components/theme/ThemeProvider";
import { TooltipProvider } from "./components/ui/tooltip";
import { ImageLightboxProvider } from "./components/ImageLightbox";
import { RunnerHealthProvider } from "./hooks/RunnerHealthProvider";
import { QueueFlushProvider } from "./hooks/QueueFlushProvider";
import { prefetchSessionHostChain } from "./hooks/useSession";
import { SessionUpdatesProvider } from "./hooks/SessionUpdatesProvider";
import { getBasePath, withBasePath } from "./lib/basePath";
import { resolveServerInfo, type ServerInfo } from "./lib/capabilities";
import { CapabilitiesProvider } from "./lib/CapabilitiesContext";
import { followPullRequestMetadataGate } from "./lib/pullRequestMetadata/lifecycle";
import { ExtensionProvider } from "./extensions/ExtensionProvider";
import { createBootServerInfo, followServerInfo, withBootTimeout } from "./lib/bootCapabilities";
import { isLoginRedirectPending, resolveIdentity, setSessionHostResolver } from "./lib/identity";
import { hideNativeChatTerminalBar } from "./lib/nativeChatTerminalBar";
import { applyDesktopAppAttribute } from "./lib/desktopAppLayout";
import { markMissingHighlightInheritance } from "./lib/highlightInheritance";
import { applyMacElectronShellAttribute } from "./lib/nativeBridge";
import { applyMobileAppTargetAttribute } from "./lib/mobileAppTargets";
import { initNativeInsets } from "./lib/nativeInsets";
import {
  applyStoredUiFontSize,
  applyUiFontFamily,
  readUiFontFamily,
} from "./lib/uiFontPreferences";
import { migrateLegacyProjectFolderPagination } from "./lib/projectFolderPaginationPreferences";
import { applyThemePalette, readThemePalette } from "./lib/themePalette";
import { applyCustomTheme, readCustomTheme } from "./lib/customTheme";
import { applyFullWidthChat, readFullWidthChat } from "./lib/fullWidthChatPreferences";
import { isTempConvId } from "./lib/tempConversationId";
import { conversationIdFromPath } from "./lib/warmSessionSwitch";
import { initChatStore, switchToBeforeRender } from "./store/chatStore";
import { followThemePaletteChanges } from "./store/themePalette";
import "katex/dist/katex.min.css";
import "streamdown/styles.css";
import "./index.css";

// Start tracing only when a collector endpoint is configured
// (VITE_OTEL_EXPORTER_OTLP_ENDPOINT). Startup does not wait for the tracing
// code, so requests sent before it loads are not traced from the browser.
if (import.meta.env.VITE_OTEL_EXPORTER_OTLP_ENDPOINT?.trim()) {
  void import("./lib/telemetry")
    .then(({ initBrowserTelemetry }) => initBrowserTelemetry())
    .catch((error: unknown) => console.warn("Browser telemetry failed to start", error));
}

// Single client at module scope — shared across the whole app.
//
// `refetchOnWindowFocus: false` is intentional: window-focus auto-refetch
// is great for SaaS dashboards but noisy for chat. We can re-enable
// per-query later (e.g. the agents list, when we add it) by passing
// `refetchOnWindowFocus: true` on that specific `useQuery`.
const queryClient = new QueryClient({
  defaultOptions: {
    queries: APP_QUERY_DEFAULTS,
  },
});

// Hand the QueryClient to the chat store so its actions can
// invalidate cached queries (e.g. the conversations list when a new
// conversation is created server-side).
initChatStore(queryClient);

// Let a host-scoped request resolve its session's routing host on demand,
// walking a hostless sub-agent child up to its host-bound ancestor (a cold
// /c/<child> open) before the request is keyed.
setSessionHostResolver((sessionId, options) =>
  prefetchSessionHostChain(queryClient, sessionId, options),
);

// Discover the current user identity from the server. Once resolved,
// all subsequent fetch calls include X-Forwarded-Email so session
// routes know who's making the request.
//
// Started here but AWAITED at the render gate below, alongside the
// /v1/info probe. The app's shell mounts ~8 queries (hosts, agents,
// conversations, projects, harnesses) with no auth gating of their own,
// so rendering before this settles fans them all out at once — logged
// out, every one 401s in parallel and the login redirect races the
// burst. Kicked off at module scope so it runs CONCURRENTLY with
// `resolveServerInfo()`; the gate waits on the slower of the two rather
// than chaining a second round-trip onto first paint.
const bootIdentity = resolveIdentity();

// Mirror the iOS shell's native bar footprints into the inset CSS variables.
// No-op off the iOS shell (the inset vars stay at their env()-only defaults).
initNativeInsets();

// Scope the macOS frameless-window CSS from <html> before first paint.
applyMacElectronShellAttribute();
// Keep the desktop layout in the desktop app, whatever its window width.
applyDesktopAppAttribute();
applyMobileAppTargetAttribute();
// Engines without highlight inheritance get the per-element ::selection/::highlight() rules.
markMissingHighlightInheritance(document.documentElement);

// The Chat/Terminal switcher lives in the header (ViewModeToggle) on every
// shell; assert the iOS shell's legacy bottom pill hidden before the router
// mounts, so stale shell state (a page served before the pill's retirement)
// can never float it — on any route, chat or auth. No-op off the iOS shell.
hideNativeChatTerminalBar();

// Apply saved font preferences before first paint. Without a saved size, CSS
// keeps its viewport-specific default.
applyStoredUiFontSize();
applyUiFontFamily(readUiFontFamily());

// The standalone sidebar font size control was removed. Clear its legacy value
// so sidebar items follow the shared desktop interface size.
if (typeof window !== "undefined") {
  try {
    localStorage.removeItem("omnigent:sidebar-font-size");
  } catch {
    // localStorage access errors are non-fatal.
  }
}
migrateLegacyProjectFolderPagination();

// Apply the saved color palette (data-theme on <html>) before first paint too,
// so the app renders in the chosen theme rather than flashing the brand default.
applyCustomTheme(readCustomTheme());
applyThemePalette(readThemePalette());
applyFullWidthChat(readFullWidthChat());
// The floating panel is a second window on this origin; it follows a palette changed in another.
followThemePaletteChanges();

// Probe /v1/info BEFORE the first render so the route table knows
// whether to mount accounts routes. The probe is unauthed and the
// failure path resolves to "accounts off" — so even a stalled or
// missing server doesn't deadlock first paint. We add a small
// safety timeout (1.5s) so users on a flaky network still get
// something on screen.
const bootServerInfo = createBootServerInfo(resolveServerInfo());

// Same 1.5s safety net for the identity probe: a hung /v1/me must not
// deadlock first paint. On timeout we render anyway and the app degrades
// exactly as it did before this gate existed.
const bootIdentityGate = withBootTimeout<string | null>(bootIdentity, null);

function RootApp({ initialInfo }: { initialInfo: ServerInfo | "loading" }) {
  const [info, setInfo] = useState<ServerInfo | "loading">(initialInfo);
  // A throttled boot read renders on the fallback until a retry answers.
  useEffect(() => followServerInfo(bootServerInfo.settled, setInfo), []);
  // While the pull request metadata catalog is off, its database is deleted.
  useEffect(() => followPullRequestMetadataGate(info), [info]);
  useEffect(() => {
    if (info === "loading") return;
    const faviconUrl = info.branding?.logos.favicon;
    if (!faviconUrl) return;
    let link = document.querySelector<HTMLLinkElement>('link[rel="icon"]');
    if (!link) {
      link = document.createElement("link");
      link.rel = "icon";
      document.head.appendChild(link);
    }
    link.removeAttribute("type");
    link.href = withBasePath(faviconUrl);
  }, [info]);
  return (
    <CapabilitiesProvider info={info}>
      <QueryClientProvider client={queryClient}>
        <ExtensionProvider>
          <ThemeProvider>
            <ServerRestartBanner />
            <RateLimitBanner />
            <TooltipProvider>
              <ImageLightboxProvider>
                <BrowserRouter basename={getBasePath() || undefined}>
                  <IdentityAwareSidebarDataProvider config={appConfig.sidebar}>
                    <SessionUpdatesProvider>
                      <RunnerHealthProvider>
                        <QueueFlushProvider>
                          <App />
                        </QueueFlushProvider>
                      </RunnerHealthProvider>
                    </SessionUpdatesProvider>
                  </IdentityAwareSidebarDataProvider>
                </BrowserRouter>
              </ImageLightboxProvider>
            </TooltipProvider>
          </ThemeProvider>
        </ExtensionProvider>
      </QueryClientProvider>
    </CapabilitiesProvider>
  );
}

function decodedBootConversationId(): string | undefined {
  const pathId = conversationIdFromPath(window.location.pathname, (path) => path);
  try {
    return pathId === undefined ? undefined : decodeURIComponent(pathId);
  } catch {
    return undefined;
  }
}

const bootConversationId = decodedBootConversationId();
const beforeFirstRender =
  bootConversationId === undefined || isTempConvId(bootConversationId)
    ? Promise.resolve()
    : switchToBeforeRender(bootConversationId, 100);

// Mount immediately so the shell renders before the server probes settle.
// The CapabilitiesProvider starts with "loading"; bootServerInfo.settled
// updates it once /v1/info returns (see RootApp's useEffect above).
const root = createRoot(document.getElementById("root")!);
const firstRender = beforeFirstRender.then(() =>
  root.render(
    <StrictMode>
      <RootApp initialInfo="loading" />
    </StrictMode>,
  ),
);

// `/v1/me` came back 401 with a login page and we're already on our way
// there. Replace the shell to stop its queries firing against an invalid
// session mid-redirect. Header mode never lands here (no login page), so
// a proxy-less deploy is unaffected.
void Promise.all([bootIdentityGate, firstRender]).then(() => {
  if (isLoginRedirectPending()) root.render(<PageLoading label="Opening sign-in…" />);
});
