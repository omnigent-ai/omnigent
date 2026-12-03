import { useId, useMemo, useState } from "react";

import {
  useScopedConversationId,
  useScopedConversationValue,
} from "@/components/chat/conversationScope";
import { outOfWindowOpenSurfaces, type OpenSurface } from "@/lib/a2uiSurfaces";
import { useChatStore } from "@/store/chatStore";

import { A2uiSurfaceAnchor, a2uiSurfaceTitle, useA2uiEnabled } from "./A2uiSurfaceSlot";

const ROW_CLASS =
  "mobile-touch-target cursor-pointer self-start rounded-md px-2 py-1 text-sm text-muted-foreground hover:bg-accent hover:text-foreground";

/**
 * Pins each open form whose anchor is outside the loaded transcript window, so it stays
 * reachable: one form as its own row, several under one "N open forms" disclosure.
 * Opening a form fetches its mutations; clicking its row again collapses it. Reads the
 * conversation it's mounted in, such as a side chat's.
 */
export function A2uiOpenSurfacesBar() {
  const enabled = useA2uiEnabled();
  // A primitive key keeps streaming frames from re-rendering the bar. (useShallow
  // here would pull zustand/react/shallow into the entry chunk for every build.)
  const sessionId = useScopedConversationId();
  const openSurfaces = useScopedConversationValue((state) => state.a2uiOpenSurfaces);
  const outOfWindowKey = useScopedConversationValue((state) =>
    outOfWindowOpenSurfaces(state.a2uiOpenSurfaces, state.blocks)
      .map((surface) => surface.instanceId)
      .join(" "),
  );
  // Display-only surfaces, such as MCP results, have nothing to submit, so aren't pinned.
  const surfaces = useMemo(() => {
    const ids = new Set(outOfWindowKey.split(" "));
    return openSurfaces.filter((surface) => surface.interactive && ids.has(surface.instanceId));
  }, [openSurfaces, outOfWindowKey]);
  const loadMutations = useChatStore((state) => state.loadA2uiSurfaceMutations);
  const [openInstanceId, setOpenInstanceId] = useState<string | null>(null);
  const [listOpen, setListOpen] = useState(false);
  const regionId = useId();
  if (!enabled || surfaces.length === 0) return null;
  const opened = surfaces.find((surface) => surface.instanceId === openInstanceId);
  const single = surfaces.length === 1;
  const showList = !single && listOpen;

  const row = (surface: OpenSurface) => (
    <button
      key={surface.instanceId}
      type="button"
      className={ROW_CLASS}
      aria-expanded={surface === opened}
      aria-controls={surface === opened ? regionId : undefined}
      onClick={() => {
        if (surface === opened) {
          setOpenInstanceId(null);
          return;
        }
        setOpenInstanceId(surface.instanceId);
        void loadMutations(surface.instanceId, sessionId ?? undefined);
      }}
    >
      Open form:{" "}
      <span className="text-foreground">{a2uiSurfaceTitle(surface.title, surface.surfaceId)}</span>
    </button>
  );

  return (
    <div className="flex flex-col gap-1 px-2 pb-2" data-testid="a2ui-open-surfaces">
      {single ? (
        row(surfaces[0]!)
      ) : (
        <button
          type="button"
          className={ROW_CLASS}
          aria-expanded={listOpen}
          aria-controls={listOpen ? regionId : undefined}
          onClick={() => {
            // Collapsing the list closes its open form too, which no visible row could close.
            if (listOpen) setOpenInstanceId(null);
            setListOpen(!listOpen);
          }}
        >
          {surfaces.length} open forms
        </button>
      )}
      {showList || opened ? (
        // Rows and form together take at most half the space above an open keyboard.
        <div
          id={regionId}
          className="flex max-h-[min(36rem,calc(var(--omnigent-viewport-height,100dvh)*0.5))] flex-col gap-1 overflow-y-auto overscroll-contain"
        >
          {showList ? surfaces.map(row) : null}
          {opened ? (
            <div className="rounded-md border border-border p-2">
              <A2uiSurfaceAnchor
                instanceId={opened.instanceId}
                title={a2uiSurfaceTitle(opened.title, opened.surfaceId)}
              />
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
