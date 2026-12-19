package ua.kasper.assistant

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL

/** Обновление приложения прямо из Каспера: последняя сборка берётся с GitHub. */
object Updater {
    private const val API = "https://api.github.com/repos/elironservicework-code/kasper/releases/tags/android-latest"
    private const val APK = "https://github.com/elironservicework-code/kasper/releases/download/android-latest/kasper.apk"

    data class Info(val build: Int, val size: Long)

    fun current(ctx: Context): Int {
        val pi = ctx.packageManager.getPackageInfo(ctx.packageName, 0)
        return if (Build.VERSION.SDK_INT >= 28) pi.longVersionCode.toInt() else @Suppress("DEPRECATION") pi.versionCode
    }

    /** Номер последней сборки на GitHub. */
    fun latest(): Info {
        val c = URL(API).openConnection() as HttpURLConnection
        try {
            c.connectTimeout = 15000
            c.readTimeout = 20000
            c.setRequestProperty("Accept", "application/vnd.github+json")
            c.setRequestProperty("User-Agent", "Kasper")
            val j = JSONObject(c.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() })
            val n = Regex("Сборка №(\\d+)").find(j.optString("body"))?.groupValues?.get(1)?.toIntOrNull() ?: 0
            var size = 0L
            val a = j.optJSONArray("assets")
            if (a != null) for (i in 0 until a.length()) {
                val o = a.getJSONObject(i)
                if (o.optString("name") == "kasper.apk") size = o.optLong("size")
            }
            return Info(n, size)
        } finally {
            c.disconnect()
        }
    }

    fun download(ctx: Context, size: Long, progress: (Int) -> Unit): File {
        val dir = File(ctx.cacheDir, "update").apply { mkdirs() }
        dir.listFiles()?.forEach { it.delete() }
        val part = File(dir, "kasper.apk.part")
        val f = File(dir, "kasper.apk")
        val c = open(URL(APK), 0)
        try {
            val total = if (size > 0) size else c.contentLengthLong
            var done = 0L
            var last = -1
            c.inputStream.use { inp ->
                part.outputStream().use { out ->
                    val buf = ByteArray(1 shl 16)
                    while (true) {
                        val n = inp.read(buf)
                        if (n < 0) break
                        out.write(buf, 0, n)
                        done += n
                        if (total > 0) {
                            val p = (done * 100 / total).toInt()
                            if (p != last) { last = p; progress(p) }
                        }
                    }
                }
            }
        } finally {
            c.disconnect()
        }
        if (!part.renameTo(f)) throw java.io.IOException("не удалось сохранить файл")
        return f
    }

    private fun open(url: URL, hops: Int): HttpURLConnection {
        val c = url.openConnection() as HttpURLConnection
        c.connectTimeout = 20000
        c.readTimeout = 60000
        c.instanceFollowRedirects = false
        c.setRequestProperty("User-Agent", "Kasper")
        val code = c.responseCode
        if (code in 300..399 && hops < 5) {
            val next = URL(url, c.getHeaderField("Location"))
            c.disconnect()
            return open(next, hops + 1)
        }
        if (code != 200) { c.disconnect(); throw java.io.IOException("HTTP $code") }
        return c
    }

    /** Можно ли Касперу ставить обновления (Android 8+ спрашивает разрешение один раз). */
    fun canInstall(ctx: Context): Boolean =
        Build.VERSION.SDK_INT < 26 || ctx.packageManager.canRequestPackageInstalls()

    fun askInstallPermission(act: Activity) {
        if (Build.VERSION.SDK_INT >= 26) act.startActivity(
            Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + act.packageName)))
    }

    fun install(act: Activity, f: File) {
        val uri = FileProvider.getUriForFile(act, act.packageName + ".files", f)
        val i = Intent(Intent.ACTION_VIEW)
            .setDataAndType(uri, "application/vnd.android.package-archive")
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        act.startActivity(i)
    }
}
