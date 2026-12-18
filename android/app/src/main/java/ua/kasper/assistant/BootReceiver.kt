package ua.kasper.assistant

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import androidx.core.content.ContextCompat

/** После перезагрузки телефона или обновления приложения снова включает Каспера. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(ctx: Context, intent: Intent) {
        val a = intent.action
        if (a != Intent.ACTION_BOOT_COMPLETED && a != Intent.ACTION_MY_PACKAGE_REPLACED) return
        try { Alarms.reschedule(ctx) } catch (e: Exception) {}
        if (!Prefs(ctx).enabled) return
        try {
            ContextCompat.startForegroundService(ctx, Intent(ctx, KasperService::class.java))
        } catch (e: Exception) {
            Notifs.needTap(ctx)
        }
    }
}
