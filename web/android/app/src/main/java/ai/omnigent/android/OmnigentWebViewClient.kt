package ai.omnigent.android

import android.content.Intent
import android.graphics.Bitmap
import android.net.Uri
import android.net.http.SslError
import android.os.Handler
import android.os.Looper
import android.webkit.RenderProcessGoneDetail
import android.webkit.SslErrorHandler
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import java.net.URI

/**
 * Signals [onPageReady] once a pinned-origin page finishes loading and decides
 * where the login flow runs: inline for server strategies whose
 * [ServerAuthentication.usesInWebViewAuth] is true, otherwise handed to the
 * system browser via [onLoginRequired]. A landing on a
 * bare Databricks workspace root is bounced to the workspace's `/omnigent`
 * mount (see [workspaceRootTarget]).
 *
 * The facade is normally registered with `addDocumentStartJavaScript` in
 * `MainActivity`. Older WebViews that support the message listener but not
 * document-start scripts inject it after the pinned page finishes.
 *
 * Also injects [WorkspaceChromeScript] once each pinned-origin document finishes,
 * so a workspace-hosted server's nav chrome stays hidden.
 *
 * Claims renderer-process death ([onRenderProcessGone]) and hands recovery to
 * [onRendererGone], so the host can rebuild the WebView instead of letting
 * Android kill the whole app.
 */
internal class OmnigentWebViewClient(
    private val pinnedOrigin: () -> String?,
    private val shouldInjectBridgeAtPageReady: () -> Boolean,
    private val onPageReady: (url: String?) -> Unit,
    private val onLoginRequired: () -> Unit,
    private val onRendererGone: (view: WebView, didCrash: Boolean) -> Unit,
    private val onNavigationStarted: () -> Unit = {},
    private val onMainFrameHttpError: (statusCode: Int) -> Unit = {},
    private val onMainFrameCommitted: (WebView) -> Unit = {},
    private val onMainFrameUnreachable: (WebView, Int, String) -> Unit = { _, _, _ -> },
    private val onMainFrameSslError: (WebView, String) -> Unit = { _, _ -> },
    private val workspaceSession: () -> DatabricksWebSession? = { null },
    private val onWorkspaceSessionInvalid: (status: Int?) -> Unit = {},
    private val onWorkspaceRootExhausted: () -> Unit = {},
    private val onWorkspaceSignOut: () -> Unit = {},
    private val bridgeScript: () -> String = { NativeBridgeScript.source },
    /** True when the shell took over a pinned-origin page load (a native OIDC auth route). */
    private val handlesNavigation: (url: String?) -> Boolean = { false },
    /** Every main-frame URL the page reaches, including in-page `pushState` navigations. */
    private val onHistoryUpdated: (url: String?) -> Unit = {},
) : WebViewClient() {
    // Bare-root -> /omnigent bounces since the last app page loaded; see
    // workspaceRootTarget for why they're capped.
    private var rootBounces = 0
    private var activeMainFrameUrl: String? = null
    private var shellStoppedUrl: String? = null
    private var failedNavigation = false

    // A root can be reported by both page-start and history callbacks.
    private var rootBouncePending = false

    private val mainHandler = Handler(Looper.getMainLooper())

    fun beginShellLoad(url: String?) {
        activeMainFrameUrl =
            url?.let { requested ->
                val parsed = Uri.parse(requested)
                if (isHttpScheme(parsed.scheme) && parsed.path.isNullOrEmpty()) {
                    parsed
                        .buildUpon()
                        .path("/")
                        .build()
                        .toString()
                } else {
                    requested
                }
            }
        shellStoppedUrl = null
        failedNavigation = false
    }

    override fun onPageStarted(
        view: WebView,
        url: String?,
        favicon: Bitmap?,
    ) {
        super.onPageStarted(view, url, favicon)

        val origin = originOf(url)
        val scheme = url?.let { Uri.parse(it).scheme?.lowercase() }
        val pinned = pinnedOrigin()
        val session = workspaceSession()
        // Each page-start is a new main-frame navigation; a later history
        // callback for that same landing must not spend the budget twice.
        rootBouncePending = false
        beginShellLoad(url)
        if (session != null && isHttpScheme(scheme)) {
            val parsed = runCatching { url?.let(::URI) }.getOrNull()
            if (parsed != null && session.isSignOutUri(parsed)) {
                shellStoppedUrl = url
                view.stopLoading()
                onWorkspaceSignOut()
                return
            }
            val accepted = runCatching { parsed?.let(session::navigationUri) }.getOrNull()
            if (accepted == null) {
                shellStoppedUrl = url
                view.stopLoading()
                onWorkspaceSessionInvalid(null)
                return
            }
        }

        // A native OIDC session handles its own auth routes; loads the shell starts
        // itself skip shouldOverrideUrlLoading, so they are caught here too.
        if (isHttpScheme(scheme) && origin == pinned && handlesNavigation(url)) {
            shellStoppedUrl = url
            view.stopLoading()
            return
        }

        // A real http(s) navigation to a foreign origin means the server bounced
        // us to the IdP and shouldOverrideUrlLoading didn't catch the redirect.
        // Stop and run native system-browser login (RFC 8252 — required for IdPs
        // like Google that reject embedded user-agents). Idempotent: the login
        // manager ignores a second start while one is in flight. Servers that
        // authenticate in the WebView keep loading instead.
        //
        // A null / about:blank / chrome-error:// URL is a failed or transitional
        // load of the pinned server (e.g. it's offline), NOT an IdP redirect —
        // don't misread it as a bounce and pop the browser. Mirror the http(s)
        // gate in shouldOverrideUrlLoading.
        // A native workspace session already vetted this URL above, including its aliases.
        if (
            session == null &&
            isHttpScheme(scheme) &&
            origin != pinned &&
            !serverAuthentication(pinned).usesInWebViewAuth
        ) {
            // Log origin only, never the full URL (carries OAuth state/PKCE).
            authLog("off-origin landing $origin -> login")
            shellStoppedUrl = url
            view.stopLoading()
            onLoginRequired()
            return
        }

        if (isHttpScheme(scheme)) onNavigationStarted()

        // Workspace roots are caught here too, not only in
        // shouldOverrideUrlLoading: that callback is skipped for loads the shell
        // starts itself and for POST-driven navigations — which is how the
        // Databricks login chain hands the session back (a form POST landing on
        // the workspace root). onPageStarted sees every main-frame load.
        if (origin == pinned) {
            val target = workspaceRootTarget(url) ?: return
            shellStoppedUrl = url
            view.stopLoading()
            bounce(view, target)
        }
    }

    /**
     * In-page navigation: the SPA swapped the URL with `pushState` /
     * `replaceState`, or the user moved through history. No page is loaded, so
     * neither [shouldOverrideUrlLoading] nor [onPageStarted] runs — this is the
     * only callback that observes it, and the only way to catch the user routing
     * client-side back to the workspace root.
     */
    override fun doUpdateVisitedHistory(
        view: WebView,
        url: String?,
        isReload: Boolean,
    ) {
        super.doUpdateVisitedHistory(view, url, isReload)
        val parsed = runCatching { url?.let(::URI) }.getOrNull()
        if (parsed != null && workspaceSession()?.isSignOutUri(parsed) == true) {
            onWorkspaceSignOut()
            return
        }
        onHistoryUpdated(url)
        if (originOf(url) != pinnedOrigin()) return
        val target = workspaceRootTarget(url) ?: return
        bounce(view, target)
    }

    override fun onPageFinished(
        view: WebView,
        url: String?,
    ) {
        super.onPageFinished(view, url)
        // WebView may report a cancelled navigation after it has moved on.
        if (workspaceSession() != null && view.url != null && view.url != url) return
        val onPinnedOrigin = originOf(url) == pinnedOrigin()
        // An app page loaded, so the mount works: re-arm the bounce budget for
        // the next time the user lands back on the workspace root.
        if (onPinnedOrigin && databricksWorkspaceUiUrl(url) == null) resetWorkspaceRootBounce()
        // Databricks workspace-hosted Omnigent renders inside the workspace's
        // top-nav chrome (the SPA is a workspace page). Hide it by overlaying
        // Omnigent's own root — see [WorkspaceChromeScript], which also explains why
        // this is keyed on the pinned origin and never on the URL's path. Re-applied
        // on every full load (a server switch is a fresh document); the SPA's
        // client-side routing keeps the same document, so the injected stylesheet
        // persists across in-app navigation.
        if (onPinnedOrigin) {
            view.evaluateJavascript(WorkspaceChromeScript.source, null)
        }
        if (onPinnedOrigin && shouldInjectBridgeAtPageReady()) {
            view.evaluateJavascript(bridgeScript()) { onPageReady(url) }
            return
        }
        onPageReady(url)
    }

    override fun onPageCommitVisible(
        view: WebView,
        url: String?,
    ) {
        super.onPageCommitVisible(view, url)
        if (sameMainFrameUrl(url, activeMainFrameUrl) &&
            !sameMainFrameUrl(url, shellStoppedUrl) &&
            !failedNavigation &&
            (acceptedMainFrame(url) || isForeignInWebViewAuthPage(url))
        ) {
            onMainFrameCommitted(view)
        }
    }

    override fun onReceivedError(
        view: WebView,
        request: WebResourceRequest,
        error: WebResourceError,
    ) {
        super.onReceivedError(view, request, error)
        val url = request.url.toString()
        if (request.isForMainFrame && sameMainFrameUrl(url, activeMainFrameUrl) &&
            isForeignInWebViewAuthPage(url)
        ) {
            failedNavigation = true
            return
        }
        if (!request.isForMainFrame || !sameMainFrameUrl(url, activeMainFrameUrl) ||
            sameMainFrameUrl(url, shellStoppedUrl) ||
            failedNavigation || !acceptedMainFrame(url) ||
            !isConnectionError(error.errorCode, error.description.toString())
        ) {
            return
        }
        failedNavigation = true
        onMainFrameUnreachable(view, error.errorCode, error.description.toString())
    }

    override fun onReceivedSslError(
        view: WebView,
        handler: SslErrorHandler,
        error: SslError,
    ) {
        handler.cancel()
        val url = error.url
        val mainFrameUrl = activeMainFrameUrl ?: view.url
        if (sameMainFrameUrl(url, mainFrameUrl) && isForeignInWebViewAuthPage(url)) {
            failedNavigation = true
            return
        }
        if (!sameMainFrameUrl(url, mainFrameUrl) || sameMainFrameUrl(url, shellStoppedUrl) ||
            failedNavigation ||
            !acceptedMainFrame(url)
        ) {
            return
        }
        failedNavigation = true
        val reason =
            when (error.primaryError) {
                SslError.SSL_NOTYETVALID -> "SSL_NOTYETVALID"
                SslError.SSL_EXPIRED -> "SSL_EXPIRED"
                SslError.SSL_IDMISMATCH -> "SSL_IDMISMATCH"
                SslError.SSL_UNTRUSTED -> "SSL_UNTRUSTED"
                SslError.SSL_DATE_INVALID -> "SSL_DATE_INVALID"
                else -> "SSL_INVALID"
            }
        onMainFrameSslError(view, reason)
    }

    private fun sameMainFrameUrl(
        first: String?,
        second: String?,
    ): Boolean {
        val firstUrl = first ?: return false
        val secondUrl = second ?: return false
        val origin = originOf(firstUrl) ?: return false
        if (origin != originOf(secondUrl)) return false
        val firstUri = Uri.parse(firstUrl)
        val secondUri = Uri.parse(secondUrl)
        val firstPath = firstUri.encodedPath.orEmpty().ifEmpty { "/" }
        val secondPath = secondUri.encodedPath.orEmpty().ifEmpty { "/" }
        return firstPath == secondPath && firstUri.encodedQuery == secondUri.encodedQuery
    }

    private fun isForeignInWebViewAuthPage(url: String?): Boolean {
        val pageUrl = url ?: return false
        val origin = originOf(pageUrl) ?: return false
        val pinned = pinnedOrigin() ?: return false
        return origin != pinned && isHttpScheme(Uri.parse(pageUrl).scheme) &&
            serverAuthentication(pinned).usesInWebViewAuth
    }

    private fun acceptedMainFrame(url: String?): Boolean {
        val parsed = runCatching { url?.let(::URI) }.getOrNull() ?: return false
        if (!isHttpScheme(parsed.scheme)) return false
        if (originOf(url) == pinnedOrigin()) return true
        return workspaceSession()?.let { runCatching { it.navigationUri(parsed) }.getOrNull() } !=
            null
    }

    override fun shouldOverrideUrlLoading(
        view: WebView,
        request: WebResourceRequest,
    ): Boolean {
        val url = request.url
        val scheme = url.scheme?.lowercase()

        // Subframes (cross-origin iframes: web previews, embeds) load inline.
        if (!request.isForMainFrame) return false

        // Non-http(s) schemes (mailto:, tel:, intent:, custom links) can't load in
        // the WebView — hand to the system, fail-closed if nothing handles them.
        if (!isHttpScheme(scheme)) {
            runCatching { view.context.startActivity(Intent(Intent.ACTION_VIEW, url)) }
            return true
        }

        val session = workspaceSession()
        if (session != null) {
            // Android's Uri allows characters java.net.URI rejects, such as `|`; those fail closed.
            val parsed = runCatching { URI(url.toString()) }.getOrNull()
            if (parsed != null && session.isSignOutUri(parsed)) {
                onWorkspaceSignOut()
                return true
            }
            val accepted = parsed?.let { runCatching { session.navigationUri(it) }.getOrNull() }
            if (accepted != null) return false
            // A workspace login page signs in again natively, in this profile, not in a browser.
            val signIn =
                parsed?.let { runCatching { session.isAuthenticationUri(it) }.getOrNull() } == true
            if (!signIn && request.hasGesture() && isCurrentWorkspacePage(view.url, session)) {
                runCatching { view.context.startActivity(Intent(Intent.ACTION_VIEW, url)) }
            } else {
                onWorkspaceSessionInvalid(null)
            }
            return true
        }

        // Same-origin app pages load in the WebView, except a landing on the bare
        // workspace root, which belongs to Databricks rather than the app.
        val origin = originOf(url.toString())
        val pinned = pinnedOrigin()
        if (origin == pinned) {
            if (handlesNavigation(url.toString())) return true
            // An override is a new navigation, not a duplicate history callback.
            rootBouncePending = false
            val target = workspaceRootTarget(url.toString()) ?: return false
            bounce(view, target)
            return true
        }

        authLog("off-origin nav $origin gesture=${request.hasGesture()}")

        // In-WebView auth: the IdP flow runs inline — safe because the native
        // bridge is origin-allowlisted to the pinned origin by WebView itself, so
        // the IdP page can't reach it. Only a gesture from a pinned-origin page is
        // an external link; once we're on the IdP's own pages its navigations
        // (sign-in buttons, form posts, tenant hops) are all gesture-driven and
        // must stay inline or the flow ejects to the browser mid-login.
        if (serverAuthentication(pinned).usesInWebViewAuth) {
            if (originOf(view.url) == pinned && request.hasGesture()) {
                runCatching { view.context.startActivity(Intent(Intent.ACTION_VIEW, url)) }
                return true
            }
            return false
        }

        // System-browser auth. A user gesture is an external link -> hand to the
        // system browser. A server redirect is the login flow bouncing to the IdP.
        if (request.hasGesture()) {
            runCatching { view.context.startActivity(Intent(Intent.ACTION_VIEW, url)) }
        } else {
            onLoginRequired()
        }
        return true
    }

    override fun onReceivedHttpError(
        view: WebView,
        request: WebResourceRequest,
        errorResponse: WebResourceResponse,
    ) {
        super.onReceivedHttpError(view, request, errorResponse)
        if (!request.isForMainFrame) return
        // A native workspace session renews itself when the workspace rejects it.
        if (workspaceSession() != null && errorResponse.statusCode in setOf(401, 403)) {
            view.stopLoading()
            onWorkspaceSessionInvalid(errorResponse.statusCode)
            return
        }
        if (originOf(request.url.toString()) != pinnedOrigin()) return
        onMainFrameHttpError(errorResponse.statusCode)
    }

    private fun isCurrentWorkspacePage(
        url: String?,
        session: DatabricksWebSession,
    ): Boolean = runCatching { url?.let(::URI)?.let(session::navigationUri) }.getOrNull() != null

    /**
     * The renderer process died — crashed, or reclaimed by the system under
     * memory pressure (routine while backgrounded). Returning the inherited
     * `false` would tell the framework the event is unhandled and Android would
     * terminate the hosting process, so claim it and let the host discard this
     * (now unusable) WebView and rebuild a fresh one.
     */
    override fun onRenderProcessGone(
        view: WebView,
        detail: RenderProcessGoneDetail,
    ): Boolean {
        // didCrash() separates a real crash from a benign system reclaim; the
        // host budgets recovery on it so a crashing page can't loop forever.
        onRendererGone(view, detail.didCrash())
        return true
    }

    /** Reset when a new native connection starts or a non-root page finishes. */
    fun resetWorkspaceRootBounce() {
        rootBounces = 0
        rootBouncePending = false
    }

    /** Bounce once, then recover a native workspace session if the mount returns to root. */
    private fun workspaceRootTarget(url: String?): String? {
        val target = databricksWorkspaceUiUrl(url) ?: return null
        if (rootBouncePending) return null
        if (rootBounces >= MAX_ROOT_BOUNCES) {
            rootBouncePending = true
            if (workspaceSession() != null) {
                onWorkspaceSessionInvalid(null)
            } else {
                onWorkspaceRootExhausted()
            }
            return null
        }
        rootBounces++
        rootBouncePending = true
        return target
    }

    /**
     * Posted, never loaded inline: a loadUrl issued while WebView is committing a
     * navigation can be dropped. Not view.post() — that queues until the view is
     * attached.
     */
    private fun bounce(
        view: WebView,
        target: String,
    ) {
        mainHandler.post {
            beginShellLoad(target)
            view.loadUrl(target)
        }
    }

    private companion object {
        const val MAX_ROOT_BOUNCES = 1
    }
}
