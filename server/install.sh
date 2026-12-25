#!/data/data/com.termux/files/usr/bin/bash
# Установка или обновление Каспера на телефоне-сервере (Termux).
# Можно запускать повторно: заметки, напоминания и ключ сохраняются.
set -e
K="$HOME/kasper"
echo "=== Установка Каспера ==="

echo "[1/4] Ставлю Python (это может занять несколько минут)…"
pkg install -y python procps termux-tools
# читатель больших офлайн-баз (офлайн-Википедия). Если не соберётся на этом телефоне —
# не беда, Каспер работает и без него, просто офлайн-Википедия будет недоступна.
pip install libzim >/dev/null 2>&1 || echo "  (libzim не установился — офлайн-Википедия пока недоступна, остальное работает)"

echo "[2/4] Готовлю настройки…"
python "$K/tools.py" init

echo "[3/4] Настраиваю команду kasper и автозапуск…"
cat > "$PREFIX/bin/kasper" <<EOF
#!$PREFIX/bin/bash
K="\$HOME/kasper"
case "\$1" in
  start)   nohup bash "\$K/start.sh" >/dev/null 2>&1 & sleep 2; echo "Каспер запущен" ;;
  stop)    [ -f "\$K/data/start.pid" ] && kill "\$(cat "\$K/data/start.pid")" 2>/dev/null
           pkill -f "\$K/server.py" 2>/dev/null; rm -f "\$K/data/start.pid"; echo "Каспер остановлен" ;;
  restart) kasper stop >/dev/null; sleep 1; kasper start ;;
  log)     tail -n 40 "\$K/data/server.out" 2>/dev/null; tail -n 20 "\$K/data/kasper.log" 2>/dev/null ;;
  *)       python "\$K/tools.py" "\$@" ;;
esac
EOF
chmod 700 "$PREFIX/bin/kasper"
chmod 700 "$K/start.sh"

mkdir -p "$HOME/.termux/boot"
cat > "$HOME/.termux/boot/10-kasper" <<EOF
#!$PREFIX/bin/sh
termux-wake-lock
bash "\$HOME/kasper/start.sh" >/dev/null 2>&1 &
EOF
chmod 700 "$HOME/.termux/boot/10-kasper"

echo "[4/4] Запускаю Каспера…"
kasper restart
sleep 3
echo
kasper status
echo
echo "=== Готово. Если выше «Каспер работает ✅» — шаг пройден. ==="
