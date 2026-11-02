#!/usr/bin/env python3
"""
afp_static_query.py - identify a clip by HTTP byte-range reads against the
static index (simulates what a browser would do: no app server, just a
fileserver serving manifest.bin + postings.bin with Range support).

  afp_static_query.py <base_url> <query.jsonl> <pl.db_for_titles> [skip_hot_bytes]

Reports: match (+ gate), per-query bytes fetched, #range requests, wall time.
"""
import sys, struct, time, re, urllib.request, sqlite3
from collections import Counter, defaultdict

HOP = 512 / 11025
def get(url, rng=None):
    req = urllib.request.Request(url, headers={"Range": f"bytes={rng}"} if rng else {})
    return urllib.request.urlopen(req, timeout=30).read()

def main():
    base, jl, titledb = sys.argv[1], sys.argv[2], sys.argv[3]
    skip_hot = int(sys.argv[4]) if len(sys.argv) > 4 else 0   # skip keys whose blob > N bytes

    t0 = time.time()
    mani = get(base + "/manifest.bin")
    man = {}
    for i in range(0, len(mani), 16):
        key, off, L = struct.unpack_from("<IQI", mani, i)
        man[key] = (off, L)
    t_mani = time.time() - t0

    # query hashes -> rows + distinct keys
    rows = []; keys = set()
    for line in open(jl):
        m1 = re.search(r'"hash":(\d+)', line)
        if not m1: continue
        m2 = re.search(r'"frame":(\d+)', line)
        h = int(m1.group(1)); frame = int(m2.group(1)) if m2 else 0
        rows.append((h >> 12, h & 0xFFF, frame)); keys.add(h >> 12)

    # one Range read per distinct key (optionally skipping hot/fat lists)
    t1 = time.time()
    blobs = {}; fetched = 0; reqs = 0; skipped = 0
    for key in keys:
        mk = man.get(key)
        if not mk: continue
        off, L = mk
        if skip_hot and L > skip_hot: skipped += 1; continue
        blobs[key] = get(base + "/postings.bin", f"{off}-{off+L-1}")
        fetched += L; reqs += 1
    t_fetch = time.time() - t1

    # vote
    votes = Counter()
    for key, dt_q, frame in rows:
        b = blobs.get(key)
        if not b: continue
        for i in range(0, len(b), 10):
            tid, dt, offp = struct.unpack_from("<IHI", b, i)
            if dt == dt_q:
                votes[(tid, offp - frame)] += 1
    # gate (floor 20 + 2x margin over a different track)
    best = votes.most_common(1)
    if not best:
        print("no match"); return
    (btid, bdelta), bv = best[0]
    second = max((v for (t, d), v in votes.items() if t != btid), default=0)
    con = sqlite3.connect(titledb)
    title = con.execute("SELECT title FROM tracks WHERE id=?", (btid,)).fetchone()
    title = title[0] if title else "?"
    ok = bv >= 20 and bv >= 2 * second

    print(f"--- static byte-range query ---")
    print(f"manifest: {len(mani)/1e6:.2f} MB  ({t_mani*1000:.0f} ms, one-time/cacheable)")
    print(f"range reads: {reqs} (skipped {skipped} hot keys)  bytes fetched: {fetched/1e6:.2f} MB  ({t_fetch:.2f} s)")
    print(f"result: {'MATCH' if ok else 'no confident match'} -> #{btid} \"{title}\" "
          f"votes={bv} runnerup={second} offset={bdelta*HOP:.2f}s")

if __name__ == "__main__":
    main()
