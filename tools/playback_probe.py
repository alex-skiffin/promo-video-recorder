# -*- coding: utf-8 -*-
# playback_probe.py — плавность при РЕАЛЬНОМ воспроизведении: кадры снимаются
# через requestVideoFrameCallback (ровно те, что видит зритель), без сиков.
#
# Использование:
#   python tools/playback_probe.py <путь к mp4>
# Chrome берётся из VIDEO_MCP_CHROME или автоопределяется (recorder.find_chrome).
import asyncio, functools, http.server, os, sys, threading
from playwright.async_api import async_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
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


CAP_JS = """async ([url]) => {
  const resp = await fetch(url);
  const blob = await resp.blob();
  const v = document.createElement('video');
  v.src = URL.createObjectURL(blob);
  v.muted = true;
  document.body.appendChild(v);
  await new Promise((res, rej) => { v.onloadedmetadata = res; v.onerror = rej; });
  const c = document.createElement('canvas');
  c.width = v.videoWidth; c.height = v.videoHeight;
  const ctx = c.getContext('2d', {willReadFrequently: true});
  const frames = [];   // {t: mediaTime, px: Uint8ClampedArray}
  let prevPx = null;
  const deltas = [];
  const times = [];
  await v.play();
  await new Promise(res => {
    const cb = (now, meta) => {
      ctx.drawImage(v, 0, 0);
      const px = ctx.getImageData(0, 0, c.width, c.height).data;
      times.push(meta.mediaTime);
      if (prevPx) {
        let sum = 0;
        for (let i = 0; i < px.length; i += 4) {
          sum += Math.abs(px[i]-prevPx[i]) + Math.abs(px[i+1]-prevPx[i+1]) + Math.abs(px[i+2]-prevPx[i+2]);
        }
        deltas.push(sum / (px.length/4) / 3);
      }
      prevPx = px;
      if (!v.ended && v.currentTime < v.duration - 0.05) {
        v.requestVideoFrameCallback(cb);
      } else { res(); }
    };
    v.requestVideoFrameCallback(cb);
    setTimeout(res, 30000);  // страховка
  });
  v.remove();
  return {deltas, times, w: v.videoWidth, h: v.videoHeight, dur: v.duration};
}"""

async def main(path):
    path = os.path.abspath(path)
    srv, port = _serve(os.path.dirname(path))
    fname = os.path.basename(path)
    try:
        chrome = os.environ.get("VIDEO_MCP_CHROME") or recorder.find_chrome()
        async with async_playwright() as p:
            browser = await p.chromium.launch(executable_path=chrome, headless=True)
            page = await browser.new_page()
            await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            res = await page.evaluate(CAP_JS, ["/" + fname])
            await browser.close()
    finally:
        srv.shutdown()
    deltas, times = res["deltas"], res["times"]
    n = len(deltas)
    s = sorted(deltas)
    def pct(q): return s[min(n-1, int(n*q))]
    print(f"=== {fname} (реальный playback, {res['w']}x{res['h']}) ===")
    print(f"  снято кадров: {n+1}, длительность видео: {res['dur']:.2f}с")
    print(f"  дельта: p10={pct(.10):.2f} p50={pct(.50):.2f} p90={pct(.90):.2f} "
          f"p99={pct(.99):.2f} max={s[-1]:.2f} среднее={sum(s)/n:.2f}")
    quiet = sum(1 for d in deltas if d < 1)
    print(f"  тихих пар (дельта<1): {quiet}/{n}")
    # равномерность presentation-времен
    if len(times) > 2:
        gaps = [(times[i+1]-times[i])*1000 for i in range(len(times)-1)]
        gs = sorted(gaps)
        print(f"  gap между показанными кадрами: p10={gs[len(gs)//10]:.1f} "
              f"p50={gs[len(gs)//2]:.1f} p90={gs[len(gs)*9//10]:.1f} мс")
        # скорость: delta/gap
        rates = sorted(d/g for d, g in zip(deltas, gaps) if g > 1)
        med = rates[len(rates)//2]
        spread = sum(1 for r in rates if abs(r-med) > 0.35*med)
        print(f"  скорость delta/gap: медиана={med:.4f} выбросов >±35%: "
              f"{spread}/{len(rates)} ({100*spread/len(rates):.0f}%)")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("использование: playback_probe.py <путь к mp4>")
        sys.exit(1)
    asyncio.run(main(sys.argv[1]))
