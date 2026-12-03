import {
  extractRefFields,
  MAX_DYNAMIC_CHILD_LIST_SIZE,
  V10_CHILD_REF_OPTIONS,
  type ComponentApi,
  type SurfaceModel,
} from "@a2ui/web_core";

/** The contract's cap on the component instances one surface renders. */
export const MAX_EXPANDED_COMPONENTS = 2000;

interface Instance {
  componentId: string;
  dataPath: string;
}

/** Resolves a template path against an instance's data path, as `DataContext.nested` does. */
function resolveDataPath(path: string, base: string): string {
  if (path.startsWith("/")) return path;
  const trimmed = base.length > 1 && base.endsWith("/") ? base.slice(0, -1) : base;
  if (path === "" || path === ".") return trimmed || "/";
  return `${trimmed === "/" ? "" : trimmed}/${path}`;
}

/**
 * Counts the component instances a surface renders, the way its node resolver
 * expands them: a template child once per item of its list in the current data
 * model, a shared child once per reference. Stops as soon as the count passes `limit`.
 */
export function expandedComponentCount(
  surface: SurfaceModel<ComponentApi>,
  limit: number = MAX_EXPANDED_COMPONENTS,
): number {
  const pending: Instance[] = [{ componentId: surface.rootId, dataPath: "/" }];
  let count = 0;
  const visitRef = (value: unknown, dataPath: string) => {
    if (typeof value === "string" && value) {
      pending.push({ componentId: value, dataPath });
    } else if (Array.isArray(value)) {
      for (const entry of value.slice(0, MAX_DYNAMIC_CHILD_LIST_SIZE)) visitRef(entry, dataPath);
    } else if (value !== null && typeof value === "object") {
      const { componentId, path } = value as { componentId?: unknown; path?: unknown };
      if (typeof componentId !== "string" || !componentId) return;
      if (typeof path !== "string") {
        pending.push({ componentId, dataPath });
        return;
      }
      const listPath = resolveDataPath(path, dataPath);
      const items: unknown = surface.dataModel.get(listPath);
      const length = Array.isArray(items) ? Math.min(items.length, MAX_DYNAMIC_CHILD_LIST_SIZE) : 0;
      for (let position = 0; position < length && pending.length <= limit; position++) {
        pending.push({ componentId, dataPath: resolveDataPath(String(position), listPath) });
      }
    }
  };
  while (pending.length > 0 && count <= limit) {
    const { componentId, dataPath } = pending.pop()!;
    const model = surface.componentsModel.get(componentId);
    const api = model && surface.defaultCatalog?.components.get(model.type);
    if (!model || !api) continue;
    count += 1;
    const properties = model.properties;
    for (const [key, ref] of extractRefFields(api.schema, V10_CHILD_REF_OPTIONS)) {
      const value = properties[key];
      if (ref.kind !== "nested" || !Array.isArray(value)) {
        visitRef(value, dataPath);
        continue;
      }
      for (const entry of value.slice(0, MAX_DYNAMIC_CHILD_LIST_SIZE)) {
        if (entry === null || typeof entry !== "object" || Array.isArray(entry)) {
          visitRef(entry, dataPath);
          continue;
        }
        for (const subKey of ref.keys)
          visitRef((entry as Record<string, unknown>)[subKey], dataPath);
      }
    }
  }
  return count;
}
