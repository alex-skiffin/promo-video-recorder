#!/usr/bin/env python3.10
# -*- coding: utf-8 -*-
"""MCP-сервер генерации промо-видео из живой веб-игры.

Запускается на мощной машине (рендер + кодирование), подключается к OpenCode
по Streamable HTTP (`opencode mcp add video --url http://<host>:<port>/mcp`).
Игру не копирует: браузер на этой машине грузит её по URL (можно отдавать по
LAN с другой машины), поэтому «снять ролик» = открыть game_url, прогнать
рецепт взаимодействия и записать гладкий mp4 конвейером recorder.py.

Инструменты:
  record_video  — записать mp4 живой игры (пресет площадки + рецепт игры).
  list_presets  — пресеты площадок (размер/длительность/битрейт/обложка).
  list_recipes  — встроенные рецепты взаимодействия + схема своего рецепта.
  list_videos   — уже записанные ролики (имя, размер, дата).
  health        — состояние сервера (Chrome, каталог вывода, IP).

Дополнительные HTTP-эндпоинты (тот же порт):
  GET /health          — healthcheck.
  GET /files/<name>    — скачивание записанного mp4 (для возврата на машину
                         вызывающей стороны, например `curl` из OpenCode).

Конфиг через переменные окружения:
  VIDEO_MCP_HOST  (0.0.0.0)   VIDEO_MCP_PORT  (8766)
  VIDEO_MCP_OUT   (<каталог сервера>/video_outputs)
  VIDEO_MCP_CHROME (путь к Chrome; иначе автоопределение)
"""
import asyncio
import importlib.util
import json
import os
import socket
import sys
import tempfile
import time
import traceback
import urllib.request
from collections import deque
from typing import Optional
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response

import recorder

HERE = os.path.dirname(os.path.abspath(__file__))
HOST = os.environ.get("VIDEO_MCP_HOST", "0.0.0.0")
PORT = int(os.environ.get("VIDEO_MCP_PORT", "8766"))
OUT_DIR = os.environ.get("VIDEO_MCP_OUT", os.path.join(HERE, "video_outputs"))
CHROME_DEFAULT = os.environ.get("VIDEO_MCP_CHROME") or None

# Диагностика: последние исключения записи с полными traceback — иначе сервер
# их глотает и причину ошибки не видно. Чтение: GET /last_errors.
_LAST_ERRORS = deque(maxlen=10)

os.makedirs(OUT_DIR, exist_ok=True)

# ── Общий экземпляр playwright ───────────────────────────────────────────────
# Spawn нового node-драйвера на каждый вызов ненадёжен на Windows: после
# первой записи второй spawn умирает мгновенно («Connection closed while
# reading from the driver» — воспроизведено на двух машинах: py3.14/pw1.66
# и py3.15). Решение: один драйвер на всё время жизни сервера — повторного
# spawn не происходит вовсе. Если драйвер умрёт во время записи, экземпляр
# сбрасывается, и следующий вызов попробует свежий spawn.
# _REC_LOCK: записи строго последовательные (нагрузка на машину).
_PW_CM = None
_PW = None
_REC_LOCK = asyncio.Lock()


async def _get_pw():
    """Общий экземпляр playwright; spawn — только на первом вызове."""
    global _PW_CM, _PW
    if _PW is None:
        import playwright as _pw_pkg
        from playwright.async_api import async_playwright
        _PW_CM = async_playwright()
        _PW = await _PW_CM.__aenter__()
        recorder.log(f"playwright driver started (pw "
                     f"{getattr(_pw_pkg, '__version__', '?')})")
    return _PW


def _reset_pw():
    """Сбросить экземпляр после смерти драйвера (следующий вызов — новый
    spawn)."""
    global _PW_CM, _PW
    _PW_CM = None
    _PW = None


# ── Пресеты площадок: размер/длительность/битрейт ────────────────────────────
# Соответствуют требованиям Яндекс Игры / CrazyGames / RuStore (см. media.py).
# Обложки площадок (publication/media/cover/*.png) — отдельные ассеты для
# витрины; в видео они НЕ подставляются: ролик начинается сразу с кадров
# игрового поля (решение 2026-12-17). Явная обложка — только параметр cover.
PRESETS = {
    "yandex_landscape": {"width": 1280, "height": 720, "duration": 14,
                         "bitrate": 5_000_000},
    "yandex_portrait": {"width": 720, "height": 1280, "duration": 14,
                        "bitrate": 5_000_000},
    "crazy_landscape": {"width": 1920, "height": 1080, "duration": 16,
                        "bitrate": 8_000_000},
    "crazy_portrait": {"width": 800, "height": 1200, "duration": 16,
                       "bitrate": 5_000_000},
    "rustore_landscape": {"width": 1280, "height": 720, "duration": 14,
                          "bitrate": 5_000_000},
}

# ── Встроенные рецепты: автообнаружение в examples/<name>/recipe.py ─────────
# Сервер остаётся универсальным: игровозависимая логика взаимодействия живёт
# в examples/ и подгружается при старте. Модуль рецепта объявляет
# get_recipe(lang) -> dict (схема — recorder.RECORD_RECIPE_SCHEMA) и
# необязательный NAME (имя для record_video(recipe_name=...)).
def _load_builtin_recipes() -> dict:
    recipes = {}
    ex_dir = os.path.join(HERE, "examples")
    if not os.path.isdir(ex_dir):
        return recipes
    for name in sorted(os.listdir(ex_dir)):
        path = os.path.join(ex_dir, name, "recipe.py")
        if not os.path.isfile(path):
            continue
        try:
            spec = importlib.util.spec_from_file_location(
                f"video_mcp_example_{name}", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            fn = getattr(mod, "get_recipe", None)
            if callable(fn):
                recipes[getattr(mod, "NAME", name)] = fn
        except Exception as e:
            print(f"[warn] recipe '{name}' пропущен: {type(e).__name__}: {e}")
    return recipes


BUILTIN_RECIPES = _load_builtin_recipes()

INSTRUCTIONS = (
    "Генерация промо-видео из живой веб-игры на удалённой мощной машине. "
    "record_video открывает game_url в headless Chrome, прогоняет рецепт "
    "взаимодействия и пишет гладкий mp4; результат скачивается через "
    "GET /files/<name>. Используй list_presets/list_recipes для выбора "
    "пресета площадки и рецепта игры."
)

mcp = MCPServer("video-recorder", instructions=INSTRUCTIONS)


# ── Вспомогательные функции ─────────────────────────────────────────────────
def _lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def _origin(game_url: str) -> str:
    u = urlparse(game_url)
    return f"{u.scheme}://{u.netloc}"


def _resolve_cover(cover_ref: str) -> str:
    """Обложка → локальный путь. URL скачивается во временный файл, путь
    используется как есть."""
    if cover_ref.startswith(("http://", "https://")):
        fd, tmp = tempfile.mkstemp(suffix=".png", prefix="cover_")
        with os.fdopen(fd, "wb") as f:
            with urllib.request.urlopen(cover_ref, timeout=30) as r:
                f.write(r.read())
        return tmp
    return cover_ref


def _err(msg: str) -> dict:
    return {"error": msg}


# ── Инструменты ─────────────────────────────────────────────────────────────
@mcp.tool()
async def record_video(
    game_url: str,
    preset: Optional[str] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
    duration: Optional[float] = None,
    recipe_name: Optional[str] = None,
    recipe: Optional[dict] = None,
    lang: str = "ru",
    fps: int = 12,
    bitrate: Optional[int] = None,
    quality: int = 60,
    every_nth: int = 2,
    warmup: float = 5.0,
    cover: Optional[str] = None,
    output_name: Optional[str] = None,
    chrome: Optional[str] = None,
    zoom: float = 1.0,
) -> dict:
    """Записать промо-видео (mp4) живой веб-игры на этой машине.

    Открывает game_url в headless Chrome, прогоняет рецепт взаимодействия
    (тапы/навигация) и пишет mp4 конвейером screencast→H.264 с ровным темпом
    кадров. Готовый файл скачивается через GET /files/<output_name>.

    Args:
        game_url: URL игры (index.html). Относительные ассеты грузятся от этого
            origin — можно отдавать по LAN с другой машины.
        preset: имя пресета площадки (yandex_landscape, yandex_portrait,
            crazy_landscape, crazy_portrait, rustore_landscape) — задаёт
            размер/длительность/битрейт. Явные width/height/duration/
            bitrate перекрывают пресет.
        width, height: целевой размер кадра (px). Обязательны без пресета.
        duration: длительность записи, сек. Обязательна без пресета.
        recipe_name: имя встроенного рецепта взаимодействия (см. list_recipes;
             рецепты подхватываются из examples/<name>/recipe.py).
        recipe: свой рецепт (см. list_recipes). Если строка — JSON.
        lang: язык для встроенного рецепта (по умолчанию ru).
        fps: темп кодировщика, кадров/с в mp4 (по умолчанию 12).
        bitrate: битрейт H.264, бит/с (по умолчанию из пресета или 5M).
        quality: JPEG-качество screencast (по умолчанию 60).
        every_nth: everyNthFrame screencast (по умолчанию 2).
        warmup: сек разогрева screencast (по умолчанию 5). Кодировщик стартует
            в начале разогрева (кадры разогрева не подаются), холодный старт
            поглощается разогревом; хвост разогрева в первом сэмпле mp4 срезает
            постобработка (mp4fix).
        cover: обложка первым кадром — URL или локальный путь к PNG. По
            умолчанию НЕ подставляется: видео начинается сразу с кадров
            игрового поля.
        output_name: имя выходного mp4 (по умолчанию пресет+размер+язык).
        chrome: путь к Chrome (по умолчанию автоопределение/VIDEO_MCP_CHROME).
        zoom: масштаб UI в кадре (1 = прежнее поведение): вьюпорт делится на
            zoom, deviceScaleFactor умножается — кадр остаётся целевого
            размера, но элементы крупнее. Для ландшафтных пресетов UI в
            десктопном вьюпорте мелковат — 1.25 даёт «чуточку крупнее».

    Returns:
        dict с name, download_url, path, size, duration, tempo (p50/p95/max мс,
        gaps_gt500ms), fresh/dup (свежие/дублированные кадры), diag (диагностика
        кодировщика: recStartTick/recStartT/reqFrames/nDA/bytes), fix (результат
        постобработки mp4: срез разогрева + равномерная сетка) или {"error": ...}.
    """
    t_call = time.time()
    try:
        pcfg = PRESETS.get(preset) if preset else None
        if preset and not pcfg:
            return _err(f"Неизвестный пресет '{preset}'. Доступны: "
                        f"{', '.join(PRESETS)}")
        w = width or (pcfg or {}).get("width")
        h = height or (pcfg or {}).get("height")
        dur = duration or (pcfg or {}).get("duration")
        br = bitrate or (pcfg or {}).get("bitrate") or 5_000_000
        if not w or not h or not dur:
            return _err("Нужны width/height/duration (явно или через preset)")

        # Рецепт: встроенный по имени, либо свой (dict или JSON-строка).
        rec = None
        if recipe_name:
            fn = BUILTIN_RECIPES.get(recipe_name)
            if not fn:
                return _err(f"Неизвестный рецепт '{recipe_name}'. Доступны: "
                            f"{', '.join(BUILTIN_RECIPES)}")
            rec = fn(lang)
        elif recipe:
            rec = json.loads(recipe) if isinstance(recipe, str) else recipe

        # Обложка НЕ подставляется автоматически: видео начинается сразу с
        # кадров игрового поля. Параметр cover — только явное подключение
        # (URL или локальный путь к PNG).
        cover_path = _resolve_cover(cover) if cover else None

        name = output_name or (
            f"{(preset or 'video')}_{w}x{h}_{lang}.mp4")
        name = os.path.basename(name)
        out_path = os.path.join(OUT_DIR, name)

        t0 = time.time()
        async with _REC_LOCK:  # записи строго последовательные
            p = await _get_pw()
            try:
                res = await recorder.record_video(
                    p, game_url=game_url, out_path=out_path, width=w,
                    height=h, duration=dur, fps=fps, bitrate=br,
                    chrome=chrome or CHROME_DEFAULT, recipe=rec,
                    cover_path=cover_path, quality=quality,
                    every_nth=every_nth, warmup=warmup, zoom=zoom)
            except Exception as e:
                if "Connection closed" in str(e):
                    _reset_pw()  # драйвер мёртв: следующий вызов — новый spawn
                raise
        elapsed = round(time.time() - t0, 1)
        return {
            "name": name,
            "download_url": f"http://{_lan_ip()}:{PORT}/files/{name}",
            "path": out_path,
            "size": res["size"],
            "size_kb": res["size"] // 1024,
            "duration": res["duration"],
            "fps": res["fps"],
            "tempo_ms": res.get("tempo_ms"),
            "fresh": res.get("fresh"),
            "dup": res.get("dup"),
            "diag": res.get("diag"),
            "fix": res.get("fix"),
            "elapsed_s": elapsed,
        }
    except Exception as e:
        _LAST_ERRORS.append({
            "time": time.strftime("%H:%M:%S"),
            "type": type(e).__name__,
            "msg": str(e),
            "elapsed_s": round(time.time() - t_call, 1),
            "params": {"preset": preset, "width": width, "height": height,
                       "duration": duration, "output_name": output_name},
            "tb": traceback.format_exc(),
        })
        return _err(f"{type(e).__name__}: {e}")


@mcp.tool()
def list_presets() -> dict:
    """Пресеты площадок: целевой размер, длительность, битрейт, обложка."""
    return {"presets": PRESETS}


@mcp.tool()
def list_recipes() -> dict:
    """Встроенные рецепты взаимодействия и схема своего рецепта.

    Встроенные рецепты объявляются модулями examples/<name>/recipe.py с
    функцией get_recipe(lang) -> dict. Свой рецепт передаётся в record_video
    параметром recipe:
      init_script — JS через addInitScript до загрузки игры;
      steps — список шагов: {"js": "...", "args"?: [...], "wait_ms"?: n}
              или {"selector": "...", "timeout_ms"?: n, "after_ms"?: n};
      tap — {"js": "...", "lead_sec"?: n, "every_sec"?: n} — тап-симуляция.
    """
    out = {
        "builtin": list(BUILTIN_RECIPES),
        "schema": recorder.RECORD_RECIPE_SCHEMA,
    }
    if BUILTIN_RECIPES:  # первый встроенный рецепт — как готовый пример
        first = next(iter(BUILTIN_RECIPES))
        out["example"] = {"name": first, "recipe": BUILTIN_RECIPES[first]("ru")}
    return out


@mcp.tool()
def list_videos() -> dict:
    """Уже записанные ролики в каталоге вывода."""
    items = []
    if os.path.isdir(OUT_DIR):
        for n in sorted(os.listdir(OUT_DIR)):
            p = os.path.join(OUT_DIR, n)
            if os.path.isfile(p) and n.endswith(".mp4"):
                st = os.stat(p)
                items.append({"name": n, "size_kb": st.st_size // 1024,
                              "mtime": time.strftime("%Y-%m-%d %H:%M:%S",
                                                     time.localtime(st.st_mtime))})
    return {"out_dir": OUT_DIR, "videos": items}


@mcp.tool()
def health() -> dict:
    """Состояние сервера: Chrome, каталог вывода, LAN IP, порт."""
    chrome = recorder.find_chrome() or CHROME_DEFAULT
    return {
        "status": "ok",
        "chrome": chrome,
        "chrome_found": bool(chrome and os.path.exists(chrome)),
        "out_dir": OUT_DIR,
        "lan_ip": _lan_ip(),
        "port": PORT,
        "host": HOST,
        "pw_started": _PW is not None,
    }


# ── Дополнительные HTTP-эндпоинты ───────────────────────────────────────────
@mcp.custom_route("/health", methods=["GET"])
async def health_route(request: Request) -> Response:
    chrome = recorder.find_chrome() or CHROME_DEFAULT
    return JSONResponse({"status": "ok", "chrome_found":
                         bool(chrome and os.path.exists(chrome)),
                         "out_dir": OUT_DIR})


@mcp.custom_route("/last_errors", methods=["GET"])
async def last_errors_route(request: Request) -> Response:
    """Последние исключения record_video с полными traceback (диагностика)."""
    return JSONResponse({"errors": list(_LAST_ERRORS)})


@mcp.custom_route("/files/{name}", methods=["GET"])
async def serve_file(request: Request) -> Response:
    name = os.path.basename(request.path_params["name"])
    path = os.path.join(OUT_DIR, name)
    if not os.path.isfile(path):
        return JSONResponse({"error": "not found", "name": name},
                            status_code=404)
    return FileResponse(path, media_type="video/mp4", filename=name)


def main():
    recorder.log(f"video-recorder MCP: http://{HOST}:{PORT}/mcp "
                 f"(out={OUT_DIR})")
    mcp.run(transport="streamable-http", host=HOST, port=PORT)


if __name__ == "__main__":
    main()