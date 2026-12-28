# promo-video-recorder

**Record smooth promo videos from live web games — an MCP server for AI agents.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)

Read this in other languages: [Русский](README.ru.md)

---

`promo-video-recorder` is an MCP (Model Context Protocol) server that turns a
live web game into polished promo video material. It opens the game's URL in
headless Chrome on a capable machine, plays a scripted interaction recipe
(taps, navigation, scene setup), and records a smooth H.264 mp4 — the kind of
footage game developers need for store pages and ad platforms (CrazyGames,
Yandex Games, RuStore, VK Play…).

The game itself is never copied or modified: the browser loads it by URL, so
the same service can record any game you can point it at.

## Why this is not trivial

Naive browser screencast → video pipelines produce visibly uneven footage:
jittery motion, stalls in the middle of the clip, a black or frozen first
frame. This project solves the whole chain of problems:

- **Newest-wins frame delivery.** Screencast frames arrive at the page's
  render rhythm, not a fixed grid. Instead of a queue (which ages frames and
  makes motion speed fluctuate), frames go into a single slot — the encoder
  always consumes the freshest frame.
- **Event-driven encoding.** A canvas + `MediaRecorder` driver calls
  `track.requestFrame()` per fresh frame with a minimum-interval guard, so the
  mp4 timeline follows the screencast rhythm instead of a resampled grid. A
  watchdog re-emits the last frame if the screencast goes silent, so the
  timeline never freezes for long.
- **Cold-start absorption.** `MediaRecorder`'s deterministic cold start
  (~3 s of silence after `rec.start`) is absorbed "in place": the encoder
  starts at the beginning of a warmup window, warmup frames are not fed to
  it, and content begins with a warmed-up encoder.
- **In-place fMP4 surgery.** Post-processing (`mp4fix.py`) parses the
  fragmented mp4 box tree and rewrites sample durations and `tfdt` bases
  byte-in-place — no re-encode, no quality loss: it trims the warmup freeze
  from the first sample and re-times all frames onto an even grid.
- **The black first frame fix.** With an empty stream at `rec.start()`,
  `MediaRecorder` emits a black sample 0 whose duration equals the gap to the
  first live frame. The recorder primes the stream with a screenshot of the
  game field (`requestFrame()` before `rec.start()`), so sample 0 is real
  gameplay.
- **Tempo telemetry.** Every recording returns encoder pacing stats —
  p50/p95/max inter-frame intervals, gaps > 500 ms, fresh/duplicated frame
  counts — so quality is measurable, not eyeballed.

A real 16-second recording from this pipeline:

```json
{
  "tempo_ms": {"p50": 28.7, "p95": 31.3, "max": 78.4, "ticks": 573, "gaps_gt500ms": 0},
  "fresh": 763, "dup": 0,
  "fix": "trim: duration кадра 0 150879 -> 879 тиков; retime: равномерная длительность 877 тиков"
}
```

## Architecture

```
 AI agent / OpenCode                     recording machine
┌─────────────────────┐      MCP       ┌──────────────────────────────────┐
│  record_video(...)  │ ─────────────► │ server.py  (MCP, streamable HTTP)│
│  list_presets(...)  │                │   │                              │
│  list_recipes(...)  │                │   ▼                              │
└─────────────────────┘                │ recorder.py                      │
        ▲                              │   headless Chrome (system)       │
        │  GET /files/<name>.mp4       │   ├─ game page  (game_url)       │
        └───────────────────────────── │   ├─ driver page (canvas +       │
                                       │   │   MediaRecorder H.264)       │
                                       │   └─ CDP screencast → newest-wins│
                                       │        → requestFrame pacing     │
                                       │ mp4fix.py (trim warmup + retime) │
                                       └──────────────────────────────────┘
```

- **server.py** — MCP server (5 tools) + plain HTTP endpoints: `GET /health`,
  `GET /files/<name>` (download), `GET /last_errors` (diagnostics).
- **recorder.py** — the recording engine: browser lifecycle, recipe steps,
  screencast plumbing, encoder driver, tempo stats.
- **mp4fix.py** — post-processing of the recorded fMP4 (byte-in-place).
- **examples/** — game-specific interaction recipes, auto-discovered by the
  server (see [Recipes](#recipes)).
- **tools/** — diagnostic probes for recorded files (gap histograms,
  playback smoothness, dropped-frame stats).

One playwright driver instance lives for the whole server lifetime (spawning
a new one per call proved unreliable on Windows), and recordings are strictly
sequential (a lock) to keep the machine load predictable.

## Quick start

Requirements:

- Python ≥ 3.10 with pip
- System Chrome / Chromium / Edge (playwright browsers are **not** downloaded —
  the system browser is used via `executable_path`)
- A free port (default **8766**, override with `VIDEO_MCP_PORT`)

```bash
git clone https://github.com/alex-skiffin/promo-video-recorder.git
cd promo-video-recorder
python3 -m pip install -r requirements.txt   # or use a venv (PEP 668)
./launch.sh                                   # Windows: start_server.bat
```

Check:

```bash
curl -s http://127.0.0.1:8766/health
# {"status":"ok","chrome_found":true,...}
```

If `chrome_found: false`, point the server at your browser:

```bash
VIDEO_MCP_CHROME=/usr/bin/chromium ./launch.sh
```

Connect an MCP client (e.g. OpenCode):

```bash
opencode mcp add video --url http://<recording-machine>:8766/mcp
```

Recordings land in `video_outputs/` and are downloadable via
`GET http://<host>:8766/files/<name>.mp4`.

## Usage

### MCP tools

| Tool | Purpose |
| --- | --- |
| `record_video` | Record an mp4: `game_url`, `preset` or explicit `width/height/duration/bitrate`, `recipe_name` or inline `recipe`, `lang`, `fps`, `output_name`, … Returns `download_url`, size, tempo stats, fresh/dup counts |
| `list_presets` | Platform presets (size/duration/bitrate) |
| `list_recipes` | Built-in recipes + recipe schema |
| `list_videos` | Already recorded files |
| `health` | Server state (Chrome, output dir, IP) |

### Example

```python
record_video(
    game_url="http://192.168.0.10:8765/index.html",
    preset="crazy_landscape",          # 1920×1080, 16 s, 8 Mbit/s
    recipe_name="cosmonaut",           # from examples/cosmonaut/
    lang="ru",
    output_name="crazy_1920x1080.mp4",
)
```

### Presets

| Preset | Size | Duration | Bitrate |
| --- | --- | --- | --- |
| `yandex_landscape` | 1280×720 | 14 s | 5 Mbit/s |
| `yandex_portrait` | 720×1280 | 14 s | 5 Mbit/s |
| `crazy_landscape` | 1920×1080 | 16 s | 8 Mbit/s |
| `crazy_portrait` | 800×1200 | 16 s | 5 Mbit/s |
| `rustore_landscape` | 1280×720 | 14 s | 5 Mbit/s |

Explicit `width`/`height`/`duration`/`bitrate` override the preset. Portrait
videos are shot in a phone-sized viewport with `deviceScaleFactor=2` (game CSS
is calibrated for phone widths), landscape videos at 1:1.

### Recipes

A recipe describes how the game is played while recording. It is either a
built-in (`recipe_name`, auto-discovered from `examples/<name>/recipe.py`) or
passed inline (`recipe`, dict or JSON string):

```json
{
  "init_script": "optional JS via addInitScript before the game loads",
  "steps": [
    {"js": "setLang('ru')", "wait_ms": 400},
    {"js": "()=>{launchHardcore(1);}"},
    {"selector": "#field .num", "timeout_ms": 15000, "after_ms": 800}
  ],
  "tap": {
    "js": "()=>{ /* click the current target, return bool */ }",
    "lead_sec": 1.0,
    "every_sec": 0.9
  }
}
```

- `steps` run before recording starts: JS evaluations (with optional args)
  and selector waits.
- `tap.js` is evaluated on every tap tick; `lead_sec`/`every_sec` set the
  tapping rhythm.
- See [`examples/cosmonaut/`](examples/cosmonaut/) for a complete,
  battle-tested recipe (99-number hardcore round, ~16 taps per video).

## Diagnostics

`tools/` contains probes for recorded files (all take a path to an mp4):

| Tool | What it measures |
| --- | --- |
| `gap_hist.py` | Histogram of frame gaps in the fMP4 box tree + stall locations |
| `gap_delta.py` | Per-frame pixel delta broken down by gap size (motion evenness) |
| `playback_probe.py` | Real-playback smoothness via `requestVideoFrameCallback` |
| `quality_probe.py` | `getVideoPlaybackQuality`: dropped vs created frames |
| `retime.py` | Standalone re-time of an fMP4 onto an even grid |

## Security notes

The server binds to `0.0.0.0` by default and has **no authentication** — it
is designed for a trusted LAN (the recording machine and the calling machine).
Do not expose it to the internet directly; put it behind a reverse proxy with
auth if you must. `GET /files/<name>` is protected against path traversal
(`os.path.basename`).

## Project layout

```
server.py            MCP server: tools + HTTP endpoints
recorder.py          recording engine (playwright + CDP + encoder driver)
mp4fix.py            fMP4 post-processing (trim warmup, retime)
launch.sh            launcher for Linux/macOS
start_server.bat     launcher for Windows (status/restart/stop)
examples/
  cosmonaut/         example game recipe (auto-discovered)
tools/               diagnostic probes for recorded mp4s
tests/
  test_smoke.py      smoke test (imports, presets, recipes, HTTP health)
```

## Configuration

| Env var | Default | Meaning |
| --- | --- | --- |
| `VIDEO_MCP_HOST` | `0.0.0.0` | Bind address |
| `VIDEO_MCP_PORT` | `8766` | Port |
| `VIDEO_MCP_OUT` | `<repo>/video_outputs` | Output directory |
| `VIDEO_MCP_CHROME` | auto-detect | Path to Chrome/Chromium/Edge |

## License

[MIT](LICENSE)
