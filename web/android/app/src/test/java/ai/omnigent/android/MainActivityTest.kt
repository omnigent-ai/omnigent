package ai.omnigent.android

import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.content.RestrictionsManager
import android.content.res.Configuration
import android.net.Uri
import android.os.Bundle
import android.os.Looper
import android.text.TextUtils
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.widget.TextView
import androidx.core.view.WindowInsetsControllerCompat
import androidx.test.core.app.ApplicationProvider
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotSame
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.shadow.api.Shadow
import org.robolectric.shadows.ShadowPopupMenu
import org.robolectric.shadows.ShadowRestrictionsManager
import java.net.URI
import java.time.Duration
import java.util.concurrent.CompletableFuture
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executor
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class MainActivityTest {
    @Before
    fun readManifestsWithoutTheNetwork() {
        MainActivity.manifestReader = { ServerManifest.BASELINE }
        MainActivity.oidcWorker = Executor { it.run() }
    }

    @After
    fun restoreManifestReader() {
        MainActivity.manifestReader = { ServerManifest.fetch(it) }
        MainActivity.oidcWorker = null
    }

    @Test
    fun `a server offering native sign-in stays covered until it has a session`() {
        MainActivity.manifestReader = {
            ServerManifest(
                1.0,
                ServerManifest.Auth(
                    ServerManifest.Mode.OIDC,
                    "__Host-ap_session",
                    listOf(OidcRedirect.REDIRECT_URI),
                ),
            )
        }
        ServerStore(
            ApplicationProvider.getApplicationContext(),
        ).connect("https://native.example.test")

        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()

        // Nothing of the server loads; a prompt blanks the page underneath.
        assertTrue(shadowOf(activity.webView()).lastLoadedUrl in setOf(null, "about:blank"))
        assertEquals(View.VISIBLE, activity.declared<View>("connectionOverlay").visibility)
        // Still renewing, or asking: a relaunch never opens the browser by itself.
        assertTrue(
            activity.declared<TextView>("connectionMessage").text.toString() in
                setOf(
                    activity.getString(R.string.oidc_signing_in),
                    "Sign in to native.example.test to continue.",
                ),
        )
    }

    @Test
    fun `switching to a server offering native sign-in stops the previous page under the cover`() {
        MainActivity.manifestReader = { url ->
            if (url.contains("native")) {
                ServerManifest(
                    1.0,
                    ServerManifest.Auth(
                        ServerManifest.Mode.OIDC,
                        "__Host-ap_session",
                        listOf(OidcRedirect.REDIRECT_URI),
                    ),
                )
            } else {
                ServerManifest.BASELINE
            }
        }
        val context = ApplicationProvider.getApplicationContext<Context>()
        ServerStore(context).connect("https://native.example.test")
        val activity = launch()
        assertEquals("https://example.com", shadowOf(activity.webView()).lastLoadedUrl)

        activity.invoke(
            "onSwitchServerRequested",
            arrayOf(String::class.java),
            "https://native.example.test",
        )

        assertEquals("about:blank", shadowOf(activity.webView()).lastLoadedUrl)
        assertEquals(View.VISIBLE, activity.declared<View>("connectionOverlay").visibility)
    }

    @Test
    fun `a server without native sign-in loads at once, uncovered`() {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")

        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()

        assertEquals("https://example.com", shadowOf(activity.webView()).lastLoadedUrl)
        assertEquals(View.GONE, activity.declared<View>("connectionOverlay").visibility)
    }

    @Test
    fun `main-frame http error opens server selection once and finishes`() {
        val activity = launch()
        val webView = activity.webView()
        val request = request("https://example.com/app")
        val response = httpError(503)
        val activityShadow = shadowOf(activity)
        activityShadow.clearNextStartedActivities()

        webView.webViewClient.onReceivedHttpError(webView, request, response)

        assertEquals(
            ConnectActivity::class.java.name,
            activityShadow.nextStartedActivity.component?.className,
        )
        assertTrue(activity.isFinishing)

        webView.webViewClient.onReceivedHttpError(webView, request, response)

        assertNull(activityShadow.nextStartedActivity)
    }

    @Test
    fun `http error after activity starts finishing does not reopen connect`() {
        val activity = launch()
        val webView = activity.webView()
        val activityShadow = shadowOf(activity)
        activityShadow.clearNextStartedActivities()
        activity.finish()

        webView.webViewClient.onReceivedHttpError(
            webView,
            request("https://example.com/app"),
            httpError(503),
        )

        assertNull(activityShadow.nextStartedActivity)
    }

    @Test
    fun `workspace without WebView profile support fails closed before WebView load`() {
        val workspace = "https://dbc-123.cloud.databricks.com/omnigent?o=42"
        ServerStore(ApplicationProvider.getApplicationContext()).connect(workspace)

        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()

        assertTrue(activity.isFinishing)
        val setup = shadowOf(activity).nextStartedActivity
        assertEquals(ConnectActivity::class.java.name, setup.component!!.className)
        assertEquals(workspace, setup.getStringExtra(ConnectActivity.EXTRA_SERVER_URL))
        // Robolectric's WebView has no multi-profile support for workspace cookies.
        val error = setup.getStringExtra(ConnectActivity.EXTRA_ERROR)!!
        assertTrue(error.contains("Update Android System WebView"))
    }

    @Test
    fun `a repeated generic root immediately reveals the switcher`() {
        val activity = launch()
        val webView = activity.webView()
        val root = "https://databricks.com/"
        activity.setDeclared("pinnedOrigin", "https://databricks.com")

        webView.webViewClient.onPageStarted(webView, root, null)
        webView.webViewClient.doUpdateVisitedHistory(webView, root, false)
        assertEquals(View.GONE, activity.switchButton().visibility)
        shadowOf(Looper.getMainLooper()).idle()
        assertEquals("https://databricks.com/omnigent", shadowOf(webView).lastLoadedUrl)
        webView.webViewClient.onPageStarted(webView, root, null)
        webView.webViewClient.doUpdateVisitedHistory(webView, root, false)

        assertEquals(View.VISIBLE, activity.switchButton().visibility)
    }

    @Test
    fun `eligible root recovery reloads the remembered non-root page once`() {
        val activity = launch()
        val webView = activity.webView()
        val origin = "https://databricks.com"
        val root = "$origin/?o=42"
        val page = URI("$origin/omnigent?o=42")
        val remembered = URI("$origin/omnigent/c/abc?o=42")
        val configuration =
            DatabricksOAuthConfiguration("client", URI("https://login.databricks.com/redirect"))
        val scope = DatabricksCredentialScope.from(page, configuration)
        val context = DatabricksWebContext(configuration, scope, page)
        val session = DatabricksWebSession(page, emptyList(), setOf(origin), configuration, "42")
        val tokens =
            DatabricksOAuthTokens(
                "access",
                "refresh",
                Long.MAX_VALUE,
                DatabricksOAuthIssuer(URI("$origin/oidc")),
            )
        val store =
            object : DatabricksCredentialStorage {
                override fun load(scope: DatabricksCredentialScope) = tokens

                override fun save(
                    scope: DatabricksCredentialScope,
                    tokens: DatabricksOAuthTokens,
                ) {
                    error("Unexpected credential write")
                }

                override fun delete(scope: DatabricksCredentialScope) {
                    error("Unexpected credential deletion")
                }
            }
        val backend =
            object : WebProfileBackend {
                private var cookie: String? = null

                override fun setAcceptCookie(accept: Boolean) = Unit

                override fun removeAllCookies(callback: (Boolean) -> Unit) {
                    cookie = null
                    callback(true)
                }

                override fun setCookie(
                    url: String,
                    value: String,
                    callback: (Boolean) -> Unit,
                ) {
                    cookie = value.substringBefore(';')
                    callback(true)
                }

                override fun getCookie(url: String): String? = cookie

                override fun flushCookies() = Unit

                override fun clearWebStorage() = Unit
            }
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val requestedPages = CopyOnWriteArrayList<URI>()
        val cookie =
            SessionCookie(
                "DBAUTH",
                "session",
                "databricks.com",
                "/",
                true,
                true,
                true,
                -1,
                URI("$origin/auth/session/create"),
                "DBAUTH=session; Path=/; Secure; HttpOnly",
            )
        val coordinator =
            DatabricksWorkspaceCoordinator(
                activity.applicationContext,
                DatabricksTokenManager(store),
                DatabricksSessionCreating { recovery, _ ->
                    requestedPages.add(recovery.pageUri)
                    entered.countDown()
                    check(release.await(10, TimeUnit.SECONDS)) { "Recovery was not released" }
                    DatabricksWebSession(
                        recovery.pageUri,
                        listOf(cookie),
                        setOf(origin),
                        configuration,
                        "42",
                    )
                },
                Executors.newSingleThreadExecutor(),
            )
        activity.setDeclared("pinnedOrigin", origin)
        activity.setDeclared("workspaceContext", context)
        activity.setDeclared("workspaceSession", session)
        activity.setDeclared("workspaceProfile", DatabricksWebProfile(context.profileName, backend))
        activity.setDeclared("workspaceCoordinator", coordinator)
        activity.setDeclared("lastWorkspacePageUri", remembered)
        val activityShadow = shadowOf(activity)
        activityShadow.clearNextStartedActivities()

        try {
            webView.loadUrl(root)
            webView.webViewClient.onPageStarted(webView, root, null)
            webView.webViewClient.doUpdateVisitedHistory(webView, root, false)
            shadowOf(Looper.getMainLooper()).idle()
            assertEquals(page.toString(), shadowOf(webView).lastLoadedUrl)

            webView.loadUrl(root)
            assertEquals(root, webView.url)
            webView.webViewClient.onPageStarted(webView, root, null)
            val attempt =
                activity.declared<CompletableFuture<DatabricksWebSession>>("workspaceFuture")
            webView.webViewClient.doUpdateVisitedHistory(webView, root, false)
            webView.webViewClient.doUpdateVisitedHistory(webView, root, false)
            val currentAttempt =
                activity.declared<CompletableFuture<DatabricksWebSession>>("workspaceFuture")
            assertSame(attempt, currentAttempt)
            assertEquals(View.GONE, activity.switchButton().visibility)
            assertNull(activityShadow.nextStartedActivity)
            assertTrue(entered.await(5, TimeUnit.SECONDS))
            assertEquals(listOf(remembered), requestedPages)

            release.countDown()
            for (attemptNumber in 0 until 1000) {
                shadowOf(Looper.getMainLooper()).idle()
                if (attempt.isCompletedExceptionally ||
                    (attempt.isDone && shadowOf(webView).lastLoadedUrl == remembered.toString())
                ) {
                    break
                }
                Thread.sleep(5)
            }
            assertTrue(attempt.isDone)
            assertEquals(remembered, attempt.get(1, TimeUnit.SECONDS).pageUri)
            assertEquals(remembered.toString(), shadowOf(webView).lastLoadedUrl)
            assertEquals(listOf(remembered), requestedPages)
            assertNull(activityShadow.nextStartedActivity)
            assertFalse(activity.isFinishing)
        } finally {
            release.countDown()
            coordinator.shutdown()
        }
    }

    @Test
    fun `an exhausted workspace root recovery returns to setup`() {
        val activity = launch()
        val webView = activity.webView()
        val origin = "https://databricks.com"
        val page = URI("$origin/omnigent?o=42")
        val configuration =
            DatabricksOAuthConfiguration("client", URI("https://login.databricks.com/redirect"))
        val scope = DatabricksCredentialScope.from(page, configuration)
        val context = DatabricksWebContext(configuration, scope, page)
        val session = DatabricksWebSession(page, emptyList(), setOf(origin), configuration, "42")
        val backend =
            object : WebProfileBackend {
                override fun setAcceptCookie(accept: Boolean) {
                    error("Unexpected profile access")
                }

                override fun removeAllCookies(callback: (Boolean) -> Unit) {
                    error("Unexpected profile access")
                }

                override fun setCookie(
                    url: String,
                    value: String,
                    callback: (Boolean) -> Unit,
                ) {
                    error("Unexpected profile access")
                }

                override fun getCookie(url: String): String? = error("Unexpected profile access")

                override fun flushCookies() {
                    error("Unexpected profile access")
                }

                override fun clearWebStorage() {
                    error("Unexpected profile access")
                }
            }
        activity.setDeclared("pinnedOrigin", origin)
        activity.setDeclared("workspaceContext", context)
        activity.setDeclared("workspaceSession", session)
        activity.setDeclared("workspaceProfile", DatabricksWebProfile(context.profileName, backend))
        assertTrue(activity.declared<DatabricksRecoveryPolicy>("workspaceRecoveryPolicy").begin())
        val activityShadow = shadowOf(activity)
        activityShadow.clearNextStartedActivities()

        webView.webViewClient.onPageStarted(webView, "$origin/?o=42", null)
        webView.webViewClient.doUpdateVisitedHistory(webView, "$origin/?o=42", false)
        assertFalse(activity.isFinishing)
        shadowOf(Looper.getMainLooper()).idle()
        assertEquals("$origin/omnigent?o=42", shadowOf(webView).lastLoadedUrl)
        webView.webViewClient.onPageStarted(webView, "$origin/?o=42", null)
        webView.webViewClient.doUpdateVisitedHistory(webView, "$origin/?o=42", false)
        webView.webViewClient.onReceivedHttpError(
            webView,
            request("$origin/omnigent?o=42"),
            httpError(403),
        )
        activity.invoke(
            "returnToSetup",
            arrayOf(String::class.java, String::class.java),
            origin,
            "Already returning",
        )

        assertTrue(activity.isFinishing)
        val setup = activityShadow.nextStartedActivity
        assertEquals(ConnectActivity::class.java.name, setup.component?.className)
        assertEquals(
            activity.getString(R.string.oauth_recovery_exhausted),
            setup.getStringExtra(ConnectActivity.EXTRA_ERROR),
        )
        assertNull(activityShadow.nextStartedActivity)
    }

    @Test
    fun `webview leaves algorithmic darkening disabled`() {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")
        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()

        assertFalse(activity.webView().settings.isAlgorithmicDarkeningAllowed)
    }

    @Test
    @Config(qualifiers = "notnight")
    fun `light configuration uses dark status bar icons`() {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")
        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()
        val insetsController =
            WindowInsetsControllerCompat(activity.window, activity.window.decorView)

        assertTrue(insetsController.isAppearanceLightStatusBars)
        assertTrue(insetsController.isAppearanceLightNavigationBars)
    }

    @Test
    @Config(qualifiers = "night")
    fun `dark configuration uses light status bar icons`() {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")
        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()
        val insetsController =
            WindowInsetsControllerCompat(activity.window, activity.window.decorView)

        assertFalse(insetsController.isAppearanceLightStatusBars)
        assertFalse(insetsController.isAppearanceLightNavigationBars)
    }

    @Test
    fun `configuration change updates system bar icon polarity`() {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")
        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()
        val insetsController =
            WindowInsetsControllerCompat(activity.window, activity.window.decorView)

        val darkConfiguration =
            Configuration(activity.resources.configuration).apply {
                uiMode =
                    (uiMode and Configuration.UI_MODE_NIGHT_MASK.inv()) or
                    Configuration.UI_MODE_NIGHT_YES
            }
        activity.onConfigurationChanged(darkConfiguration)
        assertFalse(insetsController.isAppearanceLightStatusBars)
        assertFalse(insetsController.isAppearanceLightNavigationBars)

        val lightConfiguration =
            Configuration(activity.resources.configuration).apply {
                uiMode =
                    (uiMode and Configuration.UI_MODE_NIGHT_MASK.inv()) or
                    Configuration.UI_MODE_NIGHT_NO
            }
        activity.onConfigurationChanged(lightConfiguration)
        assertTrue(insetsController.isAppearanceLightStatusBars)
        assertTrue(insetsController.isAppearanceLightNavigationBars)
    }

    @Test
    fun `navigation hides the server pill until the watchdog expires`() {
        val activity = launch()
        val webView = activity.webView()
        val pill = activity.switchButton()

        webView.webViewClient.onPageStarted(webView, "https://example.com/app", null)
        assertEquals(View.GONE, pill.visibility)

        shadowOf(Looper.getMainLooper()).idleFor(Duration.ofSeconds(7))
        assertEquals(View.VISIBLE, pill.visibility)
    }

    @Test
    fun `picker requests cancel the watchdog and hide a visible fallback`() {
        val activity = launch()
        val webView = activity.webView()

        webView.webViewClient.onPageStarted(webView, "https://example.com/app", null)
        activity.requestServerPicker(rendersReload = false)
        shadowOf(Looper.getMainLooper()).idleFor(Duration.ofSeconds(7))
        assertEquals(View.GONE, activity.switchButton().visibility)

        webView.webViewClient.onPageStarted(webView, "https://example.com/app", null)
        shadowOf(Looper.getMainLooper()).idleFor(Duration.ofSeconds(7))
        assertEquals(View.VISIBLE, activity.switchButton().visibility)

        activity.requestServerPicker()

        assertEquals(View.GONE, activity.switchButton().visibility)
        val script = shadowOf(webView).lastEvaluatedJavascript.orEmpty()
        assertTrue(script.contains("__omnigentNativeEmitServerPicker"))
        assertTrue(script.contains("currentOrigin") && script.contains("example.com"))
        // Only a server whose sign-in the shell owns offers "Sign out of <server>".
        assertTrue(script.contains("\"canSignOut\":false"))
        assertTrue(script.contains("\"offersReload\":true"))
    }

    @Test
    fun `a shell-owned OIDC sign-in keeps the pill only where its native menu has faults`() {
        val activity = launch()
        val webView = activity.webView()
        activity.connectOidc("https://example.com")
        webView.webViewClient.onPageStarted(webView, "https://example.com/app", null)
        val expected = if (OidcAuthDebugMenu.IS_AVAILABLE) View.VISIBLE else View.GONE

        for (rendersReload in listOf(false, true)) {
            activity.requestServerPicker(rendersReload)
            assertEquals(expected, activity.switchButton().visibility)
        }
        val script = shadowOf(webView).lastEvaluatedJavascript.orEmpty()
        assertTrue(script.contains("\"canSignOut\":true"))
    }

    @Test
    fun `the pill hides for a workspace only when its picker renders Reload in a release build`() {
        fun keeps(
            workspace: Boolean,
            oidc: Boolean,
            reload: Boolean,
            debug: Boolean,
        ) = keepsServerPill(
            workspace = workspace,
            shellOwnsOidcSignIn = oidc,
            pickerRendersReload = reload,
            debugBuild = debug,
        )
        // Release builds: a workspace's picker with Reload replaces the pill.
        assertTrue(keeps(workspace = true, oidc = false, reload = false, debug = false))
        assertFalse(keeps(workspace = true, oidc = false, reload = true, debug = false))
        // Debug builds keep it for the native menu's sign-in faults.
        assertTrue(keeps(workspace = true, oidc = false, reload = true, debug = true))
        // Without a workspace, nothing changes: only the OIDC debug faults keep it.
        for (debug in listOf(false, true)) {
            assertFalse(keeps(workspace = false, oidc = false, reload = false, debug = debug))
            assertEquals(
                OidcAuthDebugMenu.IS_AVAILABLE,
                keeps(workspace = false, oidc = true, reload = true, debug = debug),
            )
        }
    }

    @Test
    fun `a Databricks workspace session keeps the pill until its picker renders Reload`() {
        val activity = launch()
        val webView = activity.webView()
        val origin = "https://databricks.com"
        val page = URI("$origin/omnigent?o=42")
        val configuration =
            DatabricksOAuthConfiguration("client", URI("https://login.databricks.com/redirect"))
        activity.setDeclared(
            "workspaceSession",
            DatabricksWebSession(page, emptyList(), setOf(origin), configuration, "42"),
        )
        activity.setDeclared("pinnedOrigin", origin)
        ServerStore(ApplicationProvider.getApplicationContext()).connect(page.toString())

        webView.webViewClient.onPageStarted(webView, page.toString(), null)
        // An older page's picker has no Reload, so the pill keeps it reachable.
        activity.requestServerPicker(rendersReload = false)
        assertEquals(View.VISIBLE, activity.switchButton().visibility)

        activity.requestServerPicker()
        shadowOf(Looper.getMainLooper()).idleFor(Duration.ofSeconds(7))

        // Debug builds keep it for the native menu's sign-in faults.
        assertEquals(
            if (BuildConfig.DEBUG) View.VISIBLE else View.GONE,
            activity.switchButton().visibility,
        )
        val script = shadowOf(webView).lastEvaluatedJavascript.orEmpty()

        fun pickedServer() =
            JSONObject(
                shadowOf(webView)
                    .lastEvaluatedJavascript
                    .orEmpty()
                    .substringAfter("EmitServerPicker(")
                    .substringBeforeLast(");"),
            ).getString("currentServer")
        // The workspace selector tells this server apart from others on its host.
        assertEquals(page.toString(), pickedServer())
        assertTrue(script.contains("\"canSignOut\":true"))

        // Sign-in that landed on another host still names the server the user picked.
        activity.setDeclared("pinnedOrigin", "https://landing.example.test")
        activity.requestServerPicker()
        assertEquals(page.toString(), pickedServer())
    }

    @Test
    fun `sign-out the shell can't perform answers the page false`() {
        val activity = launch()
        val webView = activity.webView()

        activity.invoke("onSignOutOfServerRequested")

        assertEquals(
            "window.__omnigentNativeEmitSignOutResult && window.__omnigentNativeEmitSignOutResult(false);",
            shadowOf(webView).lastEvaluatedJavascript,
        )
        assertFalse(activity.isFinishing)
    }

    @Test
    fun `server menu items above the server entries are never treated as servers`() {
        val activity = launch()
        activity.invoke(
            "showServerSwitcherMenu",
            arrayOf(View::class.java),
            activity.switchButton(),
        )
        val popup = ShadowPopupMenu.getLatestPopupMenu()
        val listener = shadowOf(popup).onMenuItemClickListener

        // The debug submenus use ids far above the server entries.
        val debugRoot = popup.menu.add(3, 20_100, 0, "Debug Authentication")

        assertFalse(listener.onMenuItemClick(debugRoot))
        assertEquals(
            "https://example.com",
            ServerStore(ApplicationProvider.getApplicationContext()).currentServerUrl(),
        )
    }

    @Test
    fun `server switches accept only picker-offered URLs`() {
        val context = ApplicationProvider.getApplicationContext<Context>()
        ServerStore(context).connect("https://second.example.test")
        val activity = launch()

        activity.invoke(
            "onSwitchServerRequested",
            arrayOf(String::class.java),
            "https://unlisted.example.test",
        )
        assertEquals("https://example.com", ServerStore(context).currentServerUrl())

        activity.invoke(
            "onSwitchServerRequested",
            arrayOf(String::class.java),
            "https://second.example.test",
        )
        assertEquals("https://second.example.test", ServerStore(context).currentServerUrl())
        assertEquals("https://second.example.test", shadowOf(activity.webView()).lastLoadedUrl)
    }

    // The hand-off a link makes: the store already names the link's server, and the intent
    // carries the conversation.
    @Test
    fun `a link's conversation opens in the page already open on its server`() {
        val activity = launch()
        val webView = activity.webView()
        webView.webViewClient.onPageFinished(webView, "https://example.com/")

        activity.invoke("onNewIntent", arrayOf(Intent::class.java), conversationIntent("/c/abc"))

        assertEquals("https://example.com", shadowOf(webView).lastLoadedUrl)
        assertEquals(activationScript("/c/abc"), shadowOf(webView).lastEvaluatedJavascript)
    }

    @Test
    fun `a link that starts the app opens its conversation once the page has loaded`() {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")
        val activity =
            Robolectric
                .buildActivity(MainActivity::class.java, conversationIntent("/c/abc"))
                .setup()
                .get()
        val webView = activity.webView()

        // The page is asked for the server, not the conversation: the page's router opens it.
        assertEquals("https://example.com", shadowOf(webView).lastLoadedUrl)
        assertEquals("/c/abc", activity.declared<String?>("pendingNavigatePath"))

        webView.webViewClient.onPageFinished(webView, "https://example.com/")

        assertNull(activity.declared<String?>("pendingNavigatePath"))
    }

    // The old server's page must never be told to open a conversation that belongs to the new one.
    @Test
    fun `a link to another server opens its conversation once that server's page has loaded`() {
        val context = ApplicationProvider.getApplicationContext<Context>()
        val activity = launch()
        val webView = activity.webView()
        webView.webViewClient.onPageFinished(webView, "https://example.com/")
        val before = shadowOf(webView).lastEvaluatedJavascript

        ServerStore(context).connect("https://second.example.test")
        activity.invoke("onNewIntent", arrayOf(Intent::class.java), conversationIntent("/c/abc"))

        assertEquals("https://second.example.test", shadowOf(webView).lastLoadedUrl)
        assertEquals(before, shadowOf(webView).lastEvaluatedJavascript)
        assertEquals("/c/abc", activity.declared<String?>("pendingNavigatePath"))

        // A load of the old server that finishes late is not the page the link meant.
        webView.webViewClient.onPageFinished(webView, "https://example.com/")
        assertEquals("/c/abc", activity.declared<String?>("pendingNavigatePath"))

        webView.webViewClient.onPageFinished(webView, "https://second.example.test/")

        // Handed over; the test above shows what the page is sent.
        assertNull(activity.declared<String?>("pendingNavigatePath"))
    }

    private fun conversationIntent(path: String) =
        Intent(
            ApplicationProvider.getApplicationContext<Context>(),
            MainActivity::class.java,
        ).putExtra(NativeNotificationManager.EXTRA_NAVIGATE_PATH, path)

    private fun activationScript(path: String) =
        "window.__omnigentNativeEmitNotificationActivated && " +
            "window.__omnigentNativeEmitNotificationActivated(\"$path\");"

    @Test
    fun `server pill tracks the container width and truncates in the middle`() {
        val activity = launch()
        val pill = activity.switchButton() as TextView
        val container = pill.parent as ViewGroup
        val density = activity.resources.displayMetrics.density

        container.layout(0, 0, (300 * density).toInt(), (800 * density).toInt())
        assertEquals((120 * density).toInt(), pill.maxWidth)

        container.layout(0, 0, (400 * density).toInt(), (800 * density).toInt())
        assertEquals((152 * density).toInt(), pill.maxWidth)

        container.layout(0, 0, (500 * density).toInt(), (800 * density).toInt())
        assertEquals((172 * density).toInt(), pill.maxWidth)
        assertEquals(TextUtils.TruncateAt.MIDDLE, pill.ellipsize)
    }

    @Test
    fun `renderer death swaps in a fresh WebView and reloads the server`() {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")
        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()
        val dead = activity.webView()
        val container = dead.parent as ViewGroup

        val handled = dead.webViewClient.onRenderProcessGone(dead, rendererGone())

        assertTrue(handled)
        val replacement = activity.webView()
        assertNotSame(dead, replacement)
        assertSame(container, replacement.parent)
        assertEquals("https://example.com", shadowOf(replacement).lastLoadedUrl)
    }

    @Test
    fun `a late renderer-death report for a replaced WebView is ignored`() {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")
        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()
        val first = activity.webView()
        first.webViewClient.onRenderProcessGone(first, rendererGone())
        val replacement = activity.webView()

        // The stale report names the WebView that was already torn down.
        replacement.webViewClient.onRenderProcessGone(first, rendererGone())

        assertSame(replacement, activity.webView())
        assertFalse(shadowOf(replacement).wasDestroyCalled())
    }

    @Test
    fun `renderer death reloads the last route, not the server root`() {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")
        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()
        val dead = activity.webView()
        // The user was on a deep same-origin route when the renderer died;
        // getUrl() reports the last-committed URL, which survives the death.
        dead.loadUrl("https://example.com/chat/abc123")

        dead.webViewClient.onRenderProcessGone(dead, rendererGone())

        // The rebuilt WebView returns to the route, not the landing page.
        assertEquals(
            "https://example.com/chat/abc123",
            shadowOf(activity.webView()).lastLoadedUrl,
        )
    }

    @Test
    fun `a foreign last URL falls back to the server root on recovery`() {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")
        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()
        val dead = activity.webView()
        // A foreign / error origin must not be restored into — reload the server.
        dead.loadUrl("https://accounts.google.com/o/oauth2/v2/auth")

        dead.webViewClient.onRenderProcessGone(dead, rendererGone())

        assertEquals("https://example.com", shadowOf(activity.webView()).lastLoadedUrl)
    }

    @Test
    fun `a renderer crash loop stops auto-reloading but still rebuilds a live WebView`() {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")
        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()

        // MAX_RENDERER_CRASHES + 1 clustered crashes. Each still rebuilds (manual
        // recovery reuses the webView field, so the corpse can't stay); the loop
        // is broken by what loads, not by refusing to rebuild.
        var dead = activity.webView()
        repeat(4) {
            dead.loadUrl("https://example.com/chat/loops")
            val container = dead.parent as ViewGroup
            dead.webViewClient.onRenderProcessGone(dead, rendererGone(crashed = true))
            val rebuilt = activity.webView()
            // Every death — even the over-budget one — yields a fresh, attached,
            // non-destroyed WebView, so manual recovery always has a live target.
            assertNotSame(dead, rebuilt)
            assertSame(container, rebuilt.parent)
            assertFalse(shadowOf(rebuilt).wasDestroyCalled())
            dead = rebuilt
        }

        // Over budget: the live WebView shows the offline recovery page (no route
        // reload), so the crash loop can't continue while recovery stays possible.
        assertTrue(
            "over-budget recovery must load the local error page, not the route",
            shadowOf(dead).lastLoadDataWithBaseURL?.data?.contains("Reload") == true,
        )
    }

    @Test
    fun `a load-then-crash loop still trips the budget despite successful page loads`() {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")
        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()

        // Common crash shape: page loads fine, then crashes seconds later. A
        // page-load reset would clear the budget each cycle and never trip; the
        // gap-based budget must accumulate these clustered crashes.
        var dead = activity.webView()
        repeat(4) {
            dead.loadUrl("https://example.com/chat/heavy")
            // Simulate the successful load that precedes each crash.
            dead.webViewClient.onPageFinished(dead, "https://example.com/chat/heavy")
            dead.webViewClient.onRenderProcessGone(dead, rendererGone(crashed = true))
            dead = activity.webView()
        }

        // The 4th crash exceeded the budget even though every cycle had a healthy
        // load in between: the recovery page is shown, breaking the loop.
        assertTrue(
            "load-then-crash loop must still trip the budget",
            shadowOf(dead).lastLoadDataWithBaseURL?.data?.contains("Reload") == true,
        )
    }

    @Test
    fun `system reclaims never exhaust the crash budget`() {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")
        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()

        // Far more than MAX_RENDERER_CRASHES, but all system reclaims
        // (didCrash=false): each must recover, none counts against the budget.
        repeat(6) {
            val live = activity.webView()
            live.webViewClient.onRenderProcessGone(live, rendererGone(crashed = false))
        }
        val latest = activity.webView()

        latest.webViewClient.onRenderProcessGone(latest, rendererGone(crashed = false))
        assertNotSame(latest, activity.webView())
    }

    private fun rendererGone(crashed: Boolean = false) =
        object : RenderProcessGoneDetail() {
            override fun didCrash(): Boolean = crashed

            override fun rendererPriorityAtExit(): Int = WebView.RENDERER_PRIORITY_IMPORTANT
        }

    private fun request(url: String) =
        object : WebResourceRequest {
            override fun getUrl(): Uri = Uri.parse(url)

            override fun isForMainFrame(): Boolean = true

            override fun isRedirect(): Boolean = false

            override fun hasGesture(): Boolean = false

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

    @Test
    fun `a managed preset never overrides the server the user picked`() {
        val context = ApplicationProvider.getApplicationContext<Context>()
        ServerStore(context).connect("https://example.com")
        val manager = context.getSystemService(RestrictionsManager::class.java)
        Shadow
            .extract<ShadowRestrictionsManager>(manager)
            .setApplicationRestrictions(
                Bundle().apply {
                    putString(ManagedConfig.KEY_SERVER_URLS, "https://managed.example.com")
                },
            )

        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()

        assertEquals("https://example.com", shadowOf(activity.webView()).lastLoadedUrl)
    }

    @Test
    fun `pinned page load binds an accounts-mode WebView login and clears prior account state`() {
        val context = ApplicationProvider.getApplicationContext<Context>()
        val origin = "https://example.com"
        val tokenB = jwt("user-b")
        val store = seedPriorAccount(context, origin)
        CookieManager.getInstance().setCookie(origin, "__Host-ap_session=$tokenB")

        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()
        activity.invokePageReady("$origin/")

        assertEquals(sessionAccountIdentity(origin, tokenB), store.lastAccountIdentity())
        assertTrue(store.load().isEmpty())
        val systemNotifications = context.getSystemService(NotificationManager::class.java)
        assertEquals(0, shadowOf(systemNotifications).size())
    }

    @Test
    fun `pinned login page unbinds an accounts-mode WebView logout`() {
        val context = ApplicationProvider.getApplicationContext<Context>()
        val origin = "https://example.com"
        CookieManager.getInstance().removeAllCookies(null)
        val store = seedPriorAccount(context, origin)

        val activity = Robolectric.buildActivity(MainActivity::class.java).setup().get()
        activity.invokePageReady("$origin/login")

        assertNull(store.lastAccountIdentity())
        assertTrue(store.load().isEmpty())
        val systemNotifications = context.getSystemService(NotificationManager::class.java)
        assertEquals(0, shadowOf(systemNotifications).size())
    }

    /**
     * Seed the store + notifications with a prior account "user-a" (bound,
     * a persisted snapshot, and a leftover per-session notification), returning
     * the store the account-transition tests then assert against.
     */
    private fun seedPriorAccount(
        context: Context,
        origin: String,
    ): SessionSnapshotStore {
        ServerStore(context).connect(origin)
        val store = SessionSnapshotStore(context)
        val accountA = sessionAccountIdentity(origin, jwt("user-a"))
        store.bindAccount(accountA) {}
        assertTrue(
            store.saveIfCurrentAccount(
                mapOf("conv_a" to SessionSnapshot("running", 0)),
                store.generation(),
                accountA,
            ),
        )
        NativeNotificationManager(context).notify("A", "finished", "/c/conv_a", tag = "conv_a")
        return store
    }

    private fun MainActivity.webView(): WebView =
        MainActivity::class
            .java
            .getDeclaredField("webView")
            .apply { isAccessible = true }
            .get(this) as WebView

    private fun launch(): MainActivity {
        ServerStore(ApplicationProvider.getApplicationContext()).connect("https://example.com")
        return Robolectric.buildActivity(MainActivity::class.java).setup().get()
    }

    @Suppress("UNCHECKED_CAST")
    private fun <T> MainActivity.declared(name: String): T =
        MainActivity::class
            .java
            .getDeclaredField(name)
            .apply { isAccessible = true }
            .get(this) as T

    private fun MainActivity.setDeclared(
        name: String,
        value: Any?,
    ) {
        MainActivity::class
            .java
            .getDeclaredField(name)
            .apply { isAccessible = true }
            .set(this, value)
    }

    /** Install a native OIDC connection, as a completed sign-in would. */
    private fun MainActivity.connectOidc(serverUrl: String) {
        val controller =
            MainActivity::class
                .java
                .getDeclaredMethod("oidcController")
                .apply { isAccessible = true }
                .invoke(this)
        OidcSessionController::class
            .java
            .getDeclaredField("connection")
            .apply { isAccessible = true }
            .set(controller, OidcConnection(serverUrl, "omnigent_session"))
    }

    private fun MainActivity.switchButton(): View =
        MainActivity::class
            .java
            .getDeclaredField("switchButton")
            .apply { isAccessible = true }
            .get(this) as View

    private fun MainActivity.requestServerPicker(rendersReload: Boolean = true) =
        invoke("onServerPickerRequested", arrayOf(Boolean::class.java), rendersReload)

    private fun MainActivity.invoke(
        name: String,
        parameterTypes: Array<Class<*>> = emptyArray(),
        vararg args: Any,
    ) {
        MainActivity::class
            .java
            .getDeclaredMethod(name, *parameterTypes)
            .apply { isAccessible = true }
            .invoke(this, *args)
    }

    private fun MainActivity.invokePageReady(url: String) {
        MainActivity::class
            .java
            .getDeclaredMethod("onPageReady", String::class.java)
            .apply { isAccessible = true }
            .invoke(this, url)
    }

    private fun jwt(subject: String): String = TestJwt.forSubject(subject)
}
