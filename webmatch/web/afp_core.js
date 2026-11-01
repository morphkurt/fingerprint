// afp_core.js - pure-JS constellation fingerprinter (no WASM, no FFmpeg).
// Mirrors af_afingerprint / afp_core.c exactly; float32 math is emulated with
// Float32Array + Math.fround so hashes match the filter closely.
//
//   import { fingerprint } from './afp_core.js'
//   const jsonl = fingerprint(float32PcmAt11025Mono)   // "{frame,hash}\n..." string
//
// Node parity check:  node afp_core.js < mono_11025.f32   (raw float32-LE → JSONL)

const WIN = 1024, HOP = 512, NBINS = WIN / 2 + 1;
const NB_TIME = 3, NB_FREQ = 8, FAN_FRAMES = 40, FREQ_DELTA = 80;
const NOISE_FACTOR = 3.0, MAX_PEAKS = 12, FANOUT = 5;
const fr = Math.fround;

const HANN = new Float32Array(WIN);
for (let i = 0; i < WIN; i++) HANN[i] = fr(0.5 * (1 - Math.cos(2 * Math.PI * i / (WIN - 1))));

function fft(re, im, n) {               // in-place radix-2, float32-emulated
  for (let i = 1, j = 0; i < n; i++) {
    let bit = n >> 1;
    for (; j & bit; bit >>= 1) j ^= bit;
    j ^= bit;
    if (i < j) { let t = re[i]; re[i] = re[j]; re[j] = t; t = im[i]; im[i] = im[j]; im[j] = t; }
  }
  for (let len = 2; len <= n; len <<= 1) {
    const base = -2 * Math.PI / len;
    for (let i = 0; i < n; i += len) {
      for (let k = 0; k < len / 2; k++) {
        const a = base * k, wr = fr(Math.cos(a)), wi = fr(Math.sin(a));
        const p = i + k, q = p + len / 2;
        const vr = fr(fr(re[q] * wr) - fr(im[q] * wi));
        const vi = fr(fr(re[q] * wi) + fr(im[q] * wr));
        re[q] = fr(re[p] - vr); im[q] = fr(im[p] - vi);
        re[p] = fr(re[p] + vr); im[p] = fr(im[p] + vi);
      }
    }
  }
}

export function fingerprintLandmarks(pcm) {
  const nframes = ((pcm.length - WIN) / HOP | 0) + 1;
  if (nframes < 1) return [];
  const mag = new Float32Array(nframes * NBINS);
  const re = new Float32Array(WIN), im = new Float32Array(WIN);
  for (let f = 0; f < nframes; f++) {
    const off = f * HOP;
    for (let i = 0; i < WIN; i++) { re[i] = fr(pcm[off + i] * HANN[i]); im[i] = 0; }
    fft(re, im, WIN);
    const row = f * NBINS;
    for (let b = 0; b < NBINS; b++) mag[row + b] = fr(fr(re[b] * re[b]) + fr(im[b] * im[b]));
  }

  const peaks = [];                     // {frame,bin,mag}
  for (let c = 0; c < nframes; c++) {
    const lo = c - NB_TIME < 0 ? 0 : c - NB_TIME;
    const hi = c + NB_TIME > nframes - 1 ? nframes - 1 : c + NB_TIME;
    const cr = c * NBINS;
    const best = []; // array of {bin,mag}
    for (let b = 1; b < NBINS - 1; b++) {
      const v = mag[cr + b]; let acc = 0, cnt = 0, isMax = 1;
      for (let t = lo; t <= hi && isMax; t++) {
        const rb = t * NBINS;
        const bb0 = b - NB_FREQ < 0 ? 0 : b - NB_FREQ;
        const bb1 = b + NB_FREQ > NBINS - 1 ? NBINS - 1 : b + NB_FREQ;
        for (let bb = bb0; bb <= bb1; bb++) {
          acc = fr(acc + mag[rb + bb]); cnt++;
          if (mag[rb + bb] > v) { isMax = 0; break; }
        }
      }
      if (!isMax || cnt === 0) continue;
      if (v <= fr(NOISE_FACTOR * fr(acc / cnt))) continue;
      if (best.length < MAX_PEAKS) best.push({ bin: b, mag: v });
      else {
        let wi = 0;
        for (let i = 1; i < best.length; i++) if (best[i].mag < best[wi].mag) wi = i;
        if (v > best[wi].mag) best[wi] = { bin: b, mag: v };
      }
    }
    for (const p of best) peaks.push({ frame: c, bin: p.bin, mag: p.mag });
  }

  const out = [];
  for (let i = 0; i < peaks.length; i++) {
    const a = peaks[i]; let paired = 0;
    for (let j = i + 1; j < peaks.length && paired < FANOUT; j++) {
      const b = peaks[j], dt = b.frame - a.frame;
      if (dt <= 0) continue;
      if (dt > FAN_FRAMES) break;
      if (Math.abs(b.bin - a.bin) > FREQ_DELTA) continue;
      const hash = (((a.bin & 0x3FF) * 4194304) + ((b.bin & 0x3FF) * 4096) + (dt & 0xFFF)) >>> 0;
      out.push({ frame: a.frame, hash });
      paired++;
    }
  }
  return out;
}

export function fingerprint(pcm) {
  let s = "";
  for (const l of fingerprintLandmarks(pcm)) s += '{"frame":' + l.frame + ',"hash":' + l.hash + '}\n';
  return s;
}

// --- Node parity harness: raw float32-LE mono @11025 on stdin → JSONL on stdout ---
if (typeof process !== "undefined" && process.argv[1] &&
    import.meta.url === new URL('file://' + process.argv[1]).href) {
  const chunks = [];
  process.stdin.on("data", d => chunks.push(d));
  process.stdin.on("end", () => {
    const buf = Buffer.concat(chunks);
    const pcm = new Float32Array(buf.buffer, buf.byteOffset, buf.length >> 2);
    process.stdout.write(fingerprint(pcm));
  });
}
