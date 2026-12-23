#!/data/data/com.termux/files/usr/bin/bash
# Обновление мозга Каспера с GitHub. Заметки, напоминания, ключи и настройки не трогает.
set -e
K="$HOME/kasper"
RAW="https://raw.githubusercontent.com/elironservicework-code/kasper/main/server"
echo "=== Обновляю Каспера ==="
LIST=$(curl -fsSL "$RAW/FILES?$(date +%s)")
for f in $LIST; do
  curl -fsSL "$RAW/$f?$(date +%s)" -o "$K/$f.new"
  mv -f "$K/$f.new" "$K/$f"
  echo "  обновлён: $f"
done
# pypdf — чтобы Каспер читал PDF в базах знаний
python -c "import pypdf" 2>/dev/null || pip install -q pypdf >/dev/null 2>&1 || echo "  pypdf не поставился (PDF в базах не будут читаться)"
# telethon — чтобы Каспер мог читать свои группы Телеграма (по желанию, вход на странице сервера)
python -c "import telethon" 2>/dev/null || pip install -q telethon >/dev/null 2>&1 || echo "  telethon не поставился (прямое подключение к Телеграму не будет работать)"
# termux-api — чтобы сервер видел свой заряд (нужно ещё приложение Termux:API)
command -v termux-battery-status >/dev/null 2>&1 || pkg install -y termux-api >/dev/null 2>&1 || true
# adb нужен для управления телевизором
command -v adb >/dev/null 2>&1 || { echo "  ставлю adb (для телевизора)…"; pkg install -y android-tools >/dev/null 2>&1 || echo "  adb не поставился: выполни вручную pkg install android-tools"; }
kasper restart >/dev/null
sleep 3
kasper status
echo "=== Готово ==="
