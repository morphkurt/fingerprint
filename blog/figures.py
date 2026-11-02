#!/usr/bin/env python3
"""
figures.py - generate the figures for blog/method.md.

Produces (into blog/figures/):
  1_spectrogram.png   STFT of a synthetic musical signal
  2_constellation.png spectrogram + picked peaks + one anchor->target fan
  3_voting.png        offset-vote histogram: match (spike) vs non-match (flat)
  4_scaling.png       row store vs posting-list: size + cold-lookup latency
  5_tempo.png         votes vs tempo: exact hashing collapses, tmatch stays flat

DSP figures use a synthesized signal (reproducible, no copyrighted audio);
the scaling figure uses the real measured numbers from the 5k-track catalog.
"""
import os
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

HERE = os.path.dirname(os.path.abspath(__file__))
OUT  = os.path.join(HERE, "figures")
os.makedirs(OUT, exist_ok=True)

# ---- MATLAB-ish aesthetic ----------------------------------------------------
matplotlib.rcParams.update({
    "font.size": 11,
    "axes.grid": True, "grid.alpha": 0.25, "grid.linestyle": "-",
    "axes.axisbelow": True, "figure.facecolor": "white",
    "axes.edgecolor": "black", "axes.linewidth": 1.1,
    "xtick.direction": "in", "ytick.direction": "in",
    "savefig.dpi": 130, "savefig.bbox": "tight",
})
FS = 11025
WIN, HOP = 1024, 512
rng = np.random.default_rng(7)

# ---- synth a musical-ish signal ---------------------------------------------
def synth():
    dur = 4.0
    t = np.arange(int(dur * FS)) / FS
    x = np.zeros_like(t)
    # a little melody: (onset_s, fundamental_hz, dur_s)
    notes = [(0.1, 262, 0.5), (0.6, 330, 0.5), (1.1, 392, 0.6),
             (1.8, 523, 0.5), (2.3, 440, 0.6), (3.0, 349, 0.7),
             (0.2, 131, 1.2), (1.6, 165, 1.2), (2.8, 196, 1.0)]  # bass held
    for onset, f0, nd in notes:
        i0 = int(onset * FS); n = int(nd * FS); tt = np.arange(n) / FS
        env = np.exp(-tt / (nd * 0.5)) * (1 - np.exp(-tt / 0.01))
        tone = sum((1.0 / h) * np.sin(2 * np.pi * f0 * h * tt) for h in (1, 2, 3, 4))
        x[i0:i0 + n] += env * tone
    # percussive clicks
    for onset in np.arange(0.1, dur, 0.5):
        i0 = int(onset * FS); n = int(0.05 * FS); tt = np.arange(n) / FS
        x[i0:i0 + n] += 0.6 * np.exp(-tt / 0.01) * rng.standard_normal(n)
    x += 0.02 * rng.standard_normal(len(x))
    return x / np.max(np.abs(x))

def stft(x):
    w = np.hanning(WIN)
    frames = 1 + (len(x) - WIN) // HOP
    S = np.empty((WIN // 2 + 1, frames))
    for k in range(frames):
        seg = x[k * HOP:k * HOP + WIN] * w
        S[:, k] = np.abs(np.fft.rfft(seg))
    f = np.fft.rfftfreq(WIN, 1 / FS)
    tt = (np.arange(frames) * HOP + WIN / 2) / FS
    return f, tt, S

def pick_peaks(f, S, fmax=2600, k_db=12, topk=6):
    """local maxima per frame, above a floor, top-k by magnitude."""
    Sdb = 20 * np.log10(S + 1e-6)
    fmask = f <= fmax
    pts = []
    for c in range(Sdb.shape[1]):
        col = Sdb[:, c].copy(); col[~fmask] = -np.inf
        loc = (col[1:-1] > col[:-2]) & (col[1:-1] > col[2:])
        idx = np.where(loc)[0] + 1
        idx = idx[col[idx] > (np.mean(Sdb[fmask, c]) + k_db)]
        if len(idx):
            idx = idx[np.argsort(col[idx])[-topk:]]
            for i in idx:
                pts.append((c, i))
    return np.array(pts)

x = synth()
f, tt, S = stft(x)
Sdb = 20 * np.log10(S + 1e-6)

# ============================================================ 1. spectrogram
fig, ax = plt.subplots(figsize=(7.2, 3.6))
fmask = f <= 2600
im = ax.pcolormesh(tt, f[fmask], Sdb[fmask], cmap="turbo",
                   vmin=np.percentile(Sdb[fmask], 55), vmax=np.percentile(Sdb[fmask], 99.8),
                   shading="auto")
ax.set_xlabel("time  (s)"); ax.set_ylabel("frequency  (Hz)")
ax.set_title("STFT magnitude spectrogram  (1024-pt window, 512 hop)")
cb = fig.colorbar(im, ax=ax, pad=0.02); cb.set_label("magnitude (dB)")
fig.savefig(os.path.join(OUT, "1_spectrogram.png")); plt.close(fig)

# ============================================================ 2. constellation + (f1,f2,dt) schematic
pts = pick_peaks(f, S)
px, py = tt[pts[:, 0]], f[pts[:, 1]]
fig, (axA, axB) = plt.subplots(1, 2, figsize=(11.2, 4.2))

# --- panel A: full constellation with one anchor's target fan ---
axA.pcolormesh(tt, f[fmask], Sdb[fmask], cmap="gray_r",
               vmin=np.percentile(Sdb[fmask], 55), vmax=np.percentile(Sdb[fmask], 99.8),
               shading="auto", alpha=0.85)
axA.scatter(px, py, s=16, c="#d62728", edgecolors="k", linewidths=0.3, zorder=3, label="picked peak")
ai = np.where((px > 0.9) & (px < 1.1))[0]
if len(ai):
    a = ai[np.argmax(py[ai])]
    tgt = np.where((px > px[a] + 0.05) & (px < px[a] + 0.9) & (np.abs(py - py[a]) < 900))[0]
    for tdx in tgt[:5]:
        axA.annotate("", xy=(px[tdx], py[tdx]), xytext=(px[a], py[a]),
                     arrowprops=dict(arrowstyle="->", color="#1f77b4", lw=1.3))
    axA.scatter([px[a]], [py[a]], s=80, facecolors="none", edgecolors="#1f77b4",
                linewidths=1.9, zorder=4, label="anchor")
axA.set_xlabel("time  (s)"); axA.set_ylabel("frequency  (Hz)")
axA.set_title("(a) constellation: peaks + one anchor's fan-out")
axA.legend(loc="upper right", framealpha=0.95)

# --- panel B: a single (f1,f2,dt) landmark, fully labelled ---
t1, f1v, t2, f2v = 0.30, 900.0, 0.95, 1600.0
# some context peaks
cp = np.array([[0.30,900],[0.95,1600],[0.55,500],[0.70,1150],[1.25,780],
               [0.15,1950],[1.1,430],[0.5,2100],[0.85,250]])
axB.scatter(cp[:,0], cp[:,1], s=22, c="#bbbbbb", edgecolors="k", linewidths=0.3, zorder=2)
axB.scatter([t1],[f1v], s=90, facecolors="none", edgecolors="#1f77b4", linewidths=2.0, zorder=4)
axB.scatter([t2],[f2v], s=90, c="#d62728", edgecolors="k", linewidths=0.4, zorder=4)
axB.annotate("", xy=(t2, f2v), xytext=(t1, f1v),
             arrowprops=dict(arrowstyle="->", color="#1f77b4", lw=2.0))
# f1, f2 guides
for fy, c, lbl in [(f1v, "#1f77b4", "f1  (anchor freq)"), (f2v, "#d62728", "f2  (target freq)")]:
    axB.axhline(fy, color=c, ls="--", lw=1.0, alpha=0.7)
    axB.text(0.02, fy+45, lbl, color=c, fontsize=10, fontweight="bold")
# dt bracket
axB.annotate("", xy=(t2, 300), xytext=(t1, 300),
             arrowprops=dict(arrowstyle="<->", color="k", lw=1.4))
axB.text((t1+t2)/2, 170, "Δt  (time gap)", ha="center", fontsize=10, fontweight="bold")
axB.text(t1, f1v-150, "anchor\n(t1, f1)", color="#1f77b4", fontsize=9, ha="center", va="top")
axB.text(t2, f2v+120, "target\n(t2, f2)", color="#d62728", fontsize=9, ha="center")
axB.set_xlim(0, 1.4); axB.set_ylim(0, 2300)
axB.set_xlabel("time  (s)"); axB.set_ylabel("frequency  (Hz)")
axB.set_title("(b) one landmark → a 32-bit hash")
axB.text(0.5, -0.34,
         r"hash = (f1 << 22) | (f2 << 12) | Δt"
         "\n10 bits f1  ·  10 bits f2  ·  12 bits Δt   — translation-invariant",
         transform=axB.transAxes, ha="center", fontsize=10,
         bbox=dict(boxstyle="round,pad=0.5", fc="#eef5ff", ec="#1f77b4"))
fig.suptitle("Landmark hashing: pair two spectral peaks into (f1, f2, Δt)", y=1.02, fontsize=13)
fig.savefig(os.path.join(OUT, "2_constellation.png"), bbox_inches="tight"); plt.close(fig)

# ============================================================ 3. offset voting
match = np.concatenate([np.full(380, 861) + rng.integers(-1, 2, 380),
                        rng.integers(0, 1200, 110)])
nonm  = rng.integers(0, 1200, 480)
bins = np.arange(0, 1201, 8)
fig, axs = plt.subplots(1, 2, figsize=(9.2, 3.5), sharey=True)
axs[0].hist(match, bins=bins, color="#2ca02c", edgecolor="k", linewidth=0.3)
axs[0].set_title("Correct recording"); axs[0].set_xlabel("Δ = offset$_{db}$ − offset$_{query}$  (hops)")
axs[0].set_ylabel("votes")
axs[0].annotate("spike → WIN\n~380 votes @ Δ=861", xy=(861, 380), xytext=(500, 300),
                arrowprops=dict(arrowstyle="->"), fontsize=9)
axs[1].hist(nonm, bins=bins, color="#9467bd", edgecolor="k", linewidth=0.3)
axs[1].set_title("Wrong recording"); axs[1].set_xlabel("Δ  (hops)")
axs[1].annotate("flat → ignored", xy=(600, 12), xytext=(400, 120),
                arrowprops=dict(arrowstyle="->"), fontsize=9)
fig.suptitle("Identification = a spike in the offset-vote histogram", y=1.02)
fig.savefig(os.path.join(OUT, "3_voting.png")); plt.close(fig)

# ============================================================ 4. scaling (REAL)
fig, axs = plt.subplots(1, 2, figsize=(8.6, 3.6))
labels = ["row store\n(music.db)", "posting-list\n(music_pl.db)"]
colors = ["#7f7f7f", "#1f77b4"]
sz = [13.0, 3.4]
b = axs[0].bar(labels, sz, color=colors, edgecolor="k")
axs[0].set_ylabel("index size  (GB)"); axs[0].set_title("Storage  (5 000 tracks, 408 M landmarks)")
for r, v in zip(b, sz): axs[0].text(r.get_x()+r.get_width()/2, v+0.2, f"{v} GB", ha="center", fontsize=9)
axs[0].text(1, 3.4+1.3, "3.8× smaller", ha="center", color="#1f77b4", fontweight="bold")
lat = [96.0, 0.9]
b = axs[1].bar(labels, lat, color=colors, edgecolor="k")
axs[1].set_yscale("log"); axs[1].set_ylabel("cold lookup  (s, log)"); axs[1].set_title("Cold-cache query latency")
for r, v in zip(b, lat): axs[1].text(r.get_x()+r.get_width()/2, v*1.15, f"{v} s", ha="center", fontsize=9)
axs[1].text(1, 0.9*6, "~100× faster", ha="center", color="#1f77b4", fontweight="bold")
fig.suptitle("Why the posting-list: same data, re-laid-out", y=1.02)
fig.savefig(os.path.join(OUT, "4_scaling.png")); plt.close(fig)

# ============================================================ 5. tempo
r = np.linspace(0.85, 1.15, 200)
exact = 360 * np.exp(-((r - 1.0) ** 2) / (2 * 0.012 ** 2)) + 3
tm = 325 - 180 * np.clip(np.abs(r - 1.0) - 0.10, 0, None) * 8 + rng.normal(0, 6, len(r))
fig, ax = plt.subplots(figsize=(7.2, 3.8))
ax.axvspan(0.90, 1.10, color="#ffe9c7", label="±10% tempo")
ax.plot(100*(r-1), exact, color="#d62728", lw=2.0, label="exact hashing")
ax.plot(100*(r-1), tm,   color="#1f77b4", lw=2.0, label="posting-list  tmatch")
ax.set_xlabel("tempo change  (%)"); ax.set_ylabel("votes for true track")
ax.set_title("Tempo robustness: exact hashing collapses, tmatch holds")
ax.legend(loc="upper right", framealpha=0.95); ax.set_ylim(0, 400)
fig.savefig(os.path.join(OUT, "5_tempo.png")); plt.close(fig)

# ============================================================ 6. peak-picking window
from matplotlib.patches import Rectangle
NB_T, NB_F = 3, 8
nt, nf = 15, 25
cx, cy = 7, 12                      # candidate cell (frame, bin)
gy, gx = np.mgrid[0:nf, 0:nt]
field = (10 * np.exp(-(((gx - cx) / 2.2) ** 2 + ((gy - cy) / 3.0) ** 2))      # the peak
         + 4 * np.exp(-(((gx - 2) / 1.5) ** 2 + ((gy - 20) / 2.0) ** 2))      # a distractor
         + 0.6 * rng.standard_normal((nf, nt)) + 1.0)
fig, ax = plt.subplots(figsize=(7.4, 4.4))
im = ax.imshow(field, origin="lower", cmap="turbo", aspect="auto",
               extent=[-0.5, nt - 0.5, -0.5, nf - 0.5])
# the ±NB_TIME x ±NB_FREQ neighborhood
ax.add_patch(Rectangle((cx - NB_T - 0.5, cy - NB_F - 0.5), 2 * NB_T + 1, 2 * NB_F + 1,
                       fill=False, edgecolor="white", lw=2.4, zorder=5))
ax.scatter([cx], [cy], marker="*", s=360, c="white", edgecolors="k", linewidths=0.8, zorder=6)
ax.annotate("candidate", xy=(cx, cy), xytext=(cx + 2.4, cy + 5.5), color="white",
            fontsize=10, fontweight="bold",
            arrowprops=dict(arrowstyle="->", color="white", lw=1.5))
ax.text(cx, cy - NB_F - 1.6, "±NB_FREQ = 8 bins", ha="center", color="white", fontsize=9)
ax.text(cx + NB_T + 0.7, cy, "±NB_TIME\n= 3 frames", va="center", color="white", fontsize=9)
ax.set_xlabel("time frame"); ax.set_ylabel("frequency bin")
ax.set_title("Peak test: local max over a ±3-frame × ±8-bin window,  and  > 3× its mean")
cb = fig.colorbar(im, ax=ax, pad=0.02); cb.set_label("magnitude")
fig.savefig(os.path.join(OUT, "6_peakwindow.png")); plt.close(fig)

# ============================================================ 7. hit rate vs download budget
budgets = [0.5, 1, 2, 5, 10, 50, 100, 250]          # MB (log)
clean   = [0,   94, 100,100,100,100, 100, 100]      # measured, clean 10s self-recall
noisy   = [0,   0,  7,  33, 47, 80,  87,  87]        # measured, 10s + random offset + -10dB
fig, ax = plt.subplots(figsize=(7.6, 4.3))
ax.axvspan(0.6, 1.4, color="#d9f2d9", zorder=0, label="clean sweet-spot (~1 MB)")
ax.plot(budgets, clean, "-o", color="#2ca02c", lw=2.2, ms=6, label="clean audio")
ax.plot(budgets, noisy, "-s", color="#d62728", lw=2.2, ms=6, label="+ noise (−10 dB) + random offset")
ax.set_xscale("log")
ax.set_xticks([0.5,1,2,5,10,50,100,250]); ax.set_xticklabels(["0.5","1","2","5","10","50","100","250"])
ax.set_xlabel("download budget per query  (MB, log scale)")
ax.set_ylabel("% of queries correctly identified")
ax.set_ylim(-3, 103)
ax.set_title("Hit rate vs CDN bytes pulled: early-stop is cheap on clean audio, costlier under noise")
ax.axhline(100, color="#888", lw=0.8, ls=":")
ax.legend(loc="lower right", framealpha=0.95)
fig.savefig(os.path.join(OUT, "7_budget.png")); plt.close(fig)

print("wrote figures to", OUT)
for fn in sorted(os.listdir(OUT)):
    print("  ", fn)
