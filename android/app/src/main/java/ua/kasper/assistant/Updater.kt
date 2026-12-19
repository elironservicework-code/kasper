package ua.kasper.assistant

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import java.io.File
import java.net.HttpURLConnection
import java.net.URL

/** Обновление приложения прямо из Каспера: последняя сборка берётся с GitHub. */
object Updater {
    private const val PAGE = "https://github.com/elironservicework-code/kasper/releases/tag/android-latest"
    private const val APK = "https://github.com/elironservicework-code/kasper/releases/download/android-latest/kasper.apk"

    /** server = файл берётся с сервера Каспера; ready = сервер уже скачал его себе. */
    data class Info(val build: Int, val size: Long, val server: Boolean, val ready: Boolean, val progress: Int)

    fun current(ctx: Context): Int {
        val pi = ctx.packageManager.getPackageInfo(ctx.packageName, 0)
        return if (Build.VERSION.SDK_INT >= 28) pi.longVersionCode.toInt() else @Suppress("DEPRECATION") pi.versionCode
    }

    /** Номер последней сборки: сначала спрашиваем сервер Каспера, если он недоступен — GitHub. */
    fun latest(ctx: Context): Info {
        val api = Api.fromPrefs(ctx)
        if (api != null) try {
            val j = api.appInfo("android")
            val b = j.optInt("build")
            if (b > 0) return Info(b, j.optLong("size"), true, j.optInt("ready_build") >= b, j.optInt("progress"))
        } catch (e: Exception) {}
        return Info(githubBuild(), 0, false, true, 0)
    }

    private fun githubBuild(): Int {
        val c = open(URL(PAGE), 0)
        try {
            val html = c.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
            return Regex("Сборка №(\\d+)").find(html)?.groupValues?.get(1)?.toIntOrNull() ?: 0
        } finally {
            c.disconnect()
        }
    }

    fun download(ctx: Context, info: Info, progress: (Int) -> Unit): File {
        val size = info.size
        val dir = File(ctx.cacheDir, "update").apply { mkdirs() }
        dir.listFiles()?.forEach { it.delete() }
        val part = File(dir, "kasper.apk.part")
        val f = File(dir, "kasper.apk")
        val src = if (info.server) Api.fromPrefs(ctx)?.appUrl("kasper.apk") ?: APK else APK
        val c = open(URL(src), 0)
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
