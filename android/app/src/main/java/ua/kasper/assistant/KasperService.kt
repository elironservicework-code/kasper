package ua.kasper.assistant

import android.app.Notification
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.ToneGenerator
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.speech.tts.TextToSpeech
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.app.ServiceCompat
import com.k2fsa.sherpa.onnx.OfflineTts
import com.k2fsa.sherpa.onnx.OfflineTtsConfig
import com.k2fsa.sherpa.onnx.OfflineTtsModelConfig
import com.k2fsa.sherpa.onnx.OfflineTtsVitsModelConfig
import org.json.JSONObject
import org.vosk.Model
import org.vosk.Recognizer
import java.io.File
import java.util.Locale
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * Каспер в фоне: слушает слово «Каспер» на русском и украинском, понимает команду,
 * спрашивает мозг на сервере и отвечает голосом (Руслан — по-русски, Микита — по-украински).
 * Голос не записывается и не отправляется — на сервер уходит только распознанный текст.
 */
class KasperService : Service() {

    enum class Mode { LOADING, WAKE, COMMAND, BUSY, SPEAKING, STOPPED }

    companion object {
        const val NOTIF_ID = 1
        const val ACTION_STOP = "ua.kasper.STOP"
        const val ACTION_LISTEN = "ua.kasper.LISTEN"
        const val ACTION_TEXT = "ua.kasper.TEXT"
        const val EXTRA_TEXT = "text"
        const val DEVICE = "phone"
        const val RATE = 16000

        @Volatile var running = false
        @Volatile var status = "Каспер выключен"
        var statusListener: ((String) -> Unit)? = null
        var replyListener: ((String, String) -> Unit)? = null

        private val WAKE_RE = Regex("касп[еэи]р\\S*")
        private val UK_LOCAL = mapOf(
            "Слушаю" to "Слухаю", "Не расслышал." to "Не розчув.",
            "Нет связи с сервером Каспера. Проверь интернет и Tailscale." to
                "Немає звʼязку із сервером Каспера. Перевір інтернет і Tailscale.",
            "Сервер не принял ключ. Отсканируй QR-код заново." to
                "Сервер не прийняв ключ. Відскануй QR-код заново.",
            "Я ещё не подключён к серверу. Открой приложение Каспер и отсканируй QR-код." to
                "Я ще не підключений до сервера. Відкрий застосунок Каспер і відскануй QR-код.",
        )
    }

    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()
    private val speaker = Executors.newSingleThreadExecutor()
    private val poller = Executors.newSingleThreadScheduledExecutor()

    // распознавание (два языка сразу)
    private val models = HashMap<String, Model>()
    private var audioThread: Thread? = null
    @Volatile private var listening = false
    @Volatile private var needReset = false
    private var mode = Mode.LOADING
    private var lang = "ru"
    private var commandToken = Any()

    // голос
    private val voices = HashMap<String, OfflineTts>()
    private val sids = HashMap<String, Int>()
    private var sysTts: TextToSpeech? = null
    @Volatile private var speakSeq = 0
    private val queue = ArrayDeque<Pair<String, String>>()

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
        setStatus("Готовлю распознавание и голоса… (первый раз 1–2 минуты)")
        io.execute { loadModels() }
        poller.scheduleWithFixedDelay({ pollReminders() }, 10, 30, TimeUnit.SECONDS)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                Prefs(this).enabled = false
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_LISTEN -> main.post { if (running && models.isNotEmpty()) startCommand("Слушаю") }
            ACTION_TEXT -> intent.getStringExtra(EXTRA_TEXT)?.let { t ->
                main.post { if (running) process(t, if (Regex("[іїєґ]").containsMatchIn(t.lowercase())) "uk" else "ru") }
            }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        running = false
        listening = false
        mode = Mode.STOPPED
        try { audioThread?.join(1500) } catch (e: Exception) {}
        poller.shutdownNow()
        io.shutdownNow()
        speaker.shutdownNow()
        try { sysTts?.shutdown() } catch (e: Exception) {}
        voices.values.forEach { try { it.release() } catch (e: Exception) {} }
        models.values.forEach { try { it.close() } catch (e: Exception) {} }
        try { wakeLock?.release() } catch (e: Exception) {}
        status = "Каспер выключен"
        statusListener?.invoke(status)
        super.onDestroy()
    }

    // ------------------------------------------------------------ модели
    private fun loadModels() {
        try {
            val base = ModelInstaller.ensure(this)
            for (l in listOf("ru", "uk")) {
                val dir = File(base, "vosk-$l")
                if (dir.isDirectory) models[l] = Model(dir.absolutePath)
            }
            loadVoices(base)
            if (voices.isEmpty()) main.post { initSystemTts() }
            main.post {
                if (!running) return@post
                startAudio()
                speakNow("Каспер на связи.", "ru") { startWake() }
            }
        } catch (e: Throwable) {
            main.post { setStatus("Не удалось загрузить распознавание речи: ${e.message}") }
        }
    }

    private fun loadVoices(base: File) {
        val list = listOf(Triple("ru", "voice-ru", null as String?), Triple("uk", "voice-uk", "mykyta"))
        for ((l, folder, speakerName) in list) {
            try {
                val dir = File(base, folder)
                val onnx = dir.listFiles()?.firstOrNull { it.name.endsWith(".onnx") } ?: continue
                var sid = 0
                if (speakerName != null) {
                    try {
                        val json = JSONObject(File(onnx.absolutePath + ".json").readText())
                        sid = json.optJSONObject("speaker_id_map")?.optInt(speakerName, 0) ?: 0
                    } catch (e: Exception) {}
                }
                val cfg = OfflineTtsConfig(
                    model = OfflineTtsModelConfig(
                        vits = OfflineTtsVitsModelConfig(
                            model = onnx.absolutePath,
                            tokens = File(dir, "tokens.txt").absolutePath,
                            dataDir = File(dir, "espeak-ng-data").absolutePath,
                        ),
                        numThreads = 2,
                        debug = false,
                        provider = "cpu",
                    ),
                )
                voices[l] = OfflineTts(config = cfg)
                sids[l] = sid
            } catch (e: Throwable) {
                // голос этого языка не загрузился — будет запасной
            }
        }
    }

    private fun initSystemTts() {
        sysTts = TextToSpeech(this) { st ->
            if (st == TextToSpeech.SUCCESS) sysTts?.language = Locale("ru", "RU")
        }
    }

    // ------------------------------------------------------------ микрофон
    private fun startAudio() {
        if (audioThread != null) return
        audioThread = Thread({ audioLoop() }, "kasper-audio").apply { start() }
    }

    private fun score(res: JSONObject): Double {
        val words = res.optJSONArray("result") ?: return 0.0
        if (words.length() == 0) return 0.0
        var sum = 0.0
        for (i in 0 until words.length()) sum += words.getJSONObject(i).optDouble("conf", 0.0)
        return sum / words.length()
    }

    private fun audioLoop() {
        val recs = HashMap<String, Recognizer>()
        for ((l, m) in models) recs[l] = Recognizer(m, RATE.toFloat()).apply { setWords(true) }
        val minBuf = AudioRecord.getMinBufferSize(RATE, android.media.AudioFormat.CHANNEL_IN_MONO,
            android.media.AudioFormat.ENCODING_PCM_16BIT)
        val record = try {
            AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION, RATE,
                android.media.AudioFormat.CHANNEL_IN_MONO, android.media.AudioFormat.ENCODING_PCM_16BIT,
                maxOf(minBuf, 16000))
        } catch (e: SecurityException) {
            main.post { setStatus("Нет разрешения на микрофон.") }
            return
        }
        if (record.state != AudioRecord.STATE_INITIALIZED) {
            main.post { setStatus("Не могу включить микрофон. Проверь разрешение на микрофон.") }
            return
        }
        record.startRecording()
        val buf = ShortArray(2000)
        try {
            while (running) {
                val n = record.read(buf, 0, buf.size)
                if (n <= 0) continue
                if (!listening) continue
                if (needReset) {
                    recs.values.forEach { it.reset() }
                    needReset = false
                }
                val done = recs.filter { (_, r) -> r.acceptWaveForm(buf, n) }.keys
                if (done.isEmpty()) continue
                val results = HashMap<String, JSONObject>()
                for ((l, r) in recs) {
                    val raw = if (l in done) r.result else r.finalResult
                    results[l] = try { JSONObject(raw) } catch (e: Exception) { JSONObject() }
                    r.reset()
                }
                var best: String? = null
                var bestScore = -1.0
                val cur = lang
                for ((l, res) in results) {
                    if (res.optString("text").isBlank()) continue
                    val sc = score(res) + if (l == cur) 0.03 else 0.0
                    if (sc > bestScore) { best = l; bestScore = sc }
                }
                val b = best ?: continue
                val texts = results.mapValues { it.value.optString("text").trim() }
                main.post { onText(texts[b] ?: "", b, texts) }
            }
        } finally {
            try { record.stop() } catch (e: Exception) {}
            record.release()
            recs.values.forEach { try { it.close() } catch (e: Exception) {} }
        }
    }

    // ------------------------------------------------------------ режимы
    private fun startWake() {
        if (!running) return
        if (queue.isNotEmpty()) { speakQueued(); return }
        mode = Mode.WAKE
        needReset = true
        listening = true
        setStatus("Жду слово «Каспер»")
    }

    /** prompt = что сказать перед слушанием; null — только короткий сигнал. */
    private fun startCommand(prompt: String?) {
        if (!running) return
        val go: () -> Unit = {
            mode = Mode.COMMAND
            needReset = true
            listening = true
            setStatus("Слушаю команду…")
            val token = Any()
            commandToken = token
            main.postDelayed({
                if (commandToken === token && mode == Mode.COMMAND) {
                    speakNow(tr("Не расслышал.")) { startWake() }
                }
            }, 10000)
        }
        if (prompt != null) speakNow(tr(prompt), next = go) else { listening = false; beep(); main.postDelayed(go, 250) }
    }

    private fun onText(text: String, l: String, all: Map<String, String>) {
        if (!listening || text.isBlank()) return
        when (mode) {
            Mode.WAKE -> {
                val m = WAKE_RE.find(text)
                val rest = if (m != null) text.substring(m.range.last + 1).trim()
                else if (all.values.any { WAKE_RE.containsMatchIn(it) }) text.substringAfter(' ', "").trim()
                else return
                lang = l
                if (rest.length >= 2) process(rest, l) else startCommand("Слушаю")
            }
            Mode.COMMAND -> { lang = l; commandToken = Any(); process(text, l) }
            else -> {}
        }
    }

    private fun tr(s: String) = if (lang == "uk") UK_LOCAL[s] ?: s else s

    // ------------------------------------------------------------ обработка
    private fun process(text: String, l: String) {
        listening = false
        mode = Mode.BUSY
        lang = l
        setStatus("Думаю: «$text»")
        val api = Api.fromPrefs(this)
        io.execute {
            var say: String
            var sayLang = l
            var expect = false
            var silent = false
            var action: JSONObject? = null
            if (api == null) {
                say = "Я ещё не подключён к серверу. Открой приложение Каспер и отсканируй QR-код."
            } else try {
                val r = api.ask(text, DEVICE, l)
                say = r.optString("say", "")
                sayLang = r.optString("lang", l)
                expect = r.optBoolean("expect_reply", false)
                silent = r.optBoolean("silent", false)
                action = r.optJSONObject("action")
            } catch (e: Api.AuthError) {
                say = "Сервер не принял ключ. Отсканируй QR-код заново."
            } catch (e: Exception) {
                say = Offline.answer(text) ?: "Нет связи с сервером Каспера. Проверь интернет и Tailscale."
            }
            main.post {
                if (!running) return@post
                if (silent) { startWake(); return@post }
                val spoken = if (l == "uk") UK_LOCAL[say] ?: say else say
                replyListener?.invoke(text, spoken)
                action?.let { doAction(it) }
                speakNow(spoken, sayLang) { if (expect) startCommand(null) else startWake() }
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
                val list = (0 until items.length()).map {
                    val o = items.getJSONObject(it)
                    o.optString("say") to o.optString("lang", "ru")
                }
                api.ack(DEVICE, ids)
                main.post {
                    list.forEach {
                        Notifs.alert(this, "Каспер", it.first)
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
        val item = queue.removeFirstOrNull()
        if (item == null) { startWake(); return }
        speakNow(item.first, item.second) { speakQueued() }
    }

    // ------------------------------------------------------------ голос
    private fun speakNow(text: String, l: String = lang, next: (() -> Unit)? = null) {
        listening = false
        mode = Mode.SPEAKING
        val seq = ++speakSeq
        val done = {
            main.post { if (seq == speakSeq && running) (next ?: { startWake() })() }
        }
        if (text.isBlank()) { done(); return }
        speaker.execute {
            try {
                val v = voices[l] ?: voices["ru"]
                if (v != null) {
                    val audio = v.generate(text, sids[l] ?: 0, 1.0f)
                    playPcm(audio.samples, audio.sampleRate)
                } else {
                    sysSpeakBlocking(text)
                }
            } catch (e: Throwable) {
                // не получилось озвучить — идём дальше
            }
            done()
        }
    }

    private fun playPcm(samples: FloatArray, rate: Int) {
        if (samples.isEmpty()) return
        val track = AudioTrack.Builder()
            .setAudioAttributes(AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_ASSISTANT)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
            .setAudioFormat(AudioFormat.Builder()
                .setEncoding(AudioFormat.ENCODING_PCM_FLOAT)
                .setSampleRate(rate)
                .setChannelMask(AudioFormat.CHANNEL_OUT_MONO).build())
            .setTransferMode(AudioTrack.MODE_STATIC)
            .setBufferSizeInBytes(samples.size * 4)
            .build()
        try {
            track.write(samples, 0, samples.size, AudioTrack.WRITE_BLOCKING)
            track.play()
            Thread.sleep(samples.size * 1000L / rate + 150)
        } finally {
            try { track.stop() } catch (e: Exception) {}
            track.release()
        }
    }

    private fun sysSpeakBlocking(text: String) {
        val t = sysTts ?: return
        t.speak(text, TextToSpeech.QUEUE_FLUSH, null, "k")
        Thread.sleep(300)
        var waited = 0
        while (t.isSpeaking && waited < 30000) { Thread.sleep(100); waited += 100 }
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
