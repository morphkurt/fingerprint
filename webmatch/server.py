#!/usr/bin/env python3
"""
webmatch - audio-fingerprint identification API (+ serves the static web/ UI).

  python3 server.py [port]           # default 8443 (HTTPS, self-signed)

API (JSON, CORS-enabled so the UI may be hosted anywhere):
  POST /match      audio blob  -> ffmpeg fingerprint -> afp_db lookup
  POST /matchfp    hash JSONL  -> afp_db lookup        (no audio, no ffmpeg)
  POST /scan[?tempo=1]  mix audio -> streaming NDJSON tracklist

Static: GET / and GET /<file> are served from ./web (index.html, afp_core.js).
HTTPS is required so browsers allow getUserMedia (mic) — accept the self-signed
cert once.
"""
import http.server, ssl, subprocess, tempfile, os, json, re, sys

HOME   = os.path.expanduser("~")
HERE   = os.path.dirname(os.path.abspath(__file__))
WEB    = os.path.join(HERE, "web")
FF     = os.environ.get("FFMPEG",      f"{HOME}/ffmpeg-src/ffmpeg")
AFP_DB = os.environ.get("AFP_DB",      f"{HOME}/audio_fingerprint/afp_db")
AFP_PL = os.environ.get("AFP_PL",      f"{HOME}/audio_fingerprint/afp_pl")
DB     = os.environ.get("AFP_MUSIC_DB",f"{HOME}/audio_fingerprint/music.db")
CERT   = os.environ.get("WEBMATCH_CERT", os.path.join(HERE, "cert.pem"))
KEY    = os.environ.get("WEBMATCH_KEY",  os.path.join(HERE, "key.pem"))
SCAN   = os.environ.get("AFP_SCAN",  f"{HOME}/audio_fingerprint/afp_scan.py")
PL_DB  = os.environ.get("AFP_PL_DB", f"{HOME}/audio_fingerprint/music_pl.db")
HOP    = round(1024 * 0.5) / 11025

CTYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript",
          ".wasm": "application/wasm", ".css": "text/css", ".json": "application/json",
          ".map": "application/json", ".ico": "image/x-icon"}

def _parse_match(out):
    m = re.search(r'track #\d+ "(.*?)"\s+votes=(\d+).*?offset=([\d.]+)s', out)
    if m and "no confident" not in out:
        return {"match": True, "title": m.group(1), "votes": int(m.group(2)), "offset": float(m.group(3))}
    return {"match": False, "raw": out}

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self._cors()
        self.end_headers()
        self.wfile.write(b)

    def do_OPTIONS(self):
        self.send_response(204); self._cors(); self.end_headers()

    # ---- static UI ----
    def do_GET(self):
        p = self.path.split("?")[0]
        rel = "index.html" if p == "/" else p.lstrip("/")
        fp = os.path.normpath(os.path.join(WEB, rel))
        if not fp.startswith(WEB + os.sep) and fp != os.path.join(WEB, "index.html"):
            return self._send(404, "{}")
        if os.path.isfile(fp):
            with open(fp, "rb") as f:
                return self._send(200, f.read(), CTYPES.get(os.path.splitext(fp)[1], "application/octet-stream"))
        self._send(404, "{}")

    # ---- API ----
    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/match", "/scan", "/matchfp", "/scanfp"):
            return self._send(404, "{}")
        n = int(self.headers.get("Content-Length", 0))
        if not n or n > 300_000_000:
            return self._send(400, json.dumps({"error": "bad size"}))
        data = self.rfile.read(n)

        if path == "/matchfp":                       # hashes only — no audio, no ffmpeg
            jl2 = tempfile.NamedTemporaryFile(suffix=".jsonl", delete=False)
            jl2.write(data); jl2.close()
            try:
                out = subprocess.run([AFP_PL, "lookup", PL_DB, jl2.name, str(HOP)],
                                     capture_output=True, text=True, timeout=120).stdout.strip()
            except Exception as e:
                return self._send(500, json.dumps({"error": str(e)}))
            finally:
                try: os.unlink(jl2.name)
                except OSError: pass
            return self._send(200, json.dumps(_parse_match(out)))

        if path == "/scanfp":                   # whole-mix hashes → streaming tracklist, no audio/ffmpeg
            jl2 = tempfile.NamedTemporaryFile(suffix=".jsonl", delete=False)
            jl2.write(data); jl2.close()
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            win = re.search(r"window=(\d+)", qs); stp = re.search(r"step=(\d+)", qs)
            cmd = ["python3", "-u", SCAN, PL_DB, jl2.name, "--stream",
                   "--window", win.group(1) if win else "10",
                   "--step",   stp.group(1) if stp else "5"]
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self._cors(); self.end_headers()
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
            try:
                for line in proc.stdout:
                    self.wfile.write(line.encode()); self.wfile.flush()
            finally:
                proc.wait()
                try: os.unlink(jl2.name)
                except OSError: pass
            return

        src = tempfile.NamedTemporaryFile(suffix=".bin", delete=False); src.write(data); src.close()
        jl = src.name + ".jsonl"
        try:
            subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-vn", "-i", src.name,
                            "-af", f"afingerprint=filename={jl}", "-f", "null", "/dev/null"],
                           check=True, timeout=300)
            if path == "/scan":
                qs = self.path.split("?", 1)[1] if "?" in self.path else ""
                win = re.search(r"window=(\d+)", qs); stp = re.search(r"step=(\d+)", qs)
                cmd = ["python3", "-u", SCAN, PL_DB, jl, "--stream",
                       "--window", win.group(1) if win else "10",
                       "--step",   stp.group(1) if stp else "5"]
                if "tempo=1" in self.path and os.path.exists(PL_DB):
                    cmd += ["--tempo", PL_DB]
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self._cors()
                self.end_headers()
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
                try:
                    for line in proc.stdout:
                        self.wfile.write(line.encode()); self.wfile.flush()
                finally:
                    proc.wait()
                return
            out = subprocess.run([AFP_PL, "lookup", PL_DB, jl, str(HOP)],
                                 capture_output=True, text=True, timeout=120).stdout.strip()
        except Exception as e:
            return self._send(500, json.dumps({"error": str(e)}))
        finally:
            for pth in (src.name, jl):
                try: os.unlink(pth)
                except OSError: pass
        self._send(200, json.dumps(_parse_match(out)))

if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8443
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    print(f"webmatch API: https://0.0.0.0:{port}  (web={WEB}, DB={DB})")
    httpd.serve_forever()
