"""
Local web server: status overlay for an OBS Browser Source, and remote control.

Serves two things on http://127.0.0.1:<port>/ (or all interfaces when LAN
access is allowed, so an OBS on another PC can use it):

  /             the overlay page (transparent background)
  /stats.json   live data for every monitored stream

Overlay URL options (query string):
  stream=<name>        which stream to show (default: the first)
  hide_when_normal=1   only show the badge while protection is active
  show_bitrate=0       hide the kbps figure (state only)
  scale=1.5            size multiplier

Remote control API (off by default), same server and port:

  GET  /api/status                                   no token needed
  GET|POST /api/autoswitch?state=on|off|toggle&token=T
  GET|POST /api/test?kind=low|disconnect|end&stream=Name&token=T

GET is accepted because Stream Deck's Website action and many bots can only
open a URL. The token is what stops any web page in the user's browser from
doing the same (browsers send simple cross-site GETs to 127.0.0.1). Commands
are validated here and handed to the GUI thread through the on_command
callback (the main window emits a queued Qt signal from it).

The HTTP server runs on its own daemon thread. The GUI thread pushes
snapshots in with update(); requests only read a copy under a lock.
"""
import hmac
import json
import sys
import threading
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _OverlayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # HTTPServer sets SO_REUSEADDR. On Windows that flag lets a second socket
    # bind a port another program is already listening on, so a conflict would
    # go unnoticed and requests would be split between the two. A plain bind
    # fails properly there and still allows an immediate restart on the same
    # port. Elsewhere SO_REUSEADDR is the right default.
    allow_reuse_address = sys.platform != "win32"

OVERLAY_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Stream Guardian overlay</title>
<style>
  html, body { margin: 0; background: transparent; overflow: hidden; }
  #badge {
    display: none; align-items: center; gap: .5em;
    font: 600 calc(20px * var(--scale)) "Segoe UI", system-ui, sans-serif;
    color: #fff; padding: .35em .8em; border-radius: .6em;
    background: rgba(20, 20, 24, .78); margin: 8px; width: max-content;
    text-shadow: 0 1px 2px rgba(0,0,0,.6);
  }
  #dot { width: .7em; height: .7em; border-radius: 50%; background: #3ec45c; }
  .LOW_BITRATE #dot { background: #e8a83c; }
  .DISCONNECTED #dot { background: #e04040; }
  .OFFLINE #dot { background: #777; }
  #kbps { opacity: .85; font-weight: 500; }
</style></head>
<body><div id="badge"><span id="dot"></span><span id="label"></span><span id="kbps"></span></div>
<script>
const q = new URLSearchParams(location.search);
const want = q.get("stream");
const hideNormal = q.get("hide_when_normal") === "1";
const showKbps = q.get("show_bitrate") !== "0";
document.documentElement.style.setProperty("--scale", parseFloat(q.get("scale") || "1") || 1);
const LABELS = {NORMAL: "Live", LOW_BITRATE: "Low bitrate", DISCONNECTED: "Reconnecting", OFFLINE: "Offline"};
const badge = document.getElementById("badge");
async function tick() {
  let s = null;
  try {
    const data = await (await fetch("stats.json", {cache: "no-store"})).json();
    s = (want && data.streams.find(x => x.name === want)) || data.streams[0] || null;
  } catch (e) { s = null; }
  const state = s ? s.state : "OFFLINE";
  badge.className = state;
  document.getElementById("label").textContent = LABELS[state] || state;
  document.getElementById("kbps").textContent =
    (s && showKbps && state !== "DISCONNECTED") ? Math.round(s.average_kbps).toLocaleString() + " kbps" : "";
  badge.style.display = (hideNormal && state === "NORMAL") ? "none" : "flex";
}
tick(); setInterval(tick, 1000);
</script></body></html>
"""


class OverlayServer:
    def __init__(self):
        self._server = None
        self._thread = None
        self._lock = threading.Lock()
        self._snapshots = {}  # stream_id -> dict
        self._order = []      # stream ids in display order
        self.bound = ("", 0)
        # Set by the main window
        self.serve_overlay = True
        self.api_enabled = False
        self.api_token = ""
        self.meta = {}        # extra status fields, e.g. {"autoswitch": True, "version": ...}
        self.on_command = None  # callable(action: str, value: str, stream_id: str)

    @property
    def running(self) -> bool:
        return self._server is not None

    def start(self, port: int, allow_lan: bool = False) -> str:
        """Start (or restart) serving. Returns "" on success, else the error."""
        self.stop()
        host = "0.0.0.0" if allow_lan else "127.0.0.1"
        snapshots = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass  # keep the console quiet

            def _send(self, code, body: bytes, ctype: str):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _json(self, code, obj):
                self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

            def do_GET(self):
                url = urlsplit(self.path)
                path = url.path
                if path.startswith("/api/"):
                    code, obj = snapshots.handle_api(path, parse_qs(url.query))
                    self._json(code, obj)
                elif path in ("/", "/overlay", "/overlay.html") and snapshots.serve_overlay:
                    self._send(200, OVERLAY_HTML.encode("utf-8"), "text/html; charset=utf-8")
                elif path == "/stats.json" and snapshots.serve_overlay:
                    self._json(200, snapshots.payload())
                else:
                    self._send(404, b"not found", "text/plain")

            def do_POST(self):
                # Same as GET; parameters in the query string (body ignored)
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(min(length, 65536))
                self.do_GET()

        try:
            self._server = _OverlayHTTPServer((host, int(port)), Handler)
        except OSError as e:
            self._server = None
            return f"could not listen on {host}:{port} ({e})"
        self.bound = (host, int(port))
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True,
                                        name="StreamGuardianOverlay")
        self._thread.start()
        return ""

    def stop(self):
        server, self._server = self._server, None
        if server:
            server.shutdown()
            server.server_close()
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None

    def set_streams(self, streams: list):
        """streams: [(id, name)] in display order. Placeholders let the API
        find a stream by name before its first stats arrive."""
        with self._lock:
            self._order = [sid for sid, _ in streams]
            for sid in list(self._snapshots):
                if sid not in self._order:
                    del self._snapshots[sid]
            for sid, name in streams:
                snap = self._snapshots.setdefault(sid, {"state": "NORMAL", "test": "", "average_kbps": 0})
                snap["name"] = name

    def update(self, stream_id: str, snapshot: dict):
        with self._lock:
            self._snapshots[stream_id] = dict(snapshot)

    def payload(self) -> dict:
        with self._lock:
            streams = [self._snapshots[sid] for sid in self._order if sid in self._snapshots]
        return {"streams": streams}

    # --- Remote control API ---

    def _find_stream(self, name: str):
        """Stream id for a name (case-insensitive); first stream when blank."""
        with self._lock:
            if not name:
                return self._order[0] if self._order else None
            for sid in self._order:
                snap = self._snapshots.get(sid, {})
                if snap.get("name", "").lower() == name.lower():
                    return sid
        return None

    def handle_api(self, path: str, query: dict):
        """(http_status, json_body) for an /api/ request. Runs on the server thread."""
        if not self.api_enabled:
            return 404, {"ok": False, "error": "remote control is turned off in Stream Guardian settings"}
        q = {k: v[-1] for k, v in query.items()}
        if path == "/api/status":
            out = dict(self.meta)
            out["ok"] = True
            out["streams"] = [{k: s.get(k) for k in ("name", "state", "test", "average_kbps")}
                              for s in self.payload()["streams"]]
            return 200, out
        if not self.api_token or not hmac.compare_digest(q.get("token", ""), self.api_token):
            return 403, {"ok": False, "error": "missing or wrong token"}
        if path == "/api/autoswitch":
            state = q.get("state", "").lower()
            if state not in ("on", "off", "toggle"):
                return 400, {"ok": False, "error": "state must be on, off or toggle"}
            if self.on_command:
                self.on_command("autoswitch", state, "")
            return 200, {"ok": True, "autoswitch": state}
        if path == "/api/test":
            kind = q.get("kind", "").lower()
            if kind not in ("low", "disconnect", "end"):
                return 400, {"ok": False, "error": "kind must be low, disconnect or end"}
            sid = self._find_stream(q.get("stream", ""))
            if sid is None:
                return 404, {"ok": False, "error": f"no stream named '{q.get('stream', '')}'"}
            if self.on_command:
                self.on_command("test", "" if kind == "end" else kind, sid)
            return 200, {"ok": True, "test": kind, "stream": self._snapshots.get(sid, {}).get("name", "")}
        return 404, {"ok": False, "error": "unknown endpoint"}
