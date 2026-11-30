import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useState,
  type ReactNode,
} from "react";
import { useInertRef } from "@/hooks/useInertRef";

type RenderEditor = (onDirtyChange: (dirty: boolean) => void, visible: boolean) => ReactNode;
interface Entry {
  owner: string;
  render: RenderEditor;
  dirty: boolean;
}

const VisibleEditorContext = createContext(true);
export const useFileEditorVisible = () => useContext(VisibleEditorContext);

/** Keep unsaved editors bound to their mounted owner until their normal save path finishes. */
export function RetainedFileEditors({
  owner,
  children,
  onDirtyChange,
}: {
  owner: string;
  children: RenderEditor;
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const parentVisible = useContext(VisibleEditorContext);
  const [state, setState] = useState(() => ({
    owner,
    render: children,
    entries: [{ owner, render: children, dirty: false }] as Entry[],
  }));
  if (state.owner !== owner || state.render !== children) {
    const entries = state.entries.filter((entry) => entry.owner === owner || entry.dirty);
    const current = entries.find((entry) => entry.owner === owner);
    setState({
      owner,
      render: children,
      entries: current
        ? entries.map((entry) => (entry === current ? { ...entry, render: children } : entry))
        : [...entries, { owner, render: children, dirty: false }],
    });
  }
  const reportDirty = useCallback((editorOwner: string, dirty: boolean) => {
    setState((current) => {
      const editor = current.entries.find((entry) => entry.owner === editorOwner);
      if (!editor || editor.dirty === dirty) return current;
      return {
        ...current,
        entries: current.entries
          .map((entry) => (entry === editor ? { ...entry, dirty } : entry))
          .filter((entry) => entry.owner === current.owner || entry.dirty),
      };
    });
  }, []);
  const dirty = state.entries.find((entry) => entry.owner === owner)?.dirty ?? false;
  useLayoutEffect(() => onDirtyChange?.(dirty), [dirty, onDirtyChange]);
  const anyDirty = state.entries.some((entry) => entry.dirty);
  useEffect(() => {
    if (!anyDirty) return;
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [anyDirty]);
  return state.entries.map((entry) => (
    <RetainedEditor
      key={entry.owner}
      entry={entry}
      visible={parentVisible && entry.owner === owner}
      onDirtyChange={reportDirty}
    />
  ));
}

function RetainedEditor({
  entry,
  visible,
  onDirtyChange,
}: {
  entry: Entry;
  visible: boolean;
  onDirtyChange: (owner: string, dirty: boolean) => void;
}) {
  const ref = useInertRef<HTMLDivElement>(!visible);
  const reportDirty = useCallback(
    (dirty: boolean) => onDirtyChange(entry.owner, dirty),
    [entry.owner, onDirtyChange],
  );
  return (
    <div
      ref={ref}
      hidden={!visible}
      aria-hidden={!visible}
      className={visible ? "contents" : "hidden"}
    >
      <VisibleEditorContext.Provider value={visible}>
        {entry.render(reportDirty, visible)}
      </VisibleEditorContext.Provider>
    </div>
  );
}
