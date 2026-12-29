package ai.omnigent.android

import android.app.Application
import android.app.NotificationManager
import android.content.Context
import androidx.appcompat.app.AppCompatDelegate
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.shadows.ShadowNotificationManager

/**
 * Bridge JSON parsing, asserted end to end through the real
 * [NativeNotificationManager] into Robolectric's shadow notification
 * service — the same wiring [MainActivity] installs.
 */
@RunWith(RobolectricTestRunner::class)
class OmnigentBridgeListenerTest {
    private lateinit var context: Application
    private lateinit var listener: OmnigentBridgeListener
    private lateinit var shadow: ShadowNotificationManager

    private val badgeId = 1

    @Before
    fun setUp() {
        AppCompatDelegate.setDefaultNightMode(AppCompatDelegate.MODE_NIGHT_FOLLOW_SYSTEM)
        context = ApplicationProvider.getApplicationContext()
        listener =
            OmnigentBridgeListener(
                notifications = NativeNotificationManager(context),
                blobSaver = BlobSaver(context),
            )
        shadow =
            shadowOf(
                context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager,
            )
    }

    @Test
    fun `setColorScheme light sets night mode no`() {
        listener.handle("""{"method":"setColorScheme","scheme":"light"}""")
        assertEquals(AppCompatDelegate.MODE_NIGHT_NO, AppCompatDelegate.getDefaultNightMode())
    }

    @Test
    fun `setColorScheme dark sets night mode yes`() {
        listener.handle("""{"method":"setColorScheme","scheme":"dark"}""")
        assertEquals(AppCompatDelegate.MODE_NIGHT_YES, AppCompatDelegate.getDefaultNightMode())
    }

    @Test
    fun `setColorScheme system follows system`() {
        listener.handle("""{"method":"setColorScheme","scheme":"system"}""")
        assertEquals(
            AppCompatDelegate.MODE_NIGHT_FOLLOW_SYSTEM,
            AppCompatDelegate.getDefaultNightMode(),
        )
    }

    @Test
    fun `setColorScheme rejects missing and unsupported schemes`() {
        AppCompatDelegate.setDefaultNightMode(AppCompatDelegate.MODE_NIGHT_NO)

        listener.handle("""{"method":"setColorScheme"}""")
        listener.handle("""{"method":"setColorScheme","scheme":"auto"}""")
        listener.handle("""{"method":"setColorScheme","scheme":123}""")

        assertEquals(AppCompatDelegate.MODE_NIGHT_NO, AppCompatDelegate.getDefaultNightMode())
    }

    @Test
    fun `setBadgeCount message posts the badge with parsed fields`() {
        listener.handle(
            """{"method":"setBadgeCount","count":3,"navigatePath":"/inbox","title":"T","body":"B"}""",
        )

        val posted = shadow.getNotification(badgeId)
        assertNotNull(posted)
        assertEquals(3, posted!!.number)
        assertEquals(
            "/inbox",
            shadowOf(posted.contentIntent).savedIntent.getStringExtra(
                NativeNotificationManager.EXTRA_NAVIGATE_PATH,
            ),
        )
    }

    @Test
    fun `setBadgeCount zero clears the badge`() {
        listener.handle("""{"method":"setBadgeCount","count":2,"navigatePath":"/inbox"}""")
        listener.handle("""{"method":"setBadgeCount","count":0}""")
        assertNull(shadow.getNotification(badgeId))
    }

    @Test
    fun `legacy setBadgeCount without options still posts`() {
        // Older web builds send only the count; fields default to absent.
        listener.handle("""{"method":"setBadgeCount","count":1}""")
        val posted = shadow.getNotification(badgeId)
        assertNotNull(posted)
        assertNull(posted!!.contentIntent)
    }

    @Test
    fun `notify message posts a per-session toast with tap routing`() {
        listener.handle(
            """{"method":"notify","params":{"title":"done","body":"b","navigatePath":"/c/x"}}""",
        )

        // Toasts allocate ids above the reserved badge id.
        assertEquals(1, shadow.allNotifications.size)
        assertNull(shadow.getNotification(badgeId))
    }

    @Test
    fun `notify without a title is dropped`() {
        listener.handle("""{"method":"notify","params":{"body":"b"}}""")
        assertEquals(0, shadow.allNotifications.size)
    }

    @Test
    fun `malformed and unknown messages are dropped without crashing`() {
        listener.handle("not json at all")
        listener.handle("""{"method":"unknownThing","count":5}""")
        listener.handle("""{"count":5}""")
        assertEquals(0, shadow.allNotifications.size)
    }

    private fun serverSelectionListener(
        pickerRequests: MutableList<Boolean> = mutableListOf(),
        switchCalls: MutableList<String> = mutableListOf(),
        setupCalls: MutableList<Unit> = mutableListOf(),
    ) = OmnigentBridgeListener(
        notifications = NativeNotificationManager(context),
        blobSaver = BlobSaver(context),
        onServerPickerRequested = { pickerRequests.add(it) },
        onSwitchServer = { switchCalls.add(it) },
        onOpenServerSetup = { setupCalls.add(Unit) },
    )

    @Test
    fun `requestServerPicker and openServerSetup dispatch to their callbacks`() {
        val pickerRequests = mutableListOf<Boolean>()
        val setupCalls = mutableListOf<Unit>()
        val wired =
            serverSelectionListener(pickerRequests = pickerRequests, setupCalls = setupCalls)

        // Older pages send no capability; only a literal true says the picker renders actions.
        wired.handle("""{"method":"requestServerPicker"}""")
        wired.handle("""{"method":"requestServerPicker","rendersShellActions":true}""")
        wired.handle("""{"method":"requestServerPicker","rendersShellActions":"true"}""")
        wired.handle("""{"method":"openServerSetup"}""")

        assertEquals(listOf(false, true, false), pickerRequests)
        assertEquals(1, setupCalls.size)
        assertTrue(
            NativeBridgeScript.source.contains(
                "post({ method: \"requestServerPicker\", rendersShellActions });",
            ),
        )
        assertTrue(
            NativeBridgeScript.source.contains(
                "currentServer: typeof payload.currentServer === \"string\" ? payload.currentServer : null",
            ),
        )
    }

    @Test
    fun `workspace bridge alone exposes and dispatches local sign out`() {
        var signOuts = 0
        val workspace =
            OmnigentBridgeListener(
                notifications = NativeNotificationManager(context),
                blobSaver = BlobSaver(context),
                onSignOut = { signOuts++ },
            )

        workspace.handle("""{"method":"signOut"}""")
        listener.handle("""{"method":"signOut"}""")

        assertEquals(1, signOuts)
        assertTrue(NativeBridgeScript.source(managesWorkspace = true).contains("signOut()"))
        assertFalse(NativeBridgeScript.source.contains("signOut()"))
    }

    @Test
    fun `every bridge forwards signOutOfServer for the shell to answer`() {
        var requests = 0
        val wired =
            OmnigentBridgeListener(
                notifications = NativeNotificationManager(context),
                blobSaver = BlobSaver(context),
                onSignOutOfServer = { requests++ },
            )

        wired.handle("""{"method":"signOutOfServer"}""")

        assertEquals(1, requests)
        assertTrue(NativeBridgeScript.source.contains("signOutOfServer()"))
        assertTrue(NativeBridgeScript.source.contains("__omnigentNativeEmitSignOutResult"))
        assertTrue(NativeBridgeScript.source.contains("canSignOut: payload.canSignOut === true"))
    }

    @Test
    fun `switchServer forwards the URL and drops an empty or missing one`() {
        val switchCalls = mutableListOf<String>()
        val wired = serverSelectionListener(switchCalls = switchCalls)

        wired.handle("""{"method":"switchServer","url":"https://other.example.test"}""")
        wired.handle("""{"method":"switchServer","url":""}""")
        wired.handle("""{"method":"switchServer"}""")

        assertEquals(listOf("https://other.example.test"), switchCalls)
    }

    @Test
    fun `runAuthDebugAction forwards integer ids and drops anything else`() {
        val requested = mutableListOf<Int>()
        val wired =
            OmnigentBridgeListener(
                notifications = NativeNotificationManager(context),
                blobSaver = BlobSaver(context),
                onAuthDebugAction = { requested.add(it) },
            )

        wired.handle("""{"method":"runAuthDebugAction","id":20101}""")
        wired.handle("""{"method":"runAuthDebugAction","id":"20101"}""")
        wired.handle("""{"method":"runAuthDebugAction","id":2.5}""")
        wired.handle("""{"method":"runAuthDebugAction"}""")

        assertEquals(listOf(20_101), requested)
        assertTrue(NativeBridgeScript.source.contains("runAuthDebugAction(id)"))
        assertTrue(
            NativeBridgeScript.source.contains("offersReload: payload.offersReload === true"),
        )
    }
}
