#!/usr/bin/env bash
# Ставит симлинки из ~/.claude на файлы репозитория.
# Существующие файлы не затирает: если на месте лежит не симлинк, скрипт
# останавливается и говорит, что мешает.
set -euo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
CLAUDE="${CLAUDE_HOME:-$HOME/.claude}"

link() {
  local src="$REPO/$1" dst="$CLAUDE/$2"
  mkdir -p "$(dirname "$dst")"
  if [ -L "$dst" ]; then
    ln -sfn "$src" "$dst"
  elif [ -e "$dst" ]; then
    echo "Мешает существующий файл: $dst. Убери или перенеси его и запусти снова." >&2
    exit 1
  else
    ln -s "$src" "$dst"
  fi
  echo "$dst -> $src"
}

link skills/turn-debrief skills/turn-debrief
link output-styles/turn-debrief.md output-styles/turn-debrief.md
link hooks/turn-metrics.py hooks/turn-metrics.py

echo
echo "Готово. Добавь стиль и Stop-хук в $CLAUDE/settings.json (пример в README.md)"
echo "и начни новую сессию Claude Code."
