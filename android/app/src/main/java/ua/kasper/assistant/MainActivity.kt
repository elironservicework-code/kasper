package ua.kasper.assistant

import android.Manifest
import android.content.ComponentName
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.text.InputType
import android.util.TypedValue
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.speech.SpeechRecognizer
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions
import java.util.concurrent.Executors

class MainActivity : AppCompatActivity() {

    private lateinit var statusView: TextView
    private lateinit var serverView: TextView
    private lateinit var dialogView: TextView
    private lateinit var toggleBtn: Button
    private lateinit var textInput: EditText
    private lateinit var nameInput: EditText
    private lateinit var nameView: TextView
    private lateinit var updBtn: Button
    private lateinit var updView: TextView
    @Volatile private var updating = false
    private var lastCheck = 0L
    private val io = Executors.newSingleThreadExecutor()

    private val scan = registerForActivityResult(ScanContract()) { r ->
        r.contents?.let { saveLink(it) }
    }

    private val perms = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { res ->
        if (res[Manifest.permission.RECORD_AUDIO] == true) startKasper()
        else toast("Без доступа к микрофону Каспер не услышит тебя.")
    }

    private val callPerms = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { res ->
        if (res.values.all { it }) toast("Готово ✅ Скажи: «Каспер… позвони маме».")
        else toast("Без этого разрешения Каспер не сможет звонить.")
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        KasperService.DEVICE = Prefs(this).deviceId
        title = "Каспер"
        setContentView(buildUi())
        loadName()
    }

    override fun onResume() {
        super.onResume()
        KasperService.statusListener = { s -> runOnUiThread { statusView.text = s; refresh() } }
        KasperService.replyListener = { q, a -> runOnUiThread { dialogView.text = "Ты: $q\nКаспер: $a" } }
        if (System.currentTimeMillis() - lastCheck > 3_600_000L) checkUpdate(true)
        refresh()
    }

    override fun onPause() {
        KasperService.statusListener = null
        KasperService.replyListener = null
        super.onPause()
    }

    // ------------------------------------------------------------ интерфейс
    private fun dp(v: Int) = TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v.toFloat(), resources.displayMetrics).toInt()

    private fun showHelp() {
        val api = Api.fromPrefs(this) ?: run { toast("Сначала отсканируй QR-код сервера."); return }
        io.execute {
            val text = try { api.help() } catch (e: Exception) { "" }
            runOnUiThread {
                val body = if (text.isNotEmpty()) text
                    else "Не удалось загрузить обучение. Проверь связь с сервером и что сервер обновлён."
                val tv = TextView(this).apply {
                    setText(body); textSize = 15f; setPadding(dp(20), dp(16), dp(20), dp(16))
                }
                val sv = ScrollView(this).apply { addView(tv) }
                android.app.AlertDialog.Builder(this)
                    .setTitle("Как пользоваться Каспером")
                    .setView(sv)
                    .setPositiveButton("Понятно", null)
                    .show()
            }
        }
    }

    private fun buildUi(): ScrollView {
        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(12), dp(16), dp(24))
        }
        fun header(t: String) = col.addView(TextView(this).apply {
            text = t; textSize = 18f; setPadding(0, dp(18), 0, dp(6))
            setTypeface(typeface, android.graphics.Typeface.BOLD)
        })
        fun note(t: String) = TextView(this).apply { text = t; textSize = 14f; alpha = 0.8f }.also { col.addView(it) }
        fun button(t: String, onClick: () -> Unit) = Button(this).apply {
            text = t; isAllCaps = false; setOnClickListener { onClick() }
        }.also { col.addView(it, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT)) }

        statusView = TextView(this).apply { textSize = 17f; setPadding(0, dp(4), 0, dp(8)) }
        col.addView(statusView)
        toggleBtn = button("Включить Каспера") { toggle() }
        button("Говорить сейчас (без слова «Каспер»)") { listenNow() }
        dialogView = TextView(this).apply { textSize = 15f; setPadding(0, dp(8), 0, 0) }
        col.addView(dialogView)

        updView = TextView(this).apply {
            textSize = 14f; alpha = 0.8f; setPadding(0, dp(10), 0, 0)
            text = "Версия: сборка №${Updater.current(this@MainActivity)}"
        }
        col.addView(updView)
        updBtn = button("Проверить обновления") { updateClick() }
        button("Обновить сервер") { updateServer() }
        button("Обучение — как пользоваться") { showHelp() }

        header("1. Связь с сервером")
        serverView = note("")
        button("Сканировать QR-код сервера") {
            scan.launch(ScanOptions()
                .setDesiredBarcodeFormats(ScanOptions.QR_CODE)
                .setPrompt("Наведи на QR-код из Termux на Note 8 Pro")
                .setBeepEnabled(false)
                .setOrientationLocked(false))
        }
        button("Проверить связь") { checkServer() }

        header("Имя этого телефона для Каспера")
        note("Например: «Рабочий телефон». Тогда с другого устройства можно сказать: «Каспер, сделай тише на рабочем телефоне».")
        nameInput = EditText(this).apply {
            hint = "Имя телефона"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_SENTENCES
        }
        col.addView(nameInput, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        nameView = note("")
        button("Сохранить имя") { saveName() }

        header("2. Чтобы Каспер работал в фоне")
        note("Нажми обе кнопки по очереди. Во второй включи «Автозапуск», а в «Контроль активности» выбери «Нет ограничений».")
        button("Разрешить работу без ограничений батареи") { askBattery() }
        button("Открыть настройки Каспера в телефоне") { openAppSettings() }

        header("3. Дополнительные возможности")
        note("Как говорить: «Каспер» → короткий сигнал → команда. По-русски можно и сразу одной фразой.")
        col.addView(CheckBox(this).apply {
            text = "Распознавать команды через Google (точнее, понимает украинский)"
            isChecked = Prefs(this@MainActivity).google
            setOnCheckedChangeListener { _, v -> Prefs(this@MainActivity).google = v }
        })
        if (!SpeechRecognizer.isRecognitionAvailable(this))
            note("⚠️ Распознавание Google на этом телефоне недоступно — нужно приложение Google. Пока работает офлайн-распознавание.")
        button("Звонки по контактам") {
            callPerms.launch(arrayOf(Manifest.permission.READ_CONTACTS, Manifest.permission.CALL_PHONE))
        }
        button("Открывать приложения голосом") { askOverlay() }
        note("Управление телефоном голосом: «назад», «домой», «недавние», «листай вниз», «открой шторку», «заблокируй экран». " +
            "Нажми кнопку ниже → «Скачанные приложения» (или «Установленные службы») → «Каспер: управление» → включи.")
        button("Разрешить менять яркость") {
            try {
                startActivity(Intent(Settings.ACTION_MANAGE_WRITE_SETTINGS, android.net.Uri.parse("package:$packageName")))
            } catch (e: Exception) { toast("Открой Настройки → Приложения → Каспер → Изменение системных настроек") }
        }
        button("Управление приложениями (Спец. возможности)") {
            try { startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)) } catch (e: Exception) { toast("Открой Настройки → Спец. возможности") }
        }

        header("Сообщения (Telegram, Viber, Work.ua…)")
        note("Каспер сможет читать вам новые сообщения, искать в них и отвечать (только после вашего «да»). " +
            "Текст сообщений из уведомлений уходит только на ваш сервер Каспера и сам удаляется через 3 дня.")
        val msgBox = CheckBox(this).apply {
            text = "Разрешаю Касперу читать мои сообщения"
            isChecked = Prefs(this@MainActivity).msgOn
            setOnCheckedChangeListener { _, on ->
                Prefs(this@MainActivity).msgOn = on
                io.execute { try { Api.fromPrefs(this@MainActivity)?.msgSettings(on) } catch (e: Exception) {} }
                if (on && !KasperNotifs.allowed(this@MainActivity)) {
                    toast("Найдите в списке «Каспер» и включите доступ к уведомлениям")
                    try { startActivity(Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)) } catch (e: Exception) {}
                }
            }
        }
        col.addView(msgBox)
        button("Доступ к уведомлениям (для чтения сообщений)") {
            try { startActivity(Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)) }
            catch (e: Exception) { toast("Открой Настройки → Уведомления → Доступ к уведомлениям → Каспер") }
        }

        header("Часы (Galaxy Wearable)")
        note("Включите уведомления Каспера в Galaxy Wearable. Эта кнопка пришлёт на часы уведомление с кнопкой «Сказать» — " +
            "нажмите её на часах и продиктуйте команду. Ответ придёт на часы.")
        button("Кнопка Каспера на часы") {
            Notifs.watchPrompt(this)
            toast("Отправил. Посмотрите уведомления на часах.")
        }
        col.addView(CheckBox(this).apply {
            text = "Всегда держать кнопку Каспера на часах (если закрыли — вернуть через минуту)"
            isChecked = Prefs(this@MainActivity).watchKeep
            setOnCheckedChangeListener { _, on ->
                Prefs(this@MainActivity).watchKeep = on
                if (on) Notifs.watchPrompt(this@MainActivity)
            }
        })

        header("Голос и разговор")
        val p = Prefs(this)
        note("Слово пробуждения этого телефона. Например: «Каспер 2» или «Телефон» — тогда на «Каспер» он отзываться не будет.")
        val wakeIn = EditText(this).apply { setText(p.wakePhrase); hint = "Каспер" }
        col.addView(wakeIn, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        note("Фраза «не слушай» (можно несколько через запятую). «Не слушай 10 минут» — замолчит на 10 минут.")
        val sleepIn = EditText(this).apply { setText(p.sleepPhrase); hint = "не слушай" }
        col.addView(sleepIn, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        note("Фраза «проснись» (можно несколько через запятую).")
        val wakeupIn = EditText(this).apply { setText(p.wakeupPhrase); hint = "проснись" }
        col.addView(wakeupIn, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        val convBox = CheckBox(this).apply {
            text = "Продолжать разговор без слова пробуждения (закончить: «хватит» или «замолчи»)"
            isChecked = p.conversation
        }
        col.addView(convBox)
        val voiceInfo = note("")
        button("Сохранить голосовые настройки") {
            val pp = Prefs(this)
            pp.wakePhrase = wakeIn.text.toString().ifBlank { "Каспер" }
            pp.sleepPhrase = sleepIn.text.toString().ifBlank { "не слушай" }
            pp.wakeupPhrase = wakeupIn.text.toString().ifBlank { "проснись" }
            pp.conversation = convBox.isChecked
            voiceInfo.text = "Сохранено ✅ Этот телефон отзывается на «${pp.wakePhrase}»."
        }
        note("Если приложения всё равно не открываются: «Открыть настройки Каспера в телефоне» → «Другие разрешения» → включи «Отображать всплывающие окна, когда запущено в фоне».")

        header("4. Тихий режим: написать текстом")
        textInput = EditText(this).apply {
            hint = "Например: напомни через 10 минут…"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_SENTENCES
        }
        col.addView(textInput, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        button("Отправить (ответ без звука)") { sendText() }

        return ScrollView(this).apply { addView(col) }
    }

    private fun refresh() {
        val p = Prefs(this)
        toggleBtn.text = if (KasperService.running) "Выключить Каспера" else "Включить Каспера"
        statusView.text = if (KasperService.running) KasperService.status else "Каспер выключен"
        serverView.text = if (p.base.isBlank()) "Сервер ещё не подключён: отсканируй QR-код."
                          else "Сервер: ${p.base} ✅"
    }

    private fun toast(s: String) = Toast.makeText(this, s, Toast.LENGTH_LONG).show()

    // ------------------------------------------------------------ обновления
    private fun checkUpdate(silent: Boolean) {
        lastCheck = System.currentTimeMillis()
        Thread {
            try {
                val info = Updater.latest(this)
                val cur = Updater.current(this)
                runOnUiThread {
                    if (info.build > cur) {
                        updView.text = "Есть новая версия №${info.build}. У тебя №$cur."
                        updBtn.text = "Обновить до №${info.build}"
                    } else if (!silent) updView.text = "У тебя последняя версия ✅ (сборка №$cur)"
                }
            } catch (e: Exception) {
                if (!silent) runOnUiThread { updView.text = "Не удалось проверить: ${e.message ?: "нет связи"}" }
            }
        }.start()
    }

    private fun updateClick() {
        if (updating) return
        updating = true
        updBtn.isEnabled = false
        updView.text = "Проверяю…"
        Thread {
            val msg = try {
                val info = Updater.latest(this)
                val cur = Updater.current(this)
                if (info.build <= cur) "У тебя последняя версия ✅ (сборка №$cur)"
                else if (info.server && !info.ready)
                    "Есть версия №${info.build}. Сервер скачивает её себе: ${info.progress}%. Нажми ещё раз через минуту."
                else if (!Updater.canInstall(this)) {
                    runOnUiThread {
                        toast("Разреши Касперу «Установку приложений», вернись назад и нажми «Обновить» ещё раз.")
                        Updater.askInstallPermission(this)
                    }
                    "Разреши установку и нажми ещё раз."
                } else {
                    val f = Updater.download(this, info) { p ->
                        runOnUiThread { updView.text = "Скачиваю №${info.build}… $p%" }
                    }
                    runOnUiThread { Updater.install(this, f) }
                    "Скачано ✅ Нажми «Обновить» в окне установки."
                }
            } catch (e: Exception) {
                "Не получилось: ${e.message ?: "нет связи"}"
            }
            runOnUiThread {
                updView.text = msg
                updBtn.isEnabled = true
                updating = false
            }
        }.start()
    }

    private fun updateServer() {
        val api = Api.fromPrefs(this) ?: run { toast("Сначала отсканируй QR-код."); return }
        updView.text = "Обновляю сервер… (до минуты)"
        Thread {
            val msg = try {
                val r = api.updateServer()
                if (!r.optBoolean("ok")) "Сервер не обновился: ${r.optString("error")}"
                else {
                    var v = ""
                    for (i in 0 until 20) {
                        Thread.sleep(4000)
                        if (i < 2) continue
                        v = try { api.health().optString("version") } catch (e: Exception) { "" }
                        if (v.isNotEmpty()) break
                    }
                    if (v.isNotEmpty()) "Сервер обновлён ✅ Версия $v"
                    else "Сервер не вернулся. Открой Termux и напиши: kasper restart"
                }
            } catch (e: Exception) { "Нет связи с сервером." }
            runOnUiThread { updView.text = msg }
        }.start()
    }

    // ------------------------------------------------------------ действия
    private fun toggle() {
        if (KasperService.running) {
            Prefs(this).enabled = false
            stopService(Intent(this, KasperService::class.java))
            statusView.postDelayed({ refresh() }, 300)
        } else {
            val need = mutableListOf(Manifest.permission.RECORD_AUDIO, Manifest.permission.ACCESS_FINE_LOCATION)
            if (Build.VERSION.SDK_INT >= 33) need += Manifest.permission.POST_NOTIFICATIONS
            val missing = need.filter {
                ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
            }
            if (missing.isEmpty()) startKasper() else perms.launch(missing.toTypedArray())
        }
    }

    private fun startKasper() {
        if (Prefs(this).base.isBlank()) toast("Сначала отсканируй QR-код сервера (раздел 1).")
        Prefs(this).enabled = true
        ContextCompat.startForegroundService(this, Intent(this, KasperService::class.java))
        statusView.postDelayed({ refresh() }, 500)
    }

    private fun listenNow() {
        if (!KasperService.running) { toast("Сначала включи Каспера."); return }
        startService(Intent(this, KasperService::class.java).setAction(KasperService.ACTION_LISTEN))
    }

    private fun saveLink(link: String) {
        val parsed = Api.parseLink(link)
        if (parsed == null) { toast("Это не QR-код Каспера. Попробуй ещё раз."); return }
        val p = Prefs(this)
        p.base = parsed.first
        p.key = parsed.second
        refresh()
        checkServer()
    }

    private fun checkServer() {
        val api = Api.fromPrefs(this) ?: run { toast("Сначала отсканируй QR-код."); return }
        serverView.text = "Проверяю связь…"
        io.execute {
            val msg = try {
                api.health(); "Связь с сервером есть ✅"
            } catch (e: Api.AuthError) {
                "Сервер не принял ключ ❌ Отсканируй QR-код заново."
            } catch (e: Exception) {
                "Нет связи с сервером ❌ Проверь, что Tailscale включён на обоих телефонах."
            }
            runOnUiThread { serverView.text = "Сервер: ${Prefs(this).base}\n$msg" }
        }
    }

    private fun saveName() {
        val n = nameInput.text.toString().trim()
        if (n.isEmpty()) return
        val api = Api.fromPrefs(this) ?: run { toast("Сначала отсканируй QR-код."); return }
        nameView.text = "Сохраняю…"
        io.execute {
            val r = try { api.ask("назови это устройство $n", KasperService.DEVICE, "ru") } catch (e: Exception) { null }
            runOnUiThread {
                if (r == null) nameView.text = "Нет связи с сервером."
                else {
                    nameView.text = r.optString("say")
                    if (r.optString("intent") == "name_set") nameInput.setText("")
                }
            }
        }
    }

    private fun loadName() {
        val api = Api.fromPrefs(this) ?: return
        io.execute {
            val r = try { api.ask("как называется это устройство", KasperService.DEVICE, "ru") } catch (e: Exception) { null }
            if (r != null && r.optString("intent") == "name_get") runOnUiThread { nameView.text = r.optString("say") }
        }
    }

    private fun sendText() {
        val t = textInput.text.toString().trim()
        if (t.isEmpty()) return
        val api = Api.fromPrefs(this) ?: run { toast("Сначала отсканируй QR-код."); return }
        textInput.setText("")
        dialogView.text = "Ты: $t\nКаспер: …"
        io.execute {
            val l = if (Regex("[іїєґ]").containsMatchIn(t.lowercase())) "uk" else "ru"
            var act: org.json.JSONObject? = null
            val a = try { api.ask(t, KasperService.DEVICE, l).also { act = it.optJSONObject("action") }.optString("say") }
                    catch (e: Exception) { Offline.answer(t) ?: "Нет связи с сервером." }
            runOnUiThread {
                dialogView.text = "Ты: $t\nКаспер: $a"
                val x = act
                if (x != null && x.optString("type") == "url")
                    PhoneActions.openUrl(this, x.optString("app_url"), x.optString("url"), x.optString("pkg"))
            }
        }
    }

    private fun askOverlay() {
        if (Settings.canDrawOverlays(this)) { toast("Уже разрешено ✅"); return }
        try {
            startActivity(Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION, Uri.parse("package:$packageName")))
            toast("Включи «Поверх других окон» для Каспера.")
        } catch (e: Exception) { openAppSettings() }
    }

    private fun askBattery() {
        val pm = getSystemService(POWER_SERVICE) as PowerManager
        if (pm.isIgnoringBatteryOptimizations(packageName)) { toast("Уже разрешено ✅"); return }
        try {
            startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                Uri.parse("package:$packageName")))
        } catch (e: Exception) { openAppSettings() }
    }

    private fun openAppSettings() {
        // Сначала пробуем экран автозапуска MIUI/HyperOS, иначе — обычные настройки приложения
        val miui = Intent().setComponent(ComponentName("com.miui.securitycenter",
            "com.miui.permcenter.autostart.AutoStartManagementActivity"))
        try {
            startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:$packageName")))
            toast("Включи «Автозапуск» и «Контроль активности → Нет ограничений».")
        } catch (e: Exception) {
            try { startActivity(miui) } catch (e2: Exception) { toast("Открой настройки вручную: Приложения → Каспер.") }
        }
    }
}
