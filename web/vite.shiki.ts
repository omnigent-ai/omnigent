// Keep Shiki core and engines together while preserving lazy language and theme chunks.
// Splitting the core exposes an initialization cycle in pnpm-linked builds.
// Only installed packages match: an app module named after Shiki would otherwise load
// with Shiki instead of with the code that uses it.
export function shikiManualChunk(id: string): string | undefined {
  const normalized = id.replaceAll("\\", "/");
  if (!normalized.includes("/node_modules/")) return undefined;
  if (normalized.includes("/@shikijs/langs/") || normalized.includes("/@shikijs/themes/"))
    return undefined;
  if (normalized.includes("/shiki") || normalized.includes("/@shikijs/")) return "shiki";
  return undefined;
}
