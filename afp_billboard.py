#!/usr/bin/env python3
"""
afp_billboard - enroll the Billboard Year-End Hot 100 for a range of years.

  afp_billboard.py <db> <start_year> <end_year> [resolve|dry]

Flow:
  1. scrape each year's "Billboard Year-End Hot 100 singles of YYYY" (Wikipedia)
  2. resolve every "Artist Title" to a real YouTube video_id via ytsearch1
     (done in parallel), writing billboard_resolved.tsv
  3. dedupe video_ids against each other AND against the existing catalog
  4. queue only the NET-NEW ones through afp_yt (tagged source=billboard),
     serialized behind the shared .enroll.lock

  dry     - print the parsed queries and stop
  resolve - resolve+dedupe+dump the link list, but do NOT enroll
"""
import sys, os, re, urllib.request, urllib.parse, subprocess, fcntl, sqlite3
from concurrent.futures import ThreadPoolExecutor

HERE  = os.path.dirname(os.path.abspath(__file__))
YTDLP = "/usr/local/bin/yt-dlp"
UA    = "Mozilla/5.0 (afp_billboard; audio-fingerprint research)"
WORKERS = 12

def fetch_wikitext(year):
    title = f"Billboard Year-End Hot 100 singles of {year}"
    url = "https://en.wikipedia.org/w/index.php?" + urllib.parse.urlencode(
        {"title": title, "action": "raw"})
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")

def clean(s):
    s = re.sub(r"<ref.*?(</ref>|/>)", "", s, flags=re.S)
    s = re.sub(r"\{\{[^{}]*\}\}", "", s)
    s = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]+)\]\]", r"\1", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = s.replace("''", "").replace("&amp;", "&").replace("&quot;", '"')
    return s.strip(" \t'\"“”")

def _strip_attrs(cell):
    return re.sub(r'^(?:[a-zA-Z-]+\s*=\s*(?:"[^"]*"|[^\s|]+)\s*)+\|', "", cell).strip()

def parse_year(wt):
    songs = []
    m = re.search(r"\{\|[^\n]*wikitable.*?\n\|\}", wt, flags=re.S)
    block = m.group(0) if m else wt
    last_artist = None
    for row in re.split(r"\n\|-", block):
        cells = []
        for line in row.split("\n"):
            line = line.rstrip()
            if line.startswith("|") and not line.startswith(("|}", "|+")):
                cells.extend(_strip_attrs(p.strip()) for p in line[1:].split("||"))
        cells = [c for c in cells if c]
        if not cells or not re.match(r"^\d+$", clean(cells[0])):
            continue
        if len(cells) >= 3:
            title, artist = clean(cells[1]), clean(cells[2])
            if artist:
                last_artist = artist
        elif len(cells) == 2:
            title, artist = clean(cells[1]), (last_artist or "")
        else:
            continue
        if title and artist:
            songs.append((artist, title))
    return songs

def resolve(query):
    try:
        out = subprocess.run(
            [YTDLP, "--flat-playlist", "--no-warnings", "--print", "%(id)s\t%(title)s",
             f"ytsearch1:{query}"],
            capture_output=True, text=True, timeout=45).stdout.strip().splitlines()
        if out:
            vid, _, title = out[0].partition("\t")
            vid = vid.strip()
            if vid:
                return (vid, title.strip(), query)
    except Exception:
        pass
    return (None, None, query)

def main():
    if len(sys.argv) not in (4, 5):
        sys.exit("usage: afp_billboard.py <db> <start_year> <end_year> [resolve|dry]")
    db, y0, y1 = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    mode = sys.argv[4] if len(sys.argv) == 5 else ""

    # recovery path: enroll the already-resolved NEW links from the TSV,
    # skipping the scrape+resolve entirely.
    if mode == "enroll-tsv":
        tsv = os.path.join(HERE, "billboard_resolved.tsv")
        new_ids = []
        with open(tsv) as f:
            next(f, None)
            for ln in f:
                c = ln.rstrip("\n").split("\t")
                if len(c) >= 4 and c[3] == "NEW" and c[0]:
                    new_ids.append(c[0])
        print(f"enroll-tsv: {len(new_ids)} NEW billboard links from {tsv}", file=sys.stderr)
        lock = open(os.path.join(HERE, ".enroll.lock"), "w")
        print("waiting for enroll lock…", file=sys.stderr)
        fcntl.flock(lock, fcntl.LOCK_EX)
        print(f"got lock; enrolling {len(new_ids)} billboard tracks", file=sys.stderr)
        env = dict(os.environ, AFP_SOURCE="billboard", AFP_DELAY="1")
        afp_yt = os.path.join(HERE, "afp_yt")
        urls = [f"https://www.youtube.com/watch?v={v}" for v in new_ids]
        for i in range(0, len(urls), 120):
            subprocess.run([afp_yt, db, *urls[i:i+120]], env=env)
        print(f"billboard enroll done ({len(new_ids)})", file=sys.stderr)
        return

    # 1. scrape
    queries, seen_q = [], set()
    for y in range(y0, y1 + 1):
        try:
            songs = parse_year(fetch_wikitext(y))
        except Exception as e:
            print(f"[{y}] fetch/parse failed: {e}", file=sys.stderr); continue
        print(f"[{y}] {len(songs)} songs", file=sys.stderr)
        for artist, title in songs:
            q = re.sub(r"\s+", " ", f"{artist} {title}").strip()
            k = q.lower()
            if k not in seen_q:
                seen_q.add(k); queries.append(q)
    print(f"=== {len(queries)} unique Artist-Title queries ({y0}-{y1}) ===", file=sys.stderr)

    if mode == "dry":
        for q in queries:
            print("ytsearch1:" + q)
        return

    # 2. resolve to video_ids, in parallel
    print(f"resolving {len(queries)} queries via ytsearch1 ({WORKERS} workers)…", file=sys.stderr)
    resolved, done = [], 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for vid, title, q in ex.map(resolve, queries):
            done += 1
            if done % 100 == 0:
                print(f"  resolved {done}/{len(queries)}", file=sys.stderr)
            resolved.append((vid, title, q))

    # 3. dedupe (vs each other + existing catalog)
    existing = set(r[0] for r in sqlite3.connect(db).execute(
        "SELECT video_id FROM tracks") if r[0])
    tsv = os.path.join(HERE, "billboard_resolved.tsv")
    new_ids, seen_v, n_fail, n_dup, n_have = [], set(), 0, 0, 0
    with open(tsv, "w") as f:
        f.write("video_id\ttitle\tquery\tstatus\n")
        for vid, title, q in resolved:
            if not vid:
                f.write(f"\t\t{q}\tUNRESOLVED\n"); n_fail += 1; continue
            if vid in existing:
                f.write(f"{vid}\t{title}\t{q}\tHAVE\n"); n_have += 1; continue
            if vid in seen_v:
                f.write(f"{vid}\t{title}\t{q}\tDUP\n"); n_dup += 1; continue
            seen_v.add(vid); new_ids.append(vid)
            f.write(f"{vid}\t{title}\t{q}\tNEW\n")

    print(f"=== resolved={len(resolved)}  NEW={len(new_ids)}  already-have={n_have}  "
          f"dup={n_dup}  unresolved={n_fail} ===", file=sys.stderr)
    print(f"full link list -> {tsv}", file=sys.stderr)

    if mode == "resolve":
        return

    if not new_ids:
        print("nothing net-new to enroll.", file=sys.stderr); return

    # 4. enroll net-new, serialized behind the shared enroll lock
    lock = open(os.path.join(HERE, ".enroll.lock"), "w")
    print("waiting for enroll lock…", file=sys.stderr)
    fcntl.flock(lock, fcntl.LOCK_EX)
    print(f"got lock; enrolling {len(new_ids)} net-new billboard tracks", file=sys.stderr)
    env = dict(os.environ, AFP_SOURCE="billboard", AFP_DELAY="1")
    afp_yt = os.path.join(HERE, "afp_yt")
    urls = [f"https://www.youtube.com/watch?v={v}" for v in new_ids]
    CHUNK = 120
    for i in range(0, len(urls), CHUNK):
        subprocess.run([afp_yt, db, *urls[i:i+CHUNK]], env=env)
    print(f"billboard enroll done ({len(new_ids)} net-new)", file=sys.stderr)

if __name__ == "__main__":
    main()
