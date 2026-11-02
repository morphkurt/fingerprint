#!/usr/bin/env python3
"""Minimal static fileserver that actually honors HTTP Range (like a CDN).
   range_server.py <port>   — serves the current directory."""
import http.server, os, re, sys

import sys as _sys
class H(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *a):
        print(fmt % a, flush=True)          # to stdout/log
    def do_GET(self):
        path = self.translate_path(self.path)
        rng = self.headers.get("Range")
        if not (rng and os.path.isfile(path)):
            print(f"GET {self.path}  (full, no Range)", flush=True)
            return super().do_GET()
        size = os.path.getsize(path)
        m = re.match(r"bytes=(\d+)-(\d*)", rng)
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
        end = min(end, size - 1)
        length = end - start + 1
        print(f"GET {os.path.basename(path)}  Range: bytes={start}-{end}  -> 206  ({length} bytes)", flush=True)
        self.send_response(206)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            self.wfile.write(f.read(length))

if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1])), H).serve_forever()
