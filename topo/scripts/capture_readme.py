"""Re-record the README images in docs/img/ from a mock lab.

    pip install playwright pillow && playwright install chromium
    python scripts/capture_readme.py [output-dir]     (default: docs/img)

Seeds a throwaway database with seed_mock_lab.py, starts a server on it (port
a free port), drives Chromium, then stops the server and deletes the
database. Writes dashboard.png, themes.png, layouts.png, topology.png, compare.png and confetti-topo-demo.gif. Run it
after any UI change or rename so the README never shows an old look.
"""

import io
import json
import socket
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

from PIL import Image
from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
TOPO = os.path.dirname(HERE)
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(TOPO, "..", "docs", "img")


def free_port():
    """A port nothing listens on. A fixed one once let a different project's server answer and get photographed."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


PORT = free_port()
BASE = "http://127.0.0.1:{}".format(PORT)
SIZE = {"width": 1280, "height": 1000}

THEMES = ["light", "dark", "rainbow"]      # themes.png, in order
LAYOUTS = ["classic", "modern", "retro95", "msdos", "msdos:green"]        # layouts.png, in order ("layout:variant")
TOUR = ["/", "/devices", "/devices/1", "/changes", "/topology", "/conflicts"]


def wait_for_server():
    for _ in range(50):
        try:
            urllib.request.urlopen(BASE + "/api/health", timeout=1)
            return
        except OSError:
            time.sleep(0.2)
    sys.exit("server did not start")


def set_base_layout(name):
    """Modern is a server-wide setting (Settings > Look), not a browser choice: set it on the scratch server."""
    req = urllib.request.Request(BASE + "/api/settings/base-layout", data=json.dumps({"layout": name}).encode(),
                                 method="PUT", headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=5).read()


def shot(browser, path, theme="dark", layout="classic", wait_ms=900, size=SIZE):
    """One screenshot as a PIL image, in a fresh browser context that is closed again
    (open contexts keep polling /api/health and starve the server). Saved theme and
    layout are set in localStorage first. A layout may carry a variant: "msdos:green"."""
    layout, _, variant = layout.partition(":")
    modern = layout == "modern"            # Standard in the browser, Modern from the server setting
    if modern:
        layout = "classic"
    set_base_layout("modern" if modern else "standard")
    context = browser.new_context(viewport=size)
    page = context.new_page()
    page.add_init_script(
        "try{localStorage.setItem('confetti-topo-theme','%s');"
        "localStorage.setItem('confetti-topo-layout','%s');"
        "localStorage.setItem('confetti-topo-dos-variant','%s');}catch(e){}" % (theme, layout, variant or "blue"))
    page.goto(BASE + path)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(wait_ms + (1500 if path == "/topology" else 0))
    img = Image.open(io.BytesIO(page.screenshot())).convert("RGB")
    context.close()
    return img


def collage(images, out_path):
    w, h = SIZE["width"] // 2, SIZE["height"] // 2
    # Two columns, as many rows as it takes: every layout gets a tile.
    sheet = Image.new("RGB", (SIZE["width"], h * ((len(images) + 1) // 2)))
    for i, img in enumerate(images):
        sheet.paste(img.resize((w, h), Image.LANCZOS), ((i % 2) * w, (i // 2) * h))
    sheet.save(out_path, optimize=True)


def main():
    os.makedirs(OUT, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="topo-capture-")
    db_path = os.path.join(tmp, "mock-lab.db")
    subprocess.run([sys.executable, os.path.join(HERE, "seed_mock_lab.py"), db_path], check=True)

    env = dict(os.environ, TOPO_DB_PATH=db_path, TOPO_PORT=str(PORT), TOPO_PING_ENABLED="false", TOPO_SYSLOG_ENABLED="false")
    server = subprocess.Popen([sys.executable, os.path.join(TOPO, "serve.py")], cwd=TOPO, env=env)
    try:
        wait_for_server()
        with sync_playwright() as p:
            browser = p.chromium.launch()
            collage([shot(browser, "/", theme=t) for t in THEMES], os.path.join(OUT, "themes.png"))
            collage([shot(browser, "/", layout=l) for l in LAYOUTS], os.path.join(OUT, "layouts.png"))

            # The whole dashboard on one tall screen: the collages above cut off the lower widgets.
            shot(browser, "/", size={"width": 1280, "height": 1360}).save(os.path.join(OUT, "dashboard.png"), optimize=True)

            # The oldest snapshot of the mock lab against the live map (seed_mock_lab.older_snapshot).
            shot(browser, "/topology?compare=1,live").save(os.path.join(OUT, "compare.png"), optimize=True)

            frames = [shot(browser, path) for path in TOUR]
            frames[TOUR.index("/topology")].save(os.path.join(OUT, "topology.png"), optimize=True)
            frames += [shot(browser, "/", theme=t) for t in THEMES]
            frames += [shot(browser, "/", layout=l) for l in LAYOUTS[1:]]
            browser.close()

        small = [f.resize((960, 540), Image.LANCZOS).quantize(colors=128) for f in frames]
        small[0].save(os.path.join(OUT, "confetti-topo-demo.gif"), save_all=True,
                      append_images=small[1:], duration=1800, loop=0, optimize=True)
        print("wrote dashboard.png, themes.png, layouts.png, topology.png, compare.png, confetti-topo-demo.gif to", os.path.normpath(OUT))
    finally:
        server.terminate()
        server.wait(timeout=10)
        for name in os.listdir(tmp):
            os.remove(os.path.join(tmp, name))
        os.rmdir(tmp)


main()
