# audio_fingerprint

Shazam-style acoustic fingerprinting built as **native FFmpeg audio filters** plus small **SQLite** tools.

Given a few seconds of audio it answers **"which recording is this, and where in it?"** — robustly, through lossy codecs, added noise, speech over the top (talk-over), and clips embedded inside longer video. A second matching path adds **tempo tolerance** (identifying a track that's been sped up / slowed down), and the whole thing scales from one song to hundreds of thousands with a compaction step.

It identifies a *specific recording*, not a composition — a cover, a live take, or a re-recording is correctly reported as **not** a match (see [Limitations](#limitations)).

---

## How it works — the process

The core is the classic **constellation / landmark-hashing** algorithm (Wang, 2003), implemented end to end. A query clip is turned into a sparse set of hashes; each hash is looked up in an inverted index; and the true match emerges as a **spike of time-aligned votes** rather than by sliding the clip around.

### 1. Decode & normalize
`af_afingerprint` constrains its input via FFmpeg format negotiation to **mono, `FLTP`, resampled to 11025 Hz** (the framework inserts the resampler automatically). 11 kHz keeps everything up to ~5 kHz — plenty for identification — while keeping data small.

### 2. STFT
A sliding Short-Time Fourier Transform using FFmpeg's own `av_tx` (`AV_TX_FLOAT_RDFT`):

- window = **1024 samples**, Hann-windowed
- hop = **512 samples** (50 % overlap) → **~21.5 frames/sec**, each frame ~46 ms

Each frame yields a magnitude spectrum of 513 bins.

### 3. Spectral peak picking (the "constellation")
Within a 2-D time×frequency neighbourhood (±3 frames, ±8 bins) a bin is kept as a **peak** if it is a local maximum *and* exceeds the neighbourhood average by a factor (noise gate). The strongest `peaks` (default 12) per frame are retained. The result is a sparse set of robust points — spectral peaks survive compression, EQ, and noise because they're local maxima, not absolute levels.

```
freq
 ^          · peak
 |      ·        ·   ·        ·
 |   ·      ·         ·    ·        ·
 +----------------------------------------> time
```

### 4. Landmark hashing — `(f1, f2, dt)`
Each **anchor** peak is paired with several **target** peaks just ahead of it (target zone: next ≤40 frames, |Δbin| ≤ 80, up to `fanout`=5 targets). Each pair is a **landmark**:

```
anchor (t1,f1) ───► target (t2,f2)        dt = t2 − t1  (frames)

hash32 = (f1 & 0x3FF) << 22 | (f2 & 0x3FF) << 12 | (dt & 0xFFF)
```

Why pairs with `dt`? A single `(f1,f2)` pair is common and unspecific; adding the **time gap `dt`** makes each hash describe a *specific local shape* of the music — ~12× more distinct keys, so collisions (and false votes) plummet. `dt` is *relative* (position-independent), so the same hash occurs wherever that peak-pair appears; the *absolute* position is stored separately.

The filter emits one JSONL object per landmark:
```json
{"t":2.04,"frame":44,"hash":457687043,"f1":109,"f2":124,"dt":3}
```

### 5. Storage
`afp_db` ingests the JSONL into SQLite:

```sql
tracks(id INTEGER PRIMARY KEY, video_id TEXT UNIQUE, title TEXT, source TEXT)
fingerprints(hash INTEGER, track_id INTEGER, offset INTEGER)   -- offset = anchor frame
CREATE INDEX idx_fp_hash ON fingerprints(hash)
```

`tracks` is the dimension table (one row/song, keyed by `video_id` for dedup); `fingerprints` holds one row per landmark referencing the compact integer `track_id`. The hash is the *shape*; `offset` is the *where* (× hop/rate → seconds).

### 6. Matching by offset voting
This is the key idea — **no sliding, no cross-correlation**. For every query landmark:

1. look up its `hash` in `idx_fp_hash` → every `(track_id, offset_db)` sharing it,
2. vote for `delta = offset_db − offset_query`.

For the true recording, many landmarks **agree on one `delta`** (they're a fixed distance apart in time) → a tall spike. Wrong tracks scatter their deltas. The tallest `(track, delta)` bin is the identification; `delta × hop/rate` is where in the reference the clip starts. All candidate offsets are scored *at once* by the histogram — that's what turns matching into a hash lookup instead of an O(N·M) sweep.

```
match (same recording):  deltas = [861,861,861,861,861]  → spike  → WIN
noise (wrong track):     deltas = [12,940,377,5,1123]     → flat   → ignored
```

### 7. Confidence
A result is only reported when the top bin clears an **absolute vote floor** (`AFP_MINVOTES`, default 20) **and** beats the runner-up track by a **2× margin**. Otherwise it prints `no confident match`. This cleanly rejects noise / unknown / different-recording queries that would otherwise surface a meaningless "best" guess.

### 8. The posting-list index (serving form + tempo-robust matching)
The row store (§5) is the append-friendly ingest form, but at scale it's slow to query and bloated. The **posting-list** is a read-optimized index built as a periodic compaction of it — and it's also what makes tempo-robustness possible. It's keyed on just `(f1,f2)`, with `dt` stored *in* each posting rather than baked into the key:

```
postings(key INTEGER PRIMARY KEY, data BLOB)

key  = (f1<<10 | f2)     # dt dropped OUT of the key → one row per distinct (f1,f2)
data = concatenated 10-byte postings:  [ track_id:u32 | dt:u16 | offset:u32 ] × N
```

Each distinct `(f1,f2)` pair is stored **once**, with all of its landmarks packed into a single blob — instead of one indexed row per landmark. A lookup:

1. fingerprint the query → `(hash, frame)`; for each, split `key = hash>>12` and `dt_q = hash & 0xFFF`;
2. **one** B-tree probe on `key` returns **one contiguous blob** (every landmark sharing that `(f1,f2)`);
3. walk its 10-byte postings, keep those with `dt == dt_q` — the **dt gate**, which restores the exactness we dropped from the key — and vote `delta = offset − frame` per `track_id`;
4. the tallest `(track_id, delta)` bin wins, under the same confidence gate.

This is **~3.8× smaller** (the key is stored ~74 k times, not baked into 408 M duplicated hashes; there's no separate index — the key *is* the rowid; postings are 10 packed bytes with no per-row overhead) and **~100× faster on a cold cache**: in the row store a popular hash scatters thousands of rows across a 13 GB index → thousands of random seeks per query; here each key is **one sequential blob read**, and 3.4 GB stays cache-resident.

Because `dt` lives *inside* the posting rather than in the key, the one structure serves both **exact** lookup (`dt == dt_q`) and **tempo-robust** matching: `afp_pl tmatch` scans a grid of tempo factors `r`, keeps postings where `dt_db ≈ r·dt_q`, rescales the query offset by `r`, and votes — the ratio `r = dt_db/dt_q` **is** the tempo. Votes stay high and roughly flat across ±10 % tempo (where exact hashing collapses ~50×), and the detected tempo is reported.

`afp_pl lookup` is the **primary serving path** (web API + mix scanner), sharing the row engine's confidence gate (vote floor + 2× margin over a different-track runner-up). The builder also **prunes pathologically common "hot" hashes** (low-frequency bass bins `f1<8 or f2<8`, and octave pairs `|f2−2·f1|≤1`; the same guard runs at ingest via `is_hot_hash`).

Measured on a real 5,000-track / 408 M-landmark catalog:

| | row store (`music.db`) | posting-list (`music_pl.db`) |
|---|---|---|
| size | 13 GB | **3.4 GB** (~3.8× smaller) |
| cold lookup (empty cache) | **96 s** | **0.9 s** (~100×) |
| warm lookup | 6.4 s | 0.12 s (~50×) |

The cold number is the one that matters at scale (the index stops fitting in RAM) — it's the difference between unusable and production-grade. It's built as a periodic **compaction** of the row table (which stays the append-friendly ingest store — an LSM-style split, since posting lists are expensive to append to).

---

## Components

| File | What |
|------|------|
| `af_afingerprint.c` | in-tree FFmpeg filter: audio → landmark-hash JSONL (the fingerprinter) |
| `af_achroma.c` | in-tree FFmpeg filter: audio → 12-bin chromagram JSONL (experimental composition/cover features) |
| `afp_db.c` | SQLite ingest + offset-voting lookup with the confidence gate |
| `afp_pl.c` | posting-list index: builder (prunes hot hashes), exact `lookup` (with gate — the serving path), + `tmatch` (tempo-robust) |
| `chroma_match.c` | experimental cover/version matcher over chromagrams |
| `afp_add` `afp_yt` `afp_zophar` `afp_trickle` | enrollers (local file / YouTube / zophar.net / khinsider); all dedup on `video_id`, delete audio after fingerprinting |
| `afp_billboard.py` | bulk enroller: scrapes Billboard Year-End Hot 100 (Wikipedia), resolves each to a YouTube id (`ytsearch1`), dedupes vs catalog, enrolls net-new |
| `afp_scan.py` | mix/DJ-set scanner: sliding-window identification of every track in a long recording |
| `afp_status` | catalog + enroll-queue dashboard |
| `afp_query` | identify an audio file → track + offset |
| `afp_listen` | identify live from the microphone (early-stops at high confidence) |
| `afp_mixtest` | robustness harness: embed a known track in a host video ± noise and verify detection |

The two `.c` filters are **pure FFmpeg** (no DB dependency); the SQLite layer is a separate consumer, so the filters stay upstream-able.

---

## Build

### The filters (into an FFmpeg checkout)
```sh
cp af_afingerprint.c af_achroma.c  $FFMPEG/libavfilter/
# register in libavfilter/Makefile:
#   OBJS-$(CONFIG_AFINGERPRINT_FILTER) += af_afingerprint.o
#   OBJS-$(CONFIG_ACHROMA_FILTER)      += af_achroma.o
# and add to libavfilter/allfilters.c:
#   extern const FFFilter ff_af_afingerprint;
#   extern const FFFilter ff_af_achroma;
cd $FFMPEG && ./configure && make -j
```
API note: `FFFilter`/`.p.name`, `FILTER_QUERY_FUNC2`, `ff_set_common_*2` are current FFmpeg master (libavutil 60 / FFmpeg 8.x).

### The tools
```sh
make            # afp_db, chroma_match, afp_pl  (needs libsqlite3-dev)
```

---

## Usage

```sh
# fingerprint to JSONL
ffmpeg -i song.flac -af afingerprint=filename=out.jsonl -f null /dev/null
#   options: size, overlap, rate, peaks, fanout

# enroll
./afp_add  music.db song.webm "Artist - Title"
./afp_yt   music.db "https://youtube.com/watch?v=..."          # or a playlist URL

# identify a file (→ track + exact offset)
./afp_query music.db clip.wav              # whole file
./afp_query music.db clip.wav 45 15        # 15s from t=45

# identify from the mic (external source; built-in mic AEC cancels self-play)
./afp_listen music.db 25

# tempo-robust: build the posting index, then match
./afp_pl build  music.db music_pl.db
./afp_pl tmatch music_pl.db query.jsonl 0.0464     # reports track + detected tempo
```

---

## Scaling

Measured at ~34 bytes/landmark, ~87 k landmarks/track (dense default settings):

| catalog | row DB | posting-list | clip-query latency (row engine) |
|---------|--------|--------------|---------------------------------|
| ~1,200 tracks | ~3.4 GB | ~1.2 GB | ~0.7 s (grows ~linearly) |
| 100,000 tracks | ~300 GB | ~110 GB | needs the levers below |

At large scale the bottleneck is **lookup fan-out**, not storage. The levers (in order): query short clips not whole files; the **posting-list serving form** (now the default — ~3.8× smaller, ~100× faster cold, see §8); **hot-hash pruning** (bass/octave bins, ~4 % of rows — *implemented*, applied at both build and ingest); **aggregate votes in SQL** instead of userspace; shard. Fingerprints can also be made far sparser (lower `peaks`/`fanout`) for ~5–8× less storage at some robustness cost — which is how production systems keep fingerprints at ~1–5 % of audio size.

---

## Serverless lookup: query straight off a CDN (no app server)

The posting-list can be served as **static files over HTTP `Range`** — so the whole
identification path runs with **no database and no application server**, just a
fileserver/CDN. `static/afp_static_export.py` emits three immutable objects:

| file | holds | fetched |
|------|-------|---------|
| `manifest.bin` | `key → (byte offset, length)` into the blob file | once, cached (**~8 MB, bounded** — the `(f1,f2)` key space is a fixed 20 bits regardless of catalog size) |
| `postings.bin` | every key's posting blob, concatenated | per query, by `Range` |
| `titles.bin`/`.json` | `track_id → title` | once, cached |

A browser **fingerprints in pure JS** (bit-identical to the filter), then for each
query key issues one `Range: bytes=off-end` read against `postings.bin`, votes
locally, and resolves the title from the titles file. `static/` contains the
exporter, a range-capable fileserver, a Caddy config (HTTP/2 + HTTP/3), and the
page. HTTP/2/3 matters here: a query fans out into many small reads, which
multiplex over one connection.

### Progressive early-stop (the key optimization)
Fetching *every* key is wasteful — one query touched **3,218 keys / 175 MB**. Instead,
fetch **smallest/rarest keys first** (most selective, cheapest) in **geometrically
growing rounds**, and **stop the instant the vote gate clears**. Rare keys are highly
discriminative, so the true track accumulates votes fast while the fat "hot" keys —
which dominate the bytes but add no new information — are never fetched.

### Measured (clean 10 s self-recall, byte-range progressive lookup)

| | per query |
|---|---|
| **hit rate** | **16/16 = 100 %** |
| **downloaded** | **~0.8 MB** (vs 175 MB uncapped — **~200× less**) |
| **range reads** | **48** (vs 3,218) |
| within ≤1 MB | **94 %** of queries hit · ≤2 MB: **100 %** |

So a clean query identifies a song by pulling **under a megabyte** off a CDN. The
catch: that's *clean* audio. With **−10 dB white noise + a random clip offset** (a
realistic mic query), the rare discriminative keys get corrupted, so early-stop can't
fire early and falls through to the hot keys — hit rate drops to **13/15 ≈ 87 %** and
the cost jumps **10–100×**:

| download budget | clean | noise −10 dB + random offset |
|---|---|---|
| ≤ 1 MB | 94 % | 0 % |
| ≤ 2 MB | 100 % | 7 % |
| ≤ 10 MB | 100 % | 47 % |
| ≤ 50 MB | 100 % | 80 % |
| any | 100 % | 87 % |

(The 2 misses were random offsets landing in near-silent passages — nothing to match.)
So the bytes pulled *is* the knob: cheap on clean audio, graceful-but-expensive under
noise. A production deployment would tune the safety ceiling and accept the
degraded-query cost, or cap posting-lists to bound the worst case.

### Cost & scale
On object storage with **zero egress** (Cloudflare R2), storage is trivial (~$10/mo for
a 1 M-track index); the cost driver is **requests**, tamed by (a) the power-law cache
hit rate — everyone queries the same hits — and (b) progressive early-stop's ~48
reads/query. A planet-scale consumer "name that song" runs **low-thousands/mo**, an
order of magnitude under a DB cluster. This client-pull model works up to a **bounded
catalog / retention window** (posting-list length grows with #tracks); beyond that
(100 M+ rights-matching) you keep S3 for storage but move the scatter-gather into
**stateless edge compute** (Lambda/Worker), returning just the match.

---

## Robustness (measured)

| Condition | Result |
|-----------|--------|
| exact clip | ✅ exact track + frame-accurate offset |
| + white noise | ✅ unaffected until clipping-loud, then degrades gracefully |
| music under speech (talk-over) | ✅ matched down to ~1/12 the speech level, offset still exact |
| embedded in a longer video | ✅ found at its exact offset via vote concentration |
| mic capture | ✅ with an external source (built-in mic echo-cancellation suppresses self-play) |
| tempo ±10 % | ✅ via `tmatch` (flat votes + detected tempo); ❌ on exact-hash path |
| cover / live / different master | ❌ **by design** — different recording ⇒ no match |

---

## Limitations

- **Same-recording only.** The hashes are recording-specific by design (they maximize discrimination). A cover, live version, remaster, or trailer edit of the same song shares only noise-level hashes and correctly does **not** match. "Sounds-alike"/composition matching needs a different feature family (melodic/harmonic or learned embeddings over the *audio*), which these hashes deliberately discard.
- **Tempo** support covers *pitch-preserving* time-stretch. A raw speed change shifts pitch too (moving `f1,f2`), which needs frequency rescaling on top.

---

## Credits

Algorithm after A. Wang, *"An Industrial-Strength Audio Search Algorithm"* (2003). FFT via FFmpeg `av_tx`; storage/indexing in SQLite.
