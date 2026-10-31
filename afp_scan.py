#!/usr/bin/env python3
"""
afp_scan - identify every song in a mix/DJ-set.

  afp_scan.py <db> <whole-mix.jsonl> [window_sec=20] [step_sec=10]

Takes a fingerprint JSONL of the WHOLE mix (one `af_afingerprint` pass), slides
a window across it, looks each window up with afp_db (confidence-gated), and
collapses consecutive same-track hits into a tracklist with mix timestamps.
"""
import sys, subprocess, os, re, tempfile

DB  = sys.argv[1]
JL  = sys.argv[2]
W   = float(sys.argv[3]) if len(sys.argv) > 3 else 20.0
S   = float(sys.argv[4]) if len(sys.argv) > 4 else 10.0
HOP = round(1024 * 0.5) / 11025
AFP_DB = os.environ.get("AFP_DB", os.path.expanduser("~/audio_fingerprint/afp_db"))

# load (frame, line) for the whole mix
rows = []
with open(JL) as f:
    for ln in f:
        m = re.search(r'"frame":(\d+)', ln)
        if m:
            rows.append((int(m.group(1)), ln))
if not rows:
    print("no landmarks"); sys.exit(1)
rows.sort()
dur = rows[-1][0] * HOP

def mmss(s): return f"{int(s//60)}:{int(s%60):02d}"

# slide windows; one afp_db lookup per window
wins = []   # (t_start, title, votes, delta)
t = 0.0
while t < dur:
    f0, f1 = int(t / HOP), int((t + W) / HOP)
    sub = [ln for (fr, ln) in rows if f0 <= fr < f1]
    title, votes, delta = None, 0, None
    if len(sub) >= 10:
        tf = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        tf.writelines(sub); tf.close()
        out = subprocess.run([AFP_DB, "lookup", DB, tf.name, str(HOP)],
                             capture_output=True, text=True).stdout
        os.unlink(tf.name)
        m = re.search(r'track #\d+ "(.*?)"\s+votes=(\d+)\s+total_hits=\d+\s+delta=(-?\d+)', out)
        if m and "no confident" not in out:
            title, votes, delta = m.group(1), int(m.group(2)), int(m.group(3))
    wins.append((t, title, votes, delta))
    t += S

# collapse consecutive windows of the same track (same alignment delta), tolerating
# a single no-match window (crossfades)
segs = []   # [start, end, title, votes, delta]
gap = 0
for (t, title, votes, delta) in wins:
    if title and segs and segs[-1][2] == title and abs((delta or 0) - (segs[-1][4] or 0)) <= 3:
        segs[-1][1] = t + W; segs[-1][3] = max(segs[-1][3], votes); gap = 0
    elif title:
        segs.append([t, t + W, title, votes, delta]); gap = 0
    else:
        gap += 1

print(f"# mix duration {mmss(dur)} — {len([s for s in segs])} song(s) identified\n")
for (a, b, title, votes, delta) in segs:
    print(f"{mmss(a)}–{mmss(b)}  {title}   ({votes} votes)")
if not segs:
    print("(no confident matches — likely tempo-shifted/beatmatched; try tmatch on the posting index)")
