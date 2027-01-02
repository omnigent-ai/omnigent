package ai.omnigent.android

import android.Manifest
import android.annotation.SuppressLint
import android.app.DownloadManager
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.text.TextUtils
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.MimeTypeMap
import android.webkit.PermissionRequest
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebView
import android.widget.Button
import android.widget.FrameLayout
import android.widget.PopupMenu
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.annotation.VisibleForTesting
import androidx.appcompat.app.AppCompatActivity
import androidx.browser.auth.AuthTabIntent
import androidx.browser.customtabs.CustomTabsIntent
import androidx.core.content.ContextCompat
import androidx.core.content.getSystemService
import androidx.core.graphics.Insets
import androidx.core.view.MenuCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.webkit.ScriptHandler
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.net.URI
import java.util.concurrent.CompletableFuture
import java.util.concurrent.Executor
import java.util.concurrent.Executors

/**
 * True when [newServerUrl] isn't the server already open. An open workspace is matched by
 * identity (origin and `o`), since its page may have landed on an alias origin.
 */
internal fun isServerChange(
    newServerUrl: String,
    pinnedOrigin: String?,
    workspace: DatabricksWebContext?,
): Boolean =
    if (workspace != null) {
        !workspace.isSameWorkspace(newServerUrl)
    } else {
        originOf(newServerUrl).let { it != null && it != pinnedOrigin }
    }

/**
 * Whether the floating server pill stays up once the page's sidebar picker loads: for a
 * workspace whose picker lacks Reload, and in debug builds for the native menu's sign-in
 * faults (workspace, or an OIDC sign-in the shell owns).
 */
internal fun keepsServerPill(
    workspace: Boolean,
    shellOwnsOidcSignIn: Boolean,
    pickerRendersReload: Boolean,
    debugBuild: Boolean = BuildConfig.DEBUG,
): Boolean =
    (workspace && (debugBuild || !pickerRendersReload)) ||
        (OidcAuthDebugMenu.IS_AVAILABLE && shellOwnsOidcSignIn)

/**
 * The single WebView host. Mirrors the iOS `WebShellView` + `OmnigentWebView`:
 * loads the server-served SPA, installs the `window.omnigentNative` bridge, and
 * wires the native capabilities the web layer expects.
 *
 * Server URL comes from [ServerStore]; when none is set yet, launch routes to
 * [ConnectActivity] first. Sidebar edge-swipe is intentionally absent (README).
 */
class MainActivity : AppCompatActivity() {
    private lateinit var webView: WebView
    private lateinit var notifications: NativeNotificationManager
    private lateinit var blobSaver: BlobSaver

    // Legacy ticket sign-in for OIDC servers whose manifest lacks this app's native redirect.
    // Deprecated: removal targeted for Android 0.3.0.
    private val oidcLoginManager = OidcLoginManager()
    private val oidcAuthLauncher =
        AuthTabIntent.registerActivityResultLauncher(this, ::handleOidcAuthResult)
    private val oidcExecutor = Executors.newCachedThreadPool()
    private var oidcSession: OidcSessionController? = null
    private val mainHandler = Handler(Looper.getMainLooper())
    private var databricksLoginManager: DatabricksLoginManager? = null
    private val callbackHandoff by lazy {
        OAuthCallbackHandoff(applicationContext)
    }
    private var ignoreNextAuthTabCancellation = false
    private val databricksAuthExecutor = Executors.newSingleThreadExecutor()
    private val workspaceSessionProbe = WorkspaceSessionProbe()
    private val databricksAuthLauncher =
        AuthTabIntent.registerActivityResultLauncher(this, ::handleDatabricksAuthResult)
    private var workspaceCoordinator: DatabricksWorkspaceCoordinator? = null
    private var workspaceTokens: DatabricksTokenManager? = null
    private var workspaceSignOuts: DatabricksSignOutManager? = null
    private var workspaceContext: DatabricksWebContext? = null
    private var pendingRecoveryContext: DatabricksWebContext? = null
    private var lastWorkspacePageUri: URI? = null
    private val workspaceRecoveryPolicy = DatabricksRecoveryPolicy()
    private var workspaceProfile: DatabricksWebProfile? = null
    private var workspaceSession: DatabricksWebSession? = null
    private var workspaceFuture: CompletableFuture<DatabricksWebSession>? = null
    private var workspaceGeneration = 0
    private lateinit var connectionOverlay: ConnectionStatusView
    private var connectionStatus: ConnectionStatus? = null
    private var retryRoute: String? = null
    private var slowConnection: Runnable? = null
    private var pinnedOrigin: String? = null

    // Bridge-dependent work deferred until the page (and its injected emit
    // callbacks) exist — see onPageReady.
    private var pendingNavigatePath: String? = null
    private var lastInsets: Insets? = null
    private var pageLoaded = false
    private var bridgeTransportInstalled = false
    private var bridgeScriptHandler: ScriptHandler? = null
    private var loginAttempts = 0 // capped browser-login retries; reset in onPageReady
    private var historyCleared = false // drop pre-auth/login-redirect history once

    // Renderer-crash budget: crashes chained closer than RENDERER_CRASH_WINDOW_MS
    // count toward a give-up threshold, so a reliably-crashing page can't loop
    // forever. lastRendererCrashAt is the last crash's wall-clock time (the gap).
    private var rendererCrashes = 0
    private var lastRendererCrashAt = 0L

    // Hidden while the current page provides the sidebar picker. A watchdog
    // restores the native recovery path for old or broken web builds.
    private lateinit var switchButton: TextView
    private val revealSwitcherFallback = Runnable { switchButton.visibility = View.VISIBLE }

    // WebChromeClient affordances that need Activity-scoped result launchers.
    // Transient by design: rotation is covered by configChanges (no recreation),
    // so the only loss is the process-death case (killed while the picker /
    // permission dialog is foreground) — the re-delivered result finds a null
    // field and the fresh page simply has no pending input. No hang or crash.
    private var pendingFileCallback: ValueCallback<Array<Uri>>? = null
    private var pendingMicRequest: PermissionRequest? = null
    private var httpErrorRecoveryStarted = false

    private val requestNotifications =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
            // Denied: notify() no-ops when notifications are disabled and the
            // web layer keeps working without OS toasts. Granted: replay the
            // badge the web layer may have computed (and deduped) while the
            // permission dialog was still open — its post was silently dropped.
            if (granted) notifications.replayBadge()
        }

    private val requestMic =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
            val request = pendingMicRequest
            pendingMicRequest = null
            if (granted && request != null) {
                request.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
            } else {
                request?.deny()
            }
        }

    private val pickFiles =
        registerForActivityResult(ActivityResultContracts.OpenMultipleDocuments()) { uris ->
            val callback = pendingFileCallback
            pendingFileCallback = null
            callback?.onReceiveValue(uris.toTypedArray())
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        setTheme(R.style.Theme_Omnigent)
        super.onCreate(savedInstanceState)

        // Edge-to-edge: the WebView spans system bars; insets are pushed to CSS
        // below. Display-cutout handling is set in the manifest theme.
        WindowCompat.setDecorFitsSystemWindows(window, false)

        val store = ServerStore(this)
        if (!store.hasServer()) {
            // No server configured yet — send the user to the connect screen first.
            startActivity(Intent(this, ConnectActivity::class.java))
            finish()
            return
        }
        val serverUrl = store.currentServerUrl()
        val resolvedContext = runCatching { DatabricksWebContext.resolve(URI(serverUrl)) }
        if (resolvedContext.isFailure) {
            returnToSetup(serverUrl, resolvedContext.exceptionOrNull()?.message)
            return
        }
        workspaceContext = resolvedContext.getOrNull()
        workspaceProfile =
            workspaceContext?.let { context ->
                try {
                    DatabricksWebProfile.open(context)
                } catch (error: Throwable) {
                    returnToSetup(serverUrl, error.message)
                    return
                }
            }
        workspaceContext?.let { context ->
            val tokens = DatabricksTokenManager.shared(applicationContext)
            val signOuts = DatabricksSignOutManager(applicationContext, tokens)
            // Killed mid sign-out, after its cleanup began but before the selection was cleared.
            if (signOuts.resumeInterrupted(context, workspaceProfile!!)) {
                returnToSetup(context.pageUri.toString(), null)
                return
            }
            workspaceTokens = tokens
            workspaceSignOuts = signOuts
            workspaceCoordinator = DatabricksWorkspaceCoordinator(applicationContext, tokens)
        }
        pinnedOrigin = originOf(serverUrl)

        // Application context for the long-lived helpers so the WebView's bridge
        // reference chain can't pin this Activity.
        notifications = NativeNotificationManager(applicationContext)
        blobSaver = BlobSaver(applicationContext)

        // Capture (don't replay yet) a notification tap that cold-started us.
        pendingNavigatePath = navigatePathOf(intent)

        if (BuildConfig.DEBUG) WebView.setWebContentsDebuggingEnabled(true) // chrome://inspect

        webView = buildWebView(workspaceProfile)
        // Wrap the WebView in a FrameLayout so the floating server-switcher
        // pill can sit on top of it. The pill uses the app's brand palette
        // (values/values-night colors.xml) so it adapts to light/dark mode.
        val container = FrameLayout(this)
        container.addView(webView)
        val dp = resources.displayMetrics.density
        switchButton =
            TextView(this).apply {
                text = hostLabelOf(serverUrl)
                background =
                    ContextCompat.getDrawable(this@MainActivity, R.drawable.bg_floating_switch)
                setTextColor(ContextCompat.getColor(this@MainActivity, R.color.brand_foreground))
                textSize = 12f
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.MIDDLE
                visibility = View.GONE
                setPadding((12 * dp).toInt(), (6 * dp).toInt(), (12 * dp).toInt(), (6 * dp).toInt())
                elevation = 6 * dp
                isClickable = true
                isFocusable = true
                setOnClickListener { showServerSwitcherMenu(it) }
            }
        updateServerSwitcherWidth(resources.displayMetrics.widthPixels)
        switchButton.layoutParams =
            FrameLayout
                .LayoutParams(
                    FrameLayout.LayoutParams.WRAP_CONTENT,
                    FrameLayout.LayoutParams.WRAP_CONTENT,
                    Gravity.TOP or Gravity.CENTER_HORIZONTAL,
                ).apply {
                    // Initial position below the status bar; corrected by the
                    // insets listener once system bar insets are measured.
                    topMargin = (8 * dp).toInt()
                }
        container.addView(switchButton)
        connectionOverlay = ConnectionStatusView(this, ::handleStatusAction)
        connectionOverlay.visibility = View.GONE
        container.addView(connectionOverlay)
        container.addOnLayoutChangeListener { _, left, _, right, _, oldLeft, _, oldRight, _ ->
            if (right - left != oldRight - oldLeft) updateServerSwitcherWidth(right - left)
        }
        setContentView(container)
        applySystemBarContrast()
        installBridge()

        attachInsetsListener(webView)
        onBackPressedDispatcher.addCallback(
            this,
            object : OnBackPressedCallback(true) {
                override fun handleOnBackPressed() {
                    if (connectionOverlay.isHiding) return
                    connectionStatus?.let { status ->
                        if (status.presentation().cancel) cancelConnection() else finish()
                        return
                    }
                    // Ask the page to dismiss an open overlay first (drawer/dialog);
                    // only navigate WebView history / leave the app if there was
                    // nothing to dismiss. evaluateJavascript's result is JSON, so a
                    // true return arrives as the string "true".
                    //
                    // This callback always consumes Back, but the JS round-trip is
                    // async and its callback is silently dropped if the renderer is
                    // gone (OOM-killed / hung) — which would strand the user with a
                    // dead Back. So race a timeout fallback: whichever of the JS
                    // result or the timer fires first navigates, the other no-ops.
                    // Both run on the main thread, so the plain flag needs no lock.
                    var acted = false
                    // If the host is already going away when a late callback/timer
                    // fires, don't touch the (possibly destroyed) WebView.
                    val navigate = {
                        if (!isDestroyed && !isFinishing && ::webView.isInitialized) {
                            if (webView.canGoBack()) webView.goBack() else finish()
                        }
                    }
                    val fallback =
                        Runnable {
                            if (!acted) {
                                acted = true
                                navigate()
                            }
                        }
                    webView.postDelayed(fallback, BACK_FALLBACK_MS)
                    webView.evaluateJavascript(
                        "!!(window.__omnigentNativeHandleBack && window.__omnigentNativeHandleBack())",
                    ) { handled ->
                        if (!acted) {
                            acted = true
                            webView.removeCallbacks(fallback)
                            if (handled != "true") navigate()
                        }
                    }
                }
            },
        )

        ensureNotificationPermission()
        val userInitiated =
            UserConnectRequests.consume(
                intent.getStringExtra(EXTRA_CONNECT_REQUEST),
            )
        val context = workspaceContext
        val profile = workspaceProfile
        val callback = intent.getBooleanExtra(OAuthCallbackActivity.EXTRA_OAUTH_CALLBACK, false)
        if (context != null && profile != null) {
            beginWorkspaceConnection(context, profile, allowInteractive = userInitiated)
        } else if (!(callback && resumesOidcSignIn(serverUrl))) {
            connectServer(serverUrl, interactive = userInitiated)
        }
    }

    /** Picks up a sign-in the callback receiver finished while no shell was running. */
    private fun resumesOidcSignIn(serverUrl: String): Boolean =
        serverAuthentication(originOf(serverUrl)) == ServerAuthentication.OIDC &&
            oidcController().resumeHandedOffSignIn()

    /**
     * Loads a server that isn't a Databricks workspace. Servers that offer this app native OIDC
     * sign-in in their manifest are signed in before the page loads; the rest load as before.
     */
    private fun connectServer(
        serverUrl: String,
        interactive: Boolean,
    ) {
        if (serverAuthentication(originOf(serverUrl)) != ServerAuthentication.OIDC) {
            oidcSession?.stop()
            showStatus(ConnectionStatus.Connecting(statusHost()))
            loadShellPage(retryRoute?.takeIf { originOf(it) == pinnedOrigin } ?: serverUrl)
            retryRoute = null
            return
        }
        // A page left running under the cover keeps calling its server and could start a
        // sign-in of its own; the session's page loads fresh once it is ready.
        if (webView.url != null) loadShellPage(BLANK_PAGE)
        oidcController().connect(serverUrl, interactive)
    }

    private fun loadShellPage(url: String) {
        beginShellLoad(url)
        webView.loadUrl(url)
    }

    private fun beginShellLoad(url: String?) {
        (webView.webViewClient as OmnigentWebViewClient).beginShellLoad(url)
    }

    private fun oidcController(): OidcSessionController =
        oidcSession ?: OidcSessionController(
            host = OidcHost(),
            credentials = OidcCredentials.shared(applicationContext),
            cookies = DefaultProfileCookieJar,
            io = oidcWorker ?: oidcExecutor,
            main = { task -> runOnUiThread(task) },
            scheduler = { delayMillis, task ->
                val runnable = Runnable(task)
                mainHandler.postDelayed(runnable, delayMillis)
                val cancel: () -> Unit = { mainHandler.removeCallbacks(runnable) }
                cancel
            },
            fetchManifest = manifestReader,
        ).also { oidcSession = it }

    private fun handleOidcAuthResult(result: AuthTabIntent.AuthResult) {
        val session = oidcSession ?: return
        when (result.resultCode) {
            AuthTabIntent.RESULT_OK -> {
                val callback =
                    result.resultUri?.toString()?.let {
                        runCatching {
                            URI(
                                it,
                            )
                        }.getOrNull()
                    }
                if (callback ==
                    null
                ) {
                    session.onBrowserFailed()
                } else {
                    session.onBrowserCallback(callback)
                }
            }

            AuthTabIntent.RESULT_CANCELED -> {
                if (ignoreNextAuthTabCancellation || callbackHandoff.isInProgress()) {
                    ignoreNextAuthTabCancellation = false
                    return
                }
                session.onBrowserClosed()
            }

            else -> {
                session.onBrowserFailed()
            }
        }
    }

    /** Presents the native OIDC session's progress and outcomes. */
    private inner class OidcHost : OidcSessionController.Host {
        override fun showProgress(progress: OidcSessionController.Progress) {
            showStatus(
                when (progress) {
                    OidcSessionController.Progress.CONNECTING -> {
                        ConnectionStatus.Connecting(
                            statusHost(),
                        )
                    }

                    OidcSessionController.Progress.SIGNING_IN -> {
                        ConnectionStatus.SigningIn(
                            statusHost(),
                        )
                    }

                    OidcSessionController.Progress.COMPLETING -> {
                        ConnectionStatus.CompletingSignIn(
                            statusHost(),
                            false,
                        )
                    }
                },
            )
        }

        override fun showSignInRequired(message: String) {
            // The signed-out page under the prompt would keep asking to sign in.
            loadShellPage(BLANK_PAGE)
            showStatus(ConnectionStatus.SignInRequired(statusHost(), message, false))
        }

        override fun showServerUnreachable(error: Throwable) {
            showUnreachable(failureClassName(error))
        }

        override fun loadWithoutNativeSignIn(url: String) = loadPage(url)

        override fun loadPage(url: String) {
            // Back must not walk into the blank or signed-out pages before this one.
            historyCleared = false
            val destination = retryRoute?.takeIf { originOf(it) == pinnedOrigin } ?: url
            retryRoute = null
            val connecting = ConnectionStatus.Connecting(statusHost())
            if (connectionStatus != connecting &&
                connectionStatus !is ConnectionStatus.ConnectingSlow
            ) {
                showStatus(connecting)
            }
            loadShellPage(destination)
        }

        override fun reloadPage(url: String) {
            loadShellPage(url)
        }

        override fun returnToSetup(message: String?) {
            this@MainActivity.returnToSetup(
                ServerStore(this@MainActivity).currentServerUrl(),
                message,
            )
        }

        override fun launchSignIn(
            serverUrl: String,
            cookieName: String,
        ): Boolean =
            OidcSignInLauncher(OidcCredentials.shared(applicationContext), callbackHandoff)
                .start(oidcAuthLauncher, serverUrl, cookieName)

        override fun signedOut(message: String) = returnToSetup(message)
    }

    private fun handleDatabricksAuthResult(result: AuthTabIntent.AuthResult) {
        val context = pendingRecoveryContext ?: workspaceContext ?: return
        val profile = workspaceProfile ?: return
        val manager =
            try {
                databricksLoginManager ?: DatabricksLoginManager(applicationContext).also {
                    databricksLoginManager = it
                }
            } catch (error: Throwable) {
                returnToSetup(context.pageUri.toString(), error.message)
                return
            }
        when (result.resultCode) {
            AuthTabIntent.RESULT_CANCELED -> {
                if (ignoreNextAuthTabCancellation || callbackHandoff.isInProgress()) {
                    ignoreNextAuthTabCancellation = false
                    return
                }
                manager.cancel()
                cancelWorkspaceConnection()
            }

            AuthTabIntent.RESULT_OK -> {
                val callback =
                    result.resultUri?.toString()?.let {
                        runCatching {
                            URI(
                                it,
                            )
                        }.getOrNull()
                    }
                if (callback == null) {
                    manager.cancel()
                    returnToSetup(
                        context.pageUri.toString(),
                        getString(R.string.oauth_verification_failed),
                    )
                    return
                }
                val generation = ++workspaceGeneration
                showStatus(ConnectionStatus.CompletingSignIn(statusHost(), true))
                databricksAuthExecutor.execute {
                    val error = runCatching { manager.complete(callback) }.exceptionOrNull()
                    runOnUiThread {
                        if (generation != workspaceGeneration || isFinishing || isDestroyed) {
                            return@runOnUiThread
                        }
                        if (error == null) {
                            beginWorkspaceConnection(context, profile, allowInteractive = false)
                        } else {
                            returnToSetup(context.pageUri.toString(), error.message)
                        }
                    }
                }
            }

            AuthTabIntent.RESULT_VERIFICATION_FAILED,
            AuthTabIntent.RESULT_VERIFICATION_TIMED_OUT,
            AuthTabIntent.RESULT_UNKNOWN_CODE,
            -> {
                manager.cancel()
                returnToSetup(
                    context.pageUri.toString(),
                    getString(R.string.oauth_verification_failed),
                )
            }

            else -> {
                manager.cancel()
                returnToSetup(
                    context.pageUri.toString(),
                    getString(R.string.oauth_verification_failed),
                )
            }
        }
    }

    private fun beginWorkspaceConnection(
        context: DatabricksWebContext,
        profile: DatabricksWebProfile,
        allowInteractive: Boolean,
    ) {
        val generation = ++workspaceGeneration
        showStatus(ConnectionStatus.WorkspaceConnecting(statusHost()))
        val future = workspaceCoordinator!!.prepare(context, profile)
        workspaceFuture = future
        future.whenComplete { session, rawError ->
            runOnUiThread {
                if (generation != workspaceGeneration || isFinishing ||
                    isDestroyed
                ) {
                    return@runOnUiThread
                }
                val error = unwrapCompletionError(rawError)
                if (error == null && session != null) {
                    workspaceSession = session
                    pendingRecoveryContext = null
                    lastWorkspacePageUri = session.pageUri
                    pinnedOrigin = originOf(session.pageUri.toString())
                    removeBridge()
                    installBridge()
                    (webView.webViewClient as? OmnigentWebViewClient)?.resetWorkspaceRootBounce()
                    loadShellPage(session.pageUri.toString())
                    return@runOnUiThread
                }
                if (error is DatabricksSessionException.ReauthenticationRequired) {
                    if (allowInteractive) {
                        beginInteractiveWorkspaceSignIn(context, profile)
                    } else {
                        pendingRecoveryContext = context
                        showStatus(ConnectionStatus.SignInRequired(statusHost(), null, true))
                    }
                    return@runOnUiThread
                }
                when (error) {
                    is DatabricksSessionException.NetworkUnavailable -> {
                        showUnreachable("NetworkUnavailable")
                    }

                    else -> {
                        showStatus(
                            ConnectionStatus.WorkspaceFailure(
                                statusHost(),
                                error?.message.orEmpty(),
                                failureDetails(failureClassName(error)),
                            ),
                        )
                    }
                }
            }
        }
    }

    private fun beginInteractiveWorkspaceSignIn(
        context: DatabricksWebContext,
        profile: DatabricksWebProfile,
    ) {
        val generation = ++workspaceGeneration
        pendingRecoveryContext = context
        showStatus(ConnectionStatus.AuthTabHandoff(statusHost()))
        profile.clear().whenComplete { _, rawError ->
            runOnUiThread {
                if (generation != workspaceGeneration || isFinishing ||
                    isDestroyed
                ) {
                    return@runOnUiThread
                }
                val error = unwrapCompletionError(rawError)
                if (error != null) {
                    returnToSetup(context.pageUri.toString(), error.message)
                    return@runOnUiThread
                }
                try {
                    val manager = DatabricksLoginManager(applicationContext)
                    databricksLoginManager = manager
                    if (!manager.start(databricksAuthLauncher, context.pageUri)) {
                        returnToSetup(
                            context.pageUri.toString(),
                            getString(R.string.oauth_browser_unavailable),
                        )
                    }
                } catch (failure: Throwable) {
                    returnToSetup(context.pageUri.toString(), failure.message)
                }
            }
        }
    }

    private fun statusHost(): String = pinnedOrigin?.let(::hostLabelOf).orEmpty()

    private fun failureDetails(error: String): ConnectionFailureDetails =
        ConnectionFailureDetails(pinnedOrigin.orEmpty(), error, System.currentTimeMillis())

    private fun showStatus(status: ConnectionStatus) {
        connectionStatus = status
        connectionOverlay.show(status)
        webView.importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO_HIDE_DESCENDANTS
        slowConnection?.let(mainHandler::removeCallbacks)
        slowConnection = null
        if (status is ConnectionStatus.Connecting) {
            val runnable =
                Runnable {
                    if (connectionStatus == status) {
                        showStatus(ConnectionStatus.ConnectingSlow(status.host))
                    }
                }
            slowConnection = runnable
            mainHandler.postDelayed(runnable, 10_000L)
        }
    }

    private fun hideStatus() {
        slowConnection?.let(mainHandler::removeCallbacks)
        slowConnection = null
        connectionStatus = null
        val hidingOverlay = connectionOverlay
        hidingOverlay.hide {
            if (connectionOverlay === hidingOverlay && connectionStatus == null) {
                webView.importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_AUTO
            }
        }
    }

    private fun showUnreachable(
        error: String,
        tls: Boolean = false,
    ) {
        if (isFinishing || isDestroyed) return
        val network = getSystemService<ConnectivityManager>()
        val validated =
            network
                ?.activeNetwork
                ?.let(network::getNetworkCapabilities)
                ?.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED) == true
        val kind = unreachableKind(validated, tls)
        showStatus(ConnectionStatus.ServerUnreachable(statusHost(), kind, failureDetails(error)))
    }

    private fun handleStatusAction(action: StatusAction) {
        if (connectionStatus == null || connectionOverlay.isHiding) return
        when (action) {
            StatusAction.CANCEL -> {
                cancelConnection()
            }

            StatusAction.SIGN_IN -> {
                val context = pendingRecoveryContext ?: workspaceContext
                val profile = workspaceProfile
                if (context != null &&
                    profile != null
                ) {
                    beginInteractiveWorkspaceSignIn(context, profile)
                } else {
                    oidcSession?.signIn()
                }
            }

            StatusAction.RETRY -> {
                retryRoute = webView.url?.takeIf { originOf(it) == pinnedOrigin }
                    ?: lastWorkspacePageUri?.toString()?.takeIf { originOf(it) == pinnedOrigin }
                rendererCrashes = 0
                val context = workspaceContext
                val profile = workspaceProfile
                if (context != null && profile != null) {
                    val destination =
                        retryRoute?.let {
                            runCatching {
                                context.navigatingTo(
                                    URI(it),
                                )
                            }.getOrNull()
                        }
                            ?: context
                    beginWorkspaceConnection(destination, profile, allowInteractive = true)
                } else {
                    connectServer(ServerStore(this).currentServerUrl(), interactive = true)
                }
            }

            StatusAction.CHANGE_SERVER -> {
                returnToSetup(ServerStore(this).currentServerUrl(), null)
            }

            StatusAction.HOW_TO_UPDATE -> {
                val origin = pinnedOrigin ?: return
                runCatching {
                    CustomTabsIntent.Builder().build().launchUrl(
                        this,
                        Uri.parse("$origin/auth/cli-upgrade"),
                    )
                }
            }

            StatusAction.NONE -> {
                Unit
            }
        }
    }

    private fun cancelConnection() {
        val session = oidcSession
        if (workspaceContext == null &&
            session != null
        ) {
            session.cancel()
        } else {
            cancelWorkspaceConnection()
        }
    }

    private fun cancelWorkspaceConnection() {
        workspaceGeneration++
        workspaceFuture?.cancel(true)
        databricksLoginManager?.cancel()
        returnToSetup(workspaceContext?.pageUri?.toString(), null)
    }

    private fun handleWorkspaceSessionInvalid(status: Int?) {
        if (isFinishing || isDestroyed) return
        if (status == 403) {
            returnToSetup(
                workspaceContext?.pageUri?.toString(),
                getString(R.string.oauth_permission_denied),
            )
            return
        }
        val context = workspaceContext ?: return
        val profile = workspaceProfile ?: return
        val session = workspaceSession ?: return
        // The fallback is the last remembered non-root page, not necessarily the latest route.
        val page =
            runCatching {
                webView.url
                    ?.takeIf { databricksWorkspaceUiUrl(it) == null }
                    ?.let(::URI)
                    ?.let(session::navigationUri)
            }.getOrNull() ?: lastWorkspacePageUri
                ?: session.pageUri
        if (!workspaceRecoveryPolicy.begin()) {
            returnToSetup(context.pageUri.toString(), getString(R.string.oauth_recovery_exhausted))
            return
        }
        val recoveryPage = databricksWorkspaceUiUrl(page.toString())?.let(::URI) ?: page
        val recovery =
            try {
                context.navigatingTo(recoveryPage)
            } catch (error: Throwable) {
                returnToSetup(context.pageUri.toString(), error.message)
                return
            }
        workspaceSession = null
        webView.stopLoading()
        removeBridge()
        beginWorkspaceConnection(recovery, profile, allowInteractive = false)
    }

    private fun requestWorkspaceSignOut() {
        val context = workspaceContext ?: return
        val profile = workspaceProfile ?: return
        val signOuts = workspaceSignOuts ?: return
        workspaceGeneration++
        workspaceFuture?.cancel(true)
        databricksLoginManager?.cancel()
        workspaceSession = null
        webView.stopLoading()
        removeBridge()
        showStatus(ConnectionStatus.SigningOut(statusHost()))
        val cleanup = signOuts.begin(context, profile)
        val notStarted = runCatching { cleanup.getNow(null) }.exceptionOrNull()
        if (unwrapCompletionError(notStarted) is SignOutNotStartedException) {
            // Nothing was cleared: reconnect as before and let the user try again.
            Toast.makeText(this, R.string.oauth_sign_out_not_started, Toast.LENGTH_LONG).show()
            beginWorkspaceConnection(context, profile, allowInteractive = false)
            return
        }
        ServerStore(this).clearCurrent()
        cleanup.whenComplete { _, rawError ->
            runOnUiThread {
                val error = unwrapCompletionError(rawError)
                returnToSetup(
                    context.pageUri.toString(),
                    error?.let { getString(R.string.oauth_sign_out_incomplete) },
                )
            }
        }
    }

    private fun returnToSetup(
        serverUrl: String?,
        error: String?,
    ) {
        if (isFinishing || isDestroyed) return
        oidcLoginManager.cancel()
        ServerStore(this).clearCurrent()
        startActivity(
            Intent(this, ConnectActivity::class.java).apply {
                serverUrl?.let { putExtra(ConnectActivity.EXTRA_SERVER_URL, it) }
                error?.let { putExtra(ConnectActivity.EXTRA_ERROR, it) }
            },
        )
        finish()
    }

    private fun unwrapCompletionError(error: Throwable?): Throwable? {
        var current = error
        while (current is java.util.concurrent.CompletionException ||
            current is java.util.concurrent.ExecutionException
        ) {
            current = current.cause
        }
        return current
    }

    /**
     * Hide the pill for a fresh navigation and arm the liveness watchdog: if
     * the page never speaks the server-selection protocol over the bridge
     * within [SWITCHER_LIVENESS_TIMEOUT_MS] — an older web build, a login
     * redirect, or a broken page — reveal the pill so the user is never
     * stranded without a way back to server selection.
     */
    private fun armServerSwitcherWatchdog() {
        switchButton.removeCallbacks(revealSwitcherFallback)
        switchButton.visibility = View.GONE
        switchButton.postDelayed(revealSwitcherFallback, SWITCHER_LIVENESS_TIMEOUT_MS)
    }

    /** Stand the watchdog down and show the pill now (broken-page recovery). */
    private fun revealServerSwitcherNow() {
        switchButton.removeCallbacks(revealSwitcherFallback)
        switchButton.visibility = View.VISIBLE
    }

    /**
     * The web asked for the picker payload — proof the page hosts the
     * in-sidebar server picker, so selection lives there for this document.
     */
    private fun onServerPickerRequested(rendersReload: Boolean) {
        switchButton.removeCallbacks(revealSwitcherFallback)
        val keepsPill =
            keepsServerPill(
                workspace = workspaceSession != null,
                shellOwnsOidcSignIn = oidcSession?.canSignOut == true,
                pickerRendersReload = rendersReload,
            )
        switchButton.visibility = if (keepsPill) View.VISIBLE else View.GONE
        emitServerPicker()
    }

    /**
     * Answer a picker request with the current origin plus the managed and
     * recent server lists (recents that duplicate a managed origin are
     * dropped) — the payload the SPA's in-sidebar picker renders. Mirrors the
     * iOS shell's `emitServerPicker`.
     */
    private fun emitServerPicker() {
        val origin = pinnedOrigin ?: return
        val store = ServerStore(this)
        val payload =
            JSONObject()
                .put("currentOrigin", origin)
                // The server the user picked: its workspace (`?o=`), and its host if sign-in moved.
                .put("currentServer", store.currentServerUrl())
                .put("managedServers", JSONArray(store.managed.serverUrls))
                .put(
                    "recentServers",
                    JSONArray(store.recentServers().filterNot(store.managed::includes)),
                ).put("canSignOut", canSignOut())
                // No browser chrome to reload from, so the picker offers it.
                .put("offersReload", true)
        webView.evaluateJavascript(
            "window.__omnigentNativeEmitServerPicker && " +
                "window.__omnigentNativeEmitServerPicker($payload);",
            null,
        )
    }

    /**
     * Switch only to a server the picker itself offered — the same allow-list
     * gate the desktop and iOS shells apply, so page script can't steer the
     * shell to an arbitrary origin through the bridge.
     */
    private fun onSwitchServerRequested(url: String) {
        val store = ServerStore(this)
        if (url !in store.offeredServers()) return
        switchToServer(url)
    }

    private fun switchToServer(url: String) {
        val store = ServerStore(this)
        store.connect(url)
        val target = store.currentServerUrl()
        val origin = originOf(target) ?: return
        if (
            workspaceContext != null ||
            serverAuthentication(origin) == ServerAuthentication.DATABRICKS_WORKSPACE
        ) {
            setIntent(
                Intent(this, MainActivity::class.java)
                    .putExtra(EXTRA_CONNECT_REQUEST, UserConnectRequests.issue()),
            )
            recreate()
        } else {
            reloadWithNewServer(target, origin, interactive = true)
        }
    }

    /** Whether this connection's sign-in belongs to the shell, so the shell can sign it out. */
    private fun canSignOut(): Boolean = workspaceSession != null || oidcSession?.canSignOut == true

    /**
     * The sidebar picker's "Sign out of <server>": the same sign-out as the native menu. The
     * page hears whether the shell took it over before the shell navigates away.
     */
    private fun onSignOutOfServerRequested() {
        val handled = canSignOut()
        webView.evaluateJavascript(
            "window.__omnigentNativeEmitSignOutResult && window.__omnigentNativeEmitSignOutResult($handled);",
            null,
        )
        if (!handled) return
        if (workspaceSession != null) requestWorkspaceSignOut() else oidcSession?.signOut()
    }

    /** "Connect to new server…" from the sidebar picker — manual URL entry. */
    private fun onOpenServerSetupRequested() {
        startActivity(Intent(this, ConnectActivity::class.java))
    }

    private fun recoverFromMainFrameHttpError() {
        if (isFinishing || isDestroyed || httpErrorRecoveryStarted) return
        httpErrorRecoveryStarted = true
        startActivity(Intent(this, ConnectActivity::class.java))
        finish()
    }

    /** Build a WebView wired with the shell's settings, clients, and listeners. */
    @SuppressLint("SetJavaScriptEnabled")
    private fun buildWebView(profile: DatabricksWebProfile? = null): WebView =
        WebView(this).apply {
            profile?.bind(this)
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.mediaPlaybackRequiresUserGesture = false
            setBackgroundColor(ContextCompat.getColor(this@MainActivity, R.color.brand_background))

            webViewClient =
                OmnigentWebViewClient(
                    pinnedOrigin = { pinnedOrigin },
                    shouldInjectBridgeAtPageReady = {
                        bridgeTransportInstalled && bridgeScriptHandler == null
                    },
                    onPageReady = ::onPageReady,
                    onNavigationStarted = {
                        armServerSwitcherWatchdog()
                    },
                    onMainFrameCommitted = { view ->
                        if (view === webView) hideStatus()
                    },
                    onMainFrameUnreachable = { view, code, description ->
                        if (view === webView) {
                            showUnreachable(webViewErrorName(code, description))
                        }
                    },
                    onMainFrameSslError = { view, description ->
                        if (view === webView) {
                            showUnreachable(description, tls = true)
                        }
                    },
                    onLoginRequired = ::startLogin,
                    handlesNavigation = { url -> oidcSession?.handlesNavigation(url) == true },
                    onHistoryUpdated = { url -> oidcSession?.onPageVisited(url) },
                    onRendererGone = ::recoverFromRendererDeath,
                    onMainFrameHttpError = { recoverFromMainFrameHttpError() },
                    workspaceSession = { workspaceSession },
                    onWorkspaceSessionInvalid = ::handleWorkspaceSessionInvalid,
                    onWorkspaceRootExhausted = ::revealServerSwitcherNow,
                    onWorkspaceSignOut = ::requestWorkspaceSignOut,
                    bridgeScript = { NativeBridgeScript.source(workspaceSession != null) },
                )
            webChromeClient =
                OmnigentWebChromeClient(
                    onChooseFiles = ::chooseFiles,
                    onPermission = ::handlePermissionRequest,
                )
            setDownloadListener { downloadUrl, _, contentDisposition, mimeType, _ ->
                downloadFile(downloadUrl, contentDisposition, mimeType)
            }
        }

    /**
     * Measure the OS safe area and push it into the page as CSS custom
     * properties — Android WebView can't rely on `env(safe-area-inset-*)`
     * alone (unreliable < API 30 and across OEM builds). Cached so the first
     * post-load emit (in onPageReady) isn't lost to the pre-load race.
     */
    private fun attachInsetsListener(target: WebView) {
        val dp = resources.displayMetrics.density
        ViewCompat.setOnApplyWindowInsetsListener(target) { view, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            // Edge-to-edge (setDecorFitsSystemWindows=false, above) neutralizes the
            // manifest's adjustResize: the window no longer shrinks when the IME
            // opens, so bottom-anchored web content (a chat composer, a terminal
            // input) would sit BEHIND the keyboard. Resize the WebView ourselves —
            // shrink its laid-out HEIGHT by the IME inset. It must be the view
            // height (a bottom margin), not bottom padding: the CSS viewport
            // (100vh / the visual viewport that fixed/sticky content anchors to)
            // tracks the WebView's height, not its content box, so padding alone
            // wouldn't reflow the composer above the keyboard. This is the
            // adjustResize equivalent for an edge-to-edge window; the status/nav
            // bars stay CSS safe-areas so content still draws behind them.
            // Type.ime() is the real platform inset on API 30+; on 28-29 androidx
            // backfills it from adjustResize's systemWindowInsets, so the resize
            // still fires. If some pre-30 OEM reports none, the margin stays 0 and
            // we simply degrade to the old (unresized) behavior — no regression.
            (view.layoutParams as? ViewGroup.MarginLayoutParams)?.let { lp ->
                if (lp.bottomMargin != ime.bottom) {
                    lp.bottomMargin = ime.bottom
                    view.layoutParams = lp
                }
            }
            // Bottom safe-area: the nav bar when the keyboard is hidden; 0 while
            // it's up (the resize already lifts content above the keyboard, and the
            // keyboard covers the nav bar). Top/left/right are IME-independent.
            val bottom = if (ime.bottom > 0) 0 else bars.bottom
            lastInsets = Insets.of(bars.left, bars.top, bars.right, bottom)
            // Push the floating switch button below the status bar so it doesn't
            // disappear under the notch/status icons on edge-to-edge layouts.
            (switchButton.layoutParams as? FrameLayout.LayoutParams)?.let { lp ->
                lp.topMargin = bars.top + (8 * dp).toInt()
                switchButton.layoutParams = lp
            }
            emitInsets()
            insets
        }
    }

    /**
     * The WebView's renderer died; the instance can't render again, so always
     * destroy it and swap in a fresh one — otherwise the framework kills the app.
     * The crash budget only decides what the fresh view loads (the user's route,
     * or an offline recovery page over budget), never whether we rebuild, so the
     * server-switcher recovery paths always act on a live instance. In-page state
     * (composer text, scroll) is lost either way; only the route is preserved.
     *
     * @param dead The WebView whose renderer died.
     * @param didCrash True for a real crash, false for a system reclaim (which
     *   never counts against the budget).
     */
    private fun recoverFromRendererDeath(
        dead: WebView,
        didCrash: Boolean,
    ) {
        if (isDestroyed || isFinishing || !::webView.isInitialized) return
        // A late delivery for an already-replaced WebView must not tear down
        // the healthy replacement.
        if (dead !== webView) return

        val serverUrl = ServerStore(this).currentServerUrl()
        val lastUrl = dead.url
        val loopExhausted = didCrash && !withinCrashBudget()
        if (loopExhausted) authLog("renderer crash budget exhausted; showing recovery page")

        val parent = dead.parent as? ViewGroup
        val index = parent?.indexOfChild(dead) ?: 0
        parent?.removeView(dead)
        dead.destroy()

        // The bridge and page-ready state died with the WebView; reset so
        // installBridge() re-registers and the fresh document rebuilds them.
        bridgeScriptHandler = null
        bridgeTransportInstalled = false
        pageLoaded = false
        historyCleared = false

        webView = buildWebView(workspaceProfile)
        parent?.addView(webView, index)
        if (connectionStatus != null) {
            webView.importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO_HIDE_DESCENDANTS
        }
        attachInsetsListener(webView)
        installBridge()
        // A rebuilt view may miss the first inset dispatch; request one so the
        // IME resize margin isn't stale if the keyboard was up at death.
        ViewCompat.requestApplyInsets(webView)

        if (loopExhausted) {
            revealServerSwitcherNow()
            showStatus(
                ConnectionStatus.CrashRecovery(statusHost(), failureDetails("RENDERER_CRASH")),
            )
            return
        }

        // Reload the user's route; a blank or foreign URL falls back to the root.
        val reloadUrl =
            if (lastUrl != null && originOf(lastUrl) == pinnedOrigin) lastUrl else serverUrl
        loadShellPage(reloadUrl)
    }

    /**
     * Consume one unit of the crash budget, returning whether auto-reload may
     * proceed. Gap-based: the counter resets only after a gap longer than
     * [RENDERER_CRASH_WINDOW_MS], so crashes chained closer accumulate toward
     * [MAX_RENDERER_CRASHES]. Not reset on page load — a load-then-crash loop
     * loads fine every cycle, so a page-load reset would defeat the guard.
     */
    private fun withinCrashBudget(): Boolean {
        val now = System.currentTimeMillis()
        if (now - lastRendererCrashAt > RENDERER_CRASH_WINDOW_MS) {
            rendererCrashes = 0
        }
        lastRendererCrashAt = now
        rendererCrashes++
        return rendererCrashes <= MAX_RENDERER_CRASHES
    }

    override fun onResume() {
        super.onResume()
        oidcSession?.onForeground()
        val session = workspaceSession ?: return
        val profile = workspaceProfile ?: return
        val page = lastWorkspacePageUri ?: session.pageUri
        profile.sessionCookieValue(page).whenComplete { dbauth, rawError ->
            runOnUiThread {
                if (workspaceSession !== session || isFinishing || isDestroyed) return@runOnUiThread
                if (rawError != null || dbauth.isNullOrEmpty()) {
                    handleWorkspaceSessionInvalid(null)
                    return@runOnUiThread
                }
                verifyWorkspaceSession(session, page, dbauth)
            }
        }
    }

    /**
     * A cookie can outlive its server-side session, and the SPA keeps streaming
     * with a dead one, so ask the workspace whether it still accepts the session.
     * Only a rejection acts (through the same recovery as a failed load); a
     * network failure leaves the session alone.
     */
    private fun verifyWorkspaceSession(
        session: DatabricksWebSession,
        page: URI,
        dbauth: String,
    ) {
        databricksAuthExecutor.execute {
            val check = workspaceSessionProbe.check(page, dbauth)
            runOnUiThread {
                if (workspaceSession !== session || isFinishing || isDestroyed) {
                    return@runOnUiThread
                }
                if (check is WorkspaceSessionCheck.Rejected) {
                    handleWorkspaceSessionInvalid(check.status)
                }
            }
        }
    }

    override fun onStop() {
        oidcSession?.onBackground()
        super.onStop()
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        applySystemBarContrast(newConfig)
        if (::webView.isInitialized) {
            webView.setBackgroundColor(ContextCompat.getColor(this, R.color.brand_background))
            // Notify matchMedia listeners without reloading the SPA.
            webView.dispatchConfigurationChanged(newConfig)
        }
        if (::connectionOverlay.isInitialized) {
            val parent = connectionOverlay.parent as? ViewGroup
            val index = parent?.indexOfChild(connectionOverlay) ?: -1
            val expanded = connectionOverlay.detailsExpanded
            val deferredHide = connectionOverlay.pendingHideSnapshot()
            parent?.removeView(connectionOverlay)
            connectionOverlay = ConnectionStatusView(this, ::handleStatusAction)
            if (parent != null && index >= 0) parent.addView(connectionOverlay, index)
            connectionStatus?.let {
                connectionOverlay.show(
                    it,
                    immediate = true,
                    retainDetails = expanded,
                )
            }
                ?: run {
                    if (deferredHide != null) {
                        val rebuiltOverlay = connectionOverlay
                        rebuiltOverlay.restorePendingHide(deferredHide) {
                            if (connectionOverlay === rebuiltOverlay && connectionStatus == null) {
                                webView.importantForAccessibility =
                                    View.IMPORTANT_FOR_ACCESSIBILITY_AUTO
                            }
                        }
                        return
                    }
                    connectionOverlay.visibility = View.GONE
                    webView.importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_AUTO
                }
        }
    }

    /**
     * Install the web -> native bridge as an origin-allowlisted web message
     * listener (NOT addJavascriptInterface): the transport object reaches only
     * frames on the pinned origin, and [OmnigentBridgeListener] also drops
     * non-main-frame messages — so a sandboxed agent-HTML iframe can't reach it.
     * Requires WebView 88+ (the same floor as our env()/inset handling); if the
     * feature is missing the bridge is simply absent and the web layer falls back.
     */
    private fun installBridge() {
        val origin = pinnedOrigin ?: return
        val allowedOrigins = workspaceSession?.allowedOrigins ?: setOf(origin)
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) return
        try {
            WebViewCompat.addWebMessageListener(
                webView,
                OmnigentBridgeListener.JS_OBJECT_NAME,
                allowedOrigins,
                OmnigentBridgeListener(
                    notifications = notifications,
                    blobSaver = blobSaver,
                    onServerPickerRequested = ::onServerPickerRequested,
                    onSwitchServer = ::onSwitchServerRequested,
                    onOpenServerSetup = ::onOpenServerSetupRequested,
                    onSignOut = if (workspaceSession != null) ::requestWorkspaceSignOut else null,
                    onSignOutOfServer = ::onSignOutOfServerRequested,
                ),
            )
        } catch (_: IllegalArgumentException) {
            // Malformed origin rule — leave the bridge absent; the web layer falls back.
            return
        }
        bridgeTransportInstalled = true
        if (WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            try {
                bridgeScriptHandler =
                    WebViewCompat.addDocumentStartJavaScript(
                        webView,
                        NativeBridgeScript.source(workspaceSession != null),
                        allowedOrigins,
                    )
            } catch (_: IllegalArgumentException) {
                // Keep the transport; onPageFinished will inject the facade instead.
            }
        }
    }

    private fun applySystemBarContrast(configuration: Configuration = resources.configuration) {
        val isLightMode =
            configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK !=
                Configuration.UI_MODE_NIGHT_YES
        WindowInsetsControllerCompat(window, window.decorView).apply {
            isAppearanceLightStatusBars = isLightMode
            isAppearanceLightNavigationBars = isLightMode
        }
    }

    /**
     * Run the legacy ticket login flow for OIDC servers without native sign-in. Deprecated:
     * removal targeted for Android 0.3.0.
     *
     * Run the RFC 8252 login flow: authenticate in the system browser
     * (Google/passkey work there, not in a WebView), then [onSessionToken]
     * injects the session. Triggered by [OmnigentWebViewClient] when the server
     * redirects to the IdP.
     *
     * Capped retries: if injecting the session still leaves us redirected to
     * login (rejected cookie, expired token, clock skew), don't relaunch the
     * browser forever — give up after [MAX_LOGIN_ATTEMPTS]. The counter resets in
     * onPageReady once a pinned-origin page actually loads (i.e. we're past the
     * login redirect).
     */
    private fun startLogin() {
        val origin = pinnedOrigin ?: return
        // A native OIDC session renews itself; the identity provider never loads in the page.
        oidcSession?.takeIf { it.connection != null }?.let { session ->
            session.onSignInRequested()
            return
        }
        if (loginAttempts >= MAX_LOGIN_ATTEMPTS) {
            authLog("login attempts exhausted ($loginAttempts) — not retrying")
            return
        }
        // start() no-ops when a login is already in flight — a multi-hop OIDC
        // redirect can re-enter this before the first browser hand-off settles.
        // Count (and re-arm the history clear for) only a call that actually
        // launches a flow, so re-entrant redirects can't burn the retry budget
        // without ever relaunching and suppress a legitimate later retry.
        if (!oidcLoginManager.start(
                this,
                origin,
                ::onSessionToken,
                onUpdateRequired = {
                    showStatus(ConnectionStatus.UpdateRequired(statusHost()))
                },
                onBrowserOpened = {
                    showStatus(ConnectionStatus.AuthTabHandoff(statusHost()))
                },
                onTicketFailure = { error ->
                    when (error) {
                        is LegacyTicketFailure.BrowserUnavailable -> {
                            returnToSetup(
                                origin,
                                OidcSignInException.BrowserUnavailable(statusHost()).message,
                            )
                        }

                        is LegacyTicketFailure.NetworkDeadline -> {
                            showUnreachable(failureClassName(error.lastError))
                        }

                        is LegacyTicketFailure.HttpStatus -> {
                            showStatus(
                                ConnectionStatus.ServerUnreachable(
                                    statusHost(),
                                    UnreachableKind.GENERIC,
                                    failureDetails("HTTP ${error.code}"),
                                ),
                            )
                        }

                        is LegacyTicketFailure.TimedOut -> {
                            returnToSetup(origin, getString(R.string.status_sign_in_timed_out))
                        }

                        is IOException -> {
                            showUnreachable(failureClassName(error))
                        }

                        else -> {
                            returnToSetup(
                                origin,
                                OidcSignInException.SignInRefused(statusHost(), null).message,
                            )
                        }
                    }
                },
            )
        ) {
            return
        }
        loginAttempts++
        // A re-login (session expired mid-use) bounces through the IdP again,
        // leaving a stopped off-origin entry + stale pre-expiry pages on the back
        // stack. Re-arm the one-shot history clear so the next authenticated
        // page-ready purges them — otherwise Back walks into the stopped IdP entry
        // and re-pops the login browser.
        historyCleared = false
    }

    /**
     * Bridge the session from the browser into the WebView: the polled JWT is
     * exactly the session-cookie value, so set it as the cookie (the browser's
     * cookie store is isolated from the WebView's), reload authenticated, and get
     * the user back to the app.
     *
     * Foregrounding ourselves from the background (the poll completes while the
     * browser is in front) is blocked by Android's background-activity-launch
     * rules, so we both attempt a reorder-to-front (works within the grace
     * period) AND post a "tap to return" notification as the reliable path back.
     */
    private fun onSessionToken(token: String) {
        // The poll can land after the activity is gone (it ran on a background
        // thread up to 5 min) — never touch a destroyed WebView.
        if (isDestroyed || isFinishing || !::webView.isInitialized) return
        // Defense-in-depth: the token is interpolated into the cookie string, so a
        // value carrying ';' or whitespace could smuggle in cookie attributes
        // (e.g. Domain=, defeating the __Host- prefix). A real session token is an
        // HS256 JWT — three base64url segments — which never contains those, so
        // this only ever rejects a malformed/hostile value, never a valid login.
        if (!isJwtShaped(token)) {
            authLog("onSessionToken: token not JWT-shaped — rejecting")
            return
        }
        val origin = pinnedOrigin ?: return
        val secure = origin.startsWith("https://")
        // Matches the server's session_cookie_name: __Host- prefix on HTTPS.
        val name = if (secure) "__Host-ap_session" else "ap_session"
        val cookie =
            buildString {
                append(name).append('=').append(token).append("; Path=/")
                if (secure) append("; Secure")
                append("; SameSite=Lax")
            }
        val cookies = CookieManager.getInstance()
        cookies.setAcceptCookie(true)
        authLog("onSessionToken: injecting $name (token len=${token.length})")
        cookies.setCookie(origin, cookie) { accepted ->
            // setCookie's callback is async — re-check the WebView is still alive.
            if (isDestroyed || !::webView.isInitialized) return@setCookie
            authLog(
                "setCookie accepted=$accepted present=${cookies
                    .getCookie(
                        origin,
                    )?.contains(name) == true}",
            )
            // A rejected cookie means the reload would land unauthenticated,
            // bounce to login, and re-launch the browser — burning the retry
            // budget on a failure that retrying can't fix. Stay put instead.
            if (!accepted) return@setCookie
            cookies.flush()
            loadShellPage(origin)
        }
        startActivity(
            Intent(this, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_REORDER_TO_FRONT or Intent.FLAG_ACTIVITY_SINGLE_TOP),
        )
        notifications.notify(
            title = getString(R.string.signed_in_title),
            body = getString(R.string.signed_in_body),
            navigatePath = "/",
        )
    }

    /**
     * True if [token] is shaped like a JWT — three non-empty base64url segments
     * (`header.payload.signature`). base64url is `[A-Za-z0-9_-]`, so a JWT can
     * never carry the `;`, whitespace, or control chars that would let a value
     * break out of the cookie string and inject attributes.
     */
    private fun isJwtShaped(token: String): Boolean {
        val parts = token.split('.')
        if (parts.size != 3) return false
        return parts.all { part ->
            part.isNotEmpty() &&
                part.all { c ->
                    c in 'A'..'Z' || c in 'a'..'z' || c in '0'..'9' || c == '-' || c == '_'
                }
        }
    }

    /**
     * Extract a short host[:port] label from a URL for the server switcher pill.
     * Mirrors the iOS `URL.omnigentHostLabel` in `URL+Omnigent.swift`.
     */
    private fun hostLabelOf(url: String): String {
        val uri = Uri.parse(url)
        val host = uri.host ?: return url
        val port = uri.port
        val hostLabel =
            if (port != -1 &&
                !(
                    (uri.scheme?.lowercase() == "https" && port == 443) ||
                        (uri.scheme?.lowercase() == "http" && port == 80)
                )
            ) {
                "$host:$port"
            } else {
                host
            }
        val workspaceId = uri.getQueryParameters("o").singleOrNull()
        return workspaceId?.let { "$hostLabel · $it" } ?: hostLabel
    }

    override fun onDestroy() {
        // Unblock a pending file input / mic request, then release WebView + worker.
        if (::switchButton.isInitialized) switchButton.removeCallbacks(revealSwitcherFallback)
        pendingFileCallback?.onReceiveValue(null)
        pendingFileCallback = null
        pendingMicRequest?.deny()
        pendingMicRequest = null
        oidcLoginManager.shutdown()
        slowConnection?.let(mainHandler::removeCallbacks)
        oidcSession?.stop()
        oidcExecutor.shutdownNow()
        databricksAuthExecutor.shutdownNow()
        workspaceFuture?.cancel(true)
        workspaceCoordinator?.shutdown()
        if (::blobSaver.isInitialized) blobSaver.shutdown()
        if (::webView.isInitialized) {
            removeBridge()
            webView.destroy()
        }
        super.onDestroy()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)

        if (intent.getBooleanExtra(OAuthCallbackActivity.EXTRA_OAUTH_CALLBACK, false)) {
            callbackHandoff.clear()
            ignoreNextAuthTabCancellation = true
            val error = intent.getStringExtra(OAuthCallbackActivity.EXTRA_OAUTH_ERROR)
            val session = oidcSession
            if (workspaceContext == null && session != null) {
                session.onCallbackHandedOff(error)
                return
            }
            if (error != null) {
                returnToSetup(workspaceContext?.pageUri?.toString(), error)
                return
            }
            val context = pendingRecoveryContext ?: workspaceContext
            val profile = workspaceProfile
            if (context != null && profile != null) {
                beginWorkspaceConnection(context, profile, allowInteractive = false)
                return
            }
        }

        // Detect a server change: ConnectActivity re-enters us via
        // CLEAR_TOP|SINGLE_TOP after the user picks a different server. The
        // bridge is origin-allowlisted, so a server switch without re-registering
        // leaves the bridge dead for the new origin.
        val store = ServerStore(this)
        val newServerUrl = store.currentServerUrl()
        val newOrigin = originOf(newServerUrl)
        if (newOrigin != null && isServerChange(newServerUrl, pinnedOrigin, workspaceContext)) {
            if (
                workspaceContext != null ||
                serverAuthentication(newOrigin) == ServerAuthentication.DATABRICKS_WORKSPACE
            ) {
                recreate()
                return
            }
            val userInitiated =
                UserConnectRequests.consume(
                    intent.getStringExtra(EXTRA_CONNECT_REQUEST),
                )
            reloadWithNewServer(newServerUrl, newOrigin, userInitiated)
        }

        val path = navigatePathOf(intent) ?: return
        pendingNavigatePath = path
        // Replay now if the page is up; otherwise onPageReady will flush it.
        if (pageLoaded) flushPendingActivation()
    }

    /**
     * Swap to a new pinned server: remove the old bridge (allowlisted to the
     * old origin), update [pinnedOrigin], re-install the bridge for the new
     * origin, reset page state, and reload. Called from [onNewIntent] when
     * ConnectActivity returns with a different server.
     */
    private fun reloadWithNewServer(
        serverUrl: String,
        newOrigin: String,
        interactive: Boolean,
    ) {
        // Cancel any in-flight login before pinning the new origin: the poll runs
        // against the old server and its token must never land on the new origin's
        // cookie store. cancel() also resets inFlight so the new server can start
        // its own login immediately rather than waiting up to 5 minutes.
        oidcLoginManager.cancel()
        removeBridge()
        pinnedOrigin = newOrigin
        pageLoaded = false
        historyCleared = false
        loginAttempts = 0
        switchButton.text = hostLabelOf(serverUrl)
        installBridge()
        // An OIDC server's page stays covered while its manifest is read.
        connectServer(serverUrl, interactive)
    }

    private fun updateServerSwitcherWidth(containerWidthPx: Int) {
        if (containerWidthPx <= 0) return
        val density = resources.displayMetrics.density
        val containerWidthDp = containerWidthPx / density
        switchButton.maxWidth = ((containerWidthDp * 0.38f).coerceIn(120f, 172f) * density).toInt()
    }

    private fun removeBridge() {
        bridgeScriptHandler?.remove()
        bridgeScriptHandler = null
        bridgeTransportInstalled = false
        try {
            WebViewCompat.removeWebMessageListener(
                webView,
                OmnigentBridgeListener.JS_OBJECT_NAME,
            )
        } catch (_: Exception) {
            // Not registered (feature unsupported, or already removed) — no-op.
        }
    }

    /**
     * Show the server-switcher dropdown menu, mirroring the iOS `ServerSwitcher`
     * `Menu`. Lists the current server (disabled header), the other servers on
     * offer (organization presets, then recents), Reload, and Connect to New
     * Server. Tapping a server switches directly without leaving the app;
     * "Connect to New Server" opens [ConnectActivity] for manual URL entry.
     */
    private fun showServerSwitcherMenu(anchor: View) {
        val store = ServerStore(this)
        val currentUrl = store.currentServerUrl()
        val currentIdentity = serverIdentity(currentUrl)
        val otherServers = store.offeredServers().filter { serverIdentity(it) != currentIdentity }

        val popup = PopupMenu(this, anchor, Gravity.TOP)
        MenuCompat.setGroupDividerEnabled(popup.menu, true)
        popup.menu.apply {
            // Group 0: current server — disabled header.
            add(0, 0, 0, hostLabelOf(currentUrl)).isEnabled = false
            // Group 1: the other servers on offer (divider before this group).
            otherServers.forEachIndexed { i, url ->
                add(1, SERVER_ITEM_BASE + i, 0, hostLabelOf(url))
            }
            // Group 2: actions (divider before this group).
            add(2, 3, 0, getString(R.string.menu_reload))
            add(2, 4, 0, getString(R.string.menu_connect_new))
            if (workspaceSession != null) {
                add(2, 5, 0, getString(R.string.menu_sign_out_workspace))
                DatabricksAuthDebugMenu.addItems(this)
            } else if (oidcSession?.canSignOut == true) {
                add(2, 6, 0, getString(R.string.menu_sign_out))
                OidcAuthDebugMenu.addItems(this)
            }
        }
        popup.setOnMenuItemClickListener { item ->
            when (item.itemId) {
                3 -> {
                    beginShellLoad(webView.url)
                    webView.reload()
                    true
                }

                4 -> {
                    startActivity(Intent(this@MainActivity, ConnectActivity::class.java))
                    true
                }

                5 -> {
                    requestWorkspaceSignOut()
                    true
                }

                6 -> {
                    oidcSession?.signOut()
                    true
                }

                in SERVER_ITEM_BASE until SERVER_ITEM_BASE + otherServers.size -> {
                    switchToServer(otherServers[item.itemId - SERVER_ITEM_BASE])
                    true
                }

                else -> {
                    val session = oidcSession
                    if (DatabricksAuthDebugMenu.handles(item.itemId)) {
                        runAuthenticationDebugFault(item.itemId)
                        true
                    } else if (OidcAuthDebugMenu.handles(item.itemId) && session != null) {
                        OidcAuthDebugMenu.run(item.itemId, session) { message ->
                            Toast.makeText(this, message, Toast.LENGTH_LONG).show()
                        }
                        true
                    } else {
                        false
                    }
                }
            }
        }
        popup.show()
    }

    private fun runAuthenticationDebugFault(itemId: Int) {
        val tokens = workspaceTokens ?: return
        val context = workspaceContext ?: return
        val profile = workspaceProfile ?: return
        val session = workspaceSession ?: return
        DatabricksAuthDebugMenu
            .run(itemId, tokens, context, profile, session)
            .whenComplete { message, rawError ->
                runOnUiThread {
                    val error = unwrapCompletionError(rawError)
                    Toast
                        .makeText(
                            this,
                            error?.message ?: message,
                            Toast.LENGTH_LONG,
                        ).show()
                }
            }
    }

    private fun isWorkspacePage(url: String?): Boolean =
        workspaceSession?.let { session ->
            runCatching { url?.let(::URI)?.let(session::navigationUri) }.getOrNull() != null
        } == true

    private fun serverIdentity(url: String): String =
        runCatching {
            val configuration =
                workspaceContext?.configuration ?: DatabricksOAuthConfiguration.fromBuildConfig()
            DatabricksCredentialScope.from(URI(url), configuration).account
        }.getOrElse { originOf(url) ?: url }

    /** Run bridge-dependent work once a pinned-origin page has finished loading. */
    private fun onPageReady(url: String?) {
        // Only a real pinned-origin load carries the injected facade — an error
        // page (chrome-error://) or a foreign redirect must NOT drain
        // pendingNavigatePath or push insets into a page that can't consume them.
        if (!isWorkspacePage(url) && originOf(url) != pinnedOrigin) return
        // First authenticated app page: drop everything before it from the
        // back/forward list — the pre-auth root, any IdP pages, and the post-login
        // reload all bounce to login or show a blank if Back reaches them. After
        // this the SPA builds clean history.
        if (!historyCleared) {
            historyCleared = true
            webView.clearHistory()
        }
        pageLoaded = true
        workspaceSession?.takeIf { databricksWorkspaceUiUrl(url) == null }?.let { session ->
            runCatching { url?.let(::URI)?.let(session::navigationUri) }.getOrNull()?.let {
                lastWorkspacePageUri = it
                workspaceRecoveryPolicy.markReady()
            }
        }
        loginAttempts = 0 // reached a pinned-origin page — we're past the login redirect
        oidcSession?.onPageVisited(url)
        // Does NOT reset the crash budget: a load-then-crash loop fires onPageReady
        // every cycle, so resetting here would defeat withinCrashBudget()'s guard.
        flushPendingActivation()
        emitInsets()
    }

    private fun flushPendingActivation() {
        // A tap can arrive (onNewIntent) while the WebView is parked off-origin —
        // e.g. mid re-login — where the bridge facade doesn't exist, so emitting
        // would silently drop the path. Keep it pending; the next pinned-origin
        // onPageReady flushes it.
        if (!isWorkspacePage(webView.url) && originOf(webView.url) != pinnedOrigin) return
        emitNotificationActivation(pendingNavigatePath)
        pendingNavigatePath = null
    }

    private fun navigatePathOf(intent: Intent?): String? =
        intent
            ?.getStringExtra(NativeNotificationManager.EXTRA_NAVIGATE_PATH)
            ?.takeIf { it.startsWith("/") }

    private fun emitNotificationActivation(path: String?) {
        if (path == null) return
        webView.evaluateJavascript(
            "window.__omnigentNativeEmitNotificationActivated && " +
                "window.__omnigentNativeEmitNotificationActivated(${jsString(path)});",
            null,
        )
    }

    private fun emitInsets() {
        // Feed the OS safe area into the web layer two ways, because the shell
        // pins to a user-supplied server whose web build may PRE-DATE the Android
        // shell's CSS — it can't be assumed to carry the `[data-android-native]`
        // fold:
        //   1. `--omnigent-safe-top/bottom` — the app's OWN base inset vars. Every
        //      build already derives `--omnigent-inset-*` and its layout from
        //      these, defaulting them to `env(safe-area-inset-*)`, which Android
        //      WebView reports as 0. Setting them inline (highest priority)
        //      overrides that 0 everywhere the layout already reads them.
        //   2. `--omnigent-android-safe-area-*` — consumed by the shell's own
        //      `[data-android-native]` rules when the server IS up to date (folded
        //      via max() in index.css); a harmless no-op otherwise.
        // We deliberately do NOT call `__omnigentNativeEmitInsets` — that feeds the
        // iOS *floating-bar* footprints (--omnigent-native-*-bar; nativeInsets.ts
        // is a "no-op off the iOS shell"), and Android has no such bars. Routing
        // the safe area there would mis-assign it to a bar-footprint variable.
        val bars = lastInsets ?: return
        val d = resources.displayMetrics.density
        val js =
            """
            (() => {
              const s = document.documentElement.style;
              const top = '${bars.top / d}px';
              const bottom = '${bars.bottom / d}px';
              s.setProperty('--omnigent-safe-top', top);
              s.setProperty('--omnigent-safe-bottom', bottom);
              s.setProperty('--omnigent-android-safe-area-top', top);
              s.setProperty('--omnigent-android-safe-area-bottom', bottom);
              s.setProperty('--omnigent-android-safe-area-left', '${bars.left / d}px');
              s.setProperty('--omnigent-android-safe-area-right', '${bars.right / d}px');
            })();
            """.trimIndent()
        webView.evaluateJavascript(js, null)
    }

    private fun hasPermission(permission: String): Boolean =
        ContextCompat.checkSelfPermission(this, permission) == PackageManager.PERMISSION_GRANTED

    private fun ensureNotificationPermission() {
        // Notification permission is granted at install time below API 33.
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return
        if (!hasPermission(Manifest.permission.POST_NOTIFICATIONS)) {
            requestNotifications.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
    }

    /** Back [OmnigentWebChromeClient.onShowFileChooser] with a document picker. */
    private fun chooseFiles(
        callback: ValueCallback<Array<Uri>>,
        acceptTypes: Array<String>,
    ): Boolean {
        pendingFileCallback?.onReceiveValue(null) // cancel any in-flight chooser
        pendingFileCallback = callback
        // Keep MIME types as-is; resolve ".pdf"-style extension tokens to MIME so
        // the declared accept constraint isn't silently widened to */*.
        val mimeTypes =
            acceptTypes
                .mapNotNull(
                    ::mimeTypeFor,
                ).toTypedArray()
                .ifEmpty { arrayOf("*/*") }
        return try {
            pickFiles.launch(mimeTypes)
            true
        } catch (_: Throwable) {
            pendingFileCallback = null
            callback.onReceiveValue(null) // resolve the <input> rather than hang it
            true
        }
    }

    /** A web accept token (a MIME type, or a ".pdf"-style extension) -> a MIME type, or null. */
    private fun mimeTypeFor(accept: String): String? {
        val token = accept.trim()
        return when {
            token.isEmpty() -> {
                null
            }

            token.contains('/') -> {
                token
            }

            // already a MIME type / wildcard
            else -> {
                MimeTypeMap
                    .getSingleton()
                    .getMimeTypeFromExtension(token.removePrefix(".").lowercase())
            }
        }
    }

    /** Back [OmnigentWebChromeClient.onPermissionRequest] — grant mic to the pinned origin only. */
    private fun handlePermissionRequest(request: PermissionRequest) {
        val wantsAudio = request.resources.contains(PermissionRequest.RESOURCE_AUDIO_CAPTURE)
        if (!wantsAudio || originOf(request.origin?.toString()) != pinnedOrigin) {
            request.deny()
            return
        }
        if (hasPermission(Manifest.permission.RECORD_AUDIO)) {
            request.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
        } else {
            pendingMicRequest?.deny() // don't leave a prior request hanging forever
            pendingMicRequest = request
            requestMic.launch(Manifest.permission.RECORD_AUDIO)
        }
    }

    private fun downloadFile(
        url: String,
        contentDisposition: String?,
        mimeType: String?,
    ) {
        val name = URLUtil.guessFileName(url, contentDisposition, mimeType)

        // Agent-generated files arrive as blob:/data: URLs, which DownloadManager
        // can't handle — fetch them in page context and save via the blob bridge
        // (fixes omnigent-ai/omnigent#969, which the iOS shell leaves broken).
        if (url.startsWith("blob:") || url.startsWith("data:")) {
            webView.evaluateJavascript(BlobDownloadScript.fetchAsBase64(url, name), null)
            return
        }

        // Same normalization as the navigation gate: accepts odd casing
        // ("HTTPS://") and rejects non-http lookalikes ("httpfoo:"), which
        // DownloadManager.Request would otherwise throw on.
        if (!isHttpScheme(Uri.parse(url).scheme)) return
        val request =
            DownloadManager.Request(Uri.parse(url)).apply {
                setMimeType(mimeType)
                setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name)
                setNotificationVisibility(
                    DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED,
                )
            }
        getSystemService<DownloadManager>()?.enqueue(request)
    }

    companion object {
        /** Reads a server's manifest before it loads; replaced in tests. */
        @VisibleForTesting
        internal var manifestReader: (String) -> ServerManifest = { ServerManifest.fetch(it) }

        /** Runs native sign-in network work; null uses the activity's own pool. Tests only. */
        @VisibleForTesting
        internal var oidcWorker: Executor? = null

        /** Replaces a page the shell covers while it signs in, so it stops running. */
        private const val BLANK_PAGE = "about:blank"

        /** Server-menu ids of the other servers on offer; the debug submenus sit far above. */
        private const val SERVER_ITEM_BASE = 100

        /** A [UserConnectRequests] token: the user asked for this connect. */
        const val EXTRA_CONNECT_REQUEST = "ai.omnigent.android.CONNECT_REQUEST"
        private const val MAX_LOGIN_ATTEMPTS = 3

        // Back-press fallback: long enough that a healthy renderer's JS round-trip
        // (a few ms) always wins the race, short enough to not feel stuck if it
        // doesn't answer. Only the timer ever fires when the renderer is gone.
        private const val BACK_FALLBACK_MS = 600L

        // Renderer-crash budget. A handful of rebuilds absorbs transient crashes;
        // beyond that within the window it's a crash loop, so stop auto-recovering
        // rather than churn forever. Window bounds "rolling" so long-separated
        // one-off crashes never accumulate.
        private const val MAX_RENDERER_CRASHES = 3
        private const val RENDERER_CRASH_WINDOW_MS = 60_000L

        // How long after a navigation begins we wait for the page to speak the
        // server-selection protocol before revealing the pill as a recovery
        // path. Mirrors the iOS shell's bridgeLivenessTimeout.
        private const val SWITCHER_LIVENESS_TIMEOUT_MS = 6_000L
    }
}
