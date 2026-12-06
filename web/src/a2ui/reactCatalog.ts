import type { A2uiSurface, ReactCatalogComponent } from "@a2ui/react";
import {
  Catalog,
  type ComponentApi,
  type FunctionImplementation,
  type SurfaceModel,
} from "@a2ui/web_core";
import type { ComponentProps } from "react";

type ReactSurface = ComponentProps<typeof A2uiSurface>["surface"];

/**
 * Builds a v1.0 catalog from React implementations. `@a2ui/react` types its
 * schemas with the app's zod 4 (its zod peer resolves there) while
 * `@a2ui/web_core` uses zod 3; the runtime never touches zod in `@a2ui/react`.
 */
export function createReactCatalog(
  id: string,
  components: readonly ReactCatalogComponent[],
  functions: readonly FunctionImplementation[] = [],
): Catalog<ComponentApi> {
  return new Catalog(id, "1.0", components as unknown as readonly ComponentApi[], functions);
}

/** The same bridge for the surfaces such a catalog's processor creates. */
export function asReactSurface(surface: SurfaceModel<ComponentApi>): ReactSurface {
  return surface as unknown as ReactSurface;
}
