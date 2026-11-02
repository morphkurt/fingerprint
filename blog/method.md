# Identifying a song from 10 seconds of audio: constellations, votes, and a 100× index

*How a from-scratch audio fingerprinter works — from an FFmpeg filter that emits
landmark hashes, to an inverted index that answers "what song is this?" in under
a second against a catalog of hundreds of millions of landmarks.*

You hum a melody into your phone in a loud bar and three seconds later it names
the song, the artist, and how far into the track you are. The magic isn't
machine learning — it's a beautifully simple idea from a 2003 paper by Avery
Wang (the co-founder of Shazam): turn audio into a sparse set of **landmarks**,
hash them so they survive noise, and let the right answer emerge as a **spike of
agreeing votes**. This post walks through the whole method as we actually built
it — a real in-tree FFmpeg filter plus a SQLite index — with figures you can
regenerate.

---

## 1. From waveform to spectrogram

Audio is a 1-D pressure signal, but music lives in *frequencies over time*. So
the first move is a Short-Time Fourier Transform: slide a 1024-sample window
along the signal, hop 512 samples each step, and take the magnitude FFT of each
window. That gives a 2-D **spectrogram** — energy at each frequency, at each
moment.

![Spectrogram](figures/1_spectrogram.png)

Everything downstream operates on this picture. Crucially, we resample to a fixed
11025 Hz mono first, so the same recording always produces the same spectrogram
regardless of its original format or sample rate.

## 2. The constellation — and the `(f1, f2, Δt)` landmark

A spectrogram has far too much data (and most of it is fragile — noise and
compression smear the quiet regions). So we keep only the **peaks**: points that
are local maxima in both time and frequency and stand well above their
neighborhood. Scatter those peaks and you get a sparse "constellation" of the
loudest, most robust events in the audio — the parts most likely to survive a
noisy mic.

But a single peak isn't distinctive — lots of songs have energy at 500 Hz. The
trick that makes fingerprinting work is to **pair** peaks. Take an **anchor**
peak and join it to each of several **target** peaks a little later in time. Each
pair becomes a **landmark**, described by three numbers:

- `f1` — the anchor's frequency
- `f2` — the target's frequency
- `Δt` — the time gap between them

![Constellation and the (f1,f2,Δt) landmark](figures/2_constellation.png)

Those three numbers are packed into a single 32-bit integer — the **hash**:

```
hash = (f1 << 22) | (f2 << 12) | Δt      // 10 bits · 10 bits · 12 bits
```

Why pair peaks instead of using them alone? Two reasons, both essential:

1. **Distinctiveness.** A lone frequency is common; a *relationship* between two
   frequencies at a specific spacing is rare. Pairing turns a weak feature into a
   strong one — a 32-bit hash has ~4 billion possible values, so collisions
   between unrelated songs are rare.
2. **Translation invariance.** The hash contains only *relative* time (`Δt`),
   never absolute time. So the same two notes produce the same hash whether they
   occur at second 3 or second 93 — which is exactly what lets us match a clip
   taken from anywhere in a song. The *absolute* time of the anchor is stored
   separately, as the landmark's offset, and used only later for alignment.

One anchor fans out to several targets (panel a), so a few seconds of audio
yields a few hundred landmarks — a compact, noise-robust summary.

### Under the hood: how `f1` and `f2` are actually picked

`f1` and `f2` are just the frequency bins of two paired peaks — so it comes down
to *what counts as a peak*, and *which peaks get paired*.

**Picking peaks.** Every STFT frame is scanned bin by bin, and a point has to
pass two tests to survive:

![Peak-picking window](figures/6_peakwindow.png)

1. **Local maximum** — it must be the loudest point in a small 2-D neighborhood
   around it: **±3 frames (~140 ms) × ±8 bins (~86 Hz)**. If anything in that box
   is louder, it's discarded. (The bright blob top-left in the figure is a
   separate peak with its *own* window — it doesn't suppress the candidate.)
2. **Contrast over noise** — its magnitude must exceed **3× the mean** of that
   same neighborhood, so faint bumps in quiet or noisy regions never become
   landmarks.

Only the **12 strongest** survivors per frame are kept. Each is just
`(frame, bin, magnitude)` — and the `bin` is a 10-bit frequency index (each bin ≈
11025 ÷ 1024 ≈ **10.8 Hz**). That `bin` is what ends up as an `f1` or an `f2`.

**Pairing.** Every peak gets a turn as an **anchor** (`f1`); we then scan *later*
peaks as candidate **targets** (`f2`), keeping only ones that are local in both
axes — within **40 frames (~1.9 s)** ahead and **80 bins (~860 Hz)** in
frequency — and we stop after **5** targets per anchor:

```c
dt = target.frame - anchor.frame;
if (dt <= 0)                         continue;   // target must be later
if (dt > 40)                         break;      // ...but nearby in time
if (abs(target.bin - anchor.bin) > 80) continue; // ...and nearby in frequency
// emit:  f1 = anchor.bin,  f2 = target.bin,  Δt = dt
```

Those limits aren't arbitrary: a short time/frequency gap means both peaks tend
to survive *together* under noise, the fan-out of 5 adds redundancy (if some
targets are masked, others still match), and bounding `Δt` keeps it inside its
12-bit field. The net effect — `f1` and `f2` are always **two loud, co-occurring,
nearby spectral peaks**: a relationship rare enough to identify a song, robust
enough to survive a phone mic.

## 3. Matching by offset voting

Now the elegant part. To identify a query clip, we fingerprint it the same way,
then for every query landmark we look up its hash in the database and ask: *which
reference tracks contain this exact hash, and at what offset?*

For each hit we compute a single number:

```
Δ = offset_in_reference − offset_in_query
```

Here's the insight: if the clip really is from track X, then **every** matching
landmark is the same fixed distance into X relative to the clip — so they all
produce the **same Δ**. Hundreds of landmarks independently agree on one value.
Plot a histogram of Δ and the true track shows a towering spike; a wrong track
scatters its Δ's uniformly and stays flat.

![Offset-vote histogram](figures/3_voting.png)

The winner is simply the `(track, Δ)` bin with the most votes — and `Δ × hop ÷
rate` tells you *where in the song* the clip starts. There's no sliding, no
cross-correlation, no O(N·M) sweep: every candidate alignment is scored at once
by a histogram. Matching is a hash lookup.

## 4. Knowing when *not* to answer

A naïve system always returns a "best" match — which is useless, because every
query has a best. We gate on confidence instead: a result is reported only if the
top bin clears an **absolute vote floor** (≥ 20) **and** beats the best
*different* track by a **2× margin**. Otherwise it says *no confident match*.
That cleanly rejects noise, silence, and unknown songs — and, by design, rejects
covers and live versions (a different recording is a different constellation).

## 5. Storage: the row store, and the posting-list that replaced it

The obvious schema is one row per landmark:

```sql
fingerprints(hash INTEGER, track_id INTEGER, offset INTEGER)   -- + index on hash
```

It works, but it doesn't scale. At 5,000 tracks that table is **408 million
rows / 13 GB**, and a popular hash scatters thousands of matching rows across an
index that no longer fits in RAM. A cold query took **96 seconds**.

The fix is to re-lay-out the same data as an **inverted index** keyed on just
`(f1, f2)`, with `Δt` moved *inside* each posting:

```
postings(key INTEGER PRIMARY KEY, data BLOB)

key  = (f1<<10 | f2)        one row per distinct (f1,f2)  — ~74k, not 408M
data = packed 10-byte postings:  [ track_id:u32 | Δt:u16 | offset:u32 ] × N
```

A lookup now does **one** B-tree probe per query hash, which returns **one
contiguous blob** of every landmark sharing that `(f1,f2)`; we walk it, keep
postings whose `Δt` matches the query's (restoring exactness), and vote. Same
answer, radically different performance:

![Row store vs posting-list](figures/4_scaling.png)

The key is stored once instead of baked into 408M duplicated hashes, there's no
separate index, and each posting is 10 packed bytes. Result: **3.8× smaller and
~100× faster on a cold cache** — the difference between unusable and
production-grade. (It's built as a periodic compaction of the row store, which
stays the append-friendly ingest form — an LSM-style read/write split.)

## 6. A bonus: surviving tempo changes

Moving `Δt` out of the key and into the posting has a lovely side effect. Exact
hashing is tempo-blind — speed a track up 6% and every `Δt` shifts, so every hash
changes and the match collapses. But because the posting-list stores `Δt` as
*data*, we can scan a grid of tempo factors `r`, keep postings where `Δt_db ≈ r ·
Δt_query`, and vote. The ratio that produces the tallest spike **is** the tempo.

![Tempo robustness](figures/5_tempo.png)

Votes stay high and roughly flat across ±10% tempo — the range DJs and
pitch-shifters actually use — where plain hashing falls off a cliff.

## 7. What it takes to cover "most music"

Music consumption is a brutal power law. Of ~100–200 million recorded tracks,
most have near-zero plays; the top ~1% of songs capture ~85–90% of all streams.
So "identify most of what's actually played" needs far fewer tracks than you'd
think: ~10k–50k canonical + current hits covers the large majority of radio and
streaming; ~1–5M covers essentially every real-world query a human would make;
only *rights-matching* (catching any restream of anything) needs the full
100M+ — and that's where the index design above, sharded across a cluster, earns
its keep.

## 8. Serving it from a CDN — with zero servers

Here's the fun part. Because a lookup is just *"for each key, read its posting
blob and vote,"* the whole index can live as **static files on a CDN**, queried by
HTTP **`Range`** requests — **no database, no application server.** You export three
immutable objects:

- **`manifest.bin`** — `key → (byte offset, length)` into the blob file. It's
  **~8 MB and bounded forever** (the `(f1,f2)` key space is a fixed 20 bits, no
  matter how many tracks you enroll). Fetched once, cached.
- **`postings.bin`** — every key's posting blob, concatenated. Read by `Range`.
- **`titles`** — `track_id → title`, fetched once.

The browser **fingerprints in pure JS** (bit-identical to the C filter), then for
each query key issues one `Range: bytes=off-end` read against `postings.bin`, votes
locally, and names the match. That's a Shazam with nothing behind it but a bucket.

### Progressive early-stop

Fetching *every* key is wasteful — one real query touched **3,218 keys / 175 MB**.
So instead, fetch the **smallest (rarest) keys first**, in **geometrically growing
rounds**, and **stop the moment the vote spike clears the confidence gate.** Rare
keys are the most discriminative, so the true track racks up votes from a few cheap
reads; the fat "hot" keys that dominate the bytes — but carry little information —
are never fetched at all.

How well does it work? Measured on clean 10-second clips, identifying against the
live index purely over byte-range reads:

| | per query |
|---|---|
| hit rate | **100 %** |
| downloaded | **~0.8 MB** — vs 175 MB uncapped, **~200× less** |
| range reads | **48** (vs 3,218) |
| resolved within ≤ 1 MB | **94 %** of queries · ≤ 2 MB: **100 %** |

So a clean query names a song by pulling **under a megabyte** off a CDN, usually in
two rounds. The honest caveat: add **−10 dB noise and a random clip offset** (a
realistic mic query) and the rare keys get corrupted, so early-stop can't fire early
and falls through to the expensive hot keys. Hit rate drops to **87 %** and the cost
jumps **10–100×** — only 7 % of queries resolve within 2 MB, ~half within 10 MB, and
two missed entirely (a random offset into a near-silent passage, plus noise, leaves
nothing to match):

![Hit rate vs download budget](figures/7_budget.png)

Cheap on clean audio, graceful-but-expensive under noise — and "how many bytes did we
pull" is literally the dial. A production system tunes the safety ceiling to trade
worst-case bandwidth against recall.

### What it costs

On object storage with **zero egress** (Cloudflare R2), storage is trivial
(~$10/mo for a million-track index). The real cost is **requests**, and two things
tame it: the **power law** (everyone Shazams the same hits, so the edge cache hit
rate is enormous) and progressive early-stop (~48 reads, not thousands). A
planet-scale "name that song" lands in the **low thousands of dollars a month** —
an order of magnitude under a database fleet, because you're renting storage and a
CDN, not servers. Past a bounded catalog you keep the objects in S3 and move the
scatter-gather into **stateless edge compute** (a Lambda/Worker that does the
range-reads next to the data) — same files, the voting just moves off the client.

---

## Reproduce the figures

All five plots are generated by [`figures.py`](figures.py) (numpy + matplotlib).
The DSP figures use a synthesized signal so they're reproducible without shipping
copyrighted audio; the scaling figure uses the real measured numbers from a
5,000-track catalog.

```sh
python3 blog/figures.py      # writes blog/figures/*.png
```

## Credits

The core algorithm is Avery Wang's *"An Industrial-Strength Audio Search
Algorithm"* (ISMIR 2003). Everything here — the in-tree FFmpeg `afingerprint`
filter, the SQLite row store and posting-list index, the confidence gate, and
the tempo-robust `tmatch` — is a from-scratch implementation of that idea. See
the repository [README](../README.md) for the code and build instructions.
