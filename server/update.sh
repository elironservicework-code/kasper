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
kasper restart >/dev/null
sleep 3
kasper status
echo "=== Готово ==="
