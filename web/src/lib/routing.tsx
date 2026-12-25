// Routing inversion-of-control seam.
//
// web components consume routing through these abstractions instead of
// importing `react-router-dom` directly. The actual implementation comes from
// the nearest `RoutingProvider`; when none is present it falls back to
// react-router-dom. This keeps standalone (and the existing tests, which only
// wrap in `<MemoryRouter>`) working untouched, while letting an embedding host
// override individual primitives via `RoutingProvider` (see `embed.tsx`'s
// `routing` mount option).
//
// Scope: only the *consumption* primitives are abstracted (the things
// components call). Route *definition* (`Routes`/`Route`) stays on
// react-router-dom and matches relatively in both modes.
//
// Embedded mode (same-root): `react-router`/`react-router-dom` are bare
// externals resolved by the host's rspack to its own instance (see
// `vite.embed.config.ts`), and `OmnigentApp` renders WITHOUT its own `<Router>`
// (rendering one inside the
// host's router throws). web's `<Routes>` become descendant routes of the
// host router. Since web's `navigate()`/`<Link to>` targets are absolute,
// the host injects `basenamedRouting(basename)` via `RoutingProvider` so they
// land under the mount path instead of the host root (see `basenamedRouting`).

import {
  type ComponentPropsWithoutRef,
  type ComponentType,
  type MouseEvent,
  type ReactNode,
  type RefAttributes,
  createContext,
  forwardRef,
  useCallback,
  useContext,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  Link as RRLink,
  type NavigateOptions,
  type Location,
  type NavigationType,
  Outlet as RROutlet,
  type To,
  useLocation as useRRLocation,
  useNavigate as useRRNavigate,
  useNavigationType as useRRNavigationType,
  useParams as useRRParams,
  useSearchParams as useRRSearchParams,
} from "react-router-dom";
import { useOmnigentAnalytics } from "@/lib/analyticsEmit";

/**
 * The routing contract web depends on. Types are taken verbatim from
 * react-router-dom so call sites are identical and any host implementation
 * must conform to the same shapes (the adapter's job).
 */
/**
 * Link props: react-router-dom's `LinkProps` plus an optional `componentId` an
 * embedding host can use for per-link analytics. Standalone ignores it; the
 * Databricks host maps it to a namespaced analytics id (see the routing IoC
 * override). Optional so existing call sites are unchanged.
 */
export type OmnigentLinkProps = ComponentPropsWithoutRef<typeof RRLink> & { componentId?: string };

export interface RoutingApi {
  useNavigate: typeof useRRNavigate;
  useParams: typeof useRRParams;
  useSearchParams: typeof useRRSearchParams;
  useLocation: typeof useRRLocation;
  useNavigationType: typeof useRRNavigationType;
  Link: ComponentType<OmnigentLinkProps & RefAttributes<HTMLAnchorElement>>;
  Outlet: typeof RROutlet;
  /**
   * Rebase an app-absolute path (`/c/:id`) the same way `navigate()`/`<Link>`
   * targets are rebased. Identity in standalone; prepends `basename` in the
   * embed. Used to build absolute URLs (e.g. a shareable link) that must land
   * under the host mount path.
   */
  rebasePath: (path: string) => string;
}

// Standalone Link: react-router-dom's Link that reports a click to the host
// analytics sink when a `componentId` is given (see `lib/analytics.ts`). The id
// is consumed here and never spread onto the real <a>, so it can't warn as an
// unknown DOM attribute. When no host sink is configured the emit is a no-op.
const StandaloneLink = forwardRef<HTMLAnchorElement, OmnigentLinkProps>(function StandaloneLink(
  { componentId, onClick, ...props },
  ref,
) {
  const { trackClick } = useOmnigentAnalytics();
  const handleClick = componentId
    ? (e: MouseEvent<HTMLAnchorElement>) => {
        trackClick(componentId, "link");
        onClick?.(e);
      }
    : onClick;
  return <RRLink ref={ref} {...props} onClick={handleClick} />;
});

/** Default implementation: plain react-router-dom. */
export const reactRouterRouting: RoutingApi = {
  useNavigate: useRRNavigate,
  useParams: useRRParams,
  useSearchParams: useRRSearchParams,
  useLocation: useRRLocation,
  useNavigationType: useRRNavigationType,
  Link: StandaloneLink,
  Outlet: RROutlet,
  rebasePath: (path) => path,
};

/**
 * Prepend `basename` to an absolute path. Relative paths (no leading `/`) are
 * passed through unchanged, as are paths already under the basename.
 */
function rebasePath(path: string, basename: string): string {
  if (!path.startsWith("/")) return path;
  // Avoid double-prefixing if already under the basename. The basename ends at
  // the first `/`, `?`, or `#` (or end of string) — so `/mount`, `/mount/c/x`,
  // and `/mount?o=1` are all "already under `/mount`", but a distinct segment
  // like `/mounting` is not. Checking only `=== basename` / `${basename}/`
  // missed the query/hash forms: a mount-absolute path carrying a search (e.g.
  // the settings Back target `/mount?o=123`, captured from
  // `useLocation()` which already includes the basename) fell through and got
  // prefixed again → `/mount/mount?o=123`, a 404.
  if (path === basename) return path;
  if (path.startsWith(basename)) {
    const boundary = path[basename.length];
    if (boundary === "/" || boundary === "?" || boundary === "#") return path;
  }
  return `${basename}${path}`;
}

/**
 * Prepend `basename` to an absolute `to` value. Handles both forms web uses:
 * a string path ("/", "/c/:id") and the object form ({ pathname, search, hash })
 * — the latter is rebased on its `pathname` while `search`/`hash` pass through.
 * Relative `to` values (no leading `/`) are left unchanged.
 */
function rebaseTo(to: To, basename: string): To {
  if (typeof to === "string") return rebasePath(to, basename);
  if (to.pathname) return { ...to, pathname: rebasePath(to.pathname, basename) };
  return to;
}

/**
 * Build a `RoutingApi` whose navigation + links are rebased under `basename`,
 * while route matching (useParams/useSearchParams/useLocation/Outlet) uses the
 * host's react-router as-is.
 *
 * This is the same-root answer to the basename problem: web renders its
 * `<Routes>` as DESCENDANT routes of the host's router (no nested `<Router>`),
 * so its relative route definitions match under the host mount path — but its
 * absolute `navigate()`/`<Link to>` targets must be rebased so they land under
 * the mount instead of the host root.
 */
export function basenamedRouting(
  basename: string,
  base: RoutingApi = reactRouterRouting,
): RoutingApi {
  return {
    ...base,
    useNavigate: () => {
      const navigate = base.useNavigate();
      const basenameRef = useRef(basename);
      basenameRef.current = basename;
      return useCallback(
        ((to: To | number, options?: NavigateOptions) => {
          if (typeof to === "number") return navigate(to);
          return navigate(rebaseTo(to, basenameRef.current), options);
        }) as ReturnType<typeof useRRNavigate>,
        [navigate],
      );
    },
    Link: forwardRef<HTMLAnchorElement, OmnigentLinkProps>((props, ref) => {
      const Impl = base.Link;
      return <Impl ref={ref} {...props} to={rebaseTo(props.to, basename)} />;
    }),
    rebasePath: (path) => rebasePath(path, basename),
  };
}

const RoutingContext = createContext<RoutingApi | null>(null);

export interface RoutingProviderProps {
  value: RoutingApi;
  children: ReactNode;
}

export function RoutingProvider({ value, children }: RoutingProviderProps) {
  return <RoutingContext.Provider value={value}>{children}</RoutingContext.Provider>;
}

/** The active implementation — provider value, or react-router-dom fallback. */
function useRouting(): RoutingApi {
  return useContext(RoutingContext) ?? reactRouterRouting;
}

/** Share event navigation among consumers in the same route scope. */
export function ScopedStableNavigation({ children }: { children: ReactNode }) {
  const routing = useRouting();
  const navigate = routing.useNavigate();
  const committedNavigate = useRef(navigate);
  useLayoutEffect(() => {
    committedNavigate.current = navigate;
  }, [navigate]);
  const stableNavigate = useCallback((to: To | number, options?: NavigateOptions) => {
    if (typeof to === "number") return committedNavigate.current(to);
    return committedNavigate.current(to, options);
  }, []);
  const value = useMemo(
    () => ({ ...routing, useNavigate: () => stableNavigate }),
    [routing, stableNavigate],
  );
  return <RoutingProvider value={value}>{children}</RoutingProvider>;
}

export const useNavigate: typeof useRRNavigate = () => useRouting().useNavigate();

export function useParams<
  ParamsOrKey extends string | Record<string, string | undefined> = string,
>() {
  return useRouting().useParams<ParamsOrKey>();
}

export const useSearchParams: typeof useRRSearchParams = (defaultInit) =>
  useRouting().useSearchParams(defaultInit);

export const useLocation: typeof useRRLocation = () => useRouting().useLocation();
export const useNavigationType: typeof useRRNavigationType = () => useRouting().useNavigationType();

/** A host may reuse keys, so committed URL changes also identify a new entry. */
export function isNewNavigation(
  previous: Location,
  current: Location,
  navigationType: NavigationType,
): boolean {
  return (
    navigationType !== "REPLACE" &&
    (previous.key !== current.key ||
      previous.pathname !== current.pathname ||
      previous.search !== current.search ||
      previous.hash !== current.hash)
  );
}

const InitialNavigationContext = createContext(false);

export interface InitialNavigationScope {
  hasMounted: boolean;
}

function isDocumentHistoryTraversal(): boolean {
  if (typeof performance === "undefined" || typeof performance.getEntriesByType !== "function") {
    return false;
  }
  const navigation = performance.getEntriesByType("navigation")[0] as
    PerformanceNavigationTiming | undefined;
  return navigation?.type === "back_forward";
}

/** Keep initial page arrival distinct from Back to the router's first history entry. */
export function InitialNavigationProvider({
  children,
  scope,
}: {
  children: ReactNode;
  scope?: InitialNavigationScope;
}) {
  const location = useLocation();
  const navigationType = useNavigationType();
  const [arrival] = useState(() => ({
    location,
    left: scope?.hasMounted || isDocumentHistoryTraversal(),
  }));
  const initial = !arrival.left && !isNewNavigation(arrival.location, location, navigationType);
  useLayoutEffect(() => {
    if (scope) scope.hasMounted = true;
    arrival.left = !initial;
    arrival.location = location;
  }, [arrival, initial, location, scope]);
  return (
    <InitialNavigationContext.Provider value={initial}>
      {children}
    </InitialNavigationContext.Provider>
  );
}

export function useIsInitialNavigation(): boolean {
  return useContext(InitialNavigationContext);
}

/**
 * Replace this page's query, and its history state if given, without host navigation, which
 * may reload the app.
 */
export function useReplaceSearchParams() {
  const navigate = useRRNavigate();
  const { hash, state } = useRRLocation();
  return useCallback(
    (params: URLSearchParams | string, nextState: unknown = state) =>
      navigate(
        { search: typeof params === "string" ? params : params.toString(), hash },
        { replace: true, state: nextState },
      ),
    [navigate, hash, state],
  );
}

/**
 * The active `rebasePath` primitive. Identity standalone; prepends `basename`
 * in the embed. Use to construct absolute URLs that respect the mount path.
 */
export const useRebasePath = (): ((path: string) => string) => useRouting().rebasePath;

export const Link = forwardRef<HTMLAnchorElement, OmnigentLinkProps>((props, ref) => {
  const { Link: Impl } = useRouting();
  return <Impl ref={ref} {...props} />;
});
Link.displayName = "Link";

export const Outlet: typeof RROutlet = (props) => {
  const { Outlet: Impl } = useRouting();
  return <Impl {...props} />;
};
