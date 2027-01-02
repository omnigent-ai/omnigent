import { lazy, Suspense, useEffect, type ComponentType, type ReactNode } from "react";
import { Route, Routes } from "react-router-dom";
import { ChatPage as ChatPageImpl } from "@/pages/ChatPage";
import { NotFoundPage as NotFoundPageImpl } from "@/pages/NotFoundPage";
import { useOmnigentPageView } from "@/lib/analytics";
import { PageLoading, PaneLoading } from "@/components/PageLoading";
import { ChunkLoadErrorBoundary } from "@/components/ChunkLoadErrorBoundary";
import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";
import {
  InitialNavigationProvider,
  type InitialNavigationScope,
  Outlet,
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from "@/lib/routing";
import { isFeatureEnabled, type FeatureKey } from "@/lib/capabilities";
import { useProjectKanbanBoardPreference } from "@/lib/projectKanbanPreferences";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useFallbackDocumentTitle } from "@/lib/documentTitle";
import { AppShell } from "@/shell/AppShell";
import { useSettingsRoute } from "@/shell/settingsNav";
import { FLOATING_COMPOSER_PATH } from "@/lib/floatingComposer/floatingComposerRoute";
import { isElectronShell } from "@/lib/nativeBridge";
import { CANVAS_SESSION_ROUTE, CHAT_SESSION_ROUTE } from "@/lib/sessionRoutes";
import { PROJECT_ID_PARAM } from "@/projectHome/projectHomeNavigation";
import { ExtensionPageRoute } from "@/extensions/ExtensionPageRoute";
import { useSpaceNavigationTracker } from "@/spaces/ui/spaceNavigation";

// Bind a page component to its analytics page-view id. Declaring the id here,
// beside the component, keeps the route table clean and means no route ships
// without one. Re-fires on pathname change (see useOmnigentPageView), so a page
// kept mounted across a param change (ChatPage across `/` ↔ `/c/:id`) still emits
// one view per destination under the same id.
//
// SettingsRoute and TasksPage own their page-view IDs because their section
// depends on route/query parameters.
function withPageView<P extends object>(id: string, Component: ComponentType<P>): ComponentType<P> {
  return function WithPageView(props: P) {
    useOmnigentPageView(id);
    return <Component {...props} />;
  };
}

// A lazy page inside the shell gets its own boundary. A router transition keeps
// already-visible content, but a newly mounted boundary shows its fallback, so
// an in-app click shows the pane spinner instead of leaving the old page up.
function withPaneLoading<P extends object>(Page: ComponentType<P>): ComponentType<P> {
  return function WithPaneLoading(props: P) {
    return (
      <Suspense fallback={<PaneLoading />}>
        <Page {...props} />
      </Suspense>
    );
  };
}

// Every `*Page` here is wrapped with its page-view id. Accounts pages stay lazy
// so a non-accounts (header / OIDC) deploy doesn't ship them in the main chunk —
// their routes aren't registered there, so the chunk never downloads. (Members /
// Policies are lazy inside SettingsPage now that they're settings sub-categories.)
const ChatPage = withPageView("chat", ChatPageImpl);
const NotFoundPage = withPageView("not_found", NotFoundPageImpl);
const LoginPage = withPageView(
  "login",
  lazy(() => import("@/pages/LoginPage").then((m) => ({ default: m.LoginPage }))),
);
const RegisterPage = withPageView(
  "register",
  lazy(() => import("@/pages/RegisterPage").then((m) => ({ default: m.RegisterPage }))),
);
const SetupPage = withPageView(
  "setup",
  lazy(() => import("@/pages/SetupPage").then((m) => ({ default: m.SetupPage }))),
);
const ApprovePage = withPageView(
  "approve",
  lazy(() => import("@/pages/ApprovePage").then((m) => ({ default: m.ApprovePage }))),
);
const FloatingComposerPage = withPageView(
  "floating_composer",
  lazy(() =>
    import("@/shell/floatingComposer/FloatingComposerPage").then((m) => ({
      default: m.FloatingComposerPage,
    })),
  ),
);
const MainSessionPage = withPageView(
  "main_session",
  withPaneLoading(
    lazy(() => import("@/pages/MainSessionPage").then((m) => ({ default: m.MainSessionPage }))),
  ),
);
const InboxPage = withPageView(
  "inbox",
  withPaneLoading(lazy(() => import("@/pages/InboxPage").then((m) => ({ default: m.InboxPage })))),
);
// The shell owns the board so selecting a conversation never unmounts it.
const CanvasLandingPage = withPageView("canvas", () => null);
const GridPage = withPageView("grid", () => null);
const ProjectHomePage = withPageView(
  "project_home",
  withPaneLoading(
    lazy(() => import("@/pages/ProjectHomePage").then((m) => ({ default: m.ProjectHomePage }))),
  ),
);
const TicketLinkPage = withPageView(
  "ticket_link",
  withPaneLoading(
    lazy(() => import("@/pages/TicketLinkPage").then((m) => ({ default: m.TicketLinkPage }))),
  ),
);
const TasksPage = withPaneLoading(
  lazy(() => import("@/pages/TasksPage").then((m) => ({ default: m.TasksPage }))),
);
const UsagePage = withPageView(
  "usage",
  withPaneLoading(lazy(() => import("@/pages/UsagePage").then((m) => ({ default: m.UsagePage })))),
);
const TaskDetailPage = withPageView(
  "tasks.detail",
  withPaneLoading(
    lazy(() => import("@/pages/TaskDetailPage").then((m) => ({ default: m.TaskDetailPage }))),
  ),
);
const WorkflowsPage = withPageView(
  "workflows",
  withPaneLoading(
    lazy(() => import("@/pages/WorkflowsPage").then((m) => ({ default: m.WorkflowsPage }))),
  ),
);
const WorkflowDetailPage = withPageView(
  "workflows.detail",
  withPaneLoading(
    lazy(() =>
      import("@/pages/WorkflowDetailPage").then((m) => ({ default: m.WorkflowDetailPage })),
    ),
  ),
);
const SpaceListPage = withPageView(
  "spaces",
  withPaneLoading(
    lazy(() => import("@/spaces/ui/SpaceListPage").then((m) => ({ default: m.SpaceListPage }))),
  ),
);
const SpaceStartPage = withPageView(
  "spaces.new",
  withPaneLoading(
    lazy(() => import("@/spaces/ui/SpaceStart").then((m) => ({ default: m.SpaceStartPage }))),
  ),
);
const SpaceOpenPage = withPageView(
  "spaces.open",
  withPaneLoading(
    lazy(() => import("@/spaces/ui/SpaceOpenPage").then((m) => ({ default: m.SpaceOpenPage }))),
  ),
);
const SpaceTemplatePage = withPageView(
  "spaces.template",
  withPaneLoading(
    lazy(() =>
      import("@/spaces/ui/SpaceTemplatePage").then((m) => ({ default: m.SpaceTemplatePage })),
    ),
  ),
);
const SettingsPage = withPaneLoading(
  lazy(() => import("@/pages/SettingsPage").then((m) => ({ default: m.SettingsPage }))),
);

// A release-feature route stays registered so a hard load never falls through
// to the catch-all "Page not found" while the /v1/info probe is in flight; the
// gate is decided inside once the probe resolves.
function FeatureGatedPage({
  feature,
  children,
  loading,
}: {
  feature: FeatureKey;
  children: ReactNode;
  loading?: ReactNode;
}) {
  const info = useServerInfo();
  if (info === "loading") return loading !== undefined ? loading : <PaneLoading />;
  return isFeatureEnabled(info, feature) ? children : <NotFoundPage />;
}

// With the board turned off in Settings, a project link opens that project's composer.
function ProjectHomeRoute() {
  const boardEnabled = useProjectKanbanBoardPreference();
  const info = useServerInfo();
  const [searchParams] = useSearchParams();
  const explicitProject = searchParams.has(PROJECT_ID_PARAM);
  const sessionBoards = isFeatureEnabled(info, "project_kanban");
  const { projectName = "" } = useParams<{ projectName: string }>();
  const navigate = useNavigate();
  useEffect(() => {
    if (sessionBoards && !boardEnabled && !explicitProject)
      navigate(`/?project=${encodeURIComponent(projectName)}`, { replace: true });
  }, [sessionBoards, boardEnabled, explicitProject, navigate, projectName]);
  if (info === "loading") return <PaneLoading />;
  if (!sessionBoards && !(explicitProject && info.factory_available === true))
    return <NotFoundPage />;
  return boardEnabled || explicitProject ? <ProjectHomePage /> : null;
}

function AppRedirect({ to }: { to: string }) {
  const navigate = useNavigate();
  const { search, hash } = useLocation();
  useEffect(() => {
    navigate({ pathname: to, search, hash }, { replace: true });
  }, [navigate, to, search, hash]);
  return null;
}

// Bare /settings renders General at once and canonicalizes the URL afterwards. A
// redirect-only route would paint an empty outlet beside the swapped settings nav.
function SettingsRoute({ canonicalPath }: { canonicalPath: string }) {
  const { section: sectionSegment } = useParams<{ section?: string }>();
  const { section } = useSettingsRoute();
  const canonical = sectionSegment !== undefined;
  // One view per section; `section` is a closed union, so the id carries no PII.
  useOmnigentPageView(canonical ? `settings.${section}` : null);
  return (
    <>
      {!canonical && <AppRedirect to={canonicalPath} />}
      <SettingsPage />
    </>
  );
}

interface AppProps {
  /**
   * Mount prefix when embedded (e.g. `/ml/omnigent-embed`). The route table
   * matches the FULL pathname, so paths are declared as `${basename}/c/:id`.
   *
   * Why not rely on descendant-route prefix stripping? When embedded, web's
   * `<Routes>` uses the host's externalized react-router instance, but the host
   * mounts via `@databricks/web-shared/routing`, whose internal react-router
   * may be a DIFFERENT physical module — so the parent route-match context that
   * normally rebases descendant routes isn't reliably visible here. Matching
   * the absolute pathname removes that dependency. Standalone passes no
   * basename (BrowserRouter handles the root) and matches relatively (`prefix`
   * is empty, so every path is unchanged from the standalone route table).
   */
  basename?: string;
}

/**
 * The route table. AppShell is the parent layout-route — it renders
 * the sidebar + a main `<Outlet />` and every child route's content
 * lands in that outlet.
 *
 * Both chat routes (index and `c/:conversationId`) render the same
 * `<ChatPage />` directly. ChatPage stays mounted across the
 * transition between them; the chat store (zustand, module-scope)
 * holds the streaming state outside the React tree, so the in-flight
 * fetch survives URL changes. ChatPage observes `useParams` and calls
 * `chatStore.switchTo(...)` to mirror the URL into store state when
 * needed.
 *
 * **Accounts routes are CONDITIONAL** on the ``/v1/info`` probe
 * (see ``main.tsx`` + ``lib/CapabilitiesContext.tsx``). When
 * ``accounts_enabled`` is false — every header / OIDC deploy,
 * including the internal hosted product that syncs from this repo
 * — ``/login`` / ``/register`` / ``/members`` are NOT in the route
 * table at all. Navigating to any of those paths lands on
 * ``<NotFoundPage />``. The bundle still ships those components as
 * separate chunks (via ``React.lazy``) but they're never downloaded.
 *
 * ``/login`` and ``/register`` sit OUTSIDE the AppShell tree on
 * purpose — the shell loads sidebar / conversations / runner health
 * hooks which require an authed identity; mounting them on an
 * unauthed page is at best wasted fetches, at worst an infinite
 * loop with ``identity.ts``'s 401 redirect. Both pages own their
 * own minimal layout (centered card, no chrome).
 *
 * The wildcard route renders `<NotFoundPage />` for anything else. The
 * server's SPA fallback (`_SPAStaticFiles`) hands any extensionless URL
 * to the SPA, so unmatched paths land here after the bundle boots
 * rather than a server 404.
 */
function AppRoutes({ basename }: AppProps) {
  // Embedded: match the absolute pathname (`${basename}/...`). Standalone
  // (no basename): `prefix` is empty, so every `path` below is identical to
  // the original relative route table.
  const prefix = basename ?? "";
  const info = useServerInfo();

  // First-run: accounts on but no admin claimed yet. Route EVERY path to
  // the Create-admin form so the first visitor lands on it no matter how
  // they arrived (root, a bookmarked deep link, /login). The form's
  // /auth/setup is server-gated to the zero-admin state, and needs_setup
  // flips false the instant it succeeds — so this whole branch disappears
  // after the first admin exists.
  if (info !== "loading" && info.accounts_enabled && info.needs_setup) {
    return (
      <Suspense fallback={<PageLoading />}>
        <Routes>
          <Route path={basename ? `${prefix}/*` : "*"} element={<SetupPage />} />
        </Routes>
      </Suspense>
    );
  }

  return (
    <Suspense fallback={<PageLoading />}>
      <Routes>
        {info !== "loading" && info.accounts_enabled && (
          <>
            <Route path={`${prefix}/login`} element={<LoginPage />} />
            <Route path={`${prefix}/register`} element={<RegisterPage />} />
          </>
        )}
        <Route path={`${prefix}/approve/:sessionId/:elicitationId`} element={<ApprovePage />} />
        {/* The desktop's floating New Agent panel: the composer alone, without the shell. */}
        <Route
          path={`${prefix}${FLOATING_COMPOSER_PATH}`}
          element={
            <FeatureGatedPage
              feature="floating_composer"
              loading={isElectronShell() ? <PageLoading quiet /> : undefined}
            >
              {isElectronShell() ? (
                // The panel boots out of sight, so it shows no loading screen of its own.
                <Suspense fallback={<PageLoading quiet />}>
                  <FloatingComposerPage />
                </Suspense>
              ) : (
                <NotFoundPage />
              )}
            </FeatureGatedPage>
          }
        />
        <Route element={<AppShell />}>
          <Route path={prefix || "/"} element={<ChatPage />} />
          <Route path={`${prefix}${CHAT_SESSION_ROUTE}`} element={<ChatPage />} />
          <Route
            path={`${prefix}/grid/:gridId`}
            element={
              <FeatureGatedPage feature="grid_sessions_display_ui">
                <GridPage />
              </FeatureGatedPage>
            }
          />
          <Route path={`${prefix}/inbox`} element={<InboxPage />} />
          <Route
            path={`${prefix}/main`}
            element={
              <FeatureGatedPage feature="main_session">
                <MainSessionPage />
              </FeatureGatedPage>
            }
          />
          <Route path={`${prefix}/projects/:projectName`} element={<ProjectHomeRoute />} />
          <Route
            path={`${prefix}/projects/:projectId/:ticketRef`}
            element={
              info === "loading" ? (
                <PaneLoading />
              ) : info.factory_available !== true ? (
                <NotFoundPage />
              ) : (
                <TicketLinkPage />
              )
            }
          />
          <Route
            path={`${prefix}/canvas`}
            element={
              <FeatureGatedPage feature="canvas">
                <CanvasLandingPage />
              </FeatureGatedPage>
            }
          />
          <Route
            path={`${prefix}${CANVAS_SESSION_ROUTE}`}
            element={
              <FeatureGatedPage feature="canvas">
                <ChatPage />
              </FeatureGatedPage>
            }
          />
          <Route
            element={
              info === "loading" ? (
                <PaneLoading />
              ) : info.automations_enabled === false ? (
                <NotFoundPage />
              ) : (
                <Outlet />
              )
            }
          >
            <Route path={`${prefix}/tasks`} element={<TasksPage />} />
            <Route
              path={`${prefix}/tasks/templates`}
              element={<TasksPage key="templates" templatesOnly />}
            />
            <Route
              path={`${prefix}/tasks/:taskId`}
              element={
                <FeatureGatedPage
                  feature={isFeatureEnabled(info, "automations_v2") ? "automations_v2" : "factory"}
                >
                  <TaskDetailPage watcherOnly={!isFeatureEnabled(info, "automations_v2")} />
                </FeatureGatedPage>
              }
            />
          </Route>
          <Route
            path={`${prefix}/workflows`}
            element={
              <FeatureGatedPage feature="workflows">
                <WorkflowsPage />
              </FeatureGatedPage>
            }
          />
          <Route
            path={`${prefix}/workflows/:workflowId`}
            element={
              <FeatureGatedPage feature="workflows">
                <WorkflowDetailPage />
              </FeatureGatedPage>
            }
          />
          <Route
            path={`${prefix}/space`}
            element={
              <FeatureGatedPage feature="spaces">
                <SpaceListPage />
              </FeatureGatedPage>
            }
          />
          <Route
            path={`${prefix}/space/new`}
            element={
              <FeatureGatedPage feature="spaces">
                <SpaceStartPage />
              </FeatureGatedPage>
            }
          />
          <Route
            path={`${prefix}/space/template/:templateId`}
            element={
              <FeatureGatedPage feature="spaces">
                <SpaceTemplatePage />
              </FeatureGatedPage>
            }
          />
          <Route
            path={`${prefix}/space/:spaceId`}
            element={
              <FeatureGatedPage feature="spaces">
                <SpaceOpenPage />
              </FeatureGatedPage>
            }
          />
          <Route
            path={`${prefix}/usage`}
            element={
              <FeatureGatedPage feature="usage_page">
                <UsagePage />
              </FeatureGatedPage>
            }
          />
          {/* Settings renders into the shell outlet, so the sidebar stays mounted
              and swaps to the section nav. The URL carries the section; bare
              /settings shows General and is replaced with /settings/general. */}
          <Route
            path={`${prefix}/settings/:section?/:subSection?`}
            element={<SettingsRoute canonicalPath={`${prefix}/settings/general`} />}
          />
          <Route path={`${prefix}/extensions/:extensionId/*`} element={<ExtensionPageRoute />} />
          {/* Members / Policies are now settings sub-categories
              (/settings/members, /settings/policies) so entering them
              keeps the settings sidebar nav instead of dropping back to
              the conversation list. Redirect the old standalone paths so
              existing bookmarks / links still land in the right place.
              Registered in every multi-user mode (accounts AND OIDC) —
              the sections self-gate to admins. */}
          <Route
            path={`${prefix}/members`}
            element={<AppRedirect to={`${prefix}/settings/members`} />}
          />
          <Route
            path={`${prefix}/policies`}
            element={<AppRedirect to={`${prefix}/settings/policies`} />}
          />
          <Route path={basename ? `${prefix}/*` : "*"} element={<NotFoundPage />} />
        </Route>
      </Routes>
    </Suspense>
  );
}

// The managed host may unmount the app while its router keeps the page alive.
const pageNavigationScope: InitialNavigationScope = { hasMounted: false };

export function resetPageNavigationForTesting() {
  pageNavigationScope.hasMounted = false;
}

export default function App(props: AppProps = {}) {
  const { pathname, search } = useLocation();
  useSpaceNavigationTracker(pathname, search);
  useFallbackDocumentTitle();
  return (
    <InitialNavigationProvider scope={pageNavigationScope}>
      <ChunkLoadErrorBoundary>
        <RenderErrorBoundary name="this page" resetKey={pathname}>
          <AppRoutes {...props} />
        </RenderErrorBoundary>
      </ChunkLoadErrorBoundary>
    </InitialNavigationProvider>
  );
}
