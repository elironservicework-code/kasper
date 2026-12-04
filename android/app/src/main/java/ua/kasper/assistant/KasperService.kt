package ua.kasper.assistant

import android.app.Notification
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioManager
import android.media.ToneGenerator
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.app.ServiceCompat
import org.json.JSONObject
import org.vosk.Model
import org.vosk.Recognizer
import org.vosk.android.RecognitionListener
import org.vosk.android.SpeechService
import java.io.File
import java.util.Locale
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * Каспер в фоне: слушает слово «Каспер», распознаёт команду, спрашивает мозг на сервере,
 * отвечает голосом и проговаривает напоминания. Голос не записывается и не отправляется —
 * на сервер уходит только распознанный текст.
 */
class KasperService : Service(), RecognitionListener {

    enum class Mode { LOADING, WAKE, COMMAND, BUSY, SPEAKING, STOPPED }

    companion object {
        const val NOTIF_ID = 1
        const val ACTION_STOP = "ua.kasper.STOP"
        const val ACTION_LISTEN = "ua.kasper.LISTEN"
        const val ACTION_TEXT = "ua.kasper.TEXT"
        const val EXTRA_TEXT = "text"
        const val DEVICE = "phone"

        @Volatile var running = false
        @Volatile var status = "Каспер выключен"
        var statusListener: ((String) -> Unit)? = null
        var replyListener: ((String, String) -> Unit)? = null

        private val WAKE_RE = Regex("касп[еэи]р\\S*")
    }

    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()
    private val poller = Executors.newSingleThreadScheduledExecutor()

    private var model: Model? = null
    private var grammarWake = false
    private var speech: SpeechService? = null
    private var recognizer: Recognizer? = null
    private var mode = Mode.LOADING

    private var tts: TextToSpeech? = null
    private var ttsInitDone = false
    private var ttsReady = false
    private var afterSpeak: (() -> Unit)? = null
    private var lastUtt: String? = null
    private val queue = ArrayDeque<String>()

    private var wakeLock: PowerManager.WakeLock? = null
    @Volatile private var polling = false

    override fun onBind(intent: Intent?): IBinder? = null

    // ------------------------------------------------------------ жизненный цикл
    override fun onCreate() {
        super.onCreate()
        Notifs.channels(this)
        try {
            val type = if (Build.VERSION.SDK_INT >= 30) ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE else 0
            ServiceCompat.startForeground(this, NOTIF_ID, buildNotif("Запускаюсь…"), type)
        } catch (e: Exception) {
            Notifs.needTap(this)
            stopSelf()
            return
        }
        running = true
        val pm = getSystemService(POWER_SERVICE) as PowerManager
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "kasper:listen").apply {
            setReferenceCounted(false)
            acquire()
        }
        initTts()
        setStatus("Загружаю распознавание речи… (первый раз до минуты)")
        io.execute { loadModel() }
        poller.scheduleWithFixedDelay({ pollReminders() }, 5, 30, TimeUnit.SECONDS)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                Prefs(this).enabled = false
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_LISTEN -> main.post { if (running && model != null) startCommand("Слушаю") }
            ACTION_TEXT -> intent.getStringExtra(EXTRA_TEXT)?.let { t -> main.post { if (running) process(t) } }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        running = false
        mode = Mode.STOPPED
        stopRecognizer()
        try { tts?.stop(); tts?.shutdown() } catch (e: Exception) {}
        poller.shutdownNow()
        io.shutdownNow()
        try { wakeLock?.release() } catch (e: Exception) {}
        status = "Каспер выключен"
        statusListener?.invoke(status)
        super.onDestroy()
    }

    // ------------------------------------------------------------ модель
    private fun loadModel() {
        try {
            val dir = ModelInstaller.ensure(this)
            val m = Model(dir.absolutePath)
            val words = File(dir, "graph/words.txt")
            val hasWord = words.exists() && words.bufferedReader(Charsets.UTF_8).useLines { seq ->
                seq.any { it.substringBefore(' ') == "каспер" }
            }
            main.post {
                if (!running) { m.close(); return@post }
                model = m
                grammarWake = hasWord
                speakNow("Каспер на связи.") { startWake() }
            }
        } catch (e: Throwable) {
            main.post { setStatus("Не удалось загрузить распознавание речи: ${e.message}") }
        }
    }

    // ------------------------------------------------------------ распознавание
    private fun startRecognizer(grammar: String?, timeoutMs: Int = -1) {
        stopRecognizer()
        val m = model ?: return
        try {
            val r = if (grammar != null) Recognizer(m, 16000f, grammar) else Recognizer(m, 16000f)
            recognizer = r
            val s = SpeechService(r, 16000f)
            speech = s
            if (timeoutMs > 0) s.startListening(this, timeoutMs) else s.startListening(this)
        } catch (e: Exception) {
            stopRecognizer()
            setStatus("Не могу включить микрофон. Проверь разрешение на микрофон.")
            main.postDelayed({ if (running && mode == Mode.WAKE) startWake() }, 5000)
        }
    }

    private fun stopRecognizer() {
        val s = speech
        speech = null
        if (s != null) try { s.stop(); s.shutdown() } catch (e: Exception) {}
        val r = recognizer
        recognizer = null
        if (r != null) try { r.close() } catch (e: Exception) {}
    }

    private fun startWake() {
        if (!running) return
        if (queue.isNotEmpty()) { speakQueued(); return }
        mode = Mode.WAKE
        setStatus("Жду слово «Каспер»")
        startRecognizer(if (grammarWake) "[\"каспер\", \"[unk]\"]" else null)
    }

    /** prompt = что сказать перед слушанием; null — только короткий сигнал. */
    private fun startCommand(prompt: String?) {
        if (!running) return
        val go = {
            mode = Mode.COMMAND
            setStatus("Слушаю команду…")
            startRecognizer(null, 10000)
        }
        if (prompt != null) speakNow(prompt, next = go) else { stopRecognizer(); beep(); main.postDelayed(go, 250) }
    }

    private fun field(json: String?, name: String): String =
        try { JSONObject(json ?: "{}").optString(name, "") } catch (e: Exception) { "" }

    override fun onPartialResult(hypothesis: String?) {
        if (speech == null) return
        if (mode == Mode.WAKE && grammarWake && field(hypothesis, "partial").contains("каспер")) {
            startCommand("Слушаю")
        }
    }

    override fun onResult(hypothesis: String?) {
        if (speech == null) return
        val t = field(hypothesis, "text").trim()
        if (t.isEmpty()) return
        when (mode) {
            Mode.WAKE -> {
                val m = WAKE_RE.find(t) ?: return
                if (grammarWake) { startCommand("Слушаю"); return }
                // «Каспер, который час» одной фразой — сразу выполняем
                val rest = t.substring(m.range.last + 1).trim()
                if (rest.length >= 2) process(rest) else startCommand("Слушаю")
            }
            Mode.COMMAND -> process(t)
            else -> {}
        }
    }

    override fun onFinalResult(hypothesis: String?) {}

    override fun onError(exception: Exception?) {
        stopRecognizer()
        setStatus("Ошибка микрофона, перезапускаю…")
        main.postDelayed({ if (running) startWake() }, 3000)
    }

    override fun onTimeout() {
        if (mode == Mode.COMMAND) speakNow("Не расслышал.") { startWake() }
    }

    // ------------------------------------------------------------ обработка
    private fun process(text: String) {
        stopRecognizer()
        mode = Mode.BUSY
        setStatus("Думаю: «$text»")
        val api = Api.fromPrefs(this)
        io.execute {
            var say: String
            var expect = false
            var action: JSONObject? = null
            if (api == null) {
                say = "Я ещё не подключён к серверу. Открой приложение Каспер и отсканируй QR-код."
            } else try {
                val r = api.ask(text, DEVICE)
                say = r.optString("say", "Готово.")
                expect = r.optBoolean("expect_reply", false)
                action = r.optJSONObject("action")
            } catch (e: Api.AuthError) {
                say = "Сервер не принял ключ. Отсканируй QR-код заново."
            } catch (e: Exception) {
                say = Offline.answer(text) ?: "Нет связи с сервером Каспера. Проверь интернет и Tailscale."
            }
            main.post {
                if (!running) return@post
                replyListener?.invoke(text, say)
                action?.let { doAction(it) }
                speakNow(say) { if (expect) startCommand(null) else startWake() }
            }
        }
    }

    private fun doAction(a: JSONObject) {
        if (a.optString("type") == "wol") {
            val mac = a.optString("mac")
            io.execute { try { Wol.send(mac) } catch (e: Exception) {} }
        }
    }

    // ------------------------------------------------------------ напоминания
    private fun pollReminders() {
        if (polling || !running) return
        val api = Api.fromPrefs(this) ?: return
        polling = true
        try {
            val items = api.due(DEVICE)
            if (items.length() > 0) {
                val ids = (0 until items.length()).map { items.getJSONObject(it).getInt("id") }
                val texts = (0 until items.length()).map { items.getJSONObject(it).optString("say") }
                api.ack(DEVICE, ids)
                main.post {
                    texts.forEach {
                        Notifs.alert(this, "Каспер напоминает", it)
                        queue.addLast(it)
                    }
                    if (mode == Mode.WAKE) speakQueued()
                }
            }
        } catch (e: Exception) {
            // нет связи — попробуем через 30 секунд
        } finally {
            polling = false
        }
    }

    private fun speakQueued() {
        val t = queue.removeFirstOrNull()
        if (t == null) { startWake(); return }
        speakNow(t) { speakQueued() }
    }

    // ------------------------------------------------------------ голос
    private fun initTts() {
        tts = TextToSpeech(this) { st ->
            main.post {
                if (st == TextToSpeech.SUCCESS) {
                    val t = tts
                    val r = t?.setLanguage(Locale("ru", "RU")) ?: TextToSpeech.LANG_NOT_SUPPORTED
                    ttsReady = r != TextToSpeech.LANG_MISSING_DATA && r != TextToSpeech.LANG_NOT_SUPPORTED
                    if (!ttsReady) setStatus("Нет русского голоса. Установи: Настройки → Синтез речи → русский язык.")
                    t?.setAudioAttributes(AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_ASSISTANT)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                        .build())
                    t?.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
                        override fun onStart(utteranceId: String?) {}
                        override fun onDone(utteranceId: String?) { main.post { if (utteranceId == lastUtt) finishSpeak() } }
                        @Deprecated("Deprecated in Java")
                        override fun onError(utteranceId: String?) { main.post { if (utteranceId == lastUtt) finishSpeak() } }
                    })
                } else {
                    setStatus("Синтез речи недоступен на этом телефоне.")
                }
                ttsInitDone = true
            }
        }
    }

    private fun speakNow(text: String, tries: Int = 0, next: (() -> Unit)? = null) {
        stopRecognizer()
        mode = Mode.SPEAKING
        if (!ttsInitDone && tries < 20) {
            main.postDelayed({ speakNow(text, tries + 1, next) }, 250)
            return
        }
        val t = tts
        afterSpeak = next
        if (t == null || !ttsReady) {
            lastUtt = null
            main.postDelayed({ finishSpeakForce() }, 300)
            return
        }
        val id = "k" + SystemClock.elapsedRealtime()
        lastUtt = id
        t.speak(text, TextToSpeech.QUEUE_FLUSH, null, id)
        // страховка: если телефон не сообщит об окончании речи
        main.postDelayed({ if (lastUtt == id) finishSpeak() }, 5000L + text.length * 90L)
    }

    private fun finishSpeak() {
        if (mode != Mode.SPEAKING) return
        finishSpeakForce()
    }

    private fun finishSpeakForce() {
        lastUtt = null
        val n = afterSpeak
        afterSpeak = null
        if (!running) return
        if (n != null) n() else startWake()
    }

    private fun beep() {
        try {
            val tg = ToneGenerator(AudioManager.STREAM_MUSIC, 60)
            tg.startTone(ToneGenerator.TONE_PROP_BEEP, 150)
            main.postDelayed({ tg.release() }, 400)
        } catch (e: Exception) {}
    }

    // ------------------------------------------------------------ статус и уведомление
    private fun setStatus(s: String) {
        status = s
        statusListener?.let { l -> main.post { l(s) } }
        if (running) try {
            NotificationManagerCompat.from(this).notify(NOTIF_ID, buildNotif(s))
        } catch (e: SecurityException) {}
    }

    private fun buildNotif(text: String): Notification {
        val listen = PendingIntent.getService(this, 1,
            Intent(this, KasperService::class.java).setAction(ACTION_LISTEN), PendingIntent.FLAG_IMMUTABLE)
        val stop = PendingIntent.getService(this, 2,
            Intent(this, KasperService::class.java).setAction(ACTION_STOP), PendingIntent.FLAG_IMMUTABLE)
        return NotificationCompat.Builder(this, Notifs.CH_LISTEN)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle("Каспер")
            .setContentText(text)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setContentIntent(Notifs.openApp(this))
            .addAction(0, "Говорить", listen)
            .addAction(0, "Выключить", stop)
            .build()
    }
}
