import { useEffect, useState, type RefObject, type UIEvent } from "react";
import { decodeBase64 } from "./dataTable";
import { DataTableView } from "./DataTablePreview";
import { ParquetError, readParquet } from "./parquet";
import { PreviewTabs } from "./PreviewTabs";
import { readWorkbook, WorkbookError, type WorkbookSheet } from "./xlsx";

// ---------------------------------------------------------------------------
// SpreadsheetPreview — read-only table view of an Excel workbook (a tab per
// sheet) or a Parquet file, read in the browser from the bytes the viewer has.
// ---------------------------------------------------------------------------

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ready"; sheets: WorkbookSheet[] };

const isParquet = (path: string) => path.toLowerCase().endsWith(".parquet");

async function readSpreadsheet(
  content: string,
  encoding: "utf-8" | "base64",
  path: string,
): Promise<WorkbookSheet[]> {
  // A file whose bytes happen to be valid UTF-8 can arrive as text, not base64.
  const bytes = encoding === "base64" ? decodeBase64(content) : new TextEncoder().encode(content);
  if (isParquet(path)) return [{ name: "Parquet", table: await readParquet(bytes) }];
  return readWorkbook(bytes);
}

export function SpreadsheetPreview({
  content,
  encoding,
  path,
  truncated,
  rootRef,
  onScroll,
  onRowsChange,
  onScrollerChange,
}: {
  /** The file's bytes, base64-encoded as the server sends a binary file. */
  content: string;
  /** How the server sent *content*: base64, or UTF-8 text when the bytes allowed it. */
  encoding: "utf-8" | "base64";
  path: string;
  /** The server sent only the start of the file. */
  truncated: boolean;
  rootRef?: RefObject<HTMLDivElement | null>;
  onScroll?: (event: UIEvent<HTMLElement>) => void;
  onRowsChange?: () => void;
  /** Whether a table (the scroller *rootRef* points at) is showing, so a saved scroll can restore. */
  onScrollerChange?: (mounted: boolean) => void;
}) {
  const [state, setState] = useState<LoadState>({ status: "loading" });
  const [active, setActive] = useState(0);
  // Switching sheets, or the file loading, failing or emptying on a refresh,
  // changes what find searches.
  useEffect(() => onRowsChange?.(), [active, state, onRowsChange]);
  // Only a sheet with a table mounts the scroller; loading, errors and empty
  // sheets don't, so a saved scroll position waits for it.
  const hasScroller =
    state.status === "ready" &&
    state.sheets.length > 0 &&
    state.sheets[Math.min(active, state.sheets.length - 1)]?.table != null;
  useEffect(() => onScrollerChange?.(hasScroller), [hasScroller, onScrollerChange]);

  useEffect(() => {
    // Both formats keep their index at the end of the file, which a partial read lacks.
    if (truncated) {
      setState({
        status: "error",
        message:
          "This file is larger than the preview limit, so it can't be read here. Download it to open it.",
      });
      return;
    }
    let current = true;
    setState({ status: "loading" });
    readSpreadsheet(content, encoding, path).then(
      (sheets) => {
        if (!current) return;
        setActive(0);
        setState({ status: "ready", sheets });
      },
      (error: unknown) => {
        if (!current) return;
        const known = error instanceof WorkbookError || error instanceof ParquetError;
        setState({
          status: "error",
          message: known
            ? error.message
            : "This file couldn't be read. Download it to open it elsewhere.",
        });
      },
    );
    return () => {
      current = false;
    };
  }, [content, encoding, path, truncated]);

  if (state.status === "loading") {
    return <div className="p-8 text-ui text-muted-foreground">Reading the file…</div>;
  }
  if (state.status === "error") {
    return (
      <div role="alert" className="p-8 text-ui text-muted-foreground">
        {state.message}
      </div>
    );
  }
  const { sheets } = state;
  if (sheets.length === 0) {
    return <div className="p-8 text-ui text-muted-foreground">This workbook has no sheets.</div>;
  }
  const index = Math.min(active, sheets.length - 1);
  const sheet = sheets[index];

  return (
    <div className="flex h-full flex-col">
      {sheets.length > 1 && (
        <PreviewTabs
          label="Sheets"
          names={sheets.map((candidate) => candidate.name)}
          active={index}
          onChange={setActive}
        />
      )}
      <div role={sheets.length > 1 ? "tabpanel" : undefined} className="min-h-0 flex-1">
        {sheet.table ? (
          <DataTableView
            // A sheet keeps its own sort, filters and widths only while it is shown.
            key={index}
            table={sheet.table}
            path={sheets.length > 1 ? `${path}, sheet ${sheet.name}` : path}
            truncated={false}
            rootRef={rootRef}
            onScroll={onScroll}
            onRowsChange={onRowsChange}
          />
        ) : (
          <div
            role={sheet.message ? "alert" : undefined}
            className="p-8 text-ui text-muted-foreground"
          >
            {sheet.message ?? "This sheet is empty."}
          </div>
        )}
      </div>
    </div>
  );
}
