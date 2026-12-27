"""Serve the viewer on localhost.

    .venv\\Scripts\\python tools\\serve.py                  # live: samples\\ plus published cameras
    .venv\\Scripts\\python tools\\serve.py --samples-only   # live: only the cameras in samples\\
    .venv\\Scripts\\python tools\\serve.py --published      # exactly what's in site\\data\\ (= GitHub Pages)

Live mode needs no publish step. data/cameras.json is built on every request, and
data/<camera>/... is served from samples\\<camera>\\. Cameras that are only in site\\data\\ are
served from there; one that is in both comes from samples\\. From samples\\, only the files
tools\\publish.py would publish are reachable, never RAW files. Responses aren't cached, so
reloading the page shows results dr_analysis.py has just written. Listens on 127.0.0.1 only.

Standard library only.
"""

from __future__ import annotations

import argparse
import sys
import threading
import webbrowser
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from publish import (ROOT, SAMPLES, SITE_DATA, camera_entry, camera_files, cameras_json,  # noqa: E402
                     kept_entry, published_dirs, published_entries, scan)

SITE = ROOT / "site"


def live_entries(samples: Path, include_published: bool) -> dict[str, dict]:
    """cameras.json entries by folder name: those in samples\\, plus the published ones that
    aren't there."""
    entries = {d.name: camera_entry(d, files) for d, files in scan(samples)}
    if include_published:
        index = SITE_DATA / "cameras.json"
        try:
            old = published_entries(index)
        except ValueError as e:
            print(f"warning: {index}: {e}; using the EXIF make and model", file=sys.stderr)
            old = {}
        for d in published_dirs(SITE_DATA):
            if d.name not in entries:
                entries[d.name] = kept_entry(d, old)
    return entries


class Handler(SimpleHTTPRequestHandler):
    samples: Path | None = None       # None = published mode (plain static files)
    include_published = True          # live mode: also cameras that are only in site\data\

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_request(self, code="-", size="-"):
        if str(getattr(code, "value", code))[:1] in "45":   # only log failed requests
            super().log_request(code, size)

    def _live_parts(self):
        path = unquote(urlsplit(self.path).path)
        if self.samples is None or not path.startswith("/data/"):
            return None
        return path[len("/data/"):]

    def do_GET(self):
        rel = self._live_parts()
        if rel == "cameras.json":
            body = cameras_json(live_entries(self.samples, self.include_published)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def translate_path(self, path):
        rel = self._live_parts()
        if rel is None:
            return super().translate_path(path)
        cam, _, name = rel.partition("/")
        cam_dir = self.samples / cam
        # whitelist: only what publish.py would publish, inside a real camera folder
        if cam and "/" not in cam and cam not in (".", "..") and (cam_dir / "dr_summary.csv").is_file():
            src = camera_files(cam_dir).get(name)
            if src is not None:
                return str(src)
        elif self.include_published:
            return super().translate_path(path)
        return str(SITE / "__not_found__")


def main() -> int:
    ap = argparse.ArgumentParser(description="Serve the camera DR viewer on localhost.")
    ap.add_argument("--port", type=int, default=8000)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--samples-only", action="store_true",
                      help="only the cameras in samples\\, without the published ones")
    mode.add_argument("--published", action="store_true",
                      help="serve site\\data\\ as published instead of reading samples\\ live")
    ap.add_argument("--samples", type=Path, default=SAMPLES, help="camera folders for live mode")
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser")
    a = ap.parse_args()

    Handler.samples = None if a.published else a.samples.resolve()
    Handler.include_published = not a.samples_only
    if Handler.samples is not None and not scan(Handler.samples):
        print(f"warning: no camera folders with a dr_summary.csv under {Handler.samples}")
    if a.published and not (SITE / "data" / "cameras.json").exists():
        print("warning: site\\data\\cameras.json missing; run tools\\publish.py first")

    srv = ThreadingHTTPServer(("127.0.0.1", a.port), partial(Handler, directory=str(SITE)))
    url = f"http://localhost:{a.port}/"
    if a.published:
        source = "site\\data\\ (published)"
    else:
        source = f"{Handler.samples} (live)" + ("" if a.samples_only else " + site\\data\\ (published)")
    print(f"Serving {url}  data: {source}\nCtrl+C to stop.")
    if not a.no_browser:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
