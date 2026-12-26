package ua.kasper.assistant

import android.app.Notification
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.ToneGenerator
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.speech.tts.TextToSpeech
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.app.ServiceCompat
import com.k2fsa.sherpa.onnx.GeneratedAudio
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
import java.util.concurrent.Future
import java.util.concurrent.TimeUnit

/**
 * Каспер в фоне.
 * 1) Слово «Каспер» ловится без интернета (Vosk) — звук никуда не уходит.
 * 2) Саму команду после сигнала распознаёт Google (точнее, понимает русский и украинский).
 *    Если Google недоступен — команду распознаёт Vosk.
 * 3) Мозг на сервере решает, что ответить и что сделать; телефон выполняет действие и отвечает голосом
 *    (Руслан — по-русски, Микита — по-украински), фраза за фразой, чтобы начать говорить быстрее.
 */
class KasperService : Service() {

    enum class Mode { LOADING, WAKE, COMMAND, GOOGLE, CONFIRM, BUSY, SPEAKING, STOPPED }

    companion object {
        const val TAG = "Kasper"
        const val NOTIF_ID = 1
        const val ACTION_STOP = "ua.kasper.STOP"
        const val ACTION_LISTEN = "ua.kasper.LISTEN"
        const val ACTION_REPLY = "ua.kasper.REPLY"
        const val ACTION_TEXT = "ua.kasper.TEXT"
        const val EXTRA_TEXT = "text"
        @Volatile var DEVICE = "phone"
        const val RATE = 16000

        @Volatile var running = false
        @Volatile var status = "Каспер выключен"
        var statusListener: ((String) -> Unit)? = null
        var replyListener: ((String, String) -> Unit)? = null

        private val WAKE_RE = Regex("касп[еэи]р\\S*")
        private val YES_RE = Regex("^(да|так|ага|угу|давай|конечно|звони|звони давай|подтверждаю|да да|так так|авжеж|звісно|дзвони)\\b")
        private val NO_RE = Regex("^(нет|ні|не|не надо|не треба|отмена|скасуй|стоп)\\b")
        private val STOP_RE = Regex("(стоп|хватит|выключи|вимкни|досить|тихо|заткнись)")
        private val BARGE_RE = Regex("(стоп|хватит|замолчи|заткнись|помолчи|погоди|подожди|тихо|досить|помовч|зачекай)")
        private val UK_LOCAL = mapOf(
            "Слушаю" to "Слухаю", "Не расслышал." to "Не розчув.",
            "Нет связи с сервером Каспера. Проверь интернет и Tailscale." to
                "Немає звʼязку із сервером Каспера. Перевір інтернет і Tailscale.",
            "Сервер не принял ключ. Отсканируй QR-код заново." to
                "Сервер не прийняв ключ. Відскануй QR-код заново.",
            "Я ещё не подключён к серверу. Открой приложение Каспер и отсканируй QR-код." to
                "Я ще не підключений до сервера. Відкрий застосунок Каспер і відскануй QR-код.",
            "Скажи «да» или «нет»." to "Скажи «так» або «ні».",
            "Позвонить: %s?" to "Подзвонити: %s?",
            "Не нашёл контакт «%s»." to "Не знайшов контакт «%s».",
            "Разреши доступ к контактам и звонкам: открой приложение Каспер и нажми «Звонки по контактам»." to
                "Дозволь доступ до контактів і дзвінків: відкрий застосунок Каспер і натисни «Дзвінки за контактами».",
            "Хорошо, не звоню." to "Добре, не дзвоню.", "Хорошо." to "Добре.",
            "Не нашёл приложение «%s»." to "Не знайшов застосунок «%s».",
            "Открываю %s." to "Відкриваю %s.",
            "Нажми на уведомление, чтобы открыть %s. Чтобы открывать сразу, разреши «Поверх других окон» в Каспере." to
                "Натисни на сповіщення, щоб відкрити %s. Щоб відкривати одразу, дозволь «Поверх інших вікон» у Каспері.",
            "Не получилось включить фонарик." to "Не вдалося увімкнути ліхтарик.",
            "Звоню." to "Дзвоню.",
            "Разреши менять яркость: открой приложение Каспер и нажми «Разрешить менять яркость»." to
                "Дозволь змінювати яскравість: відкрий застосунок Каспер і натисни «Дозволити змінювати яскравість».",
            "Включи управление телефоном: открой приложение Каспер и нажми «Управление приложениями»." to
                "Увімкни керування телефоном: відкрий застосунок Каспер і натисни «Керування застосунками».",
        )
    }

    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()
    private val speaker = Executors.newSingleThreadExecutor()
    private val generator = Executors.newSingleThreadExecutor()
    private val poller = Executors.newSingleThreadScheduledExecutor()
    private lateinit var prefs: Prefs

    // распознавание слова «Каспер» (и запасное распознавание команд)
    private var model: Model? = null
    private var audioThread: Thread? = null
    @Volatile private var listening = false
    @Volatile private var needReset = false
    @Volatile private var micPaused = false
    @Volatile private var micIdle = false
    private var mode = Mode.LOADING
    private var lang = "ru"
    private var commandToken = Any()

    // распознавание команды через Google
    private var recognizer: SpeechRecognizer? = null
    private var googleToken = Any()
    /** Идёт разговор: после ответа слушаем дальше без слова пробуждения. */
    private var inDialog = false
    /** Режим «не слушай»: ждём только «проснись». 0 — до команды, иначе время пробуждения. */
    private var sleeping = false
    private var sleepUntil = 0L
    private var googleFailUntil = 0L
    private var detectedLang: String? = null

    // подтверждение (звонок)
    private var pendingYes: (() -> Unit)? = null

    // голос
    private val voices = HashMap<String, OfflineTts>()
    private val sids = HashMap<String, Int>()
    private var sysTts: TextToSpeech? = null
    private var wakeRing: android.media.Ringtone? = null
    @Volatile private var speakSeq = 0
    @Volatile private var speakingText = ""           // что Каспер сейчас говорит — для эхо-защиты перебивки
    @Volatile private var speakTrack: AudioTrack? = null  // текущий звук — чтобы оборвать на перебивке
    private var netCb: ConnectivityManager.NetworkCallback? = null  // слежение за приходом в сеть
    private val queue = ArrayDeque<Pair<String, String>>()

    private var wakeLock: PowerManager.WakeLock? = null
    @Volatile private var polling = false

    override fun onBind(intent: Intent?): IBinder? = null

    // ------------------------------------------------------------ жизненный цикл
    override fun onCreate() {
        super.onCreate()
        prefs = Prefs(this)
        DEVICE = prefs.deviceId
        lang = prefs.lang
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
        initSystemTts()
        setStatus("Готовлю распознавание и голоса… (первый раз 1–2 минуты)")
        io.execute { loadModels() }
        poller.scheduleWithFixedDelay({ pollReminders() }, 10, 30, TimeUnit.SECONDS)
        poller.scheduleWithFixedDelay({ pollInbox() }, 5, 5, TimeUnit.SECONDS)
        poller.scheduleWithFixedDelay({ try { Notifs.watchEnsure(this) } catch (e: Exception) {} }, 20, 60, TimeUnit.SECONDS)
        watchNetwork()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                Prefs(this).enabled = false
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_LISTEN -> main.post { if (running && model != null) listenCommand("Слушаю") }
            ACTION_REPLY -> {
                // ответ из уведомления — например, продиктованный на часах
                val t = androidx.core.app.RemoteInput.getResultsFromIntent(intent)
                    ?.getCharSequence(Notifs.KEY_REPLY)?.toString()?.trim()
                if (!t.isNullOrEmpty()) main.post { if (running) process(t, guessLang(t, prefs.lang), true) }
            }
            ACTION_TEXT -> intent.getStringExtra(EXTRA_TEXT)?.let { t ->
                main.post { if (running) process(t, guessLang(t, prefs.lang)) }
            }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        running = false
        listening = false
        mode = Mode.STOPPED
        unwatchNetwork()
        try { recognizer?.destroy() } catch (e: Exception) {}
        try { audioThread?.join(1500) } catch (e: Exception) {}
        poller.shutdownNow()
        io.shutdownNow()
        speaker.shutdownNow()
        generator.shutdownNow()
        try { sysTts?.shutdown() } catch (e: Exception) {}
        voices.values.forEach { try { it.release() } catch (e: Exception) {} }
        try { model?.close() } catch (e: Exception) {}
        try { wakeLock?.release() } catch (e: Exception) {}
        status = "Каспер выключен"
        statusListener?.invoke(status)
        super.onDestroy()
    }

    // ------------------------------------------------------------ модели
    private fun loadModels() {
        try {
            val base = ModelInstaller.ensure(this)
            model = Model(File(base, "vosk-ru").absolutePath)
            loadVoices(base)
            main.post {
                if (!running) return@post
                startAudio()
                speakNow(if (lang == "uk") "Каспер на звʼязку." else "Каспер на связи.", lang) { startWake() }
            }
        } catch (e: Throwable) {
            main.post { setStatus("Не удалось загрузить распознавание речи: ${e.message}") }
        }
    }

    private fun loadVoices(base: File) {
        val list = listOf(Triple("ru", "voice-ru", null as String?), Triple("uk", "voice-uk", "mykyta"))
        val sharedEspeak = File(base, "voice-ru/espeak-ng-data")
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
                val espeak = File(dir, "espeak-ng-data").takeIf { it.isDirectory } ?: sharedEspeak
                val cfg = OfflineTtsConfig(
                    model = OfflineTtsModelConfig(
                        vits = OfflineTtsVitsModelConfig(
                            model = onnx.absolutePath,
                            tokens = File(dir, "tokens.txt").absolutePath,
                            dataDir = espeak.absolutePath,
                        ),
                        numThreads = 4,
                        debug = false,
                        provider = "cpu",
                    ),
                )
                voices[l] = OfflineTts(config = cfg)
                sids[l] = sid
            } catch (e: Throwable) {
                Log.w(TAG, "голос $l не загрузился", e)
            }
        }
    }

    private fun initSystemTts() {
        sysTts = TextToSpeech(this) { st ->
            if (st == TextToSpeech.SUCCESS) sysTts?.language = Locale("ru", "RU")
        }
    }

    // ------------------------------------------------------------ микрофон (Vosk)
    private fun startAudio() {
        if (audioThread != null) return
        audioThread = Thread({ audioLoop() }, "kasper-audio").apply { start() }
    }

    private fun avgConf(words: List<JSONObject>): Double =
        if (words.isEmpty()) 0.0 else words.sumOf { it.optDouble("conf", 0.0) } / words.size

    private fun audioLoop() {
        val m = model ?: return
        val rec = Recognizer(m, RATE.toFloat()).apply { setWords(true) }
        val minBuf = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        val record = try {
            AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION, RATE,
                AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, maxOf(minBuf, 16000))
        } catch (e: SecurityException) {
            main.post { setStatus("Нет разрешения на микрофон.") }
            return
        }
        if (record.state != AudioRecord.STATE_INITIALIZED) {
            main.post { setStatus("Не могу включить микрофон. Проверь разрешение на микрофон.") }
            return
        }
        record.startRecording()
        var recording = true
        val buf = ShortArray(1600)
        try {
            while (running) {
                if (micPaused) {
                    // микрофон нужен Google — отдаём его
                    if (recording) { try { record.stop() } catch (e: Exception) {}; recording = false }
                    micIdle = true
                    Thread.sleep(40)
                    continue
                }
                if (!recording) {
                    try { record.startRecording() } catch (e: Exception) {}
                    recording = true
                    micIdle = false
                    needReset = true
                }
                val n = record.read(buf, 0, buf.size)
                val barge = (mode == Mode.SPEAKING)   // слушаем и пока Каспер говорит — для перебивки
                if (n <= 0 || (!listening && !barge)) continue
                if (needReset) { rec.reset(); needReset = false }
                if (!rec.acceptWaveForm(buf, n)) {
                    // внутри фразы Vosk финал не отдаёт — для быстрой перебивки смотрим частичный результат
                    if (barge) {
                        val p = try { JSONObject(rec.partialResult).optString("partial").trim() } catch (e: Exception) { "" }
                        if (p.length >= 3) main.post { onBargeIn(p) }
                    }
                    continue
                }
                val res = try { JSONObject(rec.result) } catch (e: Exception) { continue }
                val text = res.optString("text").trim()
                if (text.isEmpty()) continue
                if (barge) { main.post { onBargeIn(text) }; continue }
                val arr = res.optJSONArray("result")
                val words = if (arr == null) emptyList() else (0 until arr.length()).map { arr.getJSONObject(it) }
                main.post { onText(text, words) }
            }
        } finally {
            try { record.stop() } catch (e: Exception) {}
            record.release()
            try { rec.close() } catch (e: Exception) {}
        }
    }

    // ------------------------------------------------------------ режимы
    private fun startWake() {
        if (!running) return
        if (queue.isNotEmpty()) { speakQueued(); return }
        mode = Mode.WAKE
        needReset = true
        listening = true
        inDialog = false
        setStatus(if (sleeping) "Не слушаю (сплю). Скажи «${Phrases.list(prefs.wakeupPhrase, Phrases.DEFAULT_WAKEUP).first()}»"
                  else "Жду слово «${prefs.wakePhrase}»")
    }

    /** После ответа: продолжить разговор без слова пробуждения или вернуться к ожиданию. */
    private fun afterReply(expect: Boolean) {
        if (expect) { listenCommand(null); return }
        if (inDialog && prefs.conversation) { dialogNext = true; listenCommand(null); return }
        startWake()
    }

    private var dialogNext = false

    private fun goSleep(text: String) {
        val mins = Phrases.sleepMinutes(text)
        sleeping = true
        sleepUntil = if (mins > 0) System.currentTimeMillis() + mins * 60_000L else 0L
        inDialog = false
        val wake = Phrases.list(prefs.wakeupPhrase, Phrases.DEFAULT_WAKEUP).first()
        val msg = (if (mins > 0) "Хорошо, не слушаю $mins мин." else "Хорошо, не слушаю.") + " Скажи «$wake», чтобы вернуть меня."
        speakNow(msg) { startWake() }
        if (mins > 0) main.postDelayed({
            if (sleeping && sleepUntil > 0 && System.currentTimeMillis() >= sleepUntil - 1000) wakeUp()
        }, mins * 60_000L)
    }

    private fun wakeUp() {
        sleeping = false
        sleepUntil = 0L
        speakNow(if (lang == "uk") "Я знову слухаю." else "Я снова слушаю.") { startWake() }
    }

    /** Слушать команду: через Google (точнее), если он доступен, иначе офлайн. */
    private fun listenCommand(prompt: String?) {
        if (!running) return
        val google = prefs.google && System.currentTimeMillis() > googleFailUntil &&
            SpeechRecognizer.isRecognitionAvailable(this)
        if (!google) { startCommand(prompt); return }
        listening = false
        if (prompt != null) speakNow(tr(prompt), next = { startGoogle() })
        else { beep(); main.postDelayed({ startGoogle() }, 180) }
    }

    /** Запасной вариант: команду распознаёт Vosk (только русский). */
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

    private fun onText(text: String, words: List<JSONObject>) {
        if (!listening || text.isBlank()) return
        if (Alarms.ringing && STOP_RE.containsMatchIn(text)) {
            Alarms.dismissRinging(this)
            return
        }
        if (sleeping) {
            if (mode != Mode.WAKE) return
            if (sleepUntil > 0 && System.currentTimeMillis() > sleepUntil) { wakeUp(); return }
            if (Phrases.list(prefs.wakeupPhrase, Phrases.DEFAULT_WAKEUP).any { Phrases.find(it, text) != null }) wakeUp()
            return
        }
        when (mode) {
            Mode.WAKE -> {
                val hit = Phrases.find(prefs.wakePhrase, text) ?: return
                val tw = Phrases.words(text)
                val rest = tw.drop(hit.last + 1).joinToString(" ").trim()
                val idx = hit.last
                val restConf = avgConf(if (idx >= 0 && idx < words.size) words.drop(idx + 1) else emptyList())
                inDialog = true
                if (rest.length >= 2 && prefs.lang == "ru" && restConf >= 0.85) {
                    process(rest, "ru")          // сказали всё сразу и чётко — не переспрашиваем
                } else if (rest.length >= 2) {
                    listenCommand("Слушаю")       // фраза неразборчива — слушаем ещё раз, точнее
                } else {
                    listenCommand(null)           // короткий сигнал, потом команда
                }
            }
            Mode.COMMAND -> { commandToken = Any(); process(text, "ru") }
            Mode.CONFIRM -> {
                commandToken = Any()
                val t = text.lowercase()
                val yes = pendingYes
                pendingYes = null
                if (YES_RE.containsMatchIn(t) && yes != null) yes()
                else speakNow(tr("Хорошо.")) { startWake() }
            }
            else -> {}
        }
    }

    // Перебивка: пока Каспер говорит, услышал «стоп» или своё имя — замолкает и слушает.
    // В наушниках чисто (нет эха). На динамике эхо-защита: не реагируем на собственные слова.
    private fun onBargeIn(text: String) {
        if (mode != Mode.SPEAKING) return
        val t = text.lowercase().trim()
        if (t.length < 3) return
        val self = speakingText
        if (self.isNotEmpty() && self.contains(t)) return     // это свой же голос из динамика — игнор
        val stop = BARGE_RE.containsMatchIn(t)
        // на имя реагируем, только если оно не звучит в собственной фразе (или в наушниках эха нет)
        val wake = WAKE_RE.containsMatchIn(t) && (headphonesOn() || !self.contains("каспер"))
        if (!stop && !wake) return
        speakSeq++            // прерывает цикл воспроизведения в speakNow/speakSmart
        stopSpeaking()        // гасим текущий звук немедленно
        speakingText = ""
        needReset = true
        if (wake) {
            val hit = Phrases.find(prefs.wakePhrase, t)
            val rest = if (hit != null) Phrases.words(t).drop(hit.last + 1).joinToString(" ").trim() else ""
            inDialog = true
            if (rest.length >= 2) process(rest, "ru") else listenCommand(null)
        } else {
            beep(); startWake()
        }
    }

    private fun stopSpeaking() {
        speakTrack?.let { tk ->
            try { tk.pause() } catch (e: Exception) {}
            try { tk.flush() } catch (e: Exception) {}
            try { tk.stop() } catch (e: Exception) {}
        }
    }

    private fun headphonesOn(): Boolean = try {
        val am = getSystemService(AUDIO_SERVICE) as AudioManager
        am.getDevices(AudioManager.GET_DEVICES_OUTPUTS).any {
            it.type == AudioDeviceInfo.TYPE_WIRED_HEADPHONES ||
            it.type == AudioDeviceInfo.TYPE_WIRED_HEADSET ||
            it.type == AudioDeviceInfo.TYPE_BLUETOOTH_A2DP ||
            it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO
        }
    } catch (e: Exception) { false }

    // имя текущей Wi-Fi сети (нужно для встречи «дома/на работе»). Пустая строка, если нет доступа.
    private fun currentSsid(): String = try {
        val wifi = applicationContext.getSystemService(WIFI_SERVICE) as android.net.wifi.WifiManager
        val s = (wifi.connectionInfo?.ssid ?: "").trim('"')
        if (s.isBlank() || s.equals("<unknown ssid>", true) || s == "0x") "" else s
    } catch (e: Exception) { "" }

    // как только телефон вошёл в Wi-Fi — сообщаем серверу имя сети, чтобы Каспер встретил
    private fun watchNetwork() {
        try {
            val cm = getSystemService(CONNECTIVITY_SERVICE) as ConnectivityManager
            val req = NetworkRequest.Builder().addTransportType(NetworkCapabilities.TRANSPORT_WIFI).build()
            val cb = object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) {
                    main.postDelayed({
                        if (!running) return@postDelayed
                        val ssid = currentSsid()
                        if (ssid.isNotBlank()) io.execute {
                            try { Api.fromPrefs(this@KasperService)?.net(DEVICE, ssid) } catch (e: Exception) {}
                        }
                    }, 1500)   // дать Wi-Fi устаканиться, чтобы имя сети прочиталось
                }
            }
            cm.registerNetworkCallback(req, cb)
            netCb = cb
        } catch (e: Exception) {}
    }

    private fun unwatchNetwork() {
        netCb?.let {
            try { (getSystemService(CONNECTIVITY_SERVICE) as ConnectivityManager).unregisterNetworkCallback(it) } catch (e: Exception) {}
        }
        netCb = null
    }

    // ------------------------------------------------------------ Google
    private fun recognizerIntent(): Intent {
        val primary = if (prefs.lang == "uk") "uk-UA" else "ru-RU"
        val other = if (primary == "uk-UA") "ru-RU" else "uk-UA"
        return Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
            putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
            putExtra(RecognizerIntent.EXTRA_LANGUAGE, primary)
            putExtra("android.speech.extra.EXTRA_ADDITIONAL_LANGUAGES", arrayOf(other))
            putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1)
            putExtra(RecognizerIntent.EXTRA_CALLING_PACKAGE, packageName)
            putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, false)
            if (Build.VERSION.SDK_INT >= 34) {
                putExtra(RecognizerIntent.EXTRA_ENABLE_LANGUAGE_DETECTION, true)
                putExtra(RecognizerIntent.EXTRA_LANGUAGE_DETECTION_ALLOWED_LANGUAGES, arrayListOf(primary, other))
            }
        }
    }

    private fun startGoogle() {
        if (!running) return
        mode = Mode.GOOGLE
        listening = false
        micPaused = true
        detectedLang = null
        setStatus("Слушаю команду…")
        val token = Any()
        googleToken = token
        val started = System.currentTimeMillis()
        // ждём, пока Vosk отпустит микрофон
        fun go() {
            if (googleToken !== token) return
            if (!micIdle && System.currentTimeMillis() - started < 600) { main.postDelayed({ go() }, 30); return }
            val sr = try { SpeechRecognizer.createSpeechRecognizer(this) } catch (e: Exception) { null }
            if (sr == null) { googleFailed(token, -1); return }
            recognizer = sr
            sr.setRecognitionListener(object : RecognitionListener {
                override fun onResults(b: Bundle?) {
                    if (googleToken !== token) return
                    val text = b?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)?.firstOrNull()?.trim().orEmpty()
                    endGoogle()
                    if (text.isEmpty()) { notHeard(); return }
                    val l = guessLang(text, detectedLang ?: prefs.lang)
                    if (l != prefs.lang) prefs.lang = l
                    process(text, l)
                }
                override fun onError(error: Int) {
                    if (googleToken !== token) return
                    googleFailed(token, error)
                }
                override fun onLanguageDetection(results: Bundle) {
                    results.getString(SpeechRecognizer.DETECTED_LANGUAGE)?.let { detectedLang = it.take(2) }
                }
                override fun onReadyForSpeech(p: Bundle?) {}
                override fun onBeginningOfSpeech() {}
                override fun onRmsChanged(v: Float) {}
                override fun onBufferReceived(b: ByteArray?) {}
                override fun onEndOfSpeech() { setStatus("Думаю…") }
                override fun onPartialResults(b: Bundle?) {}
                override fun onEvent(t: Int, b: Bundle?) {}
            })
            try {
                sr.startListening(recognizerIntent())
            } catch (e: Exception) {
                googleFailed(token, -2)
                return
            }
            main.postDelayed({
                if (googleToken === token) { try { sr.cancel() } catch (e: Exception) {}; endGoogle(); notHeard() }
            }, 15000)
        }
        go()
    }

    private fun endGoogle() {
        googleToken = Any()
        try { recognizer?.destroy() } catch (e: Exception) {}
        recognizer = null
        micPaused = false
    }

    private fun googleFailed(token: Any, error: Int) {
        if (googleToken !== token) return
        endGoogle()
        if (error == SpeechRecognizer.ERROR_NO_MATCH || error == SpeechRecognizer.ERROR_SPEECH_TIMEOUT) {
            notHeard()
            return
        }
        // Google не работает (нет интернета, нет приложения Google и т. п.) — 10 минут слушаем сами
        Log.w(TAG, "Google recognizer error $error")
        googleFailUntil = System.currentTimeMillis() + 10 * 60_000
        startCommand("Слушаю")
    }

    private fun notHeard() {
        if (dialogNext) { dialogNext = false; startWake(); return }   // разговор закончился тишиной
        speakNow(tr("Не расслышал.")) { startWake() }
    }

    /** Язык фразы: по буквам, иначе — тот, что вернул распознаватель, иначе — обычный. */
    private fun guessLang(text: String, fallback: String): String {
        val t = text.lowercase()
        return when {
            Regex("[іїєґ]").containsMatchIn(t) -> "uk"
            Regex("[ыэъё]").containsMatchIn(t) -> "ru"
            fallback == "uk" -> "uk"
            else -> "ru"
        }
    }

    private fun tr(s: String) = if (lang == "uk") UK_LOCAL[s] ?: s else s
    private fun trf(s: String, arg: String) = tr(s).format(arg)

    // ------------------------------------------------------------ обработка
    private fun process(text: String, l: String, fromWatch: Boolean = false) {
        dialogNext = false
        val low = Phrases.words(text).joinToString(" ")
        if (Phrases.words(text).size <= 7 &&
            Phrases.list(prefs.sleepPhrase, Phrases.DEFAULT_SLEEP).any { Phrases.find(it, text) != null }) {
            lang = l
            goSleep(text)
            return
        }
        if (Phrases.STOP_DIALOG.containsMatchIn(low)) {
            lang = l
            inDialog = false
            speakNow(tr("Хорошо.")) { startWake() }
            return
        }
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
            var ttsProvider = "offline"
            var ttsVoice = ""
            if (api == null) {
                say = "Я ещё не подключён к серверу. Открой приложение Каспер и отсканируй QR-код."
            } else try {
                val r = api.ask(text, DEVICE, l, currentSsid())
                say = r.optString("say", "")
                sayLang = r.optString("lang", l)
                expect = r.optBoolean("expect_reply", false)
                silent = r.optBoolean("silent", false)
                action = r.optJSONObject("action")
                ttsProvider = r.optString("tts", "offline")
                ttsVoice = r.optString("voice", "")
            } catch (e: Api.AuthError) {
                say = "Сервер не принял ключ. Отсканируй QR-код заново."
            } catch (e: Exception) {
                say = Offline.answer(text) ?: "Нет связи с сервером Каспера. Проверь интернет и Tailscale."
            }
            main.post {
                if (!running) return@post
                if (silent) { inDialog = false; startWake(); return@post }
                val spoken = if (l == "uk") UK_LOCAL[say] ?: say else say
                if (spoken.isNotBlank()) replyListener?.invoke(text, spoken)
                if (fromWatch) Notifs.watchReply(this, text, spoken.ifBlank { "Готово." })
                val after: () -> Unit = { afterReply(expect) }
                val a = action
                if (a != null) runAction(a, spoken, sayLang, after)
                else speakSmart(spoken, sayLang, ttsProvider, ttsVoice, after)
            }
        }
    }

    private fun runAction(a: JSONObject, say: String, sayLang: String, after: () -> Unit) {
        when (a.optString("type")) {
            "wol" -> {
                val mac = a.optString("mac")
                io.execute { try { Wol.send(mac) } catch (e: Exception) {} }
                speakNow(say, sayLang, after)
            }
            "alarm", "timer" -> {
                Alarms.add(this, a.optString("type"), a.optLong("at") * 1000, a.optString("label"))
                speakNow(say, sayLang, after)
            }
            "alarm_cancel" -> {
                Alarms.cancel(this, a.optString("kind", "alarm"))
                speakNow(say, sayLang, after)
            }
            "media" -> {
                val cmd = a.optString("cmd")
                if (cmd == "play") speakNow(say, sayLang) { PhoneActions.media(this, cmd); after() }
                else { PhoneActions.media(this, cmd); speakNow(say, sayLang, after) }
            }
            "volume" -> {
                val cmd = a.optString("cmd")
                if (cmd == "mute") speakNow(say, sayLang) { PhoneActions.volume(this, cmd, 0); after() }
                else { PhoneActions.volume(this, cmd, a.optInt("value", 50)); speakNow(say, sayLang, after) }
            }
            "torch" -> {
                val ok = PhoneActions.torch(this, a.optBoolean("on", true))
                speakNow(if (ok) say else tr("Не получилось включить фонарик."), sayLang, after)
            }
            "lang" -> {
                val v = a.optString("value", "ru")
                prefs.lang = v
                lang = v
                speakNow(say, v, after)
            }
            "url" -> {
                PhoneActions.openUrl(this, a.optString("app_url"), a.optString("url"), a.optString("pkg"))
                speakNow(say, sayLang, after)
            }
            "msg_reply" -> {
                val ok = KasperNotifs.reply(this, a.optString("app"), a.optString("chat"), a.optString("text"))
                speakNow(if (ok) tr("Отправил.") else tr("Не получилось ответить: уведомление от этого чата уже закрыто. Откройте чат и ответьте сами."), sayLang, after)
            }
            "brightness" -> {
                val ok = PhoneActions.brightness(this, a.optString("cmd", "set"), a.optInt("value", 20))
                speakNow(if (ok) say else tr("Разреши менять яркость: открой приложение Каспер и нажми «Разрешить менять яркость»."), sayLang, after)
            }
            "a11y" -> {
                val svc = KasperA11y.instance
                if (svc == null) {
                    speakNow(tr("Включи управление телефоном: открой приложение Каспер и нажми «Управление приложениями»."), sayLang, after)
                } else {
                    val cmd = a.optString("cmd")
                    if (cmd == "home" || cmd == "back" || cmd == "recents" || cmd == "lock") {
                        speakNow(say, sayLang) { svc.run(cmd); after() }
                    } else { svc.run(cmd); speakNow(say, sayLang, after) }
                }
            }
            "open" -> {
                val name = a.optString("name")
                io.execute {
                    val app = try { PhoneActions.findApp(this, name) } catch (e: Exception) { null }
                    main.post {
                        if (app == null) { speakNow(trf("Не нашёл приложение «%s».", name), sayLang, after); return@post }
                        val opened = PhoneActions.openApp(this, app)
                        speakNow(if (opened) trf("Открываю %s.", app.label)
                            else trf("Нажми на уведомление, чтобы открыть %s. Чтобы открывать сразу, разреши «Поверх других окон» в Каспере.", app.label),
                            sayLang, after)
                    }
                }
            }
            "call" -> {
                val name = a.optString("name")
                if (!PhoneActions.hasCallPerms(this)) {
                    speakNow(tr("Разреши доступ к контактам и звонкам: открой приложение Каспер и нажми «Звонки по контактам»."), sayLang, after)
                    return
                }
                io.execute {
                    val c = try { PhoneActions.findContact(this, name) } catch (e: Exception) { null }
                    main.post {
                        if (c == null) { speakNow(trf("Не нашёл контакт «%s».", name), sayLang, after); return@post }
                        askConfirm(trf("Позвонить: %s?", c.name)) {
                            speakNow(tr("Звоню.")) {
                                PhoneActions.call(this, c.number)
                                startWake()
                            }
                        }
                    }
                }
            }
            else -> speakNow(say, sayLang, after)
        }
    }

    /** Спросить «да/нет». Подтверждение слушаем офлайн (быстро). */
    private fun askConfirm(question: String, onYes: () -> Unit) {
        pendingYes = onYes
        speakNow(question + " " + tr("Скажи «да» или «нет».")) {
            mode = Mode.CONFIRM
            needReset = true
            listening = true
            setStatus("Жду «да» или «нет»…")
            val token = Any()
            commandToken = token
            main.postDelayed({
                if (commandToken === token && mode == Mode.CONFIRM) {
                    pendingYes = null
                    speakNow(tr("Хорошо, не звоню.")) { startWake() }
                }
            }, 8000)
        }
    }

    // ------------------------------------------------------------ команды с других устройств
    private fun pollInbox() {
        if (!running) return
        val api = Api.fromPrefs(this) ?: return
        try {
            val items = api.inbox(DEVICE)
            for (i in 0 until items.length()) {
                val a = items.getJSONObject(i)
                main.post { runRemote(a) }
            }
            serverOk()
        } catch (e: Api.AuthError) {
        } catch (e: Exception) {
            serverFail()
        }
    }

    // ------------------------------------------------------------ связь с сервером
    private var failSince = 0L
    private var failWarned = false
    private var lastHealth = 0L

    private fun serverOk() {
        val now = System.currentTimeMillis()
        if (failWarned) {
            Notifs.alert(this, "Каспер", "✅ Связь с сервером восстановилась.")
            failWarned = false
        }
        failSince = 0L
        when (Api.lastSwitch) {
            "backup" -> Notifs.alert(this, "Каспер", "Основной сервер не отвечает — работаю через резервный.")
            "primary" -> Notifs.alert(this, "Каспер", "Основной сервер снова на связи.")
        }
        Api.lastSwitch = ""
        if (now - lastHealth > 10 * 60_000L) {
            lastHealth = now
            try {
                val h = Api.fromPrefs(this)?.health()
                val b = h?.optString("backup_url") ?: ""
                if (h != null && h.optString("role") != "backup" && b != prefs.backup) prefs.backup = b
            } catch (e: Exception) {}
        }
    }

    private fun serverFail() {
        val now = System.currentTimeMillis()
        if (failSince == 0L) failSince = now
        if (!failWarned && now - failSince > 3 * 60_000L && Net.internetOk()) {
            failWarned = true
            val t = java.text.SimpleDateFormat("HH:mm", java.util.Locale.getDefault()).format(java.util.Date(failSince))
            Notifs.alert(this, "Каспер: сервер не отвечает",
                "Нет связи с сервером с $t. Возможно, телефон-сервер разрядился, дома пропал свет или интернет, " +
                    "или выключен Tailscale.")
        }
    }

    private fun runRemote(a: JSONObject) {
        try {
            when (a.optString("type")) {
                "media" -> PhoneActions.media(this, a.optString("cmd"))
                "volume" -> PhoneActions.volume(this, a.optString("cmd"), a.optInt("value", 50))
                "torch" -> PhoneActions.torch(this, a.optBoolean("on", true))
                "alarm", "timer" -> Alarms.add(this, a.optString("type"), a.optLong("at") * 1000, a.optString("label"))
                "alarm_cancel" -> Alarms.cancel(this, a.optString("kind", "alarm"))
                "open" -> io.execute {
                    val app = try { PhoneActions.findApp(this, a.optString("name")) } catch (e: Exception) { null }
                    if (app != null) main.post { PhoneActions.openApp(this, app) }
                }
                "a11y" -> KasperA11y.instance?.run(a.optString("cmd"))
                "brightness" -> PhoneActions.brightness(this, a.optString("cmd", "set"), a.optInt("value", 20))
                "url" -> PhoneActions.openUrl(this, a.optString("app_url"), a.optString("url"), a.optString("pkg"))
                "alert" -> Notifs.alert(this, "Каспер", a.optString("text"))
                "msg_reply" -> {
                    val ok = KasperNotifs.reply(this, a.optString("app"), a.optString("chat"), a.optString("text"))
                    Notifs.alert(this, "Каспер", if (ok) "Ответ отправлен в «${a.optString("chat")}»."
                        else "Не получилось ответить в «${a.optString("chat")}»: уведомление уже закрыто.")
                }
                "say" -> {
                    // секретарь сам заговорил: разбор дня, сводка, напоминание, приветствие
                    val txt = a.optString("text")
                    if (txt.isNotEmpty()) {
                        Notifs.alert(this, "Каспер", txt)
                        queue.addLast(txt to "ru")
                        if (mode == Mode.WAKE) speakQueued()
                    }
                }
                "wake" -> {
                    // побудка с нарастанием: громкость по этапу + сигнал будильника, текст «вставай» приходит отдельным say
                    val stage = a.optInt("stage", 1)
                    if (a.optBoolean("loud", true)) {
                        val vol = (40 + stage * 10).coerceAtMost(100)
                        try { PhoneActions.volume(this, "set", vol) } catch (e: Exception) {}
                        try {
                            wakeRing?.stop()
                            val uri = android.media.RingtoneManager.getDefaultUri(android.media.RingtoneManager.TYPE_ALARM)
                            wakeRing = android.media.RingtoneManager.getRingtone(applicationContext, uri)
                            wakeRing?.play()
                            main.postDelayed({ try { wakeRing?.stop() } catch (e: Exception) {} }, 15000)
                        } catch (e: Exception) {}
                    }
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "remote action", e)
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
    private fun sentences(text: String): List<String> {
        val parts = text.trim().split(Regex("(?<=[.!?…;])\\s+"))
        val out = mutableListOf<String>()
        for (p in parts) {
            if (out.isNotEmpty() && out.last().length < 25) out[out.size - 1] = out.last() + " " + p
            else out.add(p)
        }
        return out.filter { it.isNotBlank() }
    }

    // «умная» озвучка: серьёзные ответы — голосом Gemini с сервера, на любой осечке — офлайн-Руслан
    private fun speakSmart(text: String, l: String, provider: String, voice: String, next: (() -> Unit)? = null) {
        val a = Api.fromPrefs(this)
        if (provider != "gemini" || voice.isBlank() || a == null || text.isBlank()) {
            speakNow(text, l, next); return
        }
        listening = false
        mode = Mode.SPEAKING
        speakingText = text.lowercase()
        val seq = ++speakSeq
        speaker.execute {
            var played = false
            try {
                val pcm = a.tts(text, voice, l)
                if (pcm != null && pcm.size > 64 && seq == speakSeq) {
                    playPcm16(pcm, 24000)
                    played = true
                }
            } catch (e: Throwable) {
                Log.w(TAG, "gemini tts", e)
            }
            if (played) {
                main.post { if (seq == speakSeq && running) (next ?: { startWake() })() }
            } else {
                main.post { if (running) speakNow(text, l, next) }   // откат на Руслана
            }
        }
    }

    private fun speakNow(text: String, l: String = lang, next: (() -> Unit)? = null) {
        listening = false
        mode = Mode.SPEAKING
        speakingText = text.lowercase()
        val seq = ++speakSeq
        val done = {
            main.post { if (seq == speakSeq && running) (next ?: { startWake() })() }
        }
        if (text.isBlank()) { done(); return }
        speaker.execute {
            try {
                val v = voices[l] ?: if (l == "ru" || l == "uk") voices["ru"] else null
                if (v != null) {
                    val sid = sids[l] ?: 0
                    // пока звучит одна фраза, следующая уже готовится
                    val jobs: List<Future<GeneratedAudio>> = sentences(text).map { p ->
                        // украинский голос понимает только строчные буквы и обычный апостроф
                        val t = if (l == "uk") p.lowercase().replace('ʼ', '\'').replace('’', '\'') else p
                        generator.submit<GeneratedAudio> { v.generate(t, sid, 1.0f) }
                    }
                    for (j in jobs) {
                        val audio = j.get()
                        if (seq != speakSeq) break
                        playPcm(audio.samples, audio.sampleRate)
                    }
                } else {
                    sysSpeakBlocking(text, l)
                }
            } catch (e: Throwable) {
                Log.w(TAG, "озвучка", e)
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
        speakTrack = track
        try {
            track.write(samples, 0, samples.size, AudioTrack.WRITE_BLOCKING)
            track.play()
            Thread.sleep(samples.size * 1000L / rate + 60)
        } finally {
            if (speakTrack === track) speakTrack = null
            try { track.stop() } catch (e: Exception) {}
            track.release()
        }
    }

    // проигрывание сырого PCM 16 бит (аудио от Gemini, 24кГц моно)
    private fun playPcm16(raw: ByteArray, rate: Int) {
        // отбросить WAV-заголовок, если он вдруг есть
        var data = raw
        var off = 0
        if (raw.size > 44 && raw[0].toInt() == 'R'.code && raw[1].toInt() == 'I'.code &&
            raw[2].toInt() == 'F'.code && raw[3].toInt() == 'F'.code) {
            off = 44
        }
        val len = data.size - off
        if (len < 2) return
        val track = AudioTrack.Builder()
            .setAudioAttributes(AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_ASSISTANT)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
            .setAudioFormat(AudioFormat.Builder()
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setSampleRate(rate)
                .setChannelMask(AudioFormat.CHANNEL_OUT_MONO).build())
            .setTransferMode(AudioTrack.MODE_STATIC)
            .setBufferSizeInBytes(len)
            .build()
        speakTrack = track
        try {
            track.write(data, off, len, AudioTrack.WRITE_BLOCKING)
            track.play()
            Thread.sleep(len * 1000L / (rate * 2) + 80)   // 2 байта на отсчёт
        } finally {
            if (speakTrack === track) speakTrack = null
            try { track.stop() } catch (e: Exception) {}
            track.release()
        }
    }

    private fun sysSpeakBlocking(text: String, l: String) {
        val t = sysTts ?: return
        try { t.language = Locale.forLanguageTag(l) } catch (e: Exception) {}
        t.speak(text, TextToSpeech.QUEUE_FLUSH, null, "k")
        Thread.sleep(300)
        var waited = 0
        while (t.isSpeaking && waited < 30000) { Thread.sleep(100); waited += 100 }
        try { t.language = Locale("ru", "RU") } catch (e: Exception) {}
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
            .addAction(Notifs.replyAction(this))
            .addAction(0, "Говорить", listen)
            .addAction(0, "Выключить", stop)
            .build()
    }
}
