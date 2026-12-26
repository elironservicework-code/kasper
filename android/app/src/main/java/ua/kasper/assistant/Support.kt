package ua.kasper.assistant

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.res.AssetManager
import android.net.Uri
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.URL
import java.net.URLEncoder
import java.util.Calendar

/** Настройки приложения. */
class Prefs(ctx: Context) {
    private val sp = ctx.getSharedPreferences("kasper", Context.MODE_PRIVATE)
    var base: String
        get() = sp.getString("base", "") ?: ""
        set(v) = sp.edit().putString("base", v).apply()
    var key: String
        get() = sp.getString("key", "") ?: ""
        set(v) = sp.edit().putString("key", v).apply()
    /** Адрес резервного сервера (сервер сам сообщает его). */
    var backup: String
        get() = sp.getString("backup", "") ?: ""
        set(v) = sp.edit().putString("backup", v).apply()
    /** Пользователь разрешил пересылать уведомления мессенджеров на сервер Каспера. */
    var msgOn: Boolean
        get() = sp.getBoolean("msg_on", false)
        set(v) = sp.edit().putBoolean("msg_on", v).apply()
    /** Держать кнопку Каспера на часах: если уведомление закрыли — вернуть его. */
    var watchKeep: Boolean
        get() = sp.getBoolean("watch_keep", false)
        set(v) = sp.edit().putBoolean("watch_keep", v).apply()
    var enabled: Boolean
        get() = sp.getBoolean("enabled", false)
        set(v) = sp.edit().putBoolean("enabled", v).apply()
    /** Язык, на котором чаще говорят: "ru" или "uk". */
    var lang: String
        get() = sp.getString("lang", "ru") ?: "ru"
        set(v) = sp.edit().putString("lang", v).apply()
    /** Будильники и таймеры (JSON). */
    var alarms: String
        get() = sp.getString("alarms", "[]") ?: "[]"
        set(v) = sp.edit().putString("alarms", v).apply()
    /** Своё имя устройства для сервера: «phone-модель-xxxx» (чтобы различать несколько телефонов). */
    val deviceId: String
        get() {
            var id = sp.getString("device_id", "") ?: ""
            if (id.isBlank()) {
                val model = Build.MODEL.lowercase().replace(Regex("[^a-z0-9]+"), "-").trim('-').take(20)
                id = "phone-" + (if (model.isBlank()) "android" else model) + "-" +
                    java.util.UUID.randomUUID().toString().take(4)
                sp.edit().putString("device_id", id).apply()
            }
            return id
        }
    /** Распознавать команды через Google (точнее). */
    var google: Boolean
        get() = sp.getBoolean("google", true)
        set(v) = sp.edit().putBoolean("google", v).apply()
    /** Слово пробуждения этого телефона: «Каспер», «Каспер 2», «Телефон»… */
    var wakePhrase: String
        get() = sp.getString("wake_phrase", "Каспер")?.ifBlank { "Каспер" } ?: "Каспер"
        set(v) = sp.edit().putString("wake_phrase", v.trim()).apply()
    var sleepPhrase: String
        get() = sp.getString("sleep_phrase", "не слушай") ?: "не слушай"
        set(v) = sp.edit().putString("sleep_phrase", v.trim()).apply()
    var wakeupPhrase: String
        get() = sp.getString("wakeup_phrase", "проснись") ?: "проснись"
        set(v) = sp.edit().putString("wakeup_phrase", v.trim()).apply()
    /** Продолжать разговор без слова пробуждения. */
    var conversation: Boolean
        get() = sp.getBoolean("conversation", true)
        set(v) = sp.edit().putBoolean("conversation", v).apply()
}

/** Поиск фраз в распознанном тексте с поправкой на окончания: «Каспер 2», «проснись», «не слушай». */
object Phrases {
    private val NUM = mapOf("0" to "ноль", "1" to "один", "2" to "два", "3" to "три", "4" to "четыре", "5" to "пять",
        "6" to "шесть", "7" to "семь", "8" to "восемь", "9" to "девять", "10" to "десять")
    private val KASPER = Regex("^(касп[еэиі]р|kasper|casper|гаспер)")
    val DEFAULT_SLEEP = listOf("не слушай", "не слушай меня", "спи", "режим сна", "отдохни", "не слухай")
    val DEFAULT_WAKEUP = listOf("проснись", "просыпайся", "прокинься", "слушай меня")
    val STOP_DIALOG = Regex("^(замолчи|помолчи|хватит|конец разговора|отбой|все спасибо|спасибо все|можешь идти|свободен|замовкни|досить|дякую все)\\b")

    fun words(s: String): List<String> =
        s.lowercase().replace('ё', 'е').replace(Regex("[^\\p{L}\\p{N}\\s]"), " ")
            .split(Regex("\\s+")).filter { it.isNotBlank() }.map { NUM[it] ?: it }

    private fun similar(a: String, b: String): Double {
        val d = Array(a.length + 1) { IntArray(b.length + 1) }
        for (i in 0..a.length) d[i][0] = i
        for (j in 0..b.length) d[0][j] = j
        for (i in 1..a.length) for (j in 1..b.length)
            d[i][j] = minOf(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + if (a[i - 1] == b[j - 1]) 0 else 1)
        val m = maxOf(a.length, b.length)
        return if (m == 0) 1.0 else 1.0 - d[a.length][b.length].toDouble() / m
    }

    private fun match(w: String, tok: String): Boolean {
        if (w == tok) return true
        if (KASPER.containsMatchIn(w)) return KASPER.containsMatchIn(tok)
        if (w.length <= 3 || tok.length < 3 || tok[0] != w[0]) return false
        return similar(w.take(6), tok.take(6)) >= 0.66
    }

    /** Индексы слов [начало, конец) фразы в тексте или null. */
    fun find(phrase: String, text: String): IntRange? {
        val p = words(phrase)
        val t = words(text)
        if (p.isEmpty()) return null
        for (i in 0..(t.size - p.size)) {
            if (p.indices.all { match(p[it], t[i + it]) }) return i until i + p.size
        }
        return null
    }

    fun list(custom: String, defaults: List<String>) =
        custom.split(",").map { it.trim() }.filter { it.isNotEmpty() } + defaults

    fun sleepMinutes(text: String): Int {
        val t = words(text).joinToString(" ")
        if (Regex("полчаса|пів години").containsMatchIn(t)) return 30
        val m = Regex("(\\d+|один|два|три|четыре|пять|десять)\\s*(минут|мин|хвилин|час|годин)").find(t)
        if (m != null) {
            val n = mapOf("один" to 1, "два" to 2, "три" to 3, "четыре" to 4, "пять" to 5, "десять" to 10)[m.groupValues[1]]
                ?: m.groupValues[1].toIntOrNull() ?: 0
            return if (m.groupValues[2].startsWith("час") || m.groupValues[2].startsWith("годин")) n * 60 else n
        }
        if (Regex("\\bчас\\b|годину").containsMatchIn(t)) return 60
        return 0
    }
}

/** Связь с мозгом Каспера на телефоне-сервере. */
class Api(private val primary: String, private val key: String, private val backup: String = "") {
    class AuthError : Exception("auth")

    /** Адрес, через который сейчас идёт связь (основной или резервный). */
    val base: String get() = if (useBackup && backup.isNotBlank()) backup else primary

    companion object {
        /** Пока основной сервер не отвечает — работаем через резервный (раз в минуту пробуем основной). */
        @Volatile var useBackup = false
        @Volatile var nextPrimaryTry = 0L
        @Volatile var lastSwitch = ""

        fun fromPrefs(ctx: Context): Api? {
            val p = Prefs(ctx)
            return if (p.base.isBlank() || p.key.isBlank()) null else Api(p.base, p.key, p.backup)
        }

        /** «http://100.x.x.x:8765/?k=КЛЮЧ» → (адрес, ключ) */
        fun parseLink(link: String): Pair<String, String>? {
            val u = try { Uri.parse(link.trim()) } catch (e: Exception) { return null }
            val k = u.getQueryParameter("k") ?: return null
            val host = u.host ?: return null
            val port = if (u.port > 0) u.port else 8765
            return "http://$host:$port" to k
        }
    }

    fun ask(text: String, device: String, lang: String = "ru", ssid: String = ""): JSONObject =
        request("POST", "/api/ask", JSONObject().put("text", text).put("device", device).put("lang", lang).put("ssid", ssid))

    /** Сообщить серверу, в какую сеть вошли (для встречи «дома/на работе»). */
    fun net(device: String, ssid: String): JSONObject =
        request("POST", "/api/net", JSONObject().put("device", device).put("ssid", ssid))

    fun due(device: String): JSONArray =
        request("GET", "/api/reminders/due?device=" + URLEncoder.encode(device, "UTF-8"), null)
            .optJSONArray("items") ?: JSONArray()

    fun ack(device: String, ids: List<Int>) {
        request("POST", "/api/reminders/ack", JSONObject().put("device", device).put("ids", JSONArray(ids)))
    }

    fun health(): JSONObject = request("GET", "/api/health", null)

    /** Новые сообщения из уведомлений мессенджеров. */
    fun msgAdd(device: String, items: JSONArray): JSONObject =
        request("POST", "/api/msg/add", JSONObject().put("device", device).put("items", items))

    /** Включить/выключить хранение сообщений на сервере. */
    fun msgSettings(on: Boolean): JSONObject =
        request("POST", "/api/msg/settings", JSONObject().put("on", on))

    /** Последняя сборка, которую раздаёт сервер (он сам берёт её с GitHub). */
    fun appInfo(kind: String): JSONObject = request("GET", "/api/app/info?kind=$kind", null)

    fun appUrl(name: String): String = "$base/app/$name"

    /** Обновить сервер с GitHub (он сам перезапустится). */
    fun updateServer(): JSONObject = request("POST", "/api/update", JSONObject())

    /** Команды для этого телефона, отданные с другого устройства («…на рабочем телефоне»). */
    fun help(): String =
        request("GET", "/api/help", null).optString("text")

    fun inbox(device: String): JSONArray =
        request("GET", "/api/inbox?device=" + URLEncoder.encode(device, "UTF-8"), null)
            .optJSONArray("items") ?: JSONArray()

    /** Озвучка фразы на сервере (Gemini). Вернёт сырой PCM-аудио или null (тогда приложение поёт офлайн). */
    fun tts(text: String, voice: String, lang: String): ByteArray? {
        val body = JSONObject().put("text", text).put("voice", voice).put("lang", lang)
        val order = if (useBackup && backup.isNotBlank() && System.currentTimeMillis() < nextPrimaryTry)
            listOf(backup) else listOf(primary, backup)
        for (b in order) {
            if (b.isBlank()) continue
            try {
                val audio = ttsTo(b, body)
                if (audio != null) return audio
            } catch (e: Exception) {
            }
        }
        return null
    }

    private fun ttsTo(base: String, body: JSONObject): ByteArray? {
        val c = URL(base + "/api/tts").openConnection() as HttpURLConnection
        try {
            c.requestMethod = "POST"
            c.connectTimeout = 6000
            c.readTimeout = 20000
            c.setRequestProperty("X-Kasper-Key", key)
            c.doOutput = true
            c.setRequestProperty("Content-Type", "application/json; charset=utf-8")
            c.outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
            if (c.responseCode != 200) return null
            val ct = c.contentType ?: ""
            if (!ct.startsWith("audio")) return null          // {"offline":true} → поём офлайн
            return c.inputStream.use { it.readBytes() }
        } finally {
            c.disconnect()
        }
    }

    private fun request(method: String, path: String, body: JSONObject?): JSONObject {
        val now = System.currentTimeMillis()
        val order = if (useBackup && backup.isNotBlank() && now < nextPrimaryTry) listOf(backup) else listOf(primary, backup)
        var err: Exception? = null
        for (b in order) {
            if (b.isBlank()) continue
            try {
                val r = requestTo(b, method, path, body)
                if (b == primary && useBackup) { useBackup = false; lastSwitch = "primary" }
                if (b == backup) {
                    if (!useBackup) { useBackup = true; lastSwitch = "backup" }
                    if (order.size > 1) nextPrimaryTry = now + 60_000
                }
                return r
            } catch (e: AuthError) {
                throw e
            } catch (e: IOException) {
                err = e
            }
        }
        throw err ?: IOException("нет адреса сервера")
    }

    private fun requestTo(base: String, method: String, path: String, body: JSONObject?): JSONObject {
        val c = URL(base + path).openConnection() as HttpURLConnection
        try {
            c.requestMethod = method
            c.connectTimeout = 6000
            c.readTimeout = 30000
            c.setRequestProperty("X-Kasper-Key", key)
            if (body != null) {
                c.doOutput = true
                c.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                c.outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
            }
            val code = c.responseCode
            if (code == 401) throw AuthError()
            if (code != 200) throw IOException("HTTP $code")
            val text = c.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
            return JSONObject(text)
        } finally {
            c.disconnect()
        }
    }
}

/** Что Каспер может ответить без сервера. */
object Offline {
    fun answer(text: String): String? {
        val t = text.lowercase()
        if (Regex("который час|сколько (сейчас )?времени|^время$").containsMatchIn(t)) {
            val c = Calendar.getInstance()
            return "Сейчас %d:%02d. Сервер сейчас недоступен.".format(
                c.get(Calendar.HOUR_OF_DAY), c.get(Calendar.MINUTE))
        }
        return null
    }
}

/** Пробуждение компьютера по сети (Wake-on-LAN). */
object Wol {
    fun send(mac: String) {
        val hex = mac.replace(Regex("[^0-9A-Fa-f]"), "")
        if (hex.length != 12) return
        val macBytes = ByteArray(6) { i -> hex.substring(i * 2, i * 2 + 2).toInt(16).toByte() }
        val packet = ByteArray(102)
        for (i in 0 until 6) packet[i] = 0xFF.toByte()
        for (i in 1..16) System.arraycopy(macBytes, 0, packet, i * 6, 6)
        DatagramSocket().use { s ->
            s.broadcast = true
            val addr = InetAddress.getByName("255.255.255.255")
            for (port in intArrayOf(9, 7)) s.send(DatagramPacket(packet, packet.size, addr, port))
        }
    }
}

/** Распаковка моделей (распознавание и голоса) из приложения в память телефона. */
object ModelInstaller {
    private const val ASSET = "models"

    fun ensure(ctx: Context): File {
        val dir = File(ctx.filesDir, ASSET)
        val marker = File(dir, ".installed")
        val info = ctx.packageManager.getPackageInfo(ctx.packageName, 0)
        val ver = if (Build.VERSION.SDK_INT >= 28) info.longVersionCode else @Suppress("DEPRECATION") info.versionCode.toLong()
        if (marker.exists() && marker.readText() == ver.toString()) return dir
        dir.deleteRecursively()
        copy(ctx.assets, ASSET, dir)
        marker.writeText(ver.toString())
        return dir
    }

    private fun copy(am: AssetManager, path: String, target: File) {
        val list = am.list(path) ?: emptyArray()
        if (list.isEmpty()) {
            target.parentFile?.mkdirs()
            am.open(path).use { inp -> FileOutputStream(target).use { inp.copyTo(it) } }
        } else {
            target.mkdirs()
            for (name in list) copy(am, "$path/$name", File(target, name))
        }
    }
}

/** Уведомления. */
object Notifs {
    const val CH_LISTEN = "kasper_listen"
    const val CH_ALERT = "kasper_alert"
    const val CH_WATCH = "kasper_watch"
    const val KEY_REPLY = "kasper_reply"
    private const val WATCH_ID = 77
    private var alertId = 100

    fun channels(ctx: Context) {
        if (Build.VERSION.SDK_INT < 26) return
        val nm = ctx.getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(
            NotificationChannel(CH_LISTEN, "Каспер слушает", NotificationManager.IMPORTANCE_LOW))
        nm.createNotificationChannel(
            NotificationChannel(CH_ALERT, "Напоминания Каспера", NotificationManager.IMPORTANCE_HIGH))
        nm.createNotificationChannel(
            NotificationChannel(CH_WATCH, "Ответы Каспера (для часов)", NotificationManager.IMPORTANCE_HIGH))
    }

    /** Кнопка «Сказать Касперу» с вводом текста или голоса — работает и на часах. */
    fun replyAction(ctx: Context): NotificationCompat.Action {
        val flags = PendingIntent.FLAG_UPDATE_CURRENT or
            (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
        val pi = PendingIntent.getService(ctx, 7,
            Intent(ctx, KasperService::class.java).setAction(KasperService.ACTION_REPLY), flags)
        val ri = androidx.core.app.RemoteInput.Builder(KEY_REPLY).setLabel("Скажи Касперу").build()
        return NotificationCompat.Action.Builder(android.R.drawable.ic_btn_speak_now, "Сказать", pi)
            .addRemoteInput(ri)
            .setAllowGeneratedReplies(false)
            .build()
    }

    /** Ответ Каспера на команду с часов: заметное уведомление с кнопкой «Сказать» для следующей команды. */
    fun watchReply(ctx: Context, q: String, a: String) {
        channels(ctx)
        val n = NotificationCompat.Builder(ctx, CH_WATCH)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle("Каспер")
            .setContentText(a)
            .setStyle(NotificationCompat.BigTextStyle().bigText("Ты: $q\n$a"))
            .setAutoCancel(true)
            .setContentIntent(openApp(ctx))
            .addAction(replyAction(ctx))
            .build()
        try { NotificationManagerCompat.from(ctx).notify(WATCH_ID, n) } catch (e: SecurityException) {}
    }

    /** Положить на часы заметное уведомление с кнопкой «Сказать» (Galaxy Wearable пересылает его на часы). */
    fun watchPrompt(ctx: Context) {
        channels(ctx)
        val n = NotificationCompat.Builder(ctx, CH_WATCH)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle("Каспер")
            .setContentText("Нажмите «Сказать» и продиктуйте команду")
            .setContentIntent(openApp(ctx))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .addAction(replyAction(ctx))
            .build()
        try { NotificationManagerCompat.from(ctx).notify(WATCH_ID, n) } catch (e: SecurityException) {}
    }

    /** Вернуть кнопку на часы, если её закрыли (вызывается раз в минуту). */
    fun watchEnsure(ctx: Context) {
        if (!Prefs(ctx).watchKeep || Build.VERSION.SDK_INT < 23) return
        val nm = ctx.getSystemService(NotificationManager::class.java)
        val shown = try { nm.activeNotifications.any { it.id == WATCH_ID } } catch (e: Exception) { true }
        if (!shown) watchPrompt(ctx)
    }

    fun openApp(ctx: Context): PendingIntent = PendingIntent.getActivity(
        ctx, 0, Intent(ctx, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)

    fun alert(ctx: Context, title: String, text: String) {
        channels(ctx)
        val n = NotificationCompat.Builder(ctx, CH_ALERT)
            .setSmallIcon(android.R.drawable.ic_popup_reminder)
            .setContentTitle(title)
            .setContentText(text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(text))
            .setContentIntent(openApp(ctx))
            .setAutoCancel(true)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .addAction(replyAction(ctx))          // «Сказать» — ответить Касперу прямо с часов
            .build()
        try {
            NotificationManagerCompat.from(ctx).notify(alertId++, n)
        } catch (e: SecurityException) { /* нет разрешения на уведомления */ }
    }

    fun needTap(ctx: Context) =
        alert(ctx, "Каспер выключен", "Нажми, чтобы снова включить Каспера.")
}

/** Есть ли у телефона интернет (а не только связь с сервером). */
object Net {
    fun internetOk(): Boolean = try {
        val c = URL("https://www.google.com/generate_204").openConnection() as HttpURLConnection
        c.connectTimeout = 6000
        c.readTimeout = 6000
        val ok = c.responseCode in 200..399
        c.disconnect()
        ok
    } catch (e: Exception) { false }
}
