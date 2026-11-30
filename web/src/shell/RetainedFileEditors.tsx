import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useInertRef } from "@/hooks/useInertRef";

type GuardLeave = (apply: (discard: () => void) => void, cancel?: () => void) => void;
type RenderEditor = (
  onDirtyChange: (dirty: boolean) => void,
  visible: boolean,
  guardLeave: GuardLeave,
  registerLeaveGuard: (guard: () => Promise<"leave" | "cancel">) => () => void,
) => ReactNode;
interface Entry {
  slot: number;
  owner: string;
  label: string;
  render: RenderEditor;
  dirty: boolean;
}
interface PendingLeave {
  apply: (discard: () => void) => void;
  cancel?: () => void;
}

const VisibleEditorContext = createContext(true);
export const useFileEditorVisible = () => useContext(VisibleEditorContext);

/** Freeze dirty owners in their mounted slot; clean owners reuse the current viewer. */
export function RetainedFileEditors({
  owner,
  label = owner,
  children,
  registerLeaveGuard,
}: {
  owner: string;
  label?: string;
  children: RenderEditor;
  registerLeaveGuard?: (guard: () => Promise<"leave" | "cancel">) => () => void;
}) {
  const stateRef = useRef({ entries: [] as Entry[], currentSlot: -1, nextSlot: 0 });
  let state = stateRef.current;
  let current = state.entries.find((entry) => entry.slot === state.currentSlot);
  if (current?.owner !== owner) {
    const retained = state.entries.find((entry) => entry.owner === owner);
    if (retained) {
      state = {
        ...state,
        currentSlot: retained.slot,
        entries: state.entries.filter((entry) => entry.slot === retained.slot || entry.dirty),
      };
    } else if (current && !current.dirty) {
      state = {
        ...state,
        entries: state.entries.map((entry) =>
          entry.slot === current!.slot ? { ...entry, owner } : entry,
        ),
      };
    } else {
      state = {
        entries: [
          ...state.entries,
          { slot: state.nextSlot, owner, label, render: children, dirty: false },
        ],
        currentSlot: state.nextSlot,
        nextSlot: state.nextSlot + 1,
      };
    }
  }
  state = {
    ...state,
    entries: state.entries.map((entry) =>
      entry.slot === state.currentSlot ? { ...entry, label, render: children } : entry,
    ),
  };
  useLayoutEffect(() => {
    stateRef.current = state;
  });
  const [, refresh] = useState(0);
  const reportDirty = useCallback((slot: number, dirty: boolean) => {
    const previous = stateRef.current;
    const editor = previous.entries.find((entry) => entry.slot === slot);
    if (!editor || editor.dirty === dirty) return;
    stateRef.current = {
      ...previous,
      entries: previous.entries
        .map((entry) => (entry.slot === slot ? { ...entry, dirty } : entry))
        .filter((entry) => entry.slot === previous.currentSlot || entry.dirty),
    };
    refresh((version) => version + 1);
  }, []);
  const [pending, setPending] = useState<PendingLeave | null>(null);
  const pendingRef = useRef(pending);
  const showPending = useCallback((next: PendingLeave | null) => {
    pendingRef.current = next;
    setPending(next);
  }, []);
  const guardLeave = useCallback<GuardLeave>(
    (apply, cancel) => {
      const committed = stateRef.current;
      const hasHidden = committed.entries.some(
        (entry) => entry.slot !== committed.currentSlot && entry.dirty,
      );
      if (!hasHidden) {
        apply(() => {});
        return;
      }
      pendingRef.current?.cancel?.();
      showPending({ apply, cancel });
    },
    [showPending],
  );
  const hasHiddenEdits = state.entries.some(
    (entry) => entry.slot !== state.currentSlot && entry.dirty,
  );
  useLayoutEffect(() => {
    if (!pendingRef.current) return;
    pendingRef.current.cancel?.();
    showPending(null);
  }, [owner, hasHiddenEdits, showPending]);
  useEffect(() => () => pendingRef.current?.cancel?.(), []);
  const anyDirty = state.entries.some((entry) => entry.dirty);
  const visibleGuardRef = useRef<(() => Promise<"leave" | "cancel">) | null>(null);
  const registerVisibleGuard = useCallback((guard: () => Promise<"leave" | "cancel">) => {
    visibleGuardRef.current = guard;
    return () => {
      if (visibleGuardRef.current === guard) visibleGuardRef.current = null;
    };
  }, []);
  useEffect(() => {
    if (!anyDirty || !registerLeaveGuard) return;
    return registerLeaveGuard(
      () =>
        new Promise((resolve) => {
          guardLeave(
            (discard) => {
              const guard = visibleGuardRef.current;
              if (guard) {
                void guard().then((answer) => {
                  if (answer === "leave") discard();
                  resolve(answer);
                });
              } else {
                discard();
                resolve("leave");
              }
            },
            () => resolve("cancel"),
          );
        }),
    );
  }, [anyDirty, registerLeaveGuard, guardLeave]);
  useEffect(() => {
    if (!anyDirty) return;
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [anyDirty]);
  const cancelLeave = () => {
    pendingRef.current?.cancel?.();
    showPending(null);
  };
  return (
    <>
      {state.entries.map((entry) => (
        <RetainedEditor
          key={entry.slot}
          entry={entry}
          render={entry.render}
          visible={entry.slot === state.currentSlot}
          onDirtyChange={reportDirty}
          guardLeave={guardLeave}
          registerLeaveGuard={registerVisibleGuard}
        />
      ))}
      <Dialog open={pending !== null} onOpenChange={(open) => !open && cancelLeave()}>
        <DialogContent showCloseButton={false}>
          <DialogHeader>
            <DialogTitle>Unsaved changes</DialogTitle>
            <DialogDescription>
              Leaving this viewer will lose unsaved edits in these files:
            </DialogDescription>
          </DialogHeader>
          <ul className="list-inside list-disc text-sm">
            {state.entries
              .filter((entry) => entry.slot !== state.currentSlot && entry.dirty)
              .map((entry) => (
                <li key={entry.slot}>{entry.label}</li>
              ))}
          </ul>
          <DialogFooter>
            <Button variant="outline" onClick={cancelLeave}>
              Keep editing
            </Button>
            <Button
              variant="destructive"
              onClick={() => {
                const leaving = pendingRef.current;
                if (!leaving) return;
                const committed = stateRef.current;
                const slots = new Set(
                  committed.entries
                    .filter((entry) => entry.slot !== committed.currentSlot && entry.dirty)
                    .map((entry) => entry.slot),
                );
                showPending(null);
                leaving.apply(() => {
                  const latest = stateRef.current;
                  stateRef.current = {
                    ...latest,
                    entries: latest.entries.filter(
                      (entry) => entry.slot === latest.currentSlot || !slots.has(entry.slot),
                    ),
                  };
                  refresh((version) => version + 1);
                });
              }}
            >
              Discard changes
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

function RetainedEditor({
  entry,
  visible,
  onDirtyChange,
  guardLeave,
  registerLeaveGuard,
  render,
}: {
  entry: Entry;
  render: RenderEditor;
  visible: boolean;
  onDirtyChange: (slot: number, dirty: boolean) => void;
  guardLeave: GuardLeave;
  registerLeaveGuard: (guard: () => Promise<"leave" | "cancel">) => () => void;
}) {
  const ref = useInertRef<HTMLDivElement>(!visible);
  const reportDirty = useCallback(
    (dirty: boolean) => onDirtyChange(entry.slot, dirty),
    [entry.slot, onDirtyChange],
  );
  return (
    <div
      ref={ref}
      hidden={!visible}
      aria-hidden={!visible}
      className={visible ? "contents" : "hidden"}
    >
      <VisibleEditorContext.Provider value={visible}>
        {render(reportDirty, visible, guardLeave, registerLeaveGuard)}
      </VisibleEditorContext.Provider>
    </div>
  );
}
