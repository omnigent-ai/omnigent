/** What the file viewer shows while a file, or the viewer's own code, is loading. */
export function CodeViewerLoading() {
  return (
    <div className="flex items-center justify-center p-8 text-muted-foreground text-ui">
      Loading…
    </div>
  );
}
