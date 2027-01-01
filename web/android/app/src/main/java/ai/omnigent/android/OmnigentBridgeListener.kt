package ai.omnigent.android

import android.net.Uri
import android.webkit.WebView
import androidx.appcompat.app.AppCompatDelegate
import androidx.webkit.JavaScriptReplyProxy
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewCompat
import org.json.JSONObject

/**
 * The single web -> native bridge, installed via
 * `WebViewCompat.addWebMessageListener` with an origin allowlist of just the
 * pinned server. Unlike `addJavascriptInterface`, the injected object
 * (`window.`[JS_OBJECT_NAME]`)` is delivered ONLY to frames whose origin
 * matches the allowlist, so a sandboxed / opaque agent-HTML iframe never
 * receives it. We additionally drop non-main-frame messages — together the
 * structural equivalent of the iOS `isMainFrame` + frame-origin check that a
 * raw `addJavascriptInterface` bridge cannot express.
 *
 * [BlobSaver] offloads writes to its own worker.
 */
class OmnigentBridgeListener(
    private val notifications: NativeNotificationManager,
    private val blobSaver: BlobSaver,
    /** Web asks for the picker payload and reports which actions it can show. */
    private val onServerPickerRequested: (
        rendersReload: Boolean,
        rendersDebugActions: Boolean,
    ) -> Unit = { _, _ -> },
    /** Web asked to re-point the shell at a picker-offered server URL. */
    private val onSwitchServer: (String) -> Unit = {},
    /** Web asked to open the shell's "connect to server" setup page. */
    private val onOpenServerSetup: () -> Unit = {},
    /** Present only for a natively authenticated workspace bridge. */
    private val onSignOut: (() -> Unit)? = null,
    /** Web asked to sign the server out; the shell answers whether it took over. */
    private val onSignOutOfServer: () -> Unit = {},
    /** Web picked a debug authentication fault the picker payload offered. */
    private val onAuthDebugAction: (Int) -> Unit = {},
) : WebViewCompat.WebMessageListener {
    override fun onPostMessage(
        view: WebView,
        message: WebMessageCompat,
        sourceOrigin: Uri,
        isMainFrame: Boolean,
        replyProxy: JavaScriptReplyProxy,
    ) {
        if (!isMainFrame) return // origin allowlist already gates; defense in depth.
        val data = message.data ?: return
        handle(data)
    }

    /** Parse and dispatch one bridge message; malformed input is dropped. */
    internal fun handle(data: String) {
        val json =
            try {
                JSONObject(data)
            } catch (_: Throwable) {
                return
            }

        when (json.optString("method")) {
            "setColorScheme" -> {
                when (json.optString("scheme")) {
                    "light" -> {
                        AppCompatDelegate.setDefaultNightMode(
                            AppCompatDelegate.MODE_NIGHT_NO,
                        )
                    }

                    "dark" -> {
                        AppCompatDelegate.setDefaultNightMode(
                            AppCompatDelegate.MODE_NIGHT_YES,
                        )
                    }

                    "system" -> {
                        AppCompatDelegate.setDefaultNightMode(
                            AppCompatDelegate.MODE_NIGHT_FOLLOW_SYSTEM,
                        )
                    }
                }
            }

            "setBadgeCount" -> {
                notifications.setBadgeCount(
                    count = json.optInt("count", 0),
                    navigatePath = json.optString("navigatePath").ifEmpty { null },
                    title = json.optString("title").ifEmpty { null },
                    body = json.optString("body").ifEmpty { null },
                )
            }

            "notify" -> {
                val params = json.optJSONObject("params") ?: return
                val title = params.optString("title").ifEmpty { return }
                notifications.notify(
                    title = title,
                    body = params.optString("body").ifEmpty { null },
                    navigatePath = params.optString("navigatePath").ifEmpty { null },
                )
            }

            "blobBase64" -> {
                blobSaver.save(
                    base64 = json.optString("base64").ifEmpty { return },
                    mimeType = json.optString("mimeType").ifEmpty { "application/octet-stream" },
                    suggestedName = json.optString("name"),
                )
            }

            // Server-selection protocol, mirroring the iOS picker bridge.
            "requestServerPicker" -> {
                onServerPickerRequested(
                    json.opt("rendersReload") == true,
                    json.opt("rendersDebugActions") == true,
                )
            }

            "switchServer" -> {
                onSwitchServer(json.optString("url").ifEmpty { return })
            }

            "openServerSetup" -> {
                onOpenServerSetup()
            }

            "signOut" -> {
                onSignOut?.invoke()
            }

            "signOutOfServer" -> {
                onSignOutOfServer()
            }

            "runAuthDebugAction" -> {
                val id = json.opt("id") as? Int ?: return
                onAuthDebugAction(id)
            }
        }
    }

    companion object {
        /** Name of the injected transport object as seen from page JS. */
        const val JS_OBJECT_NAME = "omnigentNativeBridge"
    }
}
