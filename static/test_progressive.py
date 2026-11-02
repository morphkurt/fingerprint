#!/usr/bin/env python3
"""
test_progressive.py <N> [clip_secs] [offset] [noise_db]
For N random enrolled tracks: fetch, fingerprint a clip, then run the SAME
progressive early-stop byte-range lookup the web page does (smallest/rarest
keys first, geometric rounds, stop when the vote gate clears) against the
local static index — recording bytes-to-hit per query. Reports overall hit%
and the % of queries that got a correct hit within each download-size budget.
"""
import sqlite3, subprocess, re, sys, tempfile, os, shutil, struct, json, random

IDX   = os.path.expanduser("~/audio_fingerprint/static/idx")
DB    = os.path.expanduser("~/audio_fingerprint/music_pl.db")
FF    = os.path.expanduser("~/ffmpeg-src/ffmpeg")
FFPRB = os.path.expanduser("~/ffmpeg-src/ffprobe")
AFPC  = "/tmp/afpc"
HOP   = 512/11025
N     = int(sys.argv[1]) if len(sys.argv) > 1 else 15
DUR   = float(sys.argv[2]) if len(sys.argv) > 2 else 10
OFF   = float(sys.argv[3]) if len(sys.argv) > 3 else 30   # negative = random per-track
NOISE = sys.argv[4] if len(sys.argv) > 4 else None

def probe_dur(mp3):
    try:
        r = subprocess.run([FFPRB, "-v", "quiet", "-show_entries", "format=duration",
                            "-of", "csv=p=0", mp3], capture_output=True, text=True, timeout=20)
        return float(r.stdout.strip())
    except Exception:
        return None

# load static index once
manifest = {}
with open(f"{IDX}/manifest.bin", "rb") as f:
    mb = f.read()
for o in range(0, len(mb), 16):
    key, off, ln = struct.unpack_from("<IQI", mb, o)
    manifest[key] = (off, ln)
pf = open(f"{IDX}/postings.bin", "rb")

def progressive(hashes):
    byKey = {}
    for h, frame in hashes:
        byKey.setdefault(h >> 12, []).append((h & 0xFFF, frame))
    cand = sorted((manifest[k][1], manifest[k][0], k) for k in byKey if k in manifest)  # by len asc
    votes = {}
    i, batch, nbytes, reads = 0, 16, 0, 0
    while i < len(cand):
        for ln, off, key in cand[i:i+batch]:
            pf.seek(off); blob = pf.read(ln); nbytes += ln; reads += 1
            qs = byKey[key]
            for p in range(0, len(blob), 10):
                tid, dt, poff = struct.unpack_from("<IHI", blob, p)
                for dq, fr in qs:
                    if dt == dq:
                        k = (tid, poff - fr); votes[k] = votes.get(k, 0) + 1
        i += batch; batch *= 2
        # gate
        best, bv = None, 0
        for k, v in votes.items():
            if v > bv: best, bv = k, v
        btid = best[0] if best else None
        runner = max((v for k, v in votes.items() if k[0] != btid), default=0)
        if bv >= 20 and bv >= 2*runner:
            return btid, nbytes, reads, bv          # confident -> stop
    return None, nbytes, reads, 0

results = []   # (hit_bool, bytes)
rows = sqlite3.connect(DB).execute(
    "SELECT id,video_id,title FROM tracks ORDER BY RANDOM() LIMIT ?", (N,)).fetchall()
for tid, vid, title in rows:
    tmp = tempfile.mkdtemp()
    try:
        subprocess.run(["/usr/local/bin/yt-dlp", "-f", "bestaudio/best", "-x", "--audio-format", "mp3",
                        "--no-playlist", "-q", "-o", f"{tmp}/a.%(ext)s",
                        f"https://www.youtube.com/watch?v={vid}"], timeout=180, stderr=subprocess.DEVNULL)
        if not os.path.exists(f"{tmp}/a.mp3"):
            print(f"skip(dl)  {title[:46]}", flush=True); continue
        if OFF < 0:                                  # random offset within the song
            d = probe_dur(f"{tmp}/a.mp3") or 180
            off = round(random.uniform(5, max(6, d - DUR - 1)), 1)
        else:
            off = OFF
        af = ["-ss", str(off), "-t", str(DUR), "-i", f"{tmp}/a.mp3"]
        if NOISE:
            af += ["-f", "lavfi", "-t", str(DUR), "-i", "anoisesrc=color=white",
                   "-filter_complex", f"[1]volume={NOISE}dB[n];[0][n]amix=inputs=2:duration=shortest"]
        subprocess.run([FF, "-y", "-hide_banner", "-loglevel", "error", *af,
                        "-f", "f32le", "-ar", "11025", "-ac", "1", f"{tmp}/c.f32"], stderr=subprocess.DEVNULL)
        if not os.path.exists(f"{tmp}/c.f32"):
            print(f"skip(clip) {title[:46]}", flush=True); continue
        with open(f"{tmp}/c.f32", "rb") as fi, open(f"{tmp}/q.jsonl", "w") as fo:
            subprocess.run([AFPC], stdin=fi, stdout=fo)
        hashes = []
        for line in open(f"{tmp}/q.jsonl"):
            m = re.search(r'"hash":(\d+).*?"frame":(\d+)|"frame":(\d+).*?"hash":(\d+)', line)
            mh = re.search(r'"hash":(\d+)', line); mf = re.search(r'"frame":(\d+)', line)
            if mh: hashes.append((int(mh.group(1)), int(mf.group(1)) if mf else 0))
        got, nbytes, reads, bv = progressive(hashes)
        hit = (got == tid)
        results.append((hit, nbytes))
        print(f"{'HIT ' if hit else 'MISS'} {nbytes/1e6:5.2f} MB  {reads:3d} reads  v={bv:<4} @{off:4.0f}s  {title[:38]}", flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

n = len(results)
if n:
    hits = sum(h for h, _ in results)
    offlbl = "random" if OFF < 0 else f"{OFF:g}s"
    print(f"\n=== overall hit rate: {hits}/{n} = {100*hits/n:.0f}%"
          f"  [{DUR:g}s @ {offlbl}{' +noise '+NOISE+'dB' if NOISE else ' clean'}] ===")
    print("=== % of ALL queries with a correct hit within a download budget ===")
    for B in (0.25, 0.5, 1, 2, 5, 10, 1e9):
        c = sum(1 for h, b in results if h and b <= B*1e6)
        tag = "any" if B > 1e8 else f"{B:>4g} MB"
        print(f"  ≤ {tag:>7}: {100*c/n:5.0f}%   ({c}/{n})")
