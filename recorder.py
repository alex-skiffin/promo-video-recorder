# -*- coding: utf-8 -*-
"""Обобщённый движок записи промо-видео из живой веб-игры.

Извлечено и параметризовано из scripts/media.py: конвейер
Page.startScreencast → очередь «самый свежий кадр» → кодировщик на canvas
драйвера с ровным темпом ENC_FPS → mp4 (MediaRecorder H.264). Всё, что в
media.py было зашито под конкретную игру (путь к Chrome, URL, конфиг эпизода,
тап-логика, каталог вывода), здесь — параметры.

Основная точка входа: record_video(). Взаимодействие с игрой описывается
рецептом (recipe) — см. RECORD_RECIPE_SCHEMA ниже.
"""
import asyncio
import base64
import os
import platform
import shutil
import signal
import subprocess
import sys
import time

# ── Логирование ──────────────────────────────────────────────────────────────
def log(msg):
    """Печать в stdout. Консоль Windows (cp866/cp1251) может не принимать
    часть символов — при UnicodeEncodeError заменяем их, а не падаем."""
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "utf-8"
        print(line.encode(enc, "replace").decode(enc, "replace"), flush=True)


# ── Поиск системного Chrome/Chromium (кроссплатформенный) ────────────────────
def find_chrome():
    """Автоопределение исполняемого файла Chrome/Chromium.

    media.py зашивал macOS-путь; для переносимости (MCP на другой машине)
    перебираем типовые locations и PATH. Возвращает путь или None.
    """
    system = platform.system()
    candidates = []
    if system == "Darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            os.path.expanduser("~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ]
    elif system == "Windows":
        for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if base:
                candidates += [
                    os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
                    os.path.join(base, "Chromium", "Application", "chrome.exe"),
                    # Edge предустановлен во всех Win10/11 — запасной браузер,
                    # если Chrome не найден (на целевой машине его нет).
                    os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
                ]
    else:  # Linux и прочие
        candidates = [
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/snap/bin/chromium",
            "/opt/google/chrome/chrome",
        ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    # PATH-поиск
    for name in ("google-chrome", "google-chrome-stable", "chromium",
                 "chromium-browser", "chrome"):
        p = shutil.which(name)
        if p:
            return p
    return None


# ── Убийство дерева Chrome (graceful close на движущейся странице висит) ─────
def _win_procs(parent_pid):
    """Прямые дети parent_pid на Windows: [(pid, cmdline), ...].

    PowerShell Get-CimInstance Win32_Process. Вывод декодируем latin-1:
    он не падает на любых байтах, а ASCII-подстроки (ключевые слова skip)
    в нём сохраняются как есть."""
    try:
        raw = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"Get-CimInstance Win32_Process -Filter 'ParentProcessId={parent_pid}'"
             ' | ForEach-Object { "$($_.ProcessId)|$($_.CommandLine)" }'],
            capture_output=True, timeout=20).stdout
    except Exception:
        return []
    res = []
    for line in raw.decode("latin-1", "replace").splitlines():
        line = line.strip()
        if "|" in line:
            pid_s, cmd = line.split("|", 1)
            try:
                res.append((int(pid_s), cmd))
            except ValueError:
                pass
    return res


def _kill_tree_win(pid, skip):
    """Рекурсивное убийство потомков pid на Windows (аналог kill_tree).

    Снизу вверх: сначала внуки, затем дети. Процессы со skip в командной
    строке (драйвер playwright — чтобы playwright выключил его штатно)
    пропускаются. При любой ошибке — тихий no-op."""
    for k, cmd in _win_procs(pid):
        _kill_tree_win(k, skip)
        if any(s in cmd for s in skip):
            continue
        try:
            subprocess.run(["taskkill", "/PID", str(k), "/F"],
                           capture_output=True, timeout=15)
        except Exception:
            pass


def kill_tree(pid, skip=("playwright/driver/node", "http.server", "video_mcp")):
    """SIGKILL потомков pid, кроме процессов с skip в командной строке.

    Драйвер playwright и сам MCP-сервер убивать нельзя. Graceful
    browser.close() на движущейся странице висит десятки секунд, поэтому после
    таймаута убиваем дерево Chrome принудительно. Спускаемся снизу вверх:
    после SIGKILL родителя дети переприсваиваются init и через pgrep -P уже
    не находятся. На Windows pgrep/ps отсутствуют — там taskkill через
    PowerShell (_kill_tree_win)."""
    if platform.system() == "Windows":
        _kill_tree_win(pid, ("playwright", "http.server", "video_mcp"))
        return
    try:
        kids = subprocess.run(["pgrep", "-P", str(pid)],
                              capture_output=True, text=True).stdout.split()
    except Exception:
        return
    for k in kids:
        k = int(k)
        try:
            cmd = subprocess.run(["ps", "-p", str(k), "-o", "command="],
                                 capture_output=True, text=True).stdout
        except Exception:
            cmd = ""
        kill_tree(k, skip)          # сначала глубокий уровень, пока дети видны
        if any(s in cmd for s in skip):
            continue
        try:
            os.kill(k, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def data_url(path):
    with open(path, "rb") as f:
        return "data:image/png;base64," + base64.b64encode(f.read()).decode()


# ── Драйвер записи: canvas + MediaRecorder, событийная подача кадров ────────
def driver_html(w, h, bitrate):
    """Canvas + MediaRecorder: каждый кадр screencast сразу уходит в кодировщик.

    Кадры screencast приходят в ритме рендеринга страницы игры (на мощной
    машине rAF ~60 fps, с everyNthFrame=2 — ровные ~30 fps). Старая схема
    пересемплировала их на фиксированную сетку __start(fps): при джитере
    интервалов screencast «возраст» выбранного кадра плавал, и движение
    плиток между кадрами mp4 становилось неровным (скорость различалась
    вдвое). Событийное кодирование убирает пересемплинг: на каждый свежий
    кадр — drawImage + requestFrame с ограничением темпа (minIv), поэтому
    таймлайн mp4 следует ритму screencast, движение всегда свежее и ровное.
    Watchdog: если screencast замолчал на >0.4 с, повторная выдача
    последнего кадра каждые 250 мс — таймлайн не зависает надолго.
    """
    return f"""<!doctype html><html><head><meta charset="utf-8">
<style>html,body{{margin:0;height:100%;background:#000}}
canvas{{display:block;width:100%;height:100%}}</style></head>
<body><canvas id="c"></canvas><script>
const W={w},H={h};
const c=document.getElementById('c');c.width=W;c.height=H;
const ctx=c.getContext('2d',{{alpha:false}});
ctx.fillStyle='#000';ctx.fillRect(0,0,W,H);
const stream=c.captureStream(0);
const track=stream.getVideoTracks()[0];
const chunks=[];let rec=null;
let latest=null,chain=Promise.resolve();
let minIv=0,lastReq=0,pend=null,started=false;
window.__ticks=[];window.__fresh=0;window.__dup=0;
window.__diag={{reqFrames:0,nDA:0,bytes:0,recStartTick:null,recStartT:null,
  stopT:null,firstTickT:null,lastTickT:null,lastPush:null,recStateEvents:[]}};
const decode=url=>new Promise(res=>{{const img=new Image();img.src=url;
  img.decode().then(()=>res(img));}});
const emit=()=>{{pend=null;
  if(!latest)return;
  lastReq=performance.now();
  if(window.__diag.firstTickT===null)window.__diag.firstTickT=lastReq;
  window.__diag.lastTickT=lastReq;
  ctx.drawImage(latest,0,0,W,H);
  track.requestFrame();
  window.__ticks.push(lastReq);
  window.__diag.reqFrames++;}};
const pump=()=>{{
  const wait=lastReq+minIv-performance.now();
  if(wait>0.5){{if(!pend)pend=setTimeout(emit,wait);return;}}
  emit();}};
window.__cover=async(url)=>{{window.__isCover=true;latest=await decode(url);
  ctx.drawImage(latest,0,0,W,H);
  track.requestFrame();
  return true;}};
window.__prime=async(url)=>{{const im=await decode(url);ctx.drawImage(im,0,0,W,H);
  track.requestFrame();
  return true;}};
window.__push=(url)=>{{chain=chain.then(async()=>{{
  latest=await decode(url);
  window.__diag.lastPush=performance.now();
  window.__fresh++;
  pump();}});return true;}};
window.__peek=()=>latest!==null;
window.__start=async(fps)=>{{
  minIv=1000/fps*0.85;
  rec=new MediaRecorder(stream,{{mimeType:'video/mp4;codecs=avc1.42E01E',
    videoBitsPerSecond:{bitrate}}});
  rec.ondataavailable=e=>{{if(e.data&&e.data.size){{chunks.push(e.data);
    window.__diag.nDA++;window.__diag.bytes+=e.data.size;}}}};
  rec.onstop=()=>{{window.__diag.recStateEvents.push(
    ['stop',performance.now(),rec.state]);}};
  window.__diag.lastPush=performance.now();
  const doStart=()=>{{rec.start(200);started=true;
    window.__diag.freshAtStart=window.__fresh;
    window.__diag.recStartTick=window.__ticks.length;
    window.__diag.recStartT=performance.now();}};
  if(window.__isCover){{
    await new Promise(r=>setTimeout(r,500));
    doStart();
  }} else {{
    // Ранний старт: rec.start в НАЧАЛЕ разогрева, но кадры разогрева в кодировщик
    // не подаются (warm["on"]=True). Детерминированный «холодный старт» (~3 с
    // молчания после rec.start) проходит «вхолостую» — кадры в это время не
    // подаются. Контент стартует на 5-й секунде разогретым кодировщиком.
    doStart();
  }}
  // Watchdog: screencast замолчал — продлеваем таймлайн последним кадром.
  setInterval(()=>{{
    if(rec&&rec.state==='recording'&&latest&&
       performance.now()-window.__diag.lastPush>400){{
      window.__dup++;
      if(pend){{clearTimeout(pend);pend=null;}}
      lastReq=0;pump();
    }}
  }},250);
  return true;}};
window.__stop=()=>new Promise(res=>{{if(!rec)return res(null);
  window.__diag.stopT=performance.now();
  const finish=async()=>{{const blob=new Blob(chunks,{{type:'video/mp4'}});
    const u=new Uint8Array(await blob.arrayBuffer());let bin='';
    for(let i=0;i<u.length;i+=32768)bin+=String.fromCharCode.apply(null,u.subarray(i,i+32768));
    res({{b64:btoa(bin),ticks:window.__ticks,fresh:window.__fresh,dup:window.__dup,
      diag:window.__diag}});}};
  if(rec.state==='inactive'){{finish();return;}}
  rec.onstop=finish;
  rec.stop();}});
</script></body></html>"""


# ── Схема рецепта взаимодействия (для документации инструмента) ──────────────
RECORD_RECIPE_SCHEMA = {
    "init_script": "str | None — JS, добавляемый через addInitScript до загрузки "
                   "игры (например, скрыть тост подарка).",
    "steps": [
        {"js": "str — вычислить в странице (setLang, startEpisode, override конфига…)",
         "wait_ms": "int — пауза после шага (по умолчанию 0)"},
        {"selector": "str — ждать появления CSS-селектора",
         "timeout_ms": "int (по умолчанию 15000)",
         "after_ms": "int — пауза после появления (по умолчанию 0)"},
    ],
    "tap": {"js": "str — вычислять на каждом тапе (возвращает bool)",
            "lead_sec": "float — пауза до первого тапа (по умолчанию 1.0)",
            "every_sec": "float — интервал между тапами (по умолчанию 1.2)"},
}


def _viewport_for(w, h, zoom=1.0):
    """Портретные видео снимаются в телефонном вьюпорте (половина целевого
    размера, масштаб ×2): CSS игры откалиброван под ширины телефонов. Кадр
    screencast = вьюпорт × deviceScaleFactor. Ландшафт: вьюпорт = целевой.

    zoom — во сколько раз UI крупнее в кадре относительно текущего поведения:
    вьюпорт делится на zoom, масштаб умножается на zoom — размер кадра
    (вьюпорт × масштаб) остаётся целевым. zoom=1 даёт прежнюю картинку."""
    if h > w:
        return max(1, round(w / 2 / zoom)), max(1, round(h / 2 / zoom)), 2 * zoom
    return max(1, round(w / zoom)), max(1, round(h / zoom)), zoom


async def record_video(p, *, game_url, out_path, width, height, duration,
                       fps=12, bitrate=5_000_000, chrome=None, recipe=None,
                       cover_path=None, quality=60, every_nth=2, warmup=5.0,
                       cover_hold=1.6, headless=True, extra_args=None,
                       tap_lead=1.0, tap_every=1.2, zoom=1.0):
    """Записывает mp4 живой игры.

    p                — playwright.async_api.AsyncPlaywright (активный контекст).
    game_url         — URL игры (index.html); все относительные ассеты грузятся
                       от этого origin (можно отдавать по LAN с другой машины).
    out_path         — куда сохранить mp4.
    width, height    — целевой размер кадра.
    duration         — длительность записи в секундах.
    fps              — темп кодировщика (кадров/с в mp4).
    bitrate          — битрейт H.264 (bps).
    chrome           — путь к Chrome; None → find_chrome().
    recipe           — рецепт взаимодействия (см. RECORD_RECIPE_SCHEMA) или None.
    cover_path       — путь к PNG обложки, первый кадр (требование CrazyGames).
    quality/every_nth— JPEG-качество и everyNthFrame screencast.
    warmup           — секунды разогрева screencast: кодировщик стартует в начале
                       разогрева, но кадры разогрева в него не подаются (его
                       «холодный старт» поглощается «вхолостую»); контент идёт
                       после разогрева разогретым кодировщиком.
    cover_hold       — секунд держится обложка первым кадром.
    extra_args       — доп. флаги Chrome.
    tap_lead/tap_every — тайминг тапов, если не заданы в recipe['tap'].
    zoom — масштаб UI в кадре (1 = прежнее поведение; вьюпорт делится на
    zoom, deviceScaleFactor умножается, кадр остаётся width×height).

    Возвращает dict {path, size, duration, fps, fresh, dup, diag, tempo_ms}.
    Бросает исключение при неудаче.
    """
    chrome = chrome or find_chrome()
    if not chrome or not os.path.exists(chrome):
        raise RuntimeError("Chrome не найден — укажите chrome явно")
    recipe = recipe or {}
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)

    vw, vh, scale = _viewport_for(width, height, zoom)
    args = ["--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            # GPU/аппаратное ускорение: композитинг и JPEG/H.264-кодирование
            # уходят с CPU на GPU (на слабом железе середина видео дёргается).
            "--enable-gpu",
            "--ignore-gpu-blocklist",
            "--enable-gpu-rasterization",
            f"--window-size={vw},{vh}"]
    # --force-device-scale-factor намеренно НЕ ставим: масштаб уже задаёт
    # контекст (device_scale_factor=scale ниже). Дублирующий браузерный флаг
    # ронял headless Edge на портретном вьюпорте 360x640 (обрыв «Connection
    # closed while reading from the driver»); контекстный dsf даёт тот же
    # devicePixelRatio=2 без него (проверено локально на Chrome).
    if extra_args:
        args += list(extra_args)

    browser = await p.chromium.launch(executable_path=chrome,
                                      headless=headless, args=args)
    try:
        result = await _record_inner(
            browser, game_url=game_url, out_path=out_path, width=width,
            height=height, duration=duration, fps=fps, bitrate=bitrate,
            recipe=recipe, cover_path=cover_path, quality=quality,
            every_nth=every_nth, warmup=warmup, cover_hold=cover_hold,
            vw=vw, vh=vh, scale=scale, tap_lead=tap_lead, tap_every=tap_every)
        return result
    finally:
        # Graceful close на движущейся странице висит; 5 секунд, затем kill tree.
        try:
            await asyncio.wait_for(browser.close(), timeout=5)
        except Exception:
            pass
        kill_tree(os.getpid())


async def _record_inner(browser, *, game_url, out_path, width, height, duration,
                        fps, bitrate, recipe, cover_path, quality, every_nth,
                        warmup, cover_hold, vw, vh, scale, tap_lead, tap_every):
    ctx = await browser.new_context(viewport={"width": vw, "height": vh},
                                    device_scale_factor=scale)
    init_script = recipe.get("init_script")
    if init_script:
        await ctx.add_init_script(init_script)
    game = await ctx.new_page()
    await game.goto(game_url, wait_until="load")
    await game.wait_for_timeout(700)

    # Шаги рецепта до записи: JS-вычисления и ожидание селекторов.
    # js может принимать один аргумент (args) — например, override конфига
    # эпизода «([si,ei,cfg])=>{SEASONS[si].eps[ei]=cfg;}» с [2, 0, cfg].
    for step in recipe.get("steps", []):
        if "js" in step:
            if "args" in step:
                await game.evaluate(step["js"], step["args"])
            else:
                await game.evaluate(step["js"])
            await game.wait_for_timeout(int(step.get("wait_ms", 0)))
        if "selector" in step:
            await game.wait_for_selector(step["selector"],
                                         timeout=int(step.get("timeout_ms", 15000)))
            await game.wait_for_timeout(int(step.get("after_ms", 0)))

    driver = await ctx.new_page()
    await driver.set_content(driver_html(width, height, bitrate))
    cdp = await ctx.new_cdp_session(game)

    # Доставка отделяется от кодирования: ack сразу (иначе сериализация режет
    # доставку вдвое). Пуши кадров строго последовательные. Newest-wins: слот,
    # а не очередь — в кадре всегда актуальное состояние.
    frame_q: asyncio.Queue = asyncio.Queue()
    warm = {"on": True}

    async def pusher():
        while True:
            url = await frame_q.get()
            while not frame_q.empty():  # бэклог не копить: нужен самый свежий кадр
                frame_q.get_nowait()
                frame_q.task_done()
            try:
                await driver.evaluate("url=>window.__push(url)", url)
            except Exception:
                return  # страница закрыта — хвост не нужен
            frame_q.task_done()

    async def on_frame(params):
        try:
            await cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
        except Exception:
            pass
        if not warm["on"]:
            frame_q.put_nowait("data:image/jpeg;base64," + params["data"])

    cdp.on("Page.screencastFrame", on_frame)
    push_task = asyncio.create_task(pusher())
    if cover_path:  # первый кадр = статичная обложка (CrazyGames)
        await driver.evaluate("url=>window.__cover(url)", data_url(cover_path))
        warm["on"] = True   # кадры разогрева и COVER_HOLD отбрасываются
    else:
        # Без обложки stream пуст к моменту rec.start (ни одного requestFrame),
        # и MediaRecorder выдаёт чёрный сэмпл 0 — чёрный первый кадр. Прокачиваем
        # stream снимком игрового поля с requestFrame() до rec.start: сэмпл 0
        # становится реальным кадром игры.
        try:
            shot = await cdp.send(
                "Page.captureScreenshot",
                {"format": "jpeg", "quality": quality})
            await driver.evaluate(
                "url=>window.__prime(url)",
                "data:image/jpeg;base64," + shot["data"])
            await asyncio.sleep(0.1)  # даём кадру улечься до rec.start
        except Exception as e:
            log(f"  prime (снимок поля) пропущен: {type(e).__name__}: {e}")
    # без обложки warm["on"] остаётся True: кадры разогрева в кодировщик не
    # подаются. rec.start вызывается в НАЧАЛЕ разогрева, и его детерминированный
    # «холодный старт» (~3 с молчания после старта) проходит «вхолостую» — в это
    # время кадры не подаются, терять нечего. Контент стартует на 5-й секунде
    # разогретым кодировщиком — окно тапов пишется без вырезанных кадров.
    await cdp.send("Page.startScreencast",
                   {"format": "jpeg", "quality": quality,
                    "maxWidth": width, "maxHeight": height,
                    "everyNthFrame": every_nth})
    await driver.evaluate("fps=>window.__start(fps)", fps)
    await asyncio.sleep(cover_hold if cover_path else warmup)
    warm["on"] = False  # разогрев окончен: живые кадры идут в видео

    # Тап-симуляция: в кадре виден живой раунд (прогресс, частицы, таймер).
    tap = recipe.get("tap")
    if tap:
        tap_js = tap["js"]
        lead = float(tap.get("lead_sec", tap_lead))
        every = float(tap.get("every_sec", tap_every))
    else:
        tap_js, lead, every = None, tap_lead, tap_every
    if tap_js:
        taps = max(0, int((duration - lead) / every))
        await asyncio.sleep(lead)
        for _ in range(taps):
            await game.evaluate(tap_js)
            await asyncio.sleep(every)
        await asyncio.sleep(max(0.0, duration - lead - taps * every))
    else:
        await asyncio.sleep(duration)

    await cdp.send("Page.stopScreencast")
    await cdp.detach()
    await frame_q.join()
    await asyncio.sleep(0.4)    # кодировщик доедает очередь
    push_task.cancel()
    res = await driver.evaluate("window.__stop()")
    ticks = res["ticks"]
    diag = res.get("diag") or {}
    tick_ms = sorted((ticks[i + 1] - ticks[i]) for i in range(len(ticks) - 1))
    tempo = {}
    if tick_ms:
        tempo = {"p50": tick_ms[len(tick_ms) // 2],
                 "p95": tick_ms[int(len(tick_ms) * 0.95)],
                 "max": tick_ms[-1], "ticks": len(ticks)}
        # Тики requestFrame с разрывом >500 мс — затык поставки (screencast/JS),
        # а не丢ка кодировщика (таких в тиках не видно: они в таймстемпах сэмплов mp4).
        big = sum(1 for d in tick_ms if d > 500)
        tempo["gaps_gt500ms"] = big
        log(f"  темп драйвера: p50={tempo['p50']:.1f} p95={tempo['p95']:.1f} "
            f"max={tempo['max']:.1f} мс ({len(ticks)} тиков, разрывов>500мс: {big}); "
            f"свежих кадров {res['fresh']}, дублей {res['dup']}")
    rst, ftt = diag.get("recStartT"), diag.get("firstTickT")
    log(f"  diag: recStartTick={diag.get('recStartTick')}, "
        f"freshAtStart={diag.get('freshAtStart')}, reqFrames={diag.get('reqFrames')}, "
        f"nDA={diag.get('nDA')}, bytes={diag.get('bytes')}, "
        f"firstTick-recStart={None if rst is None or ftt is None else round(ftt - rst, 1)} мс")
    with open(out_path, "wb") as f:
        f.write(base64.b64decode(res["b64"]))
    # Постобработка: срез разогрева (заморозка первого кадра) + равномерная
    # сетка кадров. Ленивый импорт — если модуль не задеплоен, запись не роняем.
    _fix_msg = None
    try:
        from mp4fix import fix_mp4
        _trimmed, _fix_msg = fix_mp4(out_path)
        log(f"  mp4fix: {_fix_msg}")
    except Exception as e:
        _fix_msg = f"пропущен ({type(e).__name__}: {e})"
        log(f"  mp4fix: ПРОПУЩЕН ({type(e).__name__}: {e})")
    await game.close()
    await driver.close()
    await ctx.close()
    size = os.path.getsize(out_path)
    log(f"video: {os.path.basename(out_path)} ({width}x{height}, вьюпорт "
        f"{vw}x{vh}x{scale}, {duration}с, {size // 1024} КБ)")
    return {"path": out_path, "size": size, "duration": duration, "fps": fps,
            "fresh": res["fresh"], "dup": res["dup"], "tempo_ms": tempo,
            "diag": res.get("diag"), "fix": _fix_msg}