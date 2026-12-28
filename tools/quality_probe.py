# -*- coding: utf-8 -*-
# quality_probe.py — getVideoPlaybackQuality: droppedFrames vs totalVideoFrames
# при реальном воспроизведении. Показывает, отбрасывает ли плеер кадры.
#
# Использование:
#   python tools/quality_probe.py <файл.mp4> [файл2.mp4 ...]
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
  await v.play();
  await new Promise(res => {
    const tick = () => {
      if (!v.ended && v.currentTime < v.duration - 0.05) {
        setTimeout(tick, 200);
      } else { res(); }
    };
    setTimeout(tick, 200);
  });
  const q = v.getVideoPlaybackQuality ? v.getVideoPlaybackQuality() : null;
  v.remove();
  return q ? {
    total: q.totalVideoFrames, dropped: q.droppedVideoFrames,
    created: q.createdVideoFrames, dur: v.duration
  } : null;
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
    if res is None:
        print(f"{fname}: getVideoPlaybackQuality недоступен")
        return
    created = res['created'] if res['created'] is not None else res['total']
    pct = 100*res['dropped']/max(1, created) if created else 0
    print(f"{fname}: всего={res['total']} создано={res['created']} "
          f"отброшено={res['dropped']} ({pct:.1f}%) "
          f"длительность={res['dur']:.2f}с")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("использование: quality_probe.py <файл.mp4> [файл2.mp4 ...]")
        sys.exit(1)
    for f in sys.argv[1:]:
        asyncio.run(main(f))
