import loaders from "react-19-loader";
import { setupReactOverride } from "./setupReactOverride";

// Export the promise without top-level await so Rolldown keeps app chunking.
export default setupReactOverride(loaders);
