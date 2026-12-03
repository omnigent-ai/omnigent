/**
 * Whether this build includes A2UI (`VITE_OMNIGENT_A2UI=true`). A static constant,
 * so Rollup drops every guarded entry into the renderer when it is false. The one
 * module outside `web/src/a2ui/` may import statically; it has no dependencies.
 */
export const A2UI_BUILT = import.meta.env.VITE_OMNIGENT_A2UI === "true";
