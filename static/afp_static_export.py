#!/usr/bin/env python3
"""
afp_static_export.py - emit a byte-range-queryable static index from music_pl.db.

  afp_static_export.py <pl.db> <outdir> [cap]

Writes outdir/manifest.bin and outdir/postings.bin:
  postings.bin : every key's posting blob, concatenated (key order)
  manifest.bin : records [key:u32, offset:u64, len:u32] sorted by key
                 → client loads once, maps key -> (byte offset, length)
  cap          : optional max postings per key (truncate fat/hot lists)

A query then needs ONE Range read per distinct (f1,f2) key, no server logic.
"""
import sqlite3, struct, sys, os

POST_SZ = 10
def main():
    if len(sys.argv) not in (3, 4):
        sys.exit("usage: afp_static_export.py <pl.db> <outdir> [cap]")
    db, outdir = sys.argv[1], sys.argv[2]
    cap = int(sys.argv[3]) if len(sys.argv) == 4 else 0
    os.makedirs(outdir, exist_ok=True)
    con = sqlite3.connect(db)
    mf = open(os.path.join(outdir, "manifest.bin"), "wb")
    pf = open(os.path.join(outdir, "postings.bin"), "wb")
    off = 0; nkeys = 0; nposts = 0; truncated = 0
    for key, data in con.execute("SELECT key, data FROM postings ORDER BY key"):
        if cap > 0 and len(data) > cap * POST_SZ:
            data = data[:cap * POST_SZ]; truncated += 1
        L = len(data)
        pf.write(data)
        mf.write(struct.pack("<IQI", key, off, L))
        off += L; nkeys += 1; nposts += L // POST_SZ
    mf.close(); pf.close()
    # titles.json: track_id -> title, so the page can name the match
    import json
    titles = {str(i): t for i, t in con.execute("SELECT id, title FROM tracks")}
    with open(os.path.join(outdir, "titles.json"), "w") as tf:
        json.dump(titles, tf)
    print(f"keys={nkeys}  postings={nposts}  postings.bin={off/1e9:.2f} GB  "
          f"manifest={nkeys*16/1e6:.2f} MB  titles={len(titles)}  "
          f"cap={cap or 'none'} (truncated {truncated} hot keys)")

if __name__ == "__main__":
    main()
