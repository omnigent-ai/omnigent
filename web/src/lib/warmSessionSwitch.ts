import { logBrowserView, traceBrowserView } from "@/lib/browserViewDebug";
import { matchPath } from "react-router-dom";
import { withBasePath } from "@/lib/basePath";
import { useRebasePath, type RoutingApi } from "@/lib/routing";
import { isTempConvId } from "@/lib/tempConversationId";
import { isConversationStreamCurrent, useChatStore } from "@/store/chatStore";

export function conversationIdFromPath(
  pathname: string,
  rebasePath: RoutingApi["rebasePath"],
): string | undefined {
  // Routing owns embed mounts; the server base path covers standalone proxies.
  return matchPath(withBasePath(rebasePath("/c/:conversationId")), pathname)?.params.conversationId;
}

export function isWarmSwitchPending(
  activeConversationId: string | null,
  urlConvId: string | null | undefined,
  rebasePath: RoutingApi["rebasePath"],
): boolean {
  // Read the browser path during render: history moves before React commits the route.
  return (
    activeConversationId !== null &&
    activeConversationId !== urlConvId &&
    conversationIdFromPath(window.location.pathname, rebasePath) === activeConversationId
  );
}

export function useWarmSwitchConversationId(urlConvId: string | undefined): string | undefined {
  const activeConversationId = useChatStore((state) => state.conversationId);
  const rebasePath = useRebasePath();
  return isWarmSwitchPending(activeConversationId, urlConvId, rebasePath)
    ? (activeConversationId ?? undefined)
    : urlConvId;
}

export function switchSessionBeforeNavigate(
  conversationId: string,
  rebasePath: RoutingApi["rebasePath"],
): void {
  const fromConversationId = useChatStore.getState().conversationId;
  if (
    fromConversationId === null ||
    fromConversationId === conversationId ||
    isTempConvId(fromConversationId) ||
    isTempConvId(conversationId) ||
    !isConversationStreamCurrent(conversationId)
  )
    return;
  const fromPathname = window.location.pathname;
  const sourceConversationId =
    conversationIdFromPath(fromPathname, rebasePath) ?? fromConversationId;
  if (isTempConvId(sourceConversationId)) return;
  window.setTimeout(() => {
    if (
      window.location.pathname === fromPathname &&
      useChatStore.getState().conversationId === conversationId
    ) {
      void useChatStore.getState().switchTo(sourceConversationId);
    }
  }, 0);
  void useChatStore.getState().switchTo(conversationId);
}

// Waiting for a stalled desktop process beats a native view floating over the next screen;
// the cap only guards shells that never reply.
export const BROWSER_DETACH_WAIT_MS = 2000;

export function detachBrowserViewBeforeNavigate():
  { ready: Promise<void>; restore: () => void } | undefined {
  const bridge = (
    window as unknown as {
      omnigentDesktop?: { browserSetActive?: (id: string | null) => Promise<unknown> };
    }
  ).omnigentDesktop;
  const viewId = document
    .querySelector("[data-native-browser-view]")
    ?.getAttribute("data-native-browser-view");
  const setActive = bridge?.browserSetActive;
  if (!setActive || !viewId) return;
  // Native views paint above the DOM; keep the outgoing layout until detachment is acknowledged.
  const ready = new Promise<void>((resolve) => {
    const finish = () => {
      window.clearTimeout(timeout);
      resolve();
    };
    const timeout = window.setTimeout(() => {
      logBrowserView("click-defer", "cap", { waitMs: BROWSER_DETACH_WAIT_MS });
      finish();
    }, BROWSER_DETACH_WAIT_MS);
    try {
      void traceBrowserView("click-defer", "browserSetActive", [null], () => setActive(null))!.then(
        finish,
        finish,
      );
    } catch {
      finish();
    }
  });
  return {
    ready,
    restore: () => {
      try {
        void traceBrowserView("click-restore", "browserSetActive", [viewId], () =>
          setActive(viewId),
        )!.catch(() => {});
      } catch {
        /* shell may be tearing down */
      }
    },
  };
}
