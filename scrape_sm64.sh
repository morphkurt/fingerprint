#!/bin/bash
# Download the Super Mario 64 soundtrack from khinsider, fingerprint each track
# with af_afingerprint, and ingest the landmarks into a SQLite DB.
set -u

FF=/Users/damitha/work/code.ffmpeg.org/FFmpeg/ffmpeg
DB=/Users/damitha/work/audio_fingerprint/afp_db
OUT=/Users/damitha/work/audio_fingerprint/sm64
DBFILE=/Users/damitha/work/audio_fingerprint/sm64.db
UA="Mozilla/5.0"
ALBUM="https://downloads.khinsider.com/game-soundtracks/album/super-mario-64-soundtrack"

mkdir -p "$OUT"
rm -f "$DBFILE"

curl -sL -A "$UA" "$ALBUM" -o "$OUT/album.html"
grep -oE '/game-soundtracks/album/super-mario-64-soundtrack/[^"]+\.mp3' "$OUT/album.html" \
    | sort -u > "$OUT/paths.txt"
total=$(wc -l < "$OUT/paths.txt" | tr -d ' ')
echo "found $total tracks"

n=0
while IFS= read -r p; do
    n=$((n+1))
    id=$(printf '%02d' "$n")
    curl -sL -A "$UA" "https://downloads.khinsider.com$p" -o "$OUT/page.html"
    url=$(grep -oE 'https?://[^"]+\.mp3' "$OUT/page.html" | sort -u | head -1)
    if [ -z "$url" ]; then echo "[$id] SKIP (no media url)"; continue; fi

    mp3="$OUT/$id.mp3"
    jsonl="$OUT/$id.jsonl"
    curl -sL -A "$UA" "$url" -o "$mp3"

    name=$(basename "$url" .mp3 | python3 -c 'import sys,urllib.parse;print(urllib.parse.unquote(sys.stdin.read().strip()))')

    if ! "$FF" -hide_banner -loglevel error -i "$mp3" \
            -af "afingerprint=filename=$jsonl" -f null /dev/null; then
        echo "[$id] FFMPEG FAIL: $name"; continue
    fi
    lc=$(wc -l < "$jsonl" | tr -d ' ')
    "$DB" ingest "$DBFILE" "$name" "$jsonl" >/dev/null 2>&1
    echo "[$id] $name  ($lc landmarks)"
done < "$OUT/paths.txt"

echo "DONE"
echo "=== db summary ==="
sqlite3 "$DBFILE" "SELECT count(*) AS tracks FROM tracks; SELECT count(*) AS landmarks FROM fingerprints;" 2>/dev/null \
    || echo "(install sqlite3 CLI for summary; data is in $DBFILE)"
