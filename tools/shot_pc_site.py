"""用 Edge CDP 给 PC 官网截图（桌面 + 移动），并强制展开入场动画，便于静态检查布局。"""

import base64
import io
import json
import os
import subprocess
import sys
import time
import urllib.request

import websocket

EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
URL = "file:///" + os.path.join(ROOT, "website-pc", "index.html").replace("\\", "/") + "?static=1"
OUT_DIR = ROOT


def pick_port():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class CDP:
    def __init__(self, ws_url):
        self.ws = websocket.create_connection(ws_url, timeout=60)
        self.msg_id = 0

    def send(self, method, params=None):
        self.msg_id += 1
        self.ws.send(json.dumps({"id": self.msg_id, "method": method, "params": params or {}}))
        while True:
            raw = self.ws.recv()
            data = json.loads(raw)
            if data.get("id") == self.msg_id:
                if "error" in data:
                    raise RuntimeError("%s -> %s" % (method, data["error"]))
                return data.get("result", {})

    def js(self, expression):
        result = self.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        return result.get("result", {}).get("value")

    def close(self):
        self.ws.close()


def capture(port, width, height, out_name, full_height):
    browser = json.loads(urllib.request.urlopen("http://127.0.0.1:%d/json/version" % port, timeout=10).read())
    cdp = CDP(browser["webSocketDebuggerUrl"])
    cdp.send("Target.createTarget", {"url": "about:blank"})
    targets = json.loads(urllib.request.urlopen("http://127.0.0.1:%d/json" % port, timeout=10).read())
    page = next(t for t in targets if t["type"] == "page")
    page_cdp = CDP(page["webSocketDebuggerUrl"])
    page_cdp.send("Page.enable")
    page_cdp.send("Runtime.enable")
    page_cdp.send("Emulation.setDeviceMetricsOverride", {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
    page_cdp.send("Page.navigate", {"url": URL})
    time.sleep(2.5)
    page_cdp.js("document.querySelectorAll('.reveal').forEach(function(e){e.classList.add('is-visible');}); 1")
    time.sleep(0.6)
    doc_h = page_cdp.js("Math.max(document.documentElement.scrollHeight, document.body.scrollHeight)") or height
    shot = page_cdp.send(
        "Page.captureScreenshot",
        {"format": "png", "captureBeyondViewport": True, "clip": {"x": 0, "y": 0, "width": width, "height": min(int(doc_h), full_height), "scale": 1}},
    )
    out = os.path.join(OUT_DIR, out_name)
    with open(out, "wb") as fh:
        fh.write(base64.b64decode(shot["data"]))
    print("  %s  %dx%d  %.1f KB" % (out_name, width, min(int(doc_h), full_height), os.path.getsize(out) / 1024))
    page_cdp.close()
    cdp.close()


def main():
    port = pick_port()
    proc = subprocess.Popen(
        [
            EDGE,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--hide-scrollbars",
            "--window-size=1440,1000",
            "--remote-debugging-port=%d" % port,
            "--user-data-dir=%s" % os.path.join(os.environ.get("TEMP", "."), "pc-site-cdp"),
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/json/version" % port, timeout=1).read()
                break
            except Exception:
                time.sleep(0.25)
        capture(port, 1440, 1000, ".pc-site.png", 7200)
        capture(port, 390, 900, ".pc-site-mobile.png", 9000)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
