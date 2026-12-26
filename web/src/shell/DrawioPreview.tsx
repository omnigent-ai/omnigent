// A draw.io file drawn as a picture that pans and zooms, one page at a time.

import { useEffect, useState } from "react";
import { ZoomViewer } from "@/components/ImageLightbox";
import { renderDrawioPages, type DrawioPage } from "./drawioRender";
import { PreviewTabs } from "./PreviewTabs";

/**
 * The drawn pages of a draw.io file, with page tabs when there are several.
 * Fills its parent, which must have a height.
 *
 * :param content: The file's text.
 * :param path: The file's path, e.g. ``"docs/flow.drawio"``; names the picture and its download.
 */
export function DrawioPreview({ content, path }: { content: string; path: string }) {
  const [drawn, setDrawn] = useState<{ pages: DrawioPage[] } | { error: string } | null>(null);
  const [pageIndex, setPageIndex] = useState(0);
  useEffect(() => {
    // A refreshed file keeps its last drawing on screen until the new one is ready.
    let cancelled = false;
    renderDrawioPages(content).then(
      (pages) => {
        if (cancelled) return;
        setDrawn({ pages });
        // A save can drop pages; move to the last one rather than stay past the end.
        setPageIndex((index) => Math.min(index, pages.length - 1));
      },
      (error: unknown) => {
        if (!cancelled) setDrawn({ error: error instanceof Error ? error.message : String(error) });
      },
    );
    return () => {
      cancelled = true;
    };
  }, [content]);

  const pages = drawn && "pages" in drawn ? drawn.pages : null;
  const page = pages?.[pageIndex];
  // The drawing is shown as an image, never inlined: nothing in it can run or load.
  // The image remembers its page, so the picture and its name change together.
  const [image, setImage] = useState<{
    src: string;
    blob: Blob;
    pageIndex: number;
    pageName: string;
  } | null>(null);
  useEffect(() => {
    if (!page) {
      setImage(null);
      return;
    }
    const blob = new Blob([page.svg], { type: "image/svg+xml" });
    const src = URL.createObjectURL(blob);
    setImage({ src, blob, pageIndex, pageName: page.name });
    return () => URL.revokeObjectURL(src);
  }, [page, pageIndex]);

  if (!drawn) return <p className="p-8 text-muted-foreground text-ui">Drawing diagram…</p>;
  if (!pages || !page) {
    return (
      <p className="p-8 text-muted-foreground text-ui">
        This diagram can't be drawn{"error" in drawn ? `: ${drawn.error}` : "."} View its source
        instead.
      </p>
    );
  }
  const filename = path.split("/").pop() ?? path;
  const downloadName = filename.replace(/\.(drawio|dio)$/i, "");
  return (
    <div className="flex h-full flex-col" data-testid="drawio-preview">
      {pages.length > 1 && (
        <PreviewTabs
          label="Diagram pages"
          names={pages.map((each) => each.name)}
          active={pageIndex}
          onChange={setPageIndex}
        />
      )}
      <div role={pages.length > 1 ? "tabpanel" : undefined} className="relative m-3 min-h-0 flex-1">
        {image && (
          <ZoomViewer
            // Zoom and position last through a refresh of the same page, not a page switch.
            key={image.pageIndex}
            inline
            image={{
              src: image.src,
              alt: pages.length > 1 ? `${filename}: ${image.pageName}` : filename,
              downloadName: pages.length > 1 ? `${downloadName} ${image.pageName}` : downloadName,
              downloadBlob: image.blob,
            }}
          />
        )}
      </div>
    </div>
  );
}
