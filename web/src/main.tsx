import { appConfig } from "./appConfig";
import { IdentityAwareSidebarDataProvider } from "./hooks/useSidebarData";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { APP_QUERY_DEFAULTS } from "./lib/queryRetry";
import { StrictMode, useEffect, useLayoutEffect, useState } from "react";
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
import { ExtensionProvider } from "./extensions/ExtensionProvider";
import { createBootServerInfo, withBootTimeout } from "./lib/bootCapabilities";
import { isLoginRedirectPending, resolveIdentity, setSessionHostResolver } from "./lib/identity";
import { hideNativeChatTerminalBar } from "./lib/nativeChatTerminalBar";
import { applyDesktopAppAttribute } from "./lib/desktopAppLayout";
import { applyMacElectronShellAttribute } from "./lib/nativeBridge";
import { applyMobileAppTargetAttribute } from "./lib/mobileAppTargets";
import { initNativeInsets } from "./lib/nativeInsets";
import {
  initBrowserTelemetry,
  startBrowserFirstCommit,
  startBrowserBootProbe,
} from "./lib/telemetry";
import {
  applyStoredUiFontSize,
  applyUiFontFamily,
  readUiFontFamily,
} from "./lib/uiFontPreferences";
import { migrateLegacyProjectFolderPagination } from "./lib/projectFolderPaginationPreferences";
import { applyThemePalette, readThemePalette } from "./lib/themePalette";
import { applyCustomTheme, readCustomTheme } from "./lib/customTheme";
import { initChatStore } from "./store/chatStore";
import { followThemePaletteChanges } from "./store/themePalette";
import "katex/dist/katex.min.css";
import "streamdown/styles.css";
import "./index.css";

// Start tracing before any request fires so fetch/XHR are patched in time
// and a trace begins in the browser. No-op unless a collector endpoint is
// configured (VITE_OTEL_EXPORTER_OTLP_ENDPOINT).
initBrowserTelemetry();
const recordFirstCommit = startBrowserFirstCommit();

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
// Runs concurrently with /v1/info. The shell mounts immediately; the
// deadline below bounds how long we wait before checking for a login redirect.
const recordIdentityProbe = startBrowserBootProbe("identity");
const bootIdentity = resolveIdentity();

// Mirror the iOS shell's native bar footprints into the inset CSS variables.
// No-op off the iOS shell (the inset vars stay at their env()-only defaults).
initNativeInsets();

// Scope the macOS frameless-window CSS from <html> before first paint.
applyMacElectronShellAttribute();
// Keep the desktop layout in the desktop app, whatever its window width.
applyDesktopAppAttribute();
applyMobileAppTargetAttribute();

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
// The floating panel is a second window on this origin; it follows a palette changed in another.
followThemePaletteChanges();

// Resolve capabilities independently of the immediate shell render. Observe
// the probe's deadline separately from the eventual capabilities update.
const recordServerInfoProbe = startBrowserBootProbe("server_info");
const bootServerInfo = createBootServerInfo(resolveServerInfo(), undefined, recordServerInfoProbe);

// Keep the existing 1.5s deadline for the login-redirect check.
const bootIdentityGate = withBootTimeout<string | null>(
  bootIdentity,
  null,
  undefined,
  recordIdentityProbe,
);

function RootApp({ initialInfo }: { initialInfo: ServerInfo | "loading" }) {
  useLayoutEffect(recordFirstCommit, []);
  const [info, setInfo] = useState<ServerInfo | "loading">(initialInfo);
  useEffect(() => {
    let alive = true;
    void bootServerInfo.settled.then((resolved) => {
      if (alive) setInfo(resolved);
    });
    return () => {
      alive = false;
    };
  }, []);
  useEffect(() => {
    if (info === "loading") return;
    if (info.branding?.app_name) document.title = info.branding.app_name;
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

// Mount immediately so the shell renders before the server probes settle.
// The CapabilitiesProvider starts with "loading"; bootServerInfo.settled
// updates it once /v1/info returns (see RootApp's useEffect above).
const root = createRoot(document.getElementById("root")!);
root.render(
  <StrictMode>
    <RootApp initialInfo="loading" />
  </StrictMode>,
);

// `/v1/me` came back 401 with a login page and we're already on our way
// there. Replace the shell to stop its queries firing against an invalid
// session mid-redirect. Header mode never lands here (no login page), so
// a proxy-less deploy is unaffected.
void bootIdentityGate.then(() => {
  if (isLoginRedirectPending()) root.render(<PageLoading label="Opening sign-in…" />);
});
