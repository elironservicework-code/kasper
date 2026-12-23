package ua.kasper.assistant

import android.Manifest
import android.app.AlarmManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraManager
import android.media.AudioAttributes
import android.media.AudioManager
import android.media.RingtoneManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.ContactsContract
import android.provider.Settings
import android.telecom.TelecomManager
import android.view.KeyEvent
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import org.json.JSONArray
import org.json.JSONObject

/** Что Каспер умеет делать на самом телефоне. */
object PhoneActions {

    // ------------------------------------------------------------ музыка и громкость
    fun media(ctx: Context, cmd: String) {
        val am = ctx.getSystemService(Context.AUDIO_SERVICE) as AudioManager
        val code = when (cmd) {
            "pause" -> KeyEvent.KEYCODE_MEDIA_PAUSE
            "play" -> KeyEvent.KEYCODE_MEDIA_PLAY
            "next" -> KeyEvent.KEYCODE_MEDIA_NEXT
            "prev" -> KeyEvent.KEYCODE_MEDIA_PREVIOUS
            else -> return
        }
        am.dispatchMediaKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, code))
        am.dispatchMediaKeyEvent(KeyEvent(KeyEvent.ACTION_UP, code))
    }

    fun volume(ctx: Context, cmd: String, value: Int) {
        val am = ctx.getSystemService(Context.AUDIO_SERVICE) as AudioManager
        val s = AudioManager.STREAM_MUSIC
        val flags = AudioManager.FLAG_SHOW_UI
        when (cmd) {
            "up", "down" -> {
                if (value > 0) {
                    // «громче на 20 процентов»
                    val max = am.getStreamMaxVolume(s)
                    val cur = am.getStreamVolume(s) * 100 / max
                    val target = (if (cmd == "up") cur + value else cur - value).coerceIn(0, 100)
                    am.setStreamVolume(s, (max * target + 50) / 100, flags)
                } else repeat(2) {
                    am.adjustStreamVolume(s, if (cmd == "up") AudioManager.ADJUST_RAISE else AudioManager.ADJUST_LOWER, flags)
                }
            }
            "mute" -> am.adjustStreamVolume(s, AudioManager.ADJUST_MUTE, flags)
            "unmute" -> am.adjustStreamVolume(s, AudioManager.ADJUST_UNMUTE, flags)
            "set" -> {
                am.adjustStreamVolume(s, AudioManager.ADJUST_UNMUTE, 0)
                val max = am.getStreamMaxVolume(s)
                am.setStreamVolume(s, (max * value.coerceIn(0, 100) + 50) / 100, flags)
            }
        }
    }

    // ------------------------------------------------------------ яркость
    fun canBrightness(ctx: Context) = Build.VERSION.SDK_INT < 23 || Settings.System.canWrite(ctx)

    /** Яркость экрана в процентах. false — нет разрешения «Изменение системных настроек». */
    fun brightness(ctx: Context, cmd: String, value: Int): Boolean {
        if (!canBrightness(ctx)) return false
        val cr = ctx.contentResolver
        val resId = android.content.res.Resources.getSystem()
            .getIdentifier("config_screenBrightnessSettingMaximum", "integer", "android")
        val max = (if (resId != 0) try { android.content.res.Resources.getSystem().getInteger(resId) } catch (e: Exception) { 255 } else 255)
            .let { if (it < 50) 255 else it }
        return try {
            Settings.System.putInt(cr, Settings.System.SCREEN_BRIGHTNESS_MODE, Settings.System.SCREEN_BRIGHTNESS_MODE_MANUAL)
            val cur = Settings.System.getInt(cr, Settings.System.SCREEN_BRIGHTNESS, max / 2) * 100 / max
            val target = when (cmd) {
                "up" -> cur + value
                "down" -> cur - value
                else -> value
            }.coerceIn(1, 100)
            Settings.System.putInt(cr, Settings.System.SCREEN_BRIGHTNESS, (max * target / 100).coerceAtLeast(1))
            true
        } catch (e: Exception) { false }
    }

    // ------------------------------------------------------------ фонарик
    fun torch(ctx: Context, on: Boolean): Boolean {
        return try {
            val cm = ctx.getSystemService(Context.CAMERA_SERVICE) as CameraManager
            val id = cm.cameraIdList.firstOrNull {
                cm.getCameraCharacteristics(it).get(CameraCharacteristics.FLASH_INFO_AVAILABLE) == true
            } ?: return false
            cm.setTorchMode(id, on)
            true
        } catch (e: Exception) {
            false
        }
    }

    // ------------------------------------------------------------ сравнение слов
    fun norm(s: String) = s.lowercase().replace('ё', 'е').replace(Regex("[^\\p{L}\\p{N} ]"), " ")
        .split(' ').filter { it.isNotBlank() }.joinToString(" ")

    private val TR = mapOf(
        'а' to "a", 'б' to "b", 'в' to "v", 'г' to "g", 'ґ' to "g", 'д' to "d", 'е' to "e", 'є' to "ye",
        'ж' to "zh", 'з' to "z", 'и' to "i", 'і' to "i", 'ї' to "yi", 'й' to "y", 'к' to "k", 'л' to "l",
        'м' to "m", 'н' to "n", 'о' to "o", 'п' to "p", 'р' to "r", 'с' to "s", 'т' to "t", 'у' to "u",
        'ф' to "f", 'х' to "h", 'ц' to "ts", 'ч' to "ch", 'ш' to "sh", 'щ' to "sch", 'ъ' to "", 'ы' to "y",
        'ь' to "", 'э' to "e", 'ю' to "yu", 'я' to "ya")

    fun translit(s: String) = s.lowercase().map { TR[it] ?: it.toString() }.joinToString("")

    private fun lev(a: String, b: String): Int {
        val d = IntArray(b.length + 1) { it }
        for (i in 1..a.length) {
            var prev = d[0]
            d[0] = i
            for (j in 1..b.length) {
                val tmp = d[j]
                d[j] = minOf(d[j] + 1, d[j - 1] + 1, prev + if (a[i - 1] == b[j - 1]) 0 else 1)
                prev = tmp
            }
        }
        return d[b.length]
    }

    fun similar(a: String, b: String): Double {
        if (a.isEmpty() || b.isEmpty()) return 0.0
        if (a == b) return 1.0
        if (b.startsWith(a) || a.startsWith(b)) return 0.9
        if (b.contains(a)) return 0.8
        return 1.0 - lev(a, b).toDouble() / maxOf(a.length, b.length)
    }

    // ------------------------------------------------------------ приложения
    private val APP_ALIASES = mapOf(
        "ютуб" to "youtube", "ютюб" to "youtube", "телеграм" to "telegram", "телеграмм" to "telegram",
        "вайбер" to "viber", "ватсап" to "whatsapp", "вотсап" to "whatsapp", "инстаграм" to "instagram",
        "інстаграм" to "instagram", "тикток" to "tiktok", "тік ток" to "tiktok", "тик ток" to "tiktok",
        "хром" to "chrome", "гугл" to "google", "карты" to "maps", "карти" to "maps", "гугл карты" to "maps",
        "спотифай" to "spotify", "приват" to "privat24", "приват 24" to "privat24", "моно" to "monobank",
        "монобанк" to "monobank", "почту" to "gmail", "почта" to "gmail", "джимейл" to "gmail",
        "фейсбук" to "facebook", "нову пошту" to "nova poshta", "новую почту" to "nova poshta",
        "нова пошта" to "nova poshta", "розетку" to "rozetka", "олх" to "olx", "часы" to "clock",
        "годинник" to "clock", "настройки" to "settings", "налаштування" to "settings",
        "ютуб музыку" to "youtube music", "ютуб музику" to "youtube music", "дию" to "дія", "дія" to "дія",
        "дия" to "дія", "галерею" to "галерея", "камеру" to "камера", "музыку" to "music",
    )

    data class App(val label: String, val pkg: String)

    fun findApp(ctx: Context, spoken: String): App? {
        val q = norm(spoken).removePrefix("приложение ").removePrefix("застосунок ")
        val keys = listOfNotNull(q, APP_ALIASES[q], translit(q)).distinct()
        val pm = ctx.packageManager
        val intent = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
        var best: App? = null
        var bestScore = 0.0
        for (ri in pm.queryIntentActivities(intent, 0)) {
            val label = norm(ri.loadLabel(pm).toString())
            val pkg = ri.activityInfo.packageName
            for (k in keys) {
                val sc = maxOf(similar(k, label), similar(k, translit(label)),
                    if (pkg.lowercase().contains(k.replace(" ", ""))) 0.85 else 0.0)
                if (sc > bestScore) { bestScore = sc; best = App(ri.loadLabel(pm).toString(), pkg) }
            }
        }
        return if (bestScore >= 0.72) best else null
    }

    /** true — открыли сразу; false — показали уведомление «нажми, чтобы открыть». */
    /** Открыть ссылку: сначала в приложении (например, навигация Google Maps), иначе в браузере. */
    fun openUrl(ctx: Context, appUrl: String, url: String, pkg: String): Boolean {
        val tries = mutableListOf<Intent>()
        if (appUrl.isNotEmpty()) {
            val i = Intent(Intent.ACTION_VIEW, android.net.Uri.parse(appUrl))
            if (pkg.isNotEmpty()) i.setPackage(pkg)
            tries.add(i)
        }
        if (url.isNotEmpty()) tries.add(Intent(Intent.ACTION_VIEW, android.net.Uri.parse(url)))
        for (i in tries) {
            i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            if (i.resolveActivity(ctx.packageManager) == null && i.`package` != null) continue
            if (Build.VERSION.SDK_INT < 23 || Settings.canDrawOverlays(ctx) || KasperA11y.instance != null) {
                try { ctx.startActivity(i) } catch (e: Exception) { continue }
                // Xiaomi может молча не открыть окно из фона — оставляем запасное уведомление
                if (!Build.MANUFACTURER.equals("xiaomi", true) || ctx is android.app.Activity) return true
            }
            val pi = PendingIntent.getActivity(ctx, 51, i, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
            Notifs.channels(ctx)
            val n = NotificationCompat.Builder(ctx, Notifs.CH_ALERT)
                .setSmallIcon(android.R.drawable.ic_dialog_map)
                .setContentTitle("Каспер: открыть")
                .setContentText("Нажмите, чтобы открыть " + (i.data?.host?.removePrefix("www.") ?: "ссылку"))
                .setContentIntent(pi).setAutoCancel(true).setTimeoutAfter(120_000)
                .setPriority(NotificationCompat.PRIORITY_HIGH).build()
            try { NotificationManagerCompat.from(ctx).notify(51, n) } catch (e: SecurityException) {}
            return false
        }
        return false
    }

    fun openApp(ctx: Context, app: App): Boolean {
        val launch = ctx.packageManager.getLaunchIntentForPackage(app.pkg) ?: return false
        launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        if (Build.VERSION.SDK_INT < 23 || Settings.canDrawOverlays(ctx) || KasperA11y.instance != null) {
            try { ctx.startActivity(launch); return true } catch (e: Exception) {}
        }
        val pi = PendingIntent.getActivity(ctx, app.pkg.hashCode(), launch,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        Notifs.channels(ctx)
        val n = NotificationCompat.Builder(ctx, Notifs.CH_ALERT)
            .setSmallIcon(android.R.drawable.ic_menu_view)
            .setContentTitle("Открыть ${app.label}")
            .setContentText("Нажми, чтобы открыть")
            .setContentIntent(pi).setAutoCancel(true)
            .setPriority(NotificationCompat.PRIORITY_HIGH).build()
        try { NotificationManagerCompat.from(ctx).notify(50, n) } catch (e: SecurityException) {}
        return false
    }

    // ------------------------------------------------------------ контакты и звонки
    private val RELATIVES = mapOf(
        "мам" to listOf("мама", "мамочка", "мамуля", "мать"),
        "пап" to listOf("папа", "папочка", "отец", "тато", "батько"),
        "тат" to listOf("тато", "папа", "батько"),
        "бабу" to listOf("бабушка", "бабуся", "баба"), "дед" to listOf("дедушка", "дід", "дідусь"),
        "дід" to listOf("дідусь", "дід", "дедушка"))

    fun hasCallPerms(ctx: Context) = listOf(Manifest.permission.READ_CONTACTS, Manifest.permission.CALL_PHONE)
        .all { ContextCompat.checkSelfPermission(ctx, it) == PackageManager.PERMISSION_GRANTED }

    data class Contact(val name: String, val number: String)

    private fun prefix(a: String, b: String): Int {
        var i = 0
        while (i < a.length && i < b.length && a[i] == b[i]) i++
        return i
    }

    fun findContact(ctx: Context, spoken: String): Contact? {
        val words = norm(spoken).split(' ').filter { it.length >= 2 }
        if (words.isEmpty()) return null
        val extra = words.flatMap { w -> RELATIVES.entries.filter { w.startsWith(it.key) }.flatMap { it.value } }
        var best: Contact? = null
        var bestScore = 0
        val cur = ctx.contentResolver.query(
            ContactsContract.CommonDataKinds.Phone.CONTENT_URI,
            arrayOf(ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME, ContactsContract.CommonDataKinds.Phone.NUMBER),
            null, null, null) ?: return null
        cur.use { c ->
            while (c.moveToNext()) {
                val name = c.getString(0) ?: continue
                val num = c.getString(1) ?: continue
                val nw = norm(name).split(' ')
                var score = 0
                for (w in words) {
                    var ws = 0
                    for (n in nw) {
                        val p = prefix(w, n)
                        if (w == n) ws = maxOf(ws, 100)
                        else if (p >= 3 && p >= minOf(w.length, n.length) - 2) ws = maxOf(ws, 50 + p)
                    }
                    score += ws
                }
                for (e in extra) if (nw.contains(e)) score += 90
                if (score > bestScore) { bestScore = score; best = Contact(name, num) }
            }
        }
        return if (bestScore >= 53) best else null
    }

    fun call(ctx: Context, number: String): Boolean {
        val uri = Uri.fromParts("tel", number, null)
        return try {
            val tm = ctx.getSystemService(Context.TELECOM_SERVICE) as TelecomManager
            tm.placeCall(uri, Bundle())
            true
        } catch (e: Exception) {
            try {
                ctx.startActivity(Intent(Intent.ACTION_CALL, uri).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)); true
            } catch (e2: Exception) { false }
        }
    }
}

/** Будильники и таймеры Каспера (работают, даже если Каспер выключен). */
object Alarms {
    const val CH_ALARM = "kasper_alarm2"
    const val ACTION_FIRE = "ua.kasper.ALARM_FIRE"
    const val ACTION_DISMISS = "ua.kasper.ALARM_DISMISS"

    private fun list(ctx: Context): JSONArray =
        try { JSONArray(Prefs(ctx).alarms) } catch (e: Exception) { JSONArray() }

    private fun save(ctx: Context, arr: JSONArray) { Prefs(ctx).alarms = arr.toString() }

    private fun pending(ctx: Context, id: Int, kind: String, label: String): PendingIntent =
        PendingIntent.getBroadcast(ctx, id,
            Intent(ctx, AlarmReceiver::class.java).setAction(ACTION_FIRE)
                .putExtra("id", id).putExtra("kind", kind).putExtra("label", label),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)

    fun add(ctx: Context, kind: String, at: Long, label: String) {
        val id = (System.currentTimeMillis() % 1_000_000).toInt() + 1000
        schedule(ctx, id, kind, at, label)
        val arr = list(ctx)
        arr.put(JSONObject().put("id", id).put("kind", kind).put("at", at).put("label", label))
        save(ctx, arr)
    }

    private fun schedule(ctx: Context, id: Int, kind: String, at: Long, label: String) {
        val am = ctx.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        val pi = pending(ctx, id, kind, label)
        val exact = Build.VERSION.SDK_INT < 31 || am.canScheduleExactAlarms()
        if (exact) {
            am.setAlarmClock(AlarmManager.AlarmClockInfo(at, Notifs.openApp(ctx)), pi)
        } else {
            am.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, at, pi)
        }
    }

    fun cancel(ctx: Context, kind: String): Int {
        val am = ctx.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        val arr = list(ctx)
        val keep = JSONArray()
        var n = 0
        for (i in 0 until arr.length()) {
            val o = arr.getJSONObject(i)
            if (o.optString("kind") == kind) {
                am.cancel(pending(ctx, o.getInt("id"), kind, o.optString("label")))
                n++
            } else keep.put(o)
        }
        save(ctx, keep)
        dismissRinging(ctx)
        return n
    }

    fun remove(ctx: Context, id: Int) {
        val arr = list(ctx)
        val keep = JSONArray()
        for (i in 0 until arr.length()) if (arr.getJSONObject(i).getInt("id") != id) keep.put(arr.getJSONObject(i))
        save(ctx, keep)
    }

    /** После перезагрузки телефона ставим будильники заново. */
    fun reschedule(ctx: Context) {
        val now = System.currentTimeMillis()
        val arr = list(ctx)
        val keep = JSONArray()
        for (i in 0 until arr.length()) {
            val o = arr.getJSONObject(i)
            if (o.getLong("at") > now - 60_000) {
                schedule(ctx, o.getInt("id"), o.getString("kind"), maxOf(o.getLong("at"), now + 2000), o.optString("label"))
                keep.put(o)
            }
        }
        save(ctx, keep)
    }

    fun channel(ctx: Context) {
        if (Build.VERSION.SDK_INT < 26) return
        val nm = ctx.getSystemService(NotificationManager::class.java)
        if (nm.getNotificationChannel(CH_ALARM) != null) return
        val ch = NotificationChannel(CH_ALARM, "Будильники и таймеры Каспера", NotificationManager.IMPORTANCE_HIGH)
        ch.setSound(RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM)
                ?: RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION),
            AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_ALARM)
                .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION).build())
        ch.enableVibration(true)
        ch.setBypassDnd(true)
        nm.createNotificationChannel(ch)
    }

    const val RING_ID = 777
    @Volatile var ringing = false

    fun ring(ctx: Context, kind: String, label: String) {
        channel(ctx)
        val title = if (kind == "timer") "Таймер: время вышло" else "Будильник"
        val dismiss = PendingIntent.getBroadcast(ctx, 2,
            Intent(ctx, AlarmReceiver::class.java).setAction(ACTION_DISMISS), PendingIntent.FLAG_IMMUTABLE)
        val n = NotificationCompat.Builder(ctx, CH_ALARM)
            .setSmallIcon(android.R.drawable.ic_lock_idle_alarm)
            .setContentTitle(title)
            .setContentText(if (label.isNotBlank() && label != "Будильник" && label != "Таймер") label else "Нажми «Выключить»")
            .setCategory(NotificationCompat.CATEGORY_ALARM)
            .setPriority(NotificationCompat.PRIORITY_MAX)
            .setContentIntent(dismiss)
            .addAction(0, "Выключить", dismiss)
            .setDeleteIntent(dismiss)
            .setTimeoutAfter(if (kind == "timer") 60_000 else 180_000)
            .setAutoCancel(true)
            .build()
        n.flags = n.flags or Notification.FLAG_INSISTENT
        try {
            NotificationManagerCompat.from(ctx).notify(RING_ID, n)
            ringing = true
        } catch (e: SecurityException) {}
    }

    fun dismissRinging(ctx: Context) {
        ringing = false
        NotificationManagerCompat.from(ctx).cancel(RING_ID)
    }
}

class AlarmReceiver : BroadcastReceiver() {
    override fun onReceive(ctx: Context, intent: Intent) {
        when (intent.action) {
            Alarms.ACTION_FIRE -> {
                Alarms.remove(ctx, intent.getIntExtra("id", 0))
                Alarms.ring(ctx, intent.getStringExtra("kind") ?: "alarm", intent.getStringExtra("label") ?: "")
            }
            Alarms.ACTION_DISMISS -> Alarms.dismissRinging(ctx)
        }
    }
}
