/*
 * afp_core - standalone constellation fingerprinter (no FFmpeg), suitable for
 * native use and WebAssembly (Emscripten). Produces landmark hashes IDENTICAL
 * to libavfilter's af_afingerprint, so hashes made in the browser look up
 * directly against a DB enrolled with the filter.
 *
 * Input: mono float PCM already at 11025 Hz (the browser resamples via
 * OfflineAudioContext). Output: (hash, frame) landmark pairs.
 *
 * Native test build:
 *   cc -O2 -DAFP_MAIN -o afp_core afp_core.c -lm
 *   afp_core < mono_11025.f32   # raw float32-LE on stdin → JSONL on stdout
 *
 * WASM build (after installing emscripten):
 *   emcc -O3 afp_core.c -o afp_core.js \
 *        -sEXPORTED_FUNCTIONS=_afp_fingerprint,_malloc,_free \
 *        -sEXPORTED_RUNTIME_METHODS=cwrap,HEAPF32,HEAP32 -sMODULARIZE
 */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>

#define WIN        1024
#define HOP        512
#define NBINS      (WIN/2 + 1)      /* 513 */
#define NB_TIME    3
#define NB_FREQ    8
#define FAN_FRAMES 40
#define FREQ_DELTA 80
#define NOISE_FACTOR 3.0f
#define MAX_PEAKS  12
#define FANOUT     5

#ifdef __EMSCRIPTEN__
#include <emscripten.h>
#define EXPORT EMSCRIPTEN_KEEPALIVE
#else
#define EXPORT
#endif

/* in-place radix-2 FFT; twiddles via double cos/sin per butterfly for accuracy */
static void fft(float *re, float *im, int n)
{
    for (int i = 1, j = 0; i < n; i++) {
        int bit = n >> 1;
        for (; j & bit; bit >>= 1) j ^= bit;
        j ^= bit;
        if (i < j) { float t;
            t = re[i]; re[i] = re[j]; re[j] = t;
            t = im[i]; im[i] = im[j]; im[j] = t; }
    }
    for (int len = 2; len <= n; len <<= 1) {
        double base = -2.0 * M_PI / len;
        for (int i = 0; i < n; i += len) {
            for (int k = 0; k < len / 2; k++) {
                double a = base * k;
                float wr = (float)cos(a), wi = (float)sin(a);
                int p = i + k, q = p + len / 2;
                float vr = re[q] * wr - im[q] * wi;
                float vi = re[q] * wi + im[q] * wr;
                re[q] = re[p] - vr; im[q] = im[p] - vi;
                re[p] += vr;        im[p] += vi;
            }
        }
    }
}

typedef struct { int frame, bin; float mag; } Peak;

/*
 * Fingerprint `n` mono samples. Writes up to `maxout` (hash,frame) pairs into
 * out[2*i]=hash, out[2*i+1]=frame. Returns the number of landmarks.
 */
EXPORT
int afp_fingerprint(const float *pcm, int n, uint32_t *out, int maxout)
{
    int nframes = (n - WIN) / HOP + 1;
    if (nframes < 1) return 0;

    float win[WIN];
    for (int i = 0; i < WIN; i++)
        win[i] = 0.5f * (1.0f - cosf(2.0f * (float)M_PI * i / (WIN - 1)));

    float *mag = malloc((size_t)nframes * NBINS * sizeof(float));
    float re[WIN], im[WIN];
    for (int f = 0; f < nframes; f++) {
        const float *s = pcm + (size_t)f * HOP;
        for (int i = 0; i < WIN; i++) { re[i] = s[i] * win[i]; im[i] = 0.0f; }
        fft(re, im, WIN);
        float *row = mag + (size_t)f * NBINS;
        for (int b = 0; b < NBINS; b++) row[b] = re[b] * re[b] + im[b] * im[b];
    }

    /* peak picking — mirrors af_afingerprint detect_center, every frame a center */
    Peak *peaks = NULL; int npeaks = 0, pcap = 0;
    for (int c = 0; c < nframes; c++) {
        int lo_t = c - NB_TIME < 0 ? 0 : c - NB_TIME;
        int hi_t = c + NB_TIME > nframes - 1 ? nframes - 1 : c + NB_TIME;
        const float *cr = mag + (size_t)c * NBINS;
        Peak best[MAX_PEAKS]; int nbest = 0;
        for (int b = 1; b < NBINS - 1; b++) {
            float v = cr[b]; float acc = 0.0f; int cnt = 0, is_max = 1;
            for (int t = lo_t; t <= hi_t && is_max; t++) {
                const float *row = mag + (size_t)t * NBINS;
                int bb0 = b - NB_FREQ < 0 ? 0 : b - NB_FREQ;
                int bb1 = b + NB_FREQ > NBINS - 1 ? NBINS - 1 : b + NB_FREQ;
                for (int bb = bb0; bb <= bb1; bb++) {
                    acc += row[bb]; cnt++;
                    if (row[bb] > v) { is_max = 0; break; }
                }
            }
            if (!is_max || cnt == 0) continue;
            if (v <= NOISE_FACTOR * (acc / cnt)) continue;
            if (nbest < MAX_PEAKS) {
                best[nbest].frame = c; best[nbest].bin = b; best[nbest].mag = v; nbest++;
            } else {
                int wi = 0;
                for (int i = 1; i < nbest; i++) if (best[i].mag < best[wi].mag) wi = i;
                if (v > best[wi].mag) { best[wi].frame = c; best[wi].bin = b; best[wi].mag = v; }
            }
        }
        for (int i = 0; i < nbest; i++) {
            if (npeaks == pcap) { pcap = pcap ? pcap * 2 : 4096; peaks = realloc(peaks, pcap * sizeof(Peak)); }
            peaks[npeaks++] = best[i];
        }
    }
    free(mag);

    /* pairing — mirrors af_afingerprint emit_landmarks */
    int out_n = 0;
    for (int i = 0; i < npeaks && out_n < maxout; i++) {
        Peak *a = &peaks[i]; int paired = 0;
        for (int j = i + 1; j < npeaks && paired < FANOUT; j++) {
            Peak *b = &peaks[j];
            int dt = b->frame - a->frame;
            if (dt <= 0) continue;
            if (dt > FAN_FRAMES) break;
            if (abs(b->bin - a->bin) > FREQ_DELTA) continue;
            uint32_t hash = (((uint32_t)(a->bin & 0x3FF)) << 22) |
                            (((uint32_t)(b->bin & 0x3FF)) << 12) |
                            ((uint32_t)(dt & 0xFFF));
            if (out_n < maxout) { out[2*out_n] = hash; out[2*out_n+1] = (uint32_t)a->frame; out_n++; }
            paired++;
        }
    }
    free(peaks);
    return out_n;
}

#ifdef AFP_MAIN
#include <stdio.h>
int main(void)
{
    /* read raw float32-LE mono @11025 from stdin */
    size_t cap = 1 << 20, n = 0; float *pcm = malloc(cap * sizeof(float));
    size_t r;
    while ((r = fread(pcm + n, sizeof(float), cap - n, stdin)) > 0) {
        n += r;
        if (n == cap) { cap *= 2; pcm = realloc(pcm, cap * sizeof(float)); }
    }
    int maxout = (int)n;               /* generous upper bound */
    uint32_t *out = malloc((size_t)maxout * 2 * sizeof(uint32_t));
    int k = afp_fingerprint(pcm, (int)n, out, maxout);
    for (int i = 0; i < k; i++)
        printf("{\"frame\":%u,\"hash\":%u}\n", out[2*i+1], out[2*i]);
    return 0;
}
#endif
