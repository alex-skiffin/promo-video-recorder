# -*- coding: utf-8 -*-
"""Дымовой тест promo-video-recorder.

Проверяет без записи видео:
  1. импорты recorder/mp4fix/server (синтаксис + зависимости);
  2. структуру пресетов площадок;
  3. автообнаружение встроенных рецептов из examples/;
  4. схему рецепта;
  5. вызовы инструментов list_presets/list_recipes/health напрямую;
  6. запуск сервера на свободном порту: GET /health и GET /files/<нет> → 404.

Запуск:
  python3 tests/test_smoke.py        (standalone)
  pytest tests/test_smoke.py         (если установлен pytest)
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_imports():
    import recorder  # noqa: F401
    import mp4fix    # noqa: F401
    import server    # noqa: F401


def test_presets():
    import server
    assert len(server.PRESETS) >= 5, "ожидаются пресеты площадок"
    for name, p in server.PRESETS.items():
        assert p["width"] > 0 and p["height"] > 0, name
        assert p["duration"] > 0, name
        assert p["bitrate"] > 0, name


def test_builtin_recipes():
    import server
    # examples/cosmonaut должен подхватиться автоматически
    assert "cosmonaut" in server.BUILTIN_RECIPES, \
        f"рецепт cosmonaut не обнаружен: {list(server.BUILTIN_RECIPES)}"
    rec = server.BUILTIN_RECIPES["cosmonaut"]("ru")
    assert rec.get("steps"), "рецепт пуст"
    assert rec.get("tap", {}).get("js"), "в рецепте нет тап-логики"
    # рецепт валиден для обоих языков
    for lang in ("ru", "en", "tr", "es"):
        r = server.BUILTIN_RECIPES["cosmonaut"](lang)
        assert "setLang" in json.dumps(r), f"язык {lang} не проставляется"


def test_recipe_schema():
    import recorder
    schema = recorder.RECORD_RECIPE_SCHEMA
    assert "steps" in schema and "tap" in schema


def test_tools():
    import server
    presets = server.list_presets()
    assert presets["presets"] == server.PRESETS
    recipes = server.list_recipes()
    assert "cosmonaut" in recipes["builtin"]
    assert recipes.get("example", {}).get("name") == "cosmonaut"
    assert recipes["schema"]
    videos = server.list_videos()
    assert "videos" in videos
    health = server.health()
    assert health["status"] == "ok"


def test_http_endpoints():
    port = _free_port()
    env = dict(os.environ, VIDEO_MCP_PORT=str(port),
               VIDEO_MCP_HOST="127.0.0.1",
               VIDEO_MCP_OUT=os.path.join(HERE, "_smoke_out"))
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "server.py")],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        base = f"http://127.0.0.1:{port}"
        health = None
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(base + "/health", timeout=2) as r:
                    health = json.loads(r.read())
                break
            except Exception:
                if proc.poll() is not None:
                    out = proc.stdout.read().decode("utf-8", "replace")
                    raise AssertionError(f"сервер упал:\n{out}")
                time.sleep(0.3)
        assert health is not None, "сервер не ответил на /health за 20 с"
        assert health["status"] == "ok"
        # несуществующий файл → 404 (а не 500/path traversal)
        try:
            urllib.request.urlopen(base + "/files/nonexistent.mp4", timeout=5)
            raise AssertionError("/files/<нет> должен отдавать 404")
        except urllib.error.HTTPError as e:
            assert e.code == 404, f"ожидался 404, пришёл {e.code}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        name = t.__name__
        try:
            t()
            print(f"  OK   {name}")
        except Exception as e:
            failed += 1
            print(f"  FAIL {name}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} тестов пройдено")
    sys.exit(1 if failed else 0)
