package ai.omnigent.android

import android.content.Context
import android.net.Uri
import android.net.http.SslCertificate
import android.net.http.SslError
import android.os.Looper
import android.webkit.FakeWebResourceError
import android.webkit.RenderProcessGoneDetail
import android.webkit.SslErrorHandler
import android.webkit.ValueCallback
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.shadow.api.Shadow
import org.robolectric.shadows.ShadowSslErrorHandler

@RunWith(RobolectricTestRunner::class)
class OmnigentWebViewClientTest {
    @Test
    fun `a pinned main frame transport failure is reported once until a new load`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val reported = mutableListOf<Int>()
        var committed = 0
        val client =
            client(
                onMainFrameUnreachable = { _, code, _ -> reported += code },
                onMainFrameCommitted = { committed++ },
            )

        client.onPageStarted(webView, PINNED_URL, null)
        client.onReceivedError(webView, request(PINNED_URL), transportError(-6))
        client.onReceivedError(webView, request(PINNED_URL), transportError(-6))
        client.onPageCommitVisible(webView, PINNED_URL)
        assertEquals(listOf(-6), reported)
        assertEquals(0, committed)

        client.onPageStarted(webView, PINNED_URL, null)
        client.onPageCommitVisible(webView, PINNED_URL)
        assertEquals(1, committed)
    }

    @Test
    fun `subframe foreign and aborted loads never raise the status screen`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val reported = mutableListOf<Int>()
        val client = client(onMainFrameUnreachable = { _, code, _ -> reported += code })

        client.onPageStarted(webView, PINNED_URL, null)
        client.onReceivedError(
            webView,
            request(PINNED_URL, isForMainFrame = false),
            transportError(-6),
        )
        client.onReceivedError(webView, request(IDP_URL), transportError(-6))
        client.onReceivedError(webView, request(PINNED_URL), transportError(-6, "net::ERR_ABORTED"))

        assertTrue(reported.isEmpty())
    }

    @Test
    fun `transport error canonicalizes host and rejects other origins or paths`() {
        val savedUrl = "https://Omnigent.example.com/route"
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val reported = mutableListOf<Int>()
        val client =
            client(
                pinnedOrigin = originOf(savedUrl)!!,
                onMainFrameUnreachable = { _, code, _ -> reported += code },
            )
        client.beginShellLoad(savedUrl)

        client.onReceivedError(
            webView,
            request("https://foreign.example.com/route"),
            transportError(-6),
        )
        client.onReceivedError(
            webView,
            request("https://omnigent.example.com/other"),
            transportError(-6),
        )
        assertTrue(reported.isEmpty())
        client.onReceivedError(
            webView,
            request("https://omnigent.example.com/route"),
            transportError(-6),
        )

        assertEquals(listOf(-6), reported)
    }

    @Test
    fun `transport error matches a saved explicit default port before page start`() {
        val savedUrl = "https://example.com:443/route%2Fone?next=%2F"
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val reported = mutableListOf<Int>()
        val client = client(onMainFrameUnreachable = { _, code, _ -> reported += code })
        client.beginShellLoad(savedUrl)

        client.onReceivedError(
            webView,
            request("https://example.com/route%2Fone?next=%2F"),
            transportError(-6),
        )

        assertEquals(listOf(-6), reported)
    }

    @Test
    fun `certificate failure is cancelled and reported as TLS`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        var tls = 0
        val client = client(onMainFrameSslError = { _, _ -> tls++ })
        client.onPageStarted(webView, PINNED_URL, null)
        val handler = Shadow.newInstanceOf(SslErrorHandler::class.java)

        client.onReceivedSslError(
            webView,
            handler,
            SslError(
                SslError.SSL_UNTRUSTED,
                SslCertificate("host", "issuer", java.util.Date(), java.util.Date()),
                PINNED_URL,
            ),
        )

        val shadow = Shadow.extract<ShadowSslErrorHandler>(handler)
        assertTrue(shadow.wasCancelCalled())
        assertFalse(shadow.wasProceedCalled())
        assertEquals(1, tls)
    }

    @Test
    fun `certificate failure before page start uses the pending WebView URL`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        webView.currentUrl = PINNED_URL
        var tls = 0
        var committed = 0
        val client =
            client(
                onMainFrameSslError = { _, _ -> tls++ },
                onMainFrameCommitted = { committed++ },
            )
        val handler = Shadow.newInstanceOf(SslErrorHandler::class.java)

        client.onReceivedSslError(
            webView,
            handler,
            SslError(
                SslError.SSL_UNTRUSTED,
                SslCertificate("host", "issuer", java.util.Date(), java.util.Date()),
                PINNED_URL,
            ),
        )
        client.onPageCommitVisible(webView, PINNED_URL)

        val shadow = Shadow.extract<ShadowSslErrorHandler>(handler)
        assertTrue(shadow.wasCancelCalled())
        assertFalse(shadow.wasProceedCalled())
        assertEquals(1, tls)
        assertEquals(0, committed)
    }

    @Test
    fun `certificate error matches a saved mixed-case host before page start`() {
        val savedUrl = "https://Omnigent.example.com"
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val reasons = mutableListOf<String>()
        val client =
            client(
                pinnedOrigin = originOf(savedUrl)!!,
                onMainFrameSslError = { _, reason -> reasons += reason },
            )
        client.beginShellLoad(savedUrl)
        val handler = Shadow.newInstanceOf(SslErrorHandler::class.java)

        client.onReceivedSslError(webView, handler, sslError("https://omnigent.example.com/"))

        val shadow = Shadow.extract<ShadowSslErrorHandler>(handler)
        assertTrue(shadow.wasCancelCalled())
        assertFalse(shadow.wasProceedCalled())
        assertEquals(listOf("SSL_UNTRUSTED"), reasons)
    }

    @Test
    fun `certificate error matches a saved default port with encoded route`() {
        val savedUrl = "https://example.com:443/route%2Fone?next=%2F"
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val reasons = mutableListOf<String>()
        val client = client(onMainFrameSslError = { _, reason -> reasons += reason })
        client.beginShellLoad(savedUrl)
        val handler = Shadow.newInstanceOf(SslErrorHandler::class.java)

        client.onReceivedSslError(
            webView,
            handler,
            sslError("https://example.com/route%2Fone?next=%2F"),
        )

        val shadow = Shadow.extract<ShadowSslErrorHandler>(handler)
        assertTrue(shadow.wasCancelCalled())
        assertFalse(shadow.wasProceedCalled())
        assertEquals(listOf("SSL_UNTRUSTED"), reasons)
    }

    @Test
    fun `foreign subframe different route query and stale certificate errors stay ignored`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val reasons = mutableListOf<String>()
        val client = client(onMainFrameSslError = { _, reason -> reasons += reason })
        client.beginShellLoad("$PINNED_ORIGIN/route?next=one")
        val rejected =
            listOf(
                "https://foreign.example.test/route?next=one",
                "$PINNED_ORIGIN/subframe?next=one",
                "$PINNED_ORIGIN/other?next=one",
                "$PINNED_ORIGIN/route?next=two",
            )
        rejected.forEach { url ->
            val handler = Shadow.newInstanceOf(SslErrorHandler::class.java)
            client.onReceivedSslError(webView, handler, sslError(url))
            val shadow = Shadow.extract<ShadowSslErrorHandler>(handler)
            assertTrue(shadow.wasCancelCalled())
            assertFalse(shadow.wasProceedCalled())
        }
        client.beginShellLoad("$PINNED_ORIGIN/new-route?next=one")
        val staleHandler = Shadow.newInstanceOf(SslErrorHandler::class.java)
        client.onReceivedSslError(
            webView,
            staleHandler,
            sslError("$PINNED_ORIGIN/route?next=one"),
        )

        val staleShadow = Shadow.extract<ShadowSslErrorHandler>(staleHandler)
        assertTrue(staleShadow.wasCancelCalled())
        assertFalse(staleShadow.wasProceedCalled())
        assertTrue(reasons.isEmpty())
    }

    @Test
    fun `pinned main-frame client and server errors report their status to the shell`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val reportedStatuses = mutableListOf<Int>()
        val client = client(onMainFrameHttpError = reportedStatuses::add)

        listOf(503, 500, 403, 404).forEach { status ->
            client.onReceivedHttpError(webView, request(PINNED_URL), httpError(status))
        }

        assertEquals(listOf(503, 500, 403, 404), reportedStatuses)
    }

    @Test
    fun `subresource http errors are ignored`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val reportedStatuses = mutableListOf<Int>()
        val client = client(onMainFrameHttpError = reportedStatuses::add)

        client.onReceivedHttpError(
            webView,
            request(PINNED_URL, isForMainFrame = false),
            httpError(503),
        )

        assertTrue(reportedStatuses.isEmpty())
    }

    @Test
    fun `off-origin main-frame http errors are ignored`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val reportedStatuses = mutableListOf<Int>()
        val client = client(onMainFrameHttpError = reportedStatuses::add)

        client.onReceivedHttpError(webView, request(IDP_URL), httpError(503))

        assertTrue(reportedStatuses.isEmpty())
    }

    @Test
    fun `page start notifies the shell without injecting into the outgoing document`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        var navigationStarts = 0
        val client =
            client(
                shouldInjectBridgeAtPageReady = false,
                onNavigationStarted = { navigationStarts++ },
            )

        client.onPageStarted(webView, PINNED_URL, null)
        client.onPageStarted(webView, "about:blank", null)

        assertEquals(1, navigationStarts)
        assertTrue(webView.evaluatedScripts.isEmpty())
    }

    @Test
    fun `fallback injects the facade before declaring the page ready`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        var readyUrl: String? = null
        val client =
            client(
                shouldInjectBridgeAtPageReady = true,
                onPageReady = { url -> readyUrl = url },
            )

        client.onPageFinished(webView, PINNED_URL)

        // Chrome-hide CSS first, then the facade — the facade's callback is what
        // declares the page ready, so it has to be the last script evaluated.
        assertEquals(
            listOf(WorkspaceChromeScript.source, NativeBridgeScript.source),
            webView.evaluatedScripts,
        )
        assertNull(readyUrl)

        webView.completeEvaluation()
        assertEquals(PINNED_URL, readyUrl)
    }

    @Test
    fun `pinned page finish hides the workspace chrome without the facade fallback`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val client = client(shouldInjectBridgeAtPageReady = false)

        client.onPageFinished(webView, PINNED_URL)

        assertEquals(listOf(WorkspaceChromeScript.source), webView.evaluatedScripts)
    }

    @Test
    fun `workspace chrome hide is not gated on the ui mount path`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val client = client(shouldInjectBridgeAtPageReady = false)

        // A post-login landing on the pinned server's root and a nested app route
        // both need the CSS or the workspace switcher stays visible.
        client.onPageFinished(webView, "$PINNED_ORIGIN/")
        client.onPageFinished(webView, "$PINNED_ORIGIN/omnigent/c/abc")

        assertEquals(
            listOf(WorkspaceChromeScript.source, WorkspaceChromeScript.source),
            webView.evaluatedScripts,
        )
    }

    @Test
    fun `off-origin page finish injects nothing`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val client = client(shouldInjectBridgeAtPageReady = true)

        client.onPageFinished(webView, IDP_URL)

        assertTrue(webView.evaluatedScripts.isEmpty())
    }

    @Test
    fun `idp redirect loads inline when the server authenticates in the webview`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        var logins = 0
        val client = client(pinnedOrigin = DATABRICKS_APP_ORIGIN, onLoginRequired = { logins++ })

        val handled = client.shouldOverrideUrlLoading(webView, request(IDP_URL))

        assertFalse(handled) // false = let the WebView load the IdP page
        assertEquals(0, logins)
    }

    @Test
    fun `foreign main-frame commit clears only an in-WebView-auth server`() {
        val appView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val oidcView = RecordingWebView(ApplicationProvider.getApplicationContext())
        var appCommits = 0
        var oidcCommits = 0
        val appClient =
            client(
                pinnedOrigin = DATABRICKS_APP_ORIGIN,
                onMainFrameCommitted = { appCommits++ },
            )
        val oidcClient = client(onMainFrameCommitted = { oidcCommits++ })

        appClient.onPageStarted(appView, IDP_URL, null)
        appClient.onPageCommitVisible(appView, IDP_URL)
        oidcClient.onPageStarted(oidcView, IDP_URL, null)
        oidcClient.onPageCommitVisible(oidcView, IDP_URL)

        assertEquals(1, appCommits)
        assertEquals(0, oidcCommits)
    }

    @Test
    fun `idp redirect goes to the system browser for other servers`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        var logins = 0
        val client = client(onLoginRequired = { logins++ })

        val handled = client.shouldOverrideUrlLoading(webView, request(IDP_URL))

        assertTrue(handled)
        assertEquals(1, logins)
    }

    @Test
    fun `tapped external link on the app page leaves the webview`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        webView.currentUrl = "$DATABRICKS_APP_ORIGIN/app"
        var logins = 0
        val client = client(pinnedOrigin = DATABRICKS_APP_ORIGIN, onLoginRequired = { logins++ })

        val handled =
            client.shouldOverrideUrlLoading(
                webView,
                request("https://example.org/docs", hasGesture = true),
            )

        assertTrue(handled)
        assertEquals(0, logins)
    }

    @Test
    fun `tapping sign-in on the idp page stays inline`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        webView.currentUrl = IDP_URL // already mid-login on the IdP
        var logins = 0
        val client = client(pinnedOrigin = DATABRICKS_APP_ORIGIN, onLoginRequired = { logins++ })

        // A button press inside the IdP is off-origin AND gesture-driven; it must
        // not be mistaken for an external link.
        val handled =
            client.shouldOverrideUrlLoading(
                webView,
                request("https://databricks.okta.com/login/step-up", hasGesture = true),
            )

        assertFalse(handled)
        assertEquals(0, logins)
    }

    @Test
    fun `off-origin landing keeps loading when the server authenticates in the webview`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        var logins = 0
        val client = client(pinnedOrigin = DATABRICKS_APP_ORIGIN, onLoginRequired = { logins++ })

        client.onPageStarted(webView, IDP_URL, null)

        assertFalse(webView.stopLoadingCalled)
        assertEquals(0, logins)
    }

    @Test
    fun `off-origin landing is stopped for other servers`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        var logins = 0
        val client = client(onLoginRequired = { logins++ })

        client.onPageStarted(webView, IDP_URL, null)

        assertTrue(webView.stopLoadingCalled)
        assertEquals(1, logins)
    }

    @Test
    fun `native workspace session blocks authentication navigation without generic login`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        webView.currentUrl = "$DATABRICKS_ORIGIN/omnigent"
        var invalid = 0
        var genericLogins = 0
        val session = workspaceSession()
        val client =
            client(
                pinnedOrigin = DATABRICKS_ORIGIN,
                onLoginRequired = { genericLogins++ },
                workspaceSession = { session },
                onWorkspaceSessionInvalid = { invalid++ },
            )

        val handled = client.shouldOverrideUrlLoading(webView, request("$DATABRICKS_ORIGIN/login"))
        // Tapped from the workspace page, it still signs in natively rather than in a browser.
        val tapped =
            client.shouldOverrideUrlLoading(
                webView,
                request("$DATABRICKS_ORIGIN/login", hasGesture = true),
            )

        assertTrue(handled)
        assertTrue(tapped)
        assertEquals(2, invalid)
        assertEquals(0, genericLogins)
        assertNull(
            shadowOf(
                ApplicationProvider.getApplicationContext<android.app.Application>(),
            ).nextStartedActivity,
        )
    }

    @Test
    fun `workspace navigation with an Android-only URI character fails closed without throwing`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        var invalid = 0
        val session = workspaceSession()
        val client =
            client(
                pinnedOrigin = DATABRICKS_ORIGIN,
                workspaceSession = { session },
                onWorkspaceSessionInvalid = { invalid++ },
            )

        val handled =
            client.shouldOverrideUrlLoading(
                webView,
                request("$DATABRICKS_ORIGIN/omnigent?q=a|b&o=42"),
            )

        assertTrue(handled)
        assertEquals(1, invalid)
    }

    @Test
    fun `native workspace session accepts its bootstrapped app origins`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val session = workspaceSession()
        var invalid = 0
        var genericLogins = 0
        var navigations = 0
        val client =
            client(
                pinnedOrigin = DATABRICKS_ORIGIN,
                onLoginRequired = { genericLogins++ },
                onNavigationStarted = { navigations++ },
                workspaceSession = { session },
                onWorkspaceSessionInvalid = { invalid++ },
            )
        val alias = "https://alias.cloud.databricks.com/omnigent/c/abc?o=42"

        val handled = client.shouldOverrideUrlLoading(webView, request(alias))
        client.onPageStarted(webView, alias, null)

        assertFalse(handled)
        assertFalse(webView.stopLoadingCalled)
        assertEquals(0, invalid)
        assertEquals(0, genericLogins)
        assertEquals(1, navigations)
    }

    @Test
    fun `workspace logout navigation becomes native local sign out`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        var signOuts = 0
        var invalid = 0
        val client =
            client(
                pinnedOrigin = DATABRICKS_ORIGIN,
                workspaceSession = { workspaceSession() },
                onWorkspaceSessionInvalid = { invalid++ },
                onWorkspaceSignOut = { signOuts++ },
            )

        val handled =
            client.shouldOverrideUrlLoading(
                webView,
                request("$DATABRICKS_ORIGIN/auth/logout"),
            )

        assertTrue(handled)
        assertEquals(1, signOuts)
        assertEquals(0, invalid)
    }

    @Test
    fun `native workspace main-frame 401 and 403 renew the session, other errors leave`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val statuses = mutableListOf<Int?>()
        val otherErrors = mutableListOf<Int>()
        val client =
            client(
                pinnedOrigin = DATABRICKS_ORIGIN,
                onMainFrameHttpError = otherErrors::add,
                workspaceSession = { workspaceSession() },
                onWorkspaceSessionInvalid = { statuses += it },
            )

        listOf(401, 403, 500).forEach { status ->
            client.onReceivedHttpError(
                webView,
                request("$DATABRICKS_ORIGIN/omnigent"),
                httpError(status),
            )
        }

        assertEquals(listOf(401, 403), statuses)
        assertTrue(webView.stopLoadingCalled)
        assertEquals(listOf(500), otherErrors)
    }

    @Test
    fun `a login chain landing on the workspace root bounces to the mount`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val client = client(pinnedOrigin = DATABRICKS_ORIGIN)

        // The SSO hand-back is a POST navigation, which never reaches
        // shouldOverrideUrlLoading — only onPageStarted sees it.
        client.onPageStarted(webView, "$DATABRICKS_ORIGIN/", null)
        idleMainLooper()

        assertTrue(webView.stopLoadingCalled)
        assertEquals("$DATABRICKS_ORIGIN/omnigent", webView.loadedUrl)
    }

    @Test
    fun `in-page routing to the workspace root bounces to the mount`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val client = client(pinnedOrigin = DATABRICKS_ORIGIN)

        // pushState/replaceState loads nothing, so this is the only callback the
        // shell gets for a client-side route change.
        client.doUpdateVisitedHistory(webView, "$DATABRICKS_ORIGIN/?o=123", false)
        idleMainLooper()

        assertEquals("$DATABRICKS_ORIGIN/omnigent?o=123", webView.loadedUrl)
    }

    @Test
    fun `in-page routing inside the app is left alone`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val client = client(pinnedOrigin = DATABRICKS_ORIGIN)

        client.doUpdateVisitedHistory(webView, "$DATABRICKS_ORIGIN/omnigent/c/abc", false)
        // A foreign origin mid-login must not be treated as an app route either.
        client.doUpdateVisitedHistory(webView, IDP_URL, false)
        idleMainLooper()

        assertNull(webView.loadedUrl)
    }

    @Test
    fun `landing on an app page is left alone`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val client = client(pinnedOrigin = DATABRICKS_ORIGIN)

        client.onPageStarted(webView, "$DATABRICKS_ORIGIN/omnigent", null)
        idleMainLooper()

        assertFalse(webView.stopLoadingCalled)
        assertNull(webView.loadedUrl)
    }

    @Test
    fun `landing on the workspace root bounces to the omnigent mount`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val client = client(pinnedOrigin = DATABRICKS_ORIGIN)

        val handled =
            client.shouldOverrideUrlLoading(webView, request("$DATABRICKS_ORIGIN/?o=123"))
        idleMainLooper()

        assertTrue(handled)
        assertEquals("$DATABRICKS_ORIGIN/omnigent?o=123", webView.loadedUrl)
    }

    @Test
    fun `a workspace that bounces the mount back to the root does not loop`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val client = client(pinnedOrigin = DATABRICKS_ORIGIN)

        client.shouldOverrideUrlLoading(webView, request("$DATABRICKS_ORIGIN/"))
        idleMainLooper()
        webView.loadedUrl = null

        // /omnigent answered with a redirect back to the root: no app page loaded
        // in between, so the budget is spent and the root now loads normally.
        val handled = client.shouldOverrideUrlLoading(webView, request("$DATABRICKS_ORIGIN/"))
        idleMainLooper()

        assertFalse(handled)
        assertNull(webView.loadedUrl)
    }

    @Test
    fun `stale native page finish does not re-arm the root bounce`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        var invalid = 0
        var ready = 0
        val client =
            client(
                pinnedOrigin = DATABRICKS_ORIGIN,
                workspaceSession = { workspaceSession() },
                onWorkspaceSessionInvalid = { invalid++ },
                onPageReady = { ready++ },
            )
        val root = "$DATABRICKS_ORIGIN/?o=42"
        client.onPageStarted(webView, root, null)
        idleMainLooper()
        assertEquals("$DATABRICKS_ORIGIN/omnigent?o=42", webView.loadedUrl)

        webView.currentUrl = root
        webView.loadedUrl = null
        client.onPageFinished(webView, "$DATABRICKS_ORIGIN/omnigent?o=42")
        assertEquals(0, ready)
        assertTrue(webView.evaluatedScripts.isEmpty())
        client.onPageStarted(webView, root, null)
        client.doUpdateVisitedHistory(webView, root, false)
        idleMainLooper()
        assertEquals(1, invalid)
        assertNull(webView.loadedUrl)
    }

    @Test
    fun `the budget is re-armed once an app page loads`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val client = client(pinnedOrigin = DATABRICKS_ORIGIN)

        client.doUpdateVisitedHistory(webView, "$DATABRICKS_ORIGIN/", false)
        idleMainLooper()
        client.onPageFinished(webView, "$DATABRICKS_ORIGIN/omnigent")
        webView.loadedUrl = null

        // Back to the workspace root later in the session: bounce again.
        client.doUpdateVisitedHistory(webView, "$DATABRICKS_ORIGIN/", false)
        idleMainLooper()

        assertEquals("$DATABRICKS_ORIGIN/omnigent", webView.loadedUrl)
    }

    @Test
    fun `app pages and non-databricks roots load untouched`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val databricks = client(pinnedOrigin = DATABRICKS_ORIGIN)

        assertFalse(
            databricks.shouldOverrideUrlLoading(
                webView,
                request("$DATABRICKS_ORIGIN/omnigent/c/a"),
            ),
        )
        assertFalse(
            client().shouldOverrideUrlLoading(webView, request("$PINNED_ORIGIN/")),
        )
        assertNull(webView.loadedUrl)
    }

    @Test
    fun `renderer death hands the dying WebView and crash flag to the recovery callback`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        var recovered: WebView? = null
        var reportedCrash: Boolean? = null
        val client =
            client(
                onRendererGone = { view, didCrash ->
                    recovered = view
                    reportedCrash = didCrash
                },
            )

        val handled =
            client.onRenderProcessGone(
                webView,
                object : RenderProcessGoneDetail() {
                    override fun didCrash(): Boolean = true

                    override fun rendererPriorityAtExit(): Int = WebView.RENDERER_PRIORITY_IMPORTANT
                },
            )

        assertTrue(handled)
        assertEquals(webView, recovered)
        // The client must forward detail.didCrash() so the host can budget
        // recovery for real crashes distinctly from system reclaims.
        assertEquals(true, reportedCrash)
    }

    @Test
    fun `a native OIDC session takes over its auth routes on the pinned origin`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val client = client(handlesNavigation = { url -> url?.endsWith("/auth/login") == true })

        assertTrue(client.shouldOverrideUrlLoading(webView, request("$PINNED_ORIGIN/auth/login")))
        assertFalse(client.shouldOverrideUrlLoading(webView, request(PINNED_URL)))
        assertFalse(webView.stopLoadingCalled)

        client.onPageStarted(webView, "$PINNED_ORIGIN/auth/login", null)
        assertTrue(webView.stopLoadingCalled)
    }

    @Test
    fun `in-page navigations are reported to the shell`() {
        val webView = RecordingWebView(ApplicationProvider.getApplicationContext())
        val visited = mutableListOf<String?>()
        val client = client(onHistoryUpdated = { url -> visited += url })

        client.doUpdateVisitedHistory(webView, "$PINNED_ORIGIN/c/1", false)

        assertEquals(listOf<String?>("$PINNED_ORIGIN/c/1"), visited)
    }

    /** Run posted bounces (see the client's mainHandler) before asserting. */
    private fun idleMainLooper() = shadowOf(Looper.getMainLooper()).idle()

    private fun sslError(url: String) =
        SslError(
            SslError.SSL_UNTRUSTED,
            SslCertificate("host", "issuer", java.util.Date(), java.util.Date()),
            url,
        )

    private fun client(
        shouldInjectBridgeAtPageReady: Boolean = false,
        pinnedOrigin: String = PINNED_ORIGIN,
        onLoginRequired: () -> Unit = {},
        onRendererGone: (WebView, Boolean) -> Unit = { _, _ -> },
        onPageReady: (String?) -> Unit = {},
        onNavigationStarted: () -> Unit = {},
        onMainFrameHttpError: (Int) -> Unit = {},
        onMainFrameCommitted: (WebView) -> Unit = {},
        onMainFrameUnreachable: (WebView, Int, String) -> Unit = { _, _, _ -> },
        onMainFrameSslError: (WebView, String) -> Unit = { _, _ -> },
        workspaceSession: () -> DatabricksWebSession? = { null },
        onWorkspaceSessionInvalid: (Int?) -> Unit = {},
        onWorkspaceSignOut: () -> Unit = {},
        handlesNavigation: (String?) -> Boolean = { false },
        onHistoryUpdated: (String?) -> Unit = {},
    ) = OmnigentWebViewClient(
        pinnedOrigin = { pinnedOrigin },
        shouldInjectBridgeAtPageReady = { shouldInjectBridgeAtPageReady },
        onPageReady = onPageReady,
        onNavigationStarted = onNavigationStarted,
        onLoginRequired = onLoginRequired,
        onRendererGone = onRendererGone,
        onMainFrameHttpError = onMainFrameHttpError,
        onMainFrameCommitted = onMainFrameCommitted,
        onMainFrameUnreachable = onMainFrameUnreachable,
        onMainFrameSslError = onMainFrameSslError,
        workspaceSession = workspaceSession,
        onWorkspaceSessionInvalid = onWorkspaceSessionInvalid,
        onWorkspaceSignOut = onWorkspaceSignOut,
        handlesNavigation = handlesNavigation,
        onHistoryUpdated = onHistoryUpdated,
    )

    private fun workspaceSession(): DatabricksWebSession {
        val configuration =
            DatabricksOAuthConfiguration(
                "client",
                java.net.URI("https://login.databricks.com/mobile-redirect"),
            )
        return DatabricksWebSession(
            java.net.URI("$DATABRICKS_ORIGIN/omnigent?o=42"),
            emptyList(),
            setOf(DATABRICKS_ORIGIN, "https://alias.cloud.databricks.com"),
            configuration,
            "42",
        )
    }

    private fun request(
        url: String,
        hasGesture: Boolean = false,
        isForMainFrame: Boolean = true,
    ) = object : WebResourceRequest {
        override fun getUrl(): Uri = Uri.parse(url)

        override fun isForMainFrame(): Boolean = isForMainFrame

        override fun isRedirect(): Boolean = !hasGesture

        override fun hasGesture(): Boolean = hasGesture

        override fun getMethod(): String = "GET"

        override fun getRequestHeaders(): Map<String, String> = emptyMap()
    }

    private fun httpError(statusCode: Int) =
        WebResourceResponse(
            "text/html",
            "UTF-8",
            statusCode,
            "HTTP error",
            emptyMap(),
            null,
        )

    private fun transportError(
        code: Int,
        description: String = "net::ERR_CONNECTION_FAILED",
    ) = FakeWebResourceError(code, description)

    private class RecordingWebView(
        context: Context,
    ) : WebView(context) {
        val evaluatedScripts = mutableListOf<String>()
        var stopLoadingCalled = false
        var currentUrl: String? = null
        var loadedUrl: String? = null
        private var callback: ValueCallback<String>? = null

        override fun getUrl(): String? = currentUrl

        override fun loadUrl(url: String) {
            loadedUrl = url
        }

        override fun stopLoading() {
            stopLoadingCalled = true
        }

        override fun evaluateJavascript(
            script: String,
            resultCallback: ValueCallback<String>?,
        ) {
            evaluatedScripts += script
            callback = resultCallback
        }

        fun completeEvaluation() {
            callback?.onReceiveValue("null")
        }
    }

    private companion object {
        const val PINNED_ORIGIN = "https://example.com"
        const val PINNED_URL = "$PINNED_ORIGIN/app"
        const val DATABRICKS_ORIGIN = "https://myshard.cloud.databricks.com"
        const val DATABRICKS_APP_ORIGIN = "https://myapp.databricksapps.com"
        const val IDP_URL = "https://databricks.okta.com/authorize?state=abc"
    }
}
