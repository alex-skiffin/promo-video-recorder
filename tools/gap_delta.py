# -*- coding: utf-8 -*-
# gap_delta.py — дельта движения в разрезе величин gap-ов + таблица первых кадров.
#
# Использование:
#   python tools/gap_delta.py <путь к mp4>
# Chrome берётся из VIDEO_MCP_CHROME или автоопределяется (recorder.find_chrome).
import asyncio, functools, http.server, os, sys, threading
from playwright.async_api import async_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
from gap_hist import frame_times
import recorder


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def _serve(vdir):
    """Встроенный статик-сервер каталога с видео (fetch из страницы — same-origin)."""
    handler = functools.partial(_Quiet, directory=vdir)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


DIFF_JS = """async ([url, times]) => {
  const resp = await fetch(url);
  const blob = await resp.blob();
  const v = document.createElement('video');
  v.src = URL.createObjectURL(blob);
  v.muted = true;
  await new Promise((res, rej) => { v.onloadedmetadata = res; v.onerror = rej; });
  const c = document.createElement('canvas');
  c.width = v.videoWidth; c.height = v.videoHeight;
  const ctx = c.getContext('2d', {willReadFrequently: true});
  let prev = null;
  const diffs = [];
  for (const t of times) {
    v.currentTime = t;
    await new Promise(res => { v.onseeked = res; });
    ctx.drawImage(v, 0, 0);
    const cur = ctx.getImageData(0, 0, c.width, c.height).data;
    if (prev) {
      let sum = 0;
      for (let i = 0; i < cur.length; i += 4) {
        sum += Math.abs(cur[i] - prev[i]) + Math.abs(cur[i+1] - prev[i+1]) + Math.abs(cur[i+2] - prev[i+2]);
      }
      diffs.push(sum / (cur.length / 4) / 3);
    }
    prev = cur;
  }
  return {diffs, w: v.videoWidth, h: v.videoHeight};
}"""

async def main(path):
    path = os.path.abspath(path)
    vdir, fname = os.path.dirname(path), os.path.basename(path)
    srv, port = _serve(vdir)
    try:
        _ts, ft = frame_times(path)
        times_s = [t/1000 for t, d in ft]
        chrome = os.environ.get("VIDEO_MCP_CHROME") or recorder.find_chrome()
        async with async_playwright() as p:
            browser = await p.chromium.launch(executable_path=chrome, headless=True)
            page = await browser.new_page()
            await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            res = await page.evaluate(DIFF_JS, ["/" + fname, times_s])
            await browser.close()
    finally:
        srv.shutdown()
    diffs = res["diffs"]  # diffs[i] = delta между кадром i и i+1
    times = [t*1000 for t in times_s]
    gaps = [times[i+1]-times[i] for i in range(len(times)-1)]
    print(f"=== {fname}: {len(times)} кадров ===\n")
    # дельта в разрезе gap-ов
    for lo, hi, name in [(10,20,"пары ~17мс"), (28,38,"норма ~33мс"), (48,60,"двойные ~50мс")]:
        ds = [d for g, d in zip(gaps, diffs) if lo <= g < hi]
        if ds:
            ds_sorted = sorted(ds)
            print(f"  gap [{lo},{hi}) {name}: n={len(ds)}, "
                  f"дельта p10={ds_sorted[len(ds)//10]:.2f} p50={ds_sorted[len(ds)//2]:.2f} "
                  f"p90={ds_sorted[len(ds)*9//10]:.2f}")
    print()
    # таблица первых 50 переходов
    print("  №   t(мс)    gap(мс)  дельта")
    for i in range(min(50, len(gaps))):
        mark = " ◄" if (gaps[i] < 20 or gaps[i] > 45) else ""
        print(f"  {i:3d} {times[i]:8.1f} {gaps[i]:8.2f} {diffs[i]:8.2f}{mark}")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("использование: gap_delta.py <путь к mp4>")
        sys.exit(1)
    asyncio.run(main(sys.argv[1]))
