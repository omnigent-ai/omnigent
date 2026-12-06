import { createComponentImplementation } from "@a2ui/react";
import type { ResolvedChildRef } from "@a2ui/web_core";
import {
  cloneElement,
  createContext,
  Fragment,
  isValidElement,
  useContext,
  useMemo,
  type CSSProperties,
  type ReactNode,
} from "react";

type BuildChild = (id: string, basePath?: string) => ReactNode;
type ChildRef = string | ResolvedChildRef;

/** How a component's parent lays it out: on a line, with its cross-axis alignment, or as a block. */
export type ChildPlacement = { kind: "row"; align: string } | { kind: "block" };

const BLOCK: ChildPlacement = { kind: "block" };

const PlacementContext = createContext<ChildPlacement>(BLOCK);

export function useChildPlacement(): ChildPlacement {
  return useContext(PlacementContext);
}

/** The placement for the children of a line, such as a Row, with its cross-axis alignment. */
export function useLinePlacement(align: string): ChildPlacement {
  return useMemo(() => ({ kind: "row", align }), [align]);
}

function buildRef(buildChild: BuildChild, ref: ChildRef): ReactNode {
  return typeof ref === "string" ? buildChild(ref) : buildChild(ref.id, ref.basePath);
}

export function renderChild(buildChild: BuildChild, ref: ChildRef | undefined): ReactNode {
  if (ref === undefined) return null;
  return (
    <WeightedContext.Provider value={false}>
      <PlacementContext.Provider value={BLOCK}>
        {buildRef(buildChild, ref)}
      </PlacementContext.Provider>
    </WeightedContext.Provider>
  );
}

/** Whether the parent is a Row or Column, whose direct children may carry a `weight`. */
const WeightedContext = createContext(false);

export function renderChildren(
  buildChild: BuildChild,
  refs: readonly ChildRef[] | undefined,
  placement: ChildPlacement = BLOCK,
  weighted = false,
) {
  return (
    <WeightedContext.Provider value={weighted}>
      <PlacementContext.Provider value={placement}>
        {(refs ?? []).map((ref) => (
          <Fragment key={typeof ref === "string" ? ref : `${ref.id}:${ref.basePath}`}>
            {buildRef(buildChild, ref)}
          </Fragment>
        ))}
      </PlacementContext.Provider>
    </WeightedContext.Provider>
  );
}

/**
 * Creates a catalog component whose `weight`, when it sits directly in a Row or Column, sizes
 * its own root as upstream sizes its host: `flex: <weight>`. The renderer's hosts are
 * display: contents, so the root is the flex item. On a Row's line a weighted root keeps a
 * minimum width, so narrow lines wrap rather than squeeze it.
 */
export const createCatalogComponent: typeof createComponentImplementation = (api, Render) =>
  createComponentImplementation(api, (renderProps) => {
    const weighted = useContext(WeightedContext);
    const onLine = useChildPlacement().kind === "row";
    const root = Render(renderProps);
    const weight: unknown = (renderProps.props as { weight?: unknown }).weight;
    if (
      !weighted ||
      typeof weight !== "number" ||
      !isValidElement<{ style?: CSSProperties }>(root)
    ) {
      return root;
    }
    return cloneElement(root, {
      "data-a2ui-weight": weight,
      style: { ...root.props.style, flex: weight, ...(onLine && { minWidth: "min(100%, 10rem)" }) },
    } as { style: CSSProperties });
  });

export const JUSTIFY_CLASS: Record<string, string> = {
  start: "justify-start",
  center: "justify-center",
  end: "justify-end",
  spaceBetween: "justify-between",
  spaceAround: "justify-around",
  spaceEvenly: "justify-evenly",
  stretch: "justify-stretch",
};

export const ALIGN_CLASS: Record<string, string> = {
  start: "items-start",
  center: "items-center",
  end: "items-end",
  stretch: "items-stretch",
};
