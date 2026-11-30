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
import { FileViewerContext } from "./FileViewerContext";

type GuardLeave = (apply: () => void, cancel?: () => void) => void;
type RenderEditor = (
  onDirtyChange: (dirty: boolean) => void,
  visible: boolean,
  guardLeave: GuardLeave,
) => ReactNode;
interface Entry {
  slot: number;
  owner: string;
  label: string;
  render: RenderEditor;
  dirty: boolean;
}
interface PendingLeave {
  entries: Entry[];
  apply: () => void;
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
  const stateRef = useRef({ entries: [] as Entry[], current: null as Entry | null, nextSlot: 0 });
  const state = stateRef.current;
  if (state.current?.owner !== owner) {
    const retained = state.entries.find((entry) => entry.owner === owner);
    if (retained) {
      state.entries = state.entries.filter((entry) => entry === retained || entry.dirty);
      state.current = retained;
    } else if (state.current && !state.current.dirty) {
      state.current.owner = owner;
    } else {
      const entry = { slot: state.nextSlot++, owner, label, render: children, dirty: false };
      state.entries.push(entry);
      state.current = entry;
    }
  }
  state.current.render = children;
  state.current.label = label;
  const [, refresh] = useState(0);
  const reportDirty = useCallback((slot: number, dirty: boolean) => {
    const current = stateRef.current;
    const editor = current.entries.find((entry) => entry.slot === slot);
    if (!editor || editor.dirty === dirty) return;
    editor.dirty = dirty;
    current.entries = current.entries.filter((entry) => entry === current.current || entry.dirty);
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
      const current = stateRef.current;
      const entries = current.entries.filter((entry) => entry !== current.current && entry.dirty);
      if (entries.length === 0) {
        apply();
        return;
      }
      pendingRef.current?.cancel?.();
      showPending({ entries, apply, cancel });
    },
    [showPending],
  );
  const hasHiddenEdits = state.entries.some((entry) => entry !== state.current && entry.dirty);
  useLayoutEffect(() => {
    pendingRef.current?.cancel?.();
    showPending(null);
  }, [owner, hasHiddenEdits, showPending]);
  useEffect(() => () => pendingRef.current?.cancel?.(), []);
  const registerNavigationGuard = useContext(FileViewerContext)?.registerNavigationGuard;
  useLayoutEffect(() => {
    if (!hasHiddenEdits || !registerNavigationGuard) return;
    return registerNavigationGuard((destination, _options, navigate) => {
      if (destination === null) guardLeave(navigate);
      else navigate();
    });
  }, [hasHiddenEdits, registerNavigationGuard, guardLeave]);
  useEffect(() => {
    if (!hasHiddenEdits || !registerLeaveGuard) return;
    return registerLeaveGuard(
      () =>
        new Promise((resolve) => {
          guardLeave(
            () => resolve("leave"),
            () => resolve("cancel"),
          );
        }),
    );
  }, [hasHiddenEdits, registerLeaveGuard, guardLeave]);
  const anyDirty = state.entries.some((entry) => entry.dirty);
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
          visible={entry === state.current}
          onDirtyChange={reportDirty}
          guardLeave={guardLeave}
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
            {pending?.entries.map((entry) => (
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
                const current = stateRef.current;
                current.entries = current.entries.filter(
                  (entry) => entry === current.current || !leaving.entries.includes(entry),
                );
                showPending(null);
                leaving.apply();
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
}: {
  entry: Entry;
  visible: boolean;
  onDirtyChange: (slot: number, dirty: boolean) => void;
  guardLeave: GuardLeave;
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
        {entry.render(reportDirty, visible, guardLeave)}
      </VisibleEditorContext.Provider>
    </div>
  );
}
