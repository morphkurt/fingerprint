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
    # db is the compact posting-list (afp_pl lookup == afp_db lookup output + gate)
    out = subprocess.run([AFP_PL, "lookup", db, p, str(HOP)], capture_output=True, text=True).stdout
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

def scan_iter(db, jl, W=20.0, S=10.0, tempo_db=None):
    """Yield ('meta', duration) first, then ('seg', segment) as each song's
    segment closes (streaming), then ('done', None)."""
    rows = []
    with open(jl) as f:
        for ln in f:
            m = re.search(r'"frame":(\d+)', ln)
            if m: rows.append((int(m.group(1)), ln))
    rows.sort()
    dur = rows[-1][0] * HOP if rows else 0.0
    yield ("meta", dur)

    cur = None
    t = 0.0
    while t < dur:
        f0, f1 = int(t / HOP), int((t + W) / HOP)
        sub = [ln for (fr, ln) in rows if f0 <= fr < f1]
        r = None
        if len(sub) >= 10:
            r = lookup_exact(db, sub)
            if not r and tempo_db:
                r = lookup_tempo(tempo_db, sub)
        if r and cur and cur["title"] == r["title"] and (
           r["delta"] is None or cur["delta"] is None or abs(r["delta"] - cur["delta"]) <= 3):
            cur["end"] = t + W
            cur["votes"] = max(cur["votes"], r["votes"])
            if r["tempo"] is not None: cur["tempo"] = r["tempo"]
        elif r:
            if cur: yield ("seg", cur)
            cur = {"start": t, "end": t + W, **r}
        t += S
    if cur: yield ("seg", cur)
    yield ("done", None)

def scan(db, jl, W=20.0, S=10.0, tempo_db=None):
    segs, dur = [], 0.0
    for kind, v in scan_iter(db, jl, W, S, tempo_db):
        if kind == "meta": dur = v
        elif kind == "seg": segs.append(v)
    return segs, dur

def mmss(s): return f"{int(s//60)}:{int(s%60):02d}"

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("db"); ap.add_argument("jsonl")
    ap.add_argument("--window", type=float, default=20.0)
    ap.add_argument("--step", type=float, default=10.0)
    ap.add_argument("--tempo", default=None, help="posting-list db for tempo fallback")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--stream", action="store_true", help="emit NDJSON per song as found")
    a = ap.parse_args()

    if a.stream:
        # one NDJSON object per line, flushed immediately — for live UIs
        for kind, v in scan_iter(a.db, a.jsonl, a.window, a.step, a.tempo):
            if kind == "meta":   print(json.dumps({"duration": v}), flush=True)
            elif kind == "seg":  print(json.dumps(v), flush=True)
            elif kind == "done": print(json.dumps({"done": True}), flush=True)
    elif a.json:
        segs, dur = scan(a.db, a.jsonl, a.window, a.step, a.tempo)
        print(json.dumps({"duration": dur, "tracks": segs}))
    else:
        segs, dur = scan(a.db, a.jsonl, a.window, a.step, a.tempo)
        print(f"# mix {mmss(dur)} — {len(segs)} song(s)\n")
        for s in segs:
            tt = f"  [tempo {s['tempo']:+d}%]" if s.get("tempo") is not None else ""
            print(f"{mmss(s['start'])}–{mmss(s['end'])}  {s['title']}   ({s['votes']} votes){tt}")
