#!/usr/bin/env python3
"""
test_hitrate.py <N> [clip_secs] [offset] [noise_db]
Randomly sample N enrolled tracks, re-fetch each, fingerprint a short clip
(optionally + white noise), look it up against music_pl.db, and report the
fraction whose top match is the correct track.
"""
import sqlite3, subprocess, re, sys, tempfile, os, shutil

DB = os.path.expanduser("~/audio_fingerprint/music_pl.db")
FF = os.path.expanduser("~/ffmpeg-src/ffmpeg")
PL = os.path.expanduser("~/audio_fingerprint/afp_pl")
AFPC = "/tmp/afpc"
HOP = 512 / 11025
N      = int(sys.argv[1]) if len(sys.argv) > 1 else 15
DUR    = float(sys.argv[2]) if len(sys.argv) > 2 else 10
OFF    = float(sys.argv[3]) if len(sys.argv) > 3 else 30
NOISE  = sys.argv[4] if len(sys.argv) > 4 else None   # e.g. "-18" dB, or None

rows = sqlite3.connect(DB).execute(
    "SELECT id,video_id,title FROM tracks ORDER BY RANDOM() LIMIT ?", (N,)).fetchall()

hits = tried = 0; votes_sum = 0
for tid, vid, title in rows:
    tmp = tempfile.mkdtemp()
    try:
        subprocess.run(["/usr/local/bin/yt-dlp", "-f", "bestaudio/best", "-x",
                        "--audio-format", "mp3", "--no-playlist", "-q",
                        "-o", f"{tmp}/a.%(ext)s", f"https://www.youtube.com/watch?v={vid}"],
                       timeout=150, stderr=subprocess.DEVNULL)
        mp3 = f"{tmp}/a.mp3"
        if not os.path.exists(mp3):
            print(f"skip(dl)  {title[:50]}"); continue
        af = ["-ss", str(OFF), "-t", str(DUR), "-i", mp3]
        if NOISE:   # mix in white noise at NOISE dB relative
            af = ["-ss", str(OFF), "-t", str(DUR), "-i", mp3,
                  "-f", "lavfi", "-t", str(DUR), "-i", "anoisesrc=color=white",
                  "-filter_complex", f"[1]volume={NOISE}dB[n];[0][n]amix=inputs=2:duration=shortest"]
        subprocess.run([FF, "-y", "-hide_banner", "-loglevel", "error", *af,
                        "-f", "f32le", "-ar", "11025", "-ac", "1", f"{tmp}/c.f32"],
                       stderr=subprocess.DEVNULL)
        if not os.path.exists(f"{tmp}/c.f32"):
            print(f"skip(clip) {title[:50]}"); continue
        with open(f"{tmp}/c.f32", "rb") as fi, open(f"{tmp}/q.jsonl", "w") as fo:
            subprocess.run([AFPC], stdin=fi, stdout=fo)
        out = subprocess.run([PL, "lookup", DB, f"{tmp}/q.jsonl", str(HOP)],
                             capture_output=True, text=True).stdout
        m = re.search(r'track #(\d+).*?votes=(\d+)', out)
        got = int(m.group(1)) if (m and "no confident" not in out) else None
        v = int(m.group(2)) if m else 0
        ok = (got == tid)
        hits += ok; tried += 1; votes_sum += v if ok else 0
        print(f"{'HIT ' if ok else 'MISS'} exp#{tid} got#{got} v={v:<4} {title[:48]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

if tried:
    cond = f"{DUR:g}s clip @ {OFF:g}s" + (f" + noise {NOISE}dB" if NOISE else " (clean)")
    print(f"\n=== HIT RATE: {hits}/{tried} = {100*hits/tried:.0f}%   [{cond}]"
          f"   avg votes(hits)={votes_sum/max(hits,1):.0f} ===")
