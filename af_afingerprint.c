/*
 * Copyright (c) 2026 Damitha Gunawardena
 *
 * This file is part of FFmpeg.
 *
 * FFmpeg is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License as published by the Free Software Foundation; either
 * version 2.1 of the License, or (at your option) any later version.
 *
 * FFmpeg is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
 * Lesser General Public License for more details.
 *
 * You should have received a copy of the GNU Lesser General Public
 * License along with FFmpeg; if not, write to the Free Software
 * Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA
 */

/**
 * @file
 * Audio fingerprinting filter.
 *
 * Computes a Shazam-style spectral "constellation": an overlapped STFT is
 * peak-picked in a 2-D time/frequency neighbourhood, and each anchor peak is
 * paired with a handful of peaks in a forward target zone. Every pair is
 * packed into a 32-bit landmark hash (f1, f2, dt) and emitted, together with
 * its anchor timestamp, as one JSON object per line (JSONL) to a file or
 * avio URL. Audio is passed through unmodified.
 */

#include "libavutil/avstring.h"
#include "libavutil/channel_layout.h"
#include "libavutil/mem.h"
#include "libavutil/opt.h"
#include "libavutil/tx.h"
#include "libavutil/audio_fifo.h"
#include "libavformat/avio.h"

#include "audio.h"
#include "avfilter.h"
#include "filters.h"
#include "formats.h"

/* Peak-picking neighbourhood (half-widths) and pairing geometry. */
#define NB_TIME      3      /* +/- frames for 2-D local-max test        */
#define NB_FREQ      8      /* +/- bins  for 2-D local-max test         */
#define FAN_FRAMES   40     /* target zone depth, in STFT hops          */
#define FREQ_DELTA   80     /* max |f2 - f1| in bins for a pair         */
#define NOISE_FACTOR 3.0f   /* peak must exceed this * neighbourhood avg */

typedef struct Peak {
    int   frame;            /* absolute STFT hop index */
    int   bin;              /* frequency bin           */
    float mag;              /* spectral power          */
} Peak;

typedef struct AudioFingerprintContext {
    const AVClass *class;

    /* options */
    char *filename;
    int   win_size;         /* STFT length, samples                 */
    float overlap;          /* 0..1, hop = win_size * (1 - overlap) */
    int   sample_rate;      /* forced input rate                    */
    int   max_peaks;        /* max peaks kept per frame             */
    int   fanout;           /* max targets paired per anchor        */

    /* derived */
    int   hop;
    int   nbins;            /* win_size / 2 + 1 */
    int   ring;             /* 2 * NB_TIME + 1  */

    /* dsp */
    AVTXContext     *tx;
    av_tx_fn         tx_fn;
    float           *window;    /* Hann, win_size            */
    float           *tx_in;     /* windowed frame, win_size  */
    AVComplexFloat  *tx_out;    /* nbins                     */
    float           *mag;       /* ring * nbins power spectra */
    float           *peek_buf;  /* win_size, planar mono     */
    AVAudioFifo     *fifo;

    int64_t          n_pushed;  /* spectra pushed into the ring   */
    int64_t          next_center; /* next frame awaiting peak test */

    /* collected sparse peaks */
    Peak            *peaks;
    int              n_peaks;
    unsigned         peaks_alloc;

    /* output */
    AVIOContext     *avio;
} AudioFingerprintContext;

#define OFFSET(x) offsetof(AudioFingerprintContext, x)
#define FLAGS AV_OPT_FLAG_AUDIO_PARAM | AV_OPT_FLAG_FILTERING_PARAM

static const AVOption afingerprint_options[] = {
    { "filename", "JSONL output file or avio URL", OFFSET(filename), AV_OPT_TYPE_STRING, { .str = NULL }, 0, 0, FLAGS },
    { "file",     "JSONL output file or avio URL", OFFSET(filename), AV_OPT_TYPE_STRING, { .str = NULL }, 0, 0, FLAGS },
    { "size",     "STFT window size in samples",   OFFSET(win_size), AV_OPT_TYPE_INT,    { .i64 = 1024 }, 256, 16384, FLAGS },
    { "overlap",  "window overlap fraction",       OFFSET(overlap),  AV_OPT_TYPE_FLOAT,  { .dbl = 0.5 },  0.0, 0.95, FLAGS },
    { "rate",     "forced analysis sample rate",   OFFSET(sample_rate), AV_OPT_TYPE_INT, { .i64 = 11025 }, 2000, 192000, FLAGS },
    { "peaks",    "max peaks kept per frame",      OFFSET(max_peaks), AV_OPT_TYPE_INT,   { .i64 = 12 },   1, 128, FLAGS },
    { "fanout",   "max targets paired per anchor", OFFSET(fanout),   AV_OPT_TYPE_INT,    { .i64 = 5 },    1, 64,  FLAGS },
    { NULL }
};

AVFILTER_DEFINE_CLASS(afingerprint);

static int query_formats(const AVFilterContext *ctx,
                         AVFilterFormatsConfig **cfg_in,
                         AVFilterFormatsConfig **cfg_out)
{
    const AudioFingerprintContext *s = ctx->priv;
    static const enum AVSampleFormat sample_fmts[] = {
        AV_SAMPLE_FMT_FLTP, AV_SAMPLE_FMT_NONE
    };
    AVFilterChannelLayouts *layouts = NULL;
    AVFilterFormats *formats, *rates;
    int ret;

    formats = ff_make_format_list(sample_fmts);
    if (!formats)
        return AVERROR(ENOMEM);
    if ((ret = ff_set_common_formats2(ctx, cfg_in, cfg_out, formats)) < 0)
        return ret;

    if ((ret = ff_add_channel_layout(&layouts, &(AVChannelLayout)AV_CHANNEL_LAYOUT_MONO)) < 0)
        return ret;
    if ((ret = ff_set_common_channel_layouts2(ctx, cfg_in, cfg_out, layouts)) < 0)
        return ret;

    rates = ff_make_format_list((int[]){ s->sample_rate, -1 });
    if (!rates)
        return AVERROR(ENOMEM);
    return ff_set_common_samplerates2(ctx, cfg_in, cfg_out, rates);
}

static av_cold int init(AVFilterContext *ctx)
{
    AudioFingerprintContext *s = ctx->priv;
    int ret;

    if (!s->filename) {
        av_log(ctx, AV_LOG_ERROR, "A 'filename' must be set.\n");
        return AVERROR(EINVAL);
    }

    ret = avio_open(&s->avio, s->filename, AVIO_FLAG_WRITE);
    if (ret < 0) {
        av_log(ctx, AV_LOG_ERROR, "Cannot open '%s' for writing: %s\n",
               s->filename, av_err2str(ret));
        return ret;
    }
    return 0;
}

static av_cold int config_input(AVFilterLink *inlink)
{
    AVFilterContext *ctx = inlink->dst;
    AudioFingerprintContext *s = ctx->priv;
    float scale = 1.0f;
    int ret;

    s->hop   = FFMAX(1, (int)lrintf(s->win_size * (1.0f - s->overlap)));
    s->nbins = s->win_size / 2 + 1;
    s->ring  = 2 * NB_TIME + 1;
    s->next_center = 0;
    s->n_pushed    = 0;

    ret = av_tx_init(&s->tx, &s->tx_fn, AV_TX_FLOAT_RDFT, 0,
                     s->win_size, &scale, 0);
    if (ret < 0)
        return ret;

    s->window   = av_malloc_array(s->win_size, sizeof(*s->window));
    s->tx_in    = av_malloc_array(s->win_size, sizeof(*s->tx_in));
    s->tx_out   = av_malloc_array(s->nbins,    sizeof(*s->tx_out));
    s->mag      = av_calloc((size_t)s->ring * s->nbins, sizeof(*s->mag));
    s->peek_buf = av_malloc_array(s->win_size, sizeof(*s->peek_buf));
    if (!s->window || !s->tx_in || !s->tx_out || !s->mag || !s->peek_buf)
        return AVERROR(ENOMEM);

    for (int n = 0; n < s->win_size; n++)
        s->window[n] = 0.5f * (1.0f - cosf(2.0f * M_PI * n / (s->win_size - 1)));

    s->fifo = av_audio_fifo_alloc(inlink->format, 1, s->win_size);
    if (!s->fifo)
        return AVERROR(ENOMEM);

    return 0;
}

static int add_peak(AudioFingerprintContext *s, int frame, int bin, float mag)
{
    if (s->n_peaks >= s->peaks_alloc) {
        unsigned n = s->peaks_alloc ? s->peaks_alloc * 2 : 4096;
        Peak *tmp = av_realloc_array(s->peaks, n, sizeof(*s->peaks));
        if (!tmp)
            return AVERROR(ENOMEM);
        s->peaks = tmp;
        s->peaks_alloc = n;
    }
    s->peaks[s->n_peaks++] = (Peak){ .frame = frame, .bin = bin, .mag = mag };
    return 0;
}

/* Finalise peak picking for one STFT frame, whose full time neighbourhood is
 * guaranteed resident in the magnitude ring. */
static int detect_center(AudioFingerprintContext *s, int64_t center)
{
    const int   lo_t = FFMAX(0, (int)(center - NB_TIME));
    const int   hi_t = FFMIN((int)(s->n_pushed - 1), (int)(center + NB_TIME));
    const float *c   = s->mag + (size_t)(center % s->ring) * s->nbins;

    /* top-k selection by magnitude, k = max_peaks */
    Peak best[128];
    int  nbest = 0;
    const int k = FFMIN(s->max_peaks, 128);

    for (int b = 1; b < s->nbins - 1; b++) {
        const float v = c[b];
        float acc = 0.0f;
        int   cnt = 0, is_max = 1;

        for (int t = lo_t; t <= hi_t && is_max; t++) {
            const float *row = s->mag + (size_t)(t % s->ring) * s->nbins;
            const int bb0 = FFMAX(0, b - NB_FREQ);
            const int bb1 = FFMIN(s->nbins - 1, b + NB_FREQ);
            for (int bb = bb0; bb <= bb1; bb++) {
                acc += row[bb];
                cnt++;
                if (row[bb] > v) { is_max = 0; break; }
            }
        }
        if (!is_max || cnt == 0)
            continue;
        if (v <= NOISE_FACTOR * (acc / cnt))
            continue;

        /* keep the k strongest */
        if (nbest < k) {
            best[nbest++] = (Peak){ .frame = (int)center, .bin = b, .mag = v };
        } else {
            int wi = 0;
            for (int i = 1; i < nbest; i++)
                if (best[i].mag < best[wi].mag)
                    wi = i;
            if (v > best[wi].mag)
                best[wi] = (Peak){ .frame = (int)center, .bin = b, .mag = v };
        }
    }

    for (int i = 0; i < nbest; i++) {
        int ret = add_peak(s, best[i].frame, best[i].bin, best[i].mag);
        if (ret < 0)
            return ret;
    }
    return 0;
}

/* Run one windowed transform on the current FIFO head and push its spectrum. */
static int process_window(AudioFingerprintContext *s)
{
    void *data[1] = { s->peek_buf };
    int ret;
    float *row;

    ret = av_audio_fifo_peek(s->fifo, data, s->win_size);
    if (ret < s->win_size)
        return AVERROR(EAGAIN);

    for (int n = 0; n < s->win_size; n++)
        s->tx_in[n] = s->peek_buf[n] * s->window[n];

    s->tx_fn(s->tx, s->tx_out, s->tx_in, sizeof(float));

    row = s->mag + (size_t)(s->n_pushed % s->ring) * s->nbins;
    for (int b = 0; b < s->nbins; b++) {
        const float re = s->tx_out[b].re, im = s->tx_out[b].im;
        row[b] = re * re + im * im;
    }
    s->n_pushed++;

    /* finalise every frame whose +NB_TIME future is now present */
    while (s->next_center + NB_TIME <= s->n_pushed - 1) {
        if ((ret = detect_center(s, s->next_center)) < 0)
            return ret;
        s->next_center++;
    }

    av_audio_fifo_drain(s->fifo, s->hop);
    return 0;
}

static int filter_frame(AVFilterLink *inlink, AVFrame *in)
{
    AVFilterContext *ctx = inlink->dst;
    AudioFingerprintContext *s = ctx->priv;
    int ret;

    ret = av_audio_fifo_write(s->fifo, (void **)in->extended_data, in->nb_samples);
    if (ret < 0) {
        av_frame_free(&in);
        return ret;
    }

    while (av_audio_fifo_size(s->fifo) >= s->win_size) {
        ret = process_window(s);
        if (ret == AVERROR(EAGAIN))
            break;
        if (ret < 0) {
            av_frame_free(&in);
            return ret;
        }
    }

    return ff_filter_frame(ctx->outputs[0], in);
}

static inline uint32_t pack_hash(int f1, int f2, int dt)
{
    return (((uint32_t)(f1 & 0x3FF)) << 22) |
           (((uint32_t)(f2 & 0x3FF)) << 12) |
           ((uint32_t)(dt & 0xFFF));
}

/* Pair anchors with their forward target zone and emit JSONL. */
static void emit_landmarks(AudioFingerprintContext *s)
{
    const double t_per_frame = (double)s->hop / s->sample_rate;

    for (int i = 0; i < s->n_peaks; i++) {
        const Peak *a = &s->peaks[i];
        int paired = 0;

        for (int j = i + 1; j < s->n_peaks && paired < s->fanout; j++) {
            const Peak *b = &s->peaks[j];
            int dt = b->frame - a->frame;

            if (dt <= 0)
                continue;
            if (dt > FAN_FRAMES)
                break;                 /* peaks are frame-ordered */
            if (abs(b->bin - a->bin) > FREQ_DELTA)
                continue;

            avio_printf(s->avio,
                        "{\"t\":%.4f,\"frame\":%d,\"hash\":%u,"
                        "\"f1\":%d,\"f2\":%d,\"dt\":%d}\n",
                        a->frame * t_per_frame, a->frame,
                        pack_hash(a->bin, b->bin, dt),
                        a->bin, b->bin, dt);
            paired++;
        }
    }
}

static av_cold void uninit(AVFilterContext *ctx)
{
    AudioFingerprintContext *s = ctx->priv;

    /* drain any whole windows still buffered */
    if (s->fifo) {
        while (av_audio_fifo_size(s->fifo) >= s->win_size)
            if (process_window(s) < 0)
                break;
    }
    /* finalise the trailing frames with clamped neighbourhoods */
    while (s->tx && s->next_center < s->n_pushed) {
        if (detect_center(s, s->next_center) < 0)
            break;
        s->next_center++;
    }

    if (s->avio) {
        emit_landmarks(s);
        avio_flush(s->avio);
        avio_closep(&s->avio);
    }

    av_tx_uninit(&s->tx);
    av_freep(&s->window);
    av_freep(&s->tx_in);
    av_freep(&s->tx_out);
    av_freep(&s->mag);
    av_freep(&s->peek_buf);
    av_freep(&s->peaks);
    if (s->fifo)
        av_audio_fifo_free(s->fifo);
}

static const AVFilterPad inputs[] = {
    {
        .name         = "default",
        .type         = AVMEDIA_TYPE_AUDIO,
        .config_props = config_input,
        .filter_frame = filter_frame,
    },
};

const FFFilter ff_af_afingerprint = {
    .p.name        = "afingerprint",
    .p.description  = NULL_IF_CONFIG_SMALL("Emit a spectral-peak constellation fingerprint as JSONL."),
    .p.priv_class  = &afingerprint_class,
    .priv_size     = sizeof(AudioFingerprintContext),
    .init          = init,
    .uninit        = uninit,
    FILTER_INPUTS(inputs),
    FILTER_OUTPUTS(ff_audio_default_filterpad),
    FILTER_QUERY_FUNC2(query_formats),
};
