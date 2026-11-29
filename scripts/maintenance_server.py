"""Standalone maintenance page for gdeltmonitor.com.

Serves every browser/API path on the dashboard port without opening DuckDB or
loading the Flask application. This lets the public site stay informative while
the application and briefing pipeline are offline for maintenance.
"""

from __future__ import annotations

import argparse
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAINTENANCE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<meta name="color-scheme" content="light dark">
<title>GDELT Monitor — Maintenance</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Ccircle cx='32' cy='32' r='28' fill='%23b4621a'/%3E%3Cpath d='M10 32h44M32 6c10 8 10 44 0 52M32 6c-10 8-10 44 0 52' fill='none' stroke='white' stroke-width='3'/%3E%3C/svg%3E">
<style>
:root { color-scheme: light; --page:#f6f2ea; --ink:#201d18; --muted:#625b50;
  --card:#fffdf8; --line:#ddd4c5; --accent:#b4621a; --accent-soft:#f1e3d2; }
@media (prefers-color-scheme: dark) {
  :root { color-scheme: dark; --page:#191713; --ink:#f2ece1; --muted:#b8ad9d;
    --card:#24211c; --line:#3b352c; --accent:#e69b58; --accent-soft:#38291c; }
}
* { box-sizing:border-box; }
html, body { min-height:100%; }
body { margin:0; background:var(--page); color:var(--ink);
  font-family:Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
main { width:min(720px, calc(100% - 2rem)); margin:0 auto; padding:clamp(3rem, 10vh, 7rem) 0 3rem; }
.notice { display:flex; align-items:center; gap:.55rem; font-size:.7rem; font-weight:750;
  letter-spacing:.14em; text-transform:uppercase; color:var(--accent); margin-bottom:1rem; }
.notice::before { content:""; width:.55rem; height:.55rem; border-radius:50%; background:var(--accent);
  box-shadow:0 0 0 5px var(--accent-soft); }
.card { background:var(--card); border:1px solid var(--line); border-left:4px solid var(--accent);
  border-radius:14px; padding:clamp(1.4rem, 5vw, 2.6rem); box-shadow:0 16px 50px rgba(35,25,10,.08); }
h1 { margin:0 0 1rem; font-size:clamp(1.75rem, 6vw, 2.8rem); line-height:1.08;
  letter-spacing:-.035em; font-weight:720; }
.lede { margin:0; font-size:clamp(1rem, 2.5vw, 1.18rem); line-height:1.65; color:var(--muted); }
.rule { border:0; border-top:1px solid var(--line); margin:1.6rem 0; }
h2 { margin:0 0 .55rem; font-size:.83rem; text-transform:uppercase; letter-spacing:.09em; }
p { margin:.45rem 0; line-height:1.6; }
ul { margin:.6rem 0 0; padding-left:1.2rem; color:var(--muted); }
li { margin:.45rem 0; line-height:1.55; }
footer { margin-top:1.2rem; text-align:center; color:var(--muted); font-size:.75rem; line-height:1.5; }
a { color:var(--accent); text-underline-offset:3px; }
@media (max-width:520px) { main { padding-top:2.3rem; } .card { border-radius:11px; } }
</style>
</head>
<body>
<main>
  <div class="notice">Service notice · temporary pause</div>
  <section class="card">
    <h1>GDELT Monitor is undergoing maintenance.</h1>
    <p class="lede">We’re taking the public site offline while we make changes to improve the freshness and
      reliability of our briefings. We expect to be back next week.</p>
    <hr class="rule">
    <h2>During maintenance</h2>
    <ul>
      <li>Existing bookmarks and links remain valid.</li>
      <li>The live dashboard and briefing updates are temporarily unavailable.</li>
      <li>No account action is needed.</li>
    </ul>
    <p style="margin-top:1.2rem">This notice will be removed when the site returns.</p>
  </section>
  <footer>GDELT Monitor · a self-funded, independent project</footer>
</main>
</body>
</html>
"""


class MaintenanceHandler(BaseHTTPRequestHandler):
    server_version = "GDELT"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def _send(self, include_body: bool):
        body = MAINTENANCE_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Retry-After", "86400")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if include_body:
            self.wfile.write(body)

    def do_GET(self):
        self._send(True)

    def do_HEAD(self):
        self._send(False)

    def do_POST(self):
        self._send(True)

    def log_message(self, fmt, *args):
        logging.info("%s %s", self.address_string(), fmt % args)


def serve(host: str = "127.0.0.1", port: int = 8015,
          log_path: Path | None = None) -> None:
    handlers = [logging.StreamHandler()]
    if log_path:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=handlers, force=True)
    server = ThreadingHTTPServer((host, port), MaintenanceHandler)
    server.daemon_threads = True
    logging.info("maintenance page listening on http://%s:%s", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8015)
    parser.add_argument("--log", type=Path,
                        default=Path(__file__).resolve().parents[1] / "data" / "logs" / "maintenance.log")
    args = parser.parse_args()
    serve(args.host, args.port, args.log)


if __name__ == "__main__":
    main()
