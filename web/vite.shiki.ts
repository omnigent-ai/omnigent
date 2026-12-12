// Keep Shiki core and engines together, since splitting them exposes an initialization cycle in
// pnpm-linked builds; languages and themes stay lazy. Only installed packages match, so an app
// module named after Shiki stays with the code that uses it.
export function shikiManualChunk(id: string): string | undefined {
  const normalized = id.replaceAll("\\", "/");
  if (!normalized.includes("/node_modules/")) return undefined;
  if (normalized.includes("/@shikijs/langs/") || normalized.includes("/@shikijs/themes/"))
    return undefined;
  if (normalized.includes("/shiki") || normalized.includes("/@shikijs/")) return "shiki";
  return undefined;
}
