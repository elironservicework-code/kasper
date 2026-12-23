/* Каспер для часов Samsung Gear (Tizen).
 * Нажал «Сказать» → продиктовал в клавиатуру часов (кнопка микрофона) → команда уходит серверу Каспера.
 * Ответ показывается на экране, часы вибрируют, по желанию читают ответ вслух.
 * Пока программа открыта, часы забирают сообщения и напоминания, которые им прислали другие устройства. */
(function () {
  'use strict';
  var DEFAULT_ADDR = '100.111.174.53';
  var QUICK = ['Который час', 'Какая погода', 'Что по заказам', 'Выключи телевизор', 'Включи телевизор',
               'Пауза на телевизоре', 'Громче на телевизоре', 'Тише на телевизоре', 'Мои заметки'];

  var $ = function (id) { return document.getElementById(id); };
  var store = {
    get: function (k, d) { try { var v = localStorage.getItem('kasper_' + k); return v === null ? d : v; } catch (e) { return d; } },
    set: function (k, v) { try { localStorage.setItem('kasper_' + k, v); } catch (e) {} }
  };

  var device = store.get('device', '');
  if (!device) {
    device = 'watch-' + Math.random().toString(16).slice(2, 6);
    store.set('device', device);
  }

  function base() {
    var a = (store.get('addr', DEFAULT_ADDR) || DEFAULT_ADDR).trim().replace(/\/+$/, '');
    if (!/^https?:\/\//.test(a)) a = 'http://' + a;
    if (!/:\d+$/.test(a)) a += ':8765';
    return a;
  }

  function req(method, path, body, cb) {
    var x = new XMLHttpRequest();
    var key = store.get('key', '');
    var url = base() + path + (path.indexOf('?') < 0 ? '?' : '&') + 'k=' + encodeURIComponent(key);
    x.open(method, url, true);
    x.timeout = 40000;
    x.onload = function () {
      var j = null;
      try { j = JSON.parse(x.responseText); } catch (e) {}
      if (x.status === 401) return cb('key');
      if (x.status !== 200 || !j) return cb('http ' + x.status);
      cb(null, j);
    };
    x.onerror = function () { cb('net'); };
    x.ontimeout = function () { cb('timeout'); };
    if (body) {
      x.setRequestHeader('Content-Type', 'text/plain;charset=UTF-8');
      x.send(JSON.stringify(body));
    } else x.send();
  }

  // ---------------------------------------------------------------- вывод
  function status(t) { $('status').textContent = t; }
  function buzz(ms) { try { navigator.vibrate(ms || 120); } catch (e) {} }
  function speak(text) {
    if (store.get('speak', '1') !== '1' || !text) return;
    try {
      if (window.speechSynthesis) {
        var u = new SpeechSynthesisUtterance(text);
        u.lang = /[іїєґ]/i.test(text) ? 'uk-UA' : 'ru-RU';
        window.speechSynthesis.cancel();
        window.speechSynthesis.speak(u);
      }
    } catch (e) {}
  }
  function show(text, quiet) {
    $('answer').textContent = text;
    $('main').scrollTop = $('answer').offsetTop - 60;
    buzz(quiet ? 60 : 150);
    if (!quiet) speak(text);
  }
  function keepScreen(on) {
    try {
      if (on) tizen.power.request('SCREEN', 'SCREEN_NORMAL');
      else tizen.power.release('SCREEN');
    } catch (e) {}
  }

  // ---------------------------------------------------------------- команды
  var busy = false;
  function ask(text) {
    text = (text || '').trim();
    if (!text || busy) return;
    if (!store.get('key', '')) { openSetup(); return; }
    busy = true;
    $('talk').className = 'big busy';
    status('Думаю…');
    $('answer').textContent = 'Ты: ' + text;
    keepScreen(true);
    req('POST', '/api/ask', { text: text, device: device, lang: /[іїєґ]/i.test(text) ? 'uk' : 'ru' }, function (err, j) {
      busy = false;
      $('talk').className = 'big';
      keepScreen(false);
      if (err === 'key') { status('Нужно подключить заново'); return openSetup(); }
      if (err) { status('Нет связи'); return show('Нет связи с сервером Каспера. Проверь, что телефон рядом и Tailscale на нём включён.', true); }
      status('Каспер');
      if (j.silent) return;
      show(j.say || 'Готово.');
    });
  }

  function talk() {
    var inp = $('say');
    inp.value = '';
    inp.focus();   // откроется клавиатура часов — нажми в ней микрофон и говори
    try { inp.click(); } catch (e) {}
  }

  // ---------------------------------------------------------------- входящие
  function poll() {
    if (!store.get('key', '') || document.hidden) return;
    req('GET', '/api/inbox?device=' + device, null, function (err, j) {
      if (err || !j || !j.items) return;
      for (var i = 0; i < j.items.length; i++) {
        var a = j.items[i];
        var t = a.text || a.say || (a.steps && a.steps.join(', ')) || '';
        if (a.type === 'steps' && a.steps) { ask(a.steps[0]); continue; }
        if (t) show(t);
      }
    });
    req('GET', '/api/reminders/due?device=' + device, null, function (err, j) {
      if (err || !j || !j.items) return;
      for (var i = 0; i < j.items.length; i++) {
        buzz(600);
        show('⏰ ' + (j.items[i].say || j.items[i].text));
      }
    });
  }

  // ---------------------------------------------------------------- подключение
  var pairTimer = null;
  function openSetup() {
    $('main').className = 'page hidden';
    $('setup').className = 'page';
    $('addr').value = store.get('addr', DEFAULT_ADDR);
    $('speak').checked = store.get('speak', '1') === '1';
  }
  function closeSetup() {
    store.set('speak', $('speak').checked ? '1' : '0');
    if (pairTimer) { clearInterval(pairTimer); pairTimer = null; }
    $('setup').className = 'page hidden';
    $('main').className = 'page';
  }
  function pair() {
    var a = $('addr').value.trim();
    if (a) store.set('addr', a);
    $('code').textContent = '…';
    req('POST', '/api/pair/start', { name: 'Часы' }, function (err, j) {
      if (err || !j.code) { $('code').textContent = 'нет связи'; return; }
      var code = j.code;
      $('code').textContent = code;
      if (pairTimer) clearInterval(pairTimer);
      pairTimer = setInterval(function () {
        req('GET', '/api/pair/poll?code=' + code, null, function (e2, r) {
          if (e2 || !r) return;
          if (r.status === 'approved' && r.key) {
            store.set('key', r.key);
            clearInterval(pairTimer); pairTimer = null;
            $('code').textContent = 'Готово ✅';
            buzz(200);
            setTimeout(closeSetup, 1200);
          } else if (r.status === 'expired' || r.status === 'unknown') {
            clearInterval(pairTimer); pairTimer = null;
            $('code').textContent = 'код устарел';
          }
        });
      }, 2500);
    });
  }

  // ---------------------------------------------------------------- запуск
  function init() {
    var q = $('quick');
    QUICK.forEach(function (t) {
      var b = document.createElement('button');
      b.textContent = t;
      b.onclick = function () { ask(t); };
      q.appendChild(b);
    });
    $('talk').onclick = talk;
    $('say').addEventListener('change', function () { var v = this.value; this.value = ''; this.blur(); ask(v); });
    $('say').addEventListener('keydown', function (e) { if (e.keyCode === 13) { var v = this.value; this.value = ''; this.blur(); ask(v); } });
    $('opts').onclick = openSetup;
    $('back').onclick = closeSetup;
    $('pair').onclick = pair;

    // безель — прокрутка
    document.addEventListener('rotarydetent', function (e) {
      var p = $('main').className.indexOf('hidden') < 0 ? $('main') : $('setup');
      p.scrollTop += e.detail.direction === 'CW' ? 60 : -60;
    });
    // кнопка «назад» на часах
    window.addEventListener('tizenhwkey', function (e) {
      if (e.keyName !== 'back') return;
      if ($('setup').className.indexOf('hidden') < 0) return closeSetup();
      try { tizen.application.getCurrentApplication().exit(); } catch (x) {}
    });
    document.addEventListener('visibilitychange', function () { if (!document.hidden) poll(); });

    if (!store.get('key', '')) openSetup();
    else poll();
    setInterval(poll, 8000);
  }
  window.onload = init;
})();
