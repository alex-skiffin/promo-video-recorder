#!/usr/bin/env bash
# Запуск MCP-сервера video-recorder персистентным процессом.
# Использование: ./launch.sh
# Переменные окружения:
#   VIDEO_MCP_HOST  (0.0.0.0)  адрес привязки
#   VIDEO_MCP_PORT  (8766)     порт
#   VIDEO_MCP_PY    (авто)     интерпретатор Python >= 3.10 (напр. .venv/bin/python)
set -euo pipefail
cd "$(dirname "$0")"

HOST="${VIDEO_MCP_HOST:-0.0.0.0}"
PORT="${VIDEO_MCP_PORT:-8766}"

# Поиск Python >= 3.10 (требование mcp 2.x).
PY="${VIDEO_MCP_PY:-}"
if [ -z "$PY" ]; then
  for c in python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$c" >/dev/null 2>&1 &&
       "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      PY="$c"; break
    fi
  done
fi
if [ -z "$PY" ]; then
  echo "ОШИБКА: не найден Python >= 3.10" >&2
  exit 1
fi

# Остановка предыдущего экземпляра (по PID-файлу).
if [ -f video_mcp.pid ]; then
  OLD=$(cat video_mcp.pid)
  if kill -0 "$OLD" 2>/dev/null; then
    echo "Останавливаю предыдущий экземпляр (pid $OLD)..."
    kill "$OLD" 2>/dev/null || true
    sleep 1
  fi
  rm -f video_mcp.pid
fi

mkdir -p video_outputs
VIDEO_MCP_HOST="$HOST" VIDEO_MCP_PORT="$PORT" \
  nohup "$PY" server.py > video_mcp.log 2>&1 &
echo $! > video_mcp.pid
sleep 2

if kill -0 "$(cat video_mcp.pid)" 2>/dev/null; then
  echo "video-recorder MCP запущен: pid $(cat video_mcp.pid)"
  echo "  MCP:    http://$HOST:$PORT/mcp"
  echo "  health: curl http://127.0.0.1:$PORT/health"
  echo "  лог:    $(pwd)/video_mcp.log"
else
  echo "ОШИБКА: сервер не запустился, последние строки лога:" >&2
  tail -20 video_mcp.log >&2
  exit 1
fi
