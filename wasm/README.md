# wasm — fingerprint in the browser, send only hashes

`afp_core.c` is the constellation fingerprinter with **no FFmpeg dependency** (a
bundled radix-2 FFT replaces `av_tx`). It produces landmark hashes **bit-identical**
to the `af_afingerprint` filter, so hashes computed in the browser look up directly
against a DB enrolled with the filter.

The point: the browser does the DSP and uploads only the **hashes** (~150 KB for a
15 s clip) instead of audio (~1.3 MB) — private (no audio leaves the device), tiny,
and the server does zero decode/DSP, just the index lookup via `/matchfp`.

## Validated
Native build of this exact C (what Emscripten compiles) vs the FFmpeg filter, on
identical 11025 Hz mono samples: **6177/6177 landmarks identical (100%)**. The
bundled FFT reproduces `av_tx` closely enough that no peak flips.

```sh
cc -O2 -DAFP_MAIN -o afp_core afp_core.c -lm
ffmpeg -i clip.wav -f f32le -ar 11025 -ac 1 clip.f32
ffmpeg -f f32le -ar 11025 -ac 1 -i clip.f32 -af afingerprint=filename=a.jsonl -f null -
./afp_core < clip.f32 > b.jsonl          # compare a.jsonl vs b.jsonl → identical
```

## Build to WASM (needs Emscripten)
```sh
# brew install emscripten   (or install emsdk)
emcc -O3 afp_core.c -o afp_core.js \
     -sEXPORTED_FUNCTIONS=_afp_fingerprint,_malloc,_free \
     -sEXPORTED_RUNTIME_METHODS=cwrap,getValue -sMODULARIZE -sEXPORT_ES6
```
Exports `int afp_fingerprint(const float* pcm, int n, uint32_t* out, int maxout)`
— writes `out[2i]=hash, out[2i+1]=frame`, returns the landmark count.

## Browser pipeline
```js
import createModule from './afp_core.js';
const Mod = await createModule();

async function fingerprint(file){                 // file → {frame,hash} JSONL
  const ac = new AudioContext();
  const audio = await ac.decodeAudioData(await file.arrayBuffer()); ac.close();
  // resample to 11025 mono (match the enrol rate)
  const off = new OfflineAudioContext(1, Math.ceil(audio.duration*11025), 11025);
  const s = off.createBufferSource(); s.buffer = audio; s.connect(off.destination); s.start();
  const pcm = (await off.startRendering()).getChannelData(0);          // Float32Array

  const nb = pcm.length*4, pin = Mod._malloc(nb);
  Mod.HEAPF32.set(pcm, pin>>2);
  const cap = pcm.length*2, pout = Mod._malloc(cap*4);
  const k = Mod._afp_fingerprint(pin, pcm.length, pout, cap);
  let jsonl = '';
  for (let i=0;i<k;i++){
    const hash = Mod.HEAPU32[(pout>>2)+2*i], frame = Mod.HEAPU32[(pout>>2)+2*i+1];
    jsonl += `{"frame":${frame},"hash":${hash}}\n`;
  }
  Mod._free(pin); Mod._free(pout);
  return jsonl;                                   // ~150 KB; POST to /matchfp
}

const r = await fetch('/matchfp', {method:'POST', body: await fingerprint(file)});
console.log(await r.json());   // {match, title, votes, offset}
```

The `/matchfp` endpoint (in `../webmatch/server.py`) takes this JSONL directly —
no audio, no ffmpeg — and returns the confidence-gated match.

> Note: the browser's resampler differs slightly from ffmpeg's `swr`, so a
> browser fingerprint of the *same recording* may lose a few votes vs a
> server-side one. Peaks are robust, so matches hold; it's the one place the
> pipeline isn't bit-identical end to end.
