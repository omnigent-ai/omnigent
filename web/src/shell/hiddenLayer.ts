// A mounted layer kept out of sight keeps its layout. Its children don't ease out: `transition-all`
// would carry their inherited visibility for 150ms, drawn and clickable over the shown one.

/** Classes that hide a mounted layer at once. */
export const HIDDEN_LAYER = "invisible [&_*]:transition-none";
