// How the app build groups modules into chunks. Rolldown tries the groups in order, and a
// module goes to the first group that names it; the rest are split by which entries use them.
import { isReact19EntryModule } from "./vite.reactOverride";
import { shikiManualChunk } from "./vite.shiki";
import { streamdownManualChunk } from "./vite.streamdown";

// Vite's preload helper and oxc's transform helpers. The bundler serves them as virtual
// modules, whose ids start with a NUL character instead of a file path.
const VIRTUAL_MODULE_PREFIX = "\0";
const RUNTIME_HELPER = /^(?:vite\/preload-helper\.js$|@oxc-project\+runtime@[^/]+\/helpers\/)/;

const isRuntimeHelper = (id: string) =>
  id.startsWith(VIRTUAL_MODULE_PREFIX) &&
  RUNTIME_HELPER.test(id.slice(VIRTUAL_MODULE_PREFIX.length));

export const STARTUP_CHUNK = "app";

export const appChunkGroups = [
  // Code everywhere calls these, so they stay small and apart rather than joining a
  // feature's chunk, which every caller would then have to load.
  { name: (id: string) => (isRuntimeHelper(id) ? "runtime-helpers" : null) },
  { name: (id: string) => streamdownManualChunk(id) ?? null },
  // Everything the first screen imports statically, in one chunk instead of hundreds of
  // small shared ones. Ahead of Shiki, so a module both use loads with the app, not with Shiki.
  // The React 19 entry is an entry too, and its modules must not share a chunk with the app's.
  {
    name: STARTUP_CHUNK,
    tags: ["$initial" as const],
    test: (id: string) => !isReact19EntryModule(id),
  },
  { name: (id: string) => shikiManualChunk(id) ?? null },
];
