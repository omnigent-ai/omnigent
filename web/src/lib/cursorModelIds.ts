// Mirrors `_cursor_base_model_id` in omnigent/harnesses/cursor_native/main.py: the
// host lists Cursor models by base id, while a session keeps the variant it launched.
const CURSOR_VARIANT_SUFFIX = /(?:-(?:extra-high|thinking|xhigh|medium|high|low|none|max|fast))+$/;
const CURSOR_DOTTED_CLAUDE = /^claude-(\d+)\.(\d+)-([a-z][a-z0-9-]*)$/;

/**
 * The picker id the host's Cursor catalog lists for a model or variant id.
 *
 * @param modelId - A Cursor launch id, e.g. "gpt-5.3-codex-high-fast".
 * @returns The base picker id, e.g. "gpt-5.3-codex".
 */
export function cursorBaseModelId(modelId: string): string {
  const baseId = modelId.replace(CURSOR_VARIANT_SUFFIX, "");
  const dotted = CURSOR_DOTTED_CLAUDE.exec(baseId);
  return dotted ? `claude-${dotted[3]}-${dotted[1]}-${dotted[2]}` : baseId;
}
