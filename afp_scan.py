#!/usr/bin/env python3
"""
afp_scan - identify every song in a mix / DJ set.

  afp_scan.py <db> <whole-mix.jsonl> [--window 20] [--step 10]
                                     [--tempo <posting.db>] [--json]

Slides a window over a whole-mix fingerprint JSONL, looks each window up with
afp_db (confidence-gated), and collapses consecutive same-track/same-alignment
hits into a timestamped tracklist. With --tempo, windows that the exact-hash
lookup misses are retried against a posting-list index via `afp_pl tmatch`,
catching beatmatched / tempo-shifted tracks (and reporting the tempo).
"""
import sys, subprocess, os, re, tempfile, argparse, json

HOP    = round(1024 * 0.5) / 11025
AFP_DB = os.environ.get("AFP_DB", os.path.expanduser("~/audio_fingerprint/afp_db"))
AFP_PL = os.environ.get("AFP_PL", os.path.expanduser("~/audio_fingerprint/afp_pl"))

def _write(sub):
    tf = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
    tf.writelines(sub); tf.close()
    return tf.name

def lookup_exact(db, sub):
    p = _write(sub)
    out = subprocess.run([AFP_DB, "lookup", db, p, str(HOP)], capture_output=True, text=True).stdout
    os.unlink(p)
    m = re.search(r'track #\d+ "(.*?)"\s+votes=(\d+)\s+total_hits=\d+\s+delta=(-?\d+)', out)
    if m and "no confident" not in out:
        return {"title": m.group(1), "votes": int(m.group(2)), "delta": int(m.group(3)), "tempo": None}
    return None

def lookup_tempo(pdb, sub):
    p = _write(sub)
    out = subprocess.run([AFP_PL, "tmatch", pdb, p, str(HOP)], capture_output=True, text=True).stdout
    os.unlink(p)
    m = re.search(r'track #\d+ "(.*?)"\s+votes=(\d+)\s+tempo=([+-]?\d+)%', out)
    if m and "no confident" not in out:
        return {"title": m.group(1), "votes": int(m.group(2)), "delta": None, "tempo": int(m.group(3))}
    return None

def scan(db, jl, W=20.0, S=10.0, tempo_db=None):
    rows = []
    with open(jl) as f:
        for ln in f:
            m = re.search(r'"frame":(\d+)', ln)
            if m: rows.append((int(m.group(1)), ln))
    rows.sort()
    if not rows: return [], 0.0
    dur = rows[-1][0] * HOP

    wins = []
    t = 0.0
    while t < dur:
        f0, f1 = int(t / HOP), int((t + W) / HOP)
        sub = [ln for (fr, ln) in rows if f0 <= fr < f1]
        r = None
        if len(sub) >= 10:
            r = lookup_exact(db, sub)
            if not r and tempo_db:
                r = lookup_tempo(tempo_db, sub)
        wins.append((t, r))
        t += S

    segs = []
    for (t, r) in wins:
        if r and segs and segs[-1]["title"] == r["title"] and (
           r["delta"] is None or segs[-1]["delta"] is None or abs(r["delta"] - segs[-1]["delta"]) <= 3):
            segs[-1]["end"] = t + W
            segs[-1]["votes"] = max(segs[-1]["votes"], r["votes"])
            if r["tempo"] is not None: segs[-1]["tempo"] = r["tempo"]
        elif r:
            segs.append({"start": t, "end": t + W, **r})
    return segs, dur

def mmss(s): return f"{int(s//60)}:{int(s%60):02d}"

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("db"); ap.add_argument("jsonl")
    ap.add_argument("--window", type=float, default=20.0)
    ap.add_argument("--step", type=float, default=10.0)
    ap.add_argument("--tempo", default=None, help="posting-list db for tempo fallback")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    segs, dur = scan(a.db, a.jsonl, a.window, a.step, a.tempo)
    if a.json:
        print(json.dumps({"duration": dur, "tracks": segs}))
    else:
        print(f"# mix {mmss(dur)} — {len(segs)} song(s)\n")
        for s in segs:
            tt = f"  [tempo {s['tempo']:+d}%]" if s.get("tempo") is not None else ""
            print(f"{mmss(s['start'])}–{mmss(s['end'])}  {s['title']}   ({s['votes']} votes){tt}")
