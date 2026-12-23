package ua.kasper.assistant

import android.app.Notification
import android.app.RemoteInput
import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors

/**
 * Читает уведомления мессенджеров (Telegram, Viber, WhatsApp, Work.ua…) и пересылает текст
 * на сервер Каспера. Работает ТОЛЬКО если пользователь сам включил «Читать сообщения» в приложении
 * и дал доступ к уведомлениям в настройках телефона.
 * Запоминает кнопку «Ответить» у уведомления, чтобы Каспер мог ответить голосом (после «да»).
 */
class KasperNotifs : NotificationListenerService() {

    companion object {
        private const val TAG = "KasperNotifs"
        @Volatile var instance: KasperNotifs? = null
        private val io = Executors.newSingleThreadExecutor()
        /** «app|чат» → кнопка «Ответить» последнего уведомления этого чата. */
        private val replies = ConcurrentHashMap<String, Notification.Action>()

        private val KNOWN = mapOf(
            "org.telegram.messenger" to "telegram", "org.telegram.messenger.web" to "telegram",
            "org.thunderdog.challegram" to "telegram", "com.viber.voip" to "viber",
            "com.whatsapp" to "whatsapp", "com.whatsapp.w4b" to "whatsapp",
            "org.thoughtcrime.securesms" to "signal", "com.facebook.orca" to "messenger",
            "com.instagram.android" to "instagram", "ua.slando" to "olx", "com.google.android.apps.messaging" to "sms",
            "com.samsung.android.messaging" to "sms", "com.android.mms" to "sms",
        )

        fun allowed(ctx: Context): Boolean =
            NotificationManagerCompat.getEnabledListenerPackages(ctx).contains(ctx.packageName)

        fun appKey(pkg: String, label: String): String? {
            KNOWN[pkg]?.let { return it }
            val p = (pkg + " " + label).lowercase()
            if (Regex("work\\.?ua|workua").containsMatchIn(p)) return "workua"
            return null
        }

        /** Ответить в чат через кнопку уведомления. true — если получилось. */
        fun reply(ctx: Context, app: String, chat: String, text: String): Boolean {
            val c = chat.lowercase()
            val a = replies["$app|$c"] ?: replies.entries.firstOrNull { (k, _) ->
                k.startsWith("$app|") && (k.substringAfter('|').contains(c) || c.contains(k.substringAfter('|')))
            }?.value ?: return false
            val inputs = a.remoteInputs ?: return false
            return try {
                val intent = Intent()
                val b = Bundle()
                for (r in inputs) b.putCharSequence(r.resultKey, text)
                RemoteInput.addResultsToIntent(inputs, intent, b)
                a.actionIntent.send(ctx, 0, intent)
                true
            } catch (e: Exception) {
                Log.w(TAG, "reply", e)
                false
            }
        }
    }

    override fun onListenerConnected() { instance = this }
    override fun onListenerDisconnected() { instance = null }

    override fun onNotificationPosted(sbn: StatusBarNotification) {
        try { handle(sbn) } catch (e: Exception) { Log.w(TAG, "posted", e) }
    }

    private fun handle(sbn: StatusBarNotification) {
        val prefs = Prefs(this)
        if (!prefs.msgOn || sbn.packageName == packageName) return
        val n = sbn.notification ?: return
        if (n.flags and Notification.FLAG_GROUP_SUMMARY != 0) return
        val label = try {
            packageManager.getApplicationLabel(packageManager.getApplicationInfo(sbn.packageName, 0)).toString()
        } catch (e: Exception) { sbn.packageName }
        val app = appKey(sbn.packageName, label)
            ?: if (n.category == Notification.CATEGORY_MESSAGE) sbn.packageName.substringAfterLast('.') else return
        val ex = n.extras
        val title = ex.getCharSequence(Notification.EXTRA_TITLE)?.toString() ?: ""
        val items = JSONArray()
        var chat = title
        val style = NotificationCompat.MessagingStyle.extractMessagingStyleFromNotification(n)
        if (style != null && style.messages.isNotEmpty()) {
            val group = style.isGroupConversation
            chat = style.conversationTitle?.toString()?.ifBlank { null } ?: title
            for (m in style.messages.takeLast(5)) {
                val text = m.text?.toString() ?: continue
                val who = m.person?.name?.toString() ?: ""
                items.put(JSONObject().put("pkg", sbn.packageName).put("label", label).put("chat", chat)
                    .put("sender", if (group) who else (who.ifBlank { chat })).put("text", text)
                    .put("ts", m.timestamp).put("group", group))
            }
        } else {
            val text = (ex.getCharSequence(Notification.EXTRA_BIG_TEXT) ?: ex.getCharSequence(Notification.EXTRA_TEXT))
                ?.toString() ?: return
            if (text.isBlank() || Regex("^\\d+ (нов|new|повідом)").containsMatchIn(text.lowercase())) return
            items.put(JSONObject().put("pkg", sbn.packageName).put("label", label).put("chat", title)
                .put("sender", title).put("text", text).put("ts", sbn.postTime).put("group", false))
        }
        n.actions?.firstOrNull { it.remoteInputs?.isNotEmpty() == true }?.let { replies["$app|${chat.lowercase()}"] = it }
        if (items.length() == 0) return
        io.execute {
            try { Api.fromPrefs(this)?.msgAdd(prefs.deviceId, items) }
            catch (e: Exception) { Log.w(TAG, "send", e) }
        }
    }
}
