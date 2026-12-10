"""Optional subtitles in a browser: a second monitor, a tablet or your phone.
This is the answer for games that only run in true exclusive fullscreen.

Off by default. Listens on this PC only unless [web] lan = true, and then
needs a random key in the URL. Read-only, nothing is stored.
"""

from __future__ import annotations

import json
import queue
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dolmetscher</title>
<style>
body{margin:0;background:#0d0f12;color:#fff;font:600 clamp(18px,4.2vw,30px)/1.35 system-ui,Segoe UI,sans-serif}
#log{display:flex;flex-direction:column;justify-content:flex-end;min-height:100vh;padding:16px;box-sizing:border-box}
.e{margin:6px 0;padding:8px 12px;border-radius:10px;background:#171a20}
.n{font-weight:800;margin-right:.5em}.p{color:#aaa;font-style:italic}.o{display:block;color:#9aa;font-size:.62em;font-weight:500}
#s{position:fixed;top:0;left:0;right:0;padding:4px 10px;font-size:13px;color:#888;background:#0d0f12}
</style></head><body><div id="s">connecting...</div><div id="log"></div>
<script>
const P=["#7FD8FF","#FFD166","#A0E57B","#FF9AA2","#C3A6FF","#FFB86B","#6EE7C8","#F4A7D7"];
function col(k){let h=0;for(const ch of k)h=(h*31+ch.charCodeAt(0))>>>0;return k?P[h%P.length]:"#fff"}
const log=document.getElementById("log"),st=document.getElementById("s"),rows={};
const es=new EventSource("events"+location.search);
es.onopen=()=>st.textContent="live";es.onerror=()=>st.textContent="reconnecting...";
es.onmessage=m=>{const e=JSON.parse(m.data);
 if(e.type==="drop"){rows[e.id]&&rows[e.id].remove();delete rows[e.id];return}
 if(e.type!=="final"&&e.type!=="partial")return;
 let r=rows[e.id];if(!r){r=rows[e.id]=document.createElement("div");r.className="e";log.appendChild(r)}
 r.textContent="";const sp=(e.speakers||[]).join(" + ");
 if(sp){const n=document.createElement("span");n.className="n";n.style.color=col((e.speaker_ids||e.speakers)[0]);n.textContent=sp;r.appendChild(n)}
 const t=document.createElement("span");t.textContent=e.text;if(e.type==="partial")t.className="p";r.appendChild(t);
 if(e.original){const o=document.createElement("span");o.className="o";o.textContent=e.original;r.appendChild(o)}
 while(log.children.length>60)log.removeChild(log.firstChild);window.scrollTo(0,document.body.scrollHeight)};
</script></body></html>"""


def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is sent for UDP connect
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


MAX_CLIENTS = 8
SECURITY_HEADERS = {
    # the page may only talk to itself: no outside scripts, frames, or forms
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                               "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",  # the access key never leaks to another site
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
}


class WebView:
    def __init__(self, port: int = 8765, lan: bool = False):
        self.lan = lan
        self.port = port
        self.key = secrets.token_urlsafe(9) if lan else ""
        self._clients: list[queue.Queue] = []
        self._lock = threading.Lock()
        self._server = None

    @property
    def url(self) -> str:
        host = lan_ip() if self.lan else "127.0.0.1"
        return f"http://{host}:{self.port}/" + (f"?k={self.key}" if self.key else "")

    def publish(self, ev: dict) -> None:
        if ev.get("type") not in ("final", "partial", "drop"):
            return
        data = json.dumps(ev, ensure_ascii=False)
        with self._lock:
            for q in self._clients:
                try:
                    q.put_nowait(data)
                except queue.Full:
                    pass

    def start(self) -> None:
        view = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # no request logs
                pass

            def do_POST(self):  # read-only page
                self.send_error(405)

            do_PUT = do_DELETE = do_PATCH = do_POST

            def _host_ok(self) -> bool:
                """This-PC-only mode answers only to 127.0.0.1/localhost. That blocks
                DNS rebinding (a web page making your browser read this one)."""
                if view.lan:
                    return True
                host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
                return host in ("127.0.0.1", "localhost")

            def _key_ok(self, url) -> bool:
                if not view.key:
                    return True
                given = parse_qs(url.query).get("k", [""])[0]
                return secrets.compare_digest(given.encode(), view.key.encode())

            def _headers(self, ctype):
                self.send_header("Content-Type", ctype)
                for k, v in SECURITY_HEADERS.items():
                    self.send_header(k, v)

            def do_GET(self):
                url = urlparse(self.path)
                if not self._host_ok() or not self._key_ok(url):
                    self.send_error(403)
                    return
                if url.path == "/":
                    body = PAGE.encode()
                    self.send_response(200)
                    self._headers("text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif url.path == "/events":
                    q: queue.Queue = queue.Queue(maxsize=200)
                    with view._lock:
                        full = len(view._clients) >= MAX_CLIENTS
                        if not full:
                            view._clients.append(q)
                    if full:
                        self.send_error(429)
                        return
                    try:
                        self.send_response(200)
                        self._headers("text/event-stream")
                        self.end_headers()
                        self.wfile.write(b": hi\n\n")
                        self.wfile.flush()
                        while True:
                            try:
                                data = q.get(timeout=15)
                                self.wfile.write(f"data: {data}\n\n".encode())
                            except queue.Empty:
                                self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    finally:
                        with view._lock:
                            view._clients.remove(q)
                else:
                    self.send_error(404)

        host = "0.0.0.0" if self.lan else "127.0.0.1"
        self._server = ThreadingHTTPServer((host, self.port), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, name="webview", daemon=True).start()

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
