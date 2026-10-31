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
 * Chromagram filter.
 *
 * Overlapped STFT (av_tx), with each frame's magnitude spectrum folded into a
 * 12-bin pitch-class (chroma) vector. Vectors are averaged over a short block,
 * L2-normalised, and emitted as JSONL. Unlike af_afingerprint, chroma discards
 * timbre and octave, so it is suited to comparing different performances of the
 * same piece (cover/version matching) rather than the same recording. Audio is
 * passed through unmodified.
 */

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

#define NCHROMA 12

typedef struct AChromaContext {
    const AVClass *class;

    /* options */
    char *filename;
    int   win_size;
    float overlap;
    int   sample_rate;
    int   avg;              /* STFT frames averaged per emitted vector */
    float fmin, fmax;       /* frequency range folded into chroma      */

    /* derived */
    int   hop;
    int   nbins;
    int  *bin_pc;           /* bin -> pitch class, or -1 to skip */

    /* dsp */
    AVTXContext    *tx;
    av_tx_fn        tx_fn;
    float          *window;
    float          *tx_in;
    AVComplexFloat *tx_out;
    float          *peek_buf;
    AVAudioFifo    *fifo;

    /* accumulation */
    double          acc[NCHROMA];
    int             acc_frames;    /* frames in the current block    */
    int64_t         block_start;   /* STFT hop index of block start  */
    int64_t         n_pushed;

    AVIOContext    *avio;
} AChromaContext;

#define OFFSET(x) offsetof(AChromaContext, x)
#define FLAGS AV_OPT_FLAG_AUDIO_PARAM | AV_OPT_FLAG_FILTERING_PARAM

static const AVOption achroma_options[] = {
    { "filename", "JSONL output file or avio URL", OFFSET(filename), AV_OPT_TYPE_STRING, { .str = NULL }, 0, 0, FLAGS },
    { "file",     "JSONL output file or avio URL", OFFSET(filename), AV_OPT_TYPE_STRING, { .str = NULL }, 0, 0, FLAGS },
    { "size",     "STFT window size in samples",   OFFSET(win_size), AV_OPT_TYPE_INT,    { .i64 = 4096 }, 512, 32768, FLAGS },
    { "overlap",  "window overlap fraction",       OFFSET(overlap),  AV_OPT_TYPE_FLOAT,  { .dbl = 0.5 },  0.0, 0.95, FLAGS },
    { "rate",     "forced analysis sample rate",   OFFSET(sample_rate), AV_OPT_TYPE_INT, { .i64 = 22050 }, 4000, 192000, FLAGS },
    { "avg",      "STFT frames per emitted vector", OFFSET(avg),     AV_OPT_TYPE_INT,    { .i64 = 5 },    1, 1000, FLAGS },
    { "fmin",     "lowest folded frequency (Hz)",  OFFSET(fmin),     AV_OPT_TYPE_FLOAT,  { .dbl = 55.0 },  10.0, 10000.0, FLAGS },
    { "fmax",     "highest folded frequency (Hz)", OFFSET(fmax),     AV_OPT_TYPE_FLOAT,  { .dbl = 5000.0 }, 20.0, 20000.0, FLAGS },
    { NULL }
};

AVFILTER_DEFINE_CLASS(achroma);

static int query_formats(const AVFilterContext *ctx,
                         AVFilterFormatsConfig **cfg_in,
                         AVFilterFormatsConfig **cfg_out)
{
    const AChromaContext *s = ctx->priv;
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
    AChromaContext *s = ctx->priv;
    int ret;

    if (!s->filename) {
        av_log(ctx, AV_LOG_ERROR, "A 'filename' must be set.\n");
        return AVERROR(EINVAL);
    }
    ret = avio_open(&s->avio, s->filename, AVIO_FLAG_WRITE);
    if (ret < 0) {
        av_log(ctx, AV_LOG_ERROR, "Cannot open '%s': %s\n",
               s->filename, av_err2str(ret));
        return ret;
    }
    return 0;
}

static av_cold int config_input(AVFilterLink *inlink)
{
    AVFilterContext *ctx = inlink->dst;
    AChromaContext *s = ctx->priv;
    float scale = 1.0f;
    int ret;

    s->hop         = FFMAX(1, (int)lrintf(s->win_size * (1.0f - s->overlap)));
    s->nbins       = s->win_size / 2 + 1;
    s->block_start = 0;
    s->acc_frames  = 0;
    s->n_pushed    = 0;
    memset(s->acc, 0, sizeof(s->acc));

    ret = av_tx_init(&s->tx, &s->tx_fn, AV_TX_FLOAT_RDFT, 0,
                     s->win_size, &scale, 0);
    if (ret < 0)
        return ret;

    s->window   = av_malloc_array(s->win_size, sizeof(*s->window));
    s->tx_in    = av_malloc_array(s->win_size, sizeof(*s->tx_in));
    s->tx_out   = av_malloc_array(s->nbins,    sizeof(*s->tx_out));
    s->peek_buf = av_malloc_array(s->win_size, sizeof(*s->peek_buf));
    s->bin_pc   = av_malloc_array(s->nbins,    sizeof(*s->bin_pc));
    if (!s->window || !s->tx_in || !s->tx_out || !s->peek_buf || !s->bin_pc)
        return AVERROR(ENOMEM);

    for (int n = 0; n < s->win_size; n++)
        s->window[n] = 0.5f * (1.0f - cosf(2.0f * M_PI * n / (s->win_size - 1)));

    /* map each bin to a pitch class (C = 0), or -1 if outside [fmin,fmax] */
    for (int b = 0; b < s->nbins; b++) {
        double f = (double)b * s->sample_rate / s->win_size;
        if (f < s->fmin || f > s->fmax) {
            s->bin_pc[b] = -1;
        } else {
            int midi = (int)lround(69.0 + 12.0 * log2(f / 440.0));
            s->bin_pc[b] = ((midi % 12) + 12) % 12;
        }
    }

    s->fifo = av_audio_fifo_alloc(inlink->format, 1, s->win_size);
    if (!s->fifo)
        return AVERROR(ENOMEM);
    return 0;
}

static void emit_block(AChromaContext *s)
{
    double norm = 0.0;
    double t = (double)s->block_start * s->hop / s->sample_rate;

    for (int k = 0; k < NCHROMA; k++)
        norm += s->acc[k] * s->acc[k];
    norm = sqrt(norm);
    if (norm <= 0.0)
        norm = 1.0;

    avio_printf(s->avio, "{\"t\":%.3f,\"c\":[", t);
    for (int k = 0; k < NCHROMA; k++)
        avio_printf(s->avio, k ? ",%.5f" : "%.5f", s->acc[k] / norm);
    avio_printf(s->avio, "]}\n");

    memset(s->acc, 0, sizeof(s->acc));
    s->acc_frames = 0;
}

static int process_window(AChromaContext *s)
{
    void *data[1] = { s->peek_buf };
    int ret;

    ret = av_audio_fifo_peek(s->fifo, data, s->win_size);
    if (ret < s->win_size)
        return AVERROR(EAGAIN);

    for (int n = 0; n < s->win_size; n++)
        s->tx_in[n] = s->peek_buf[n] * s->window[n];
    s->tx_fn(s->tx, s->tx_out, s->tx_in, sizeof(float));

    if (s->acc_frames == 0)
        s->block_start = s->n_pushed;

    for (int b = 1; b < s->nbins; b++) {
        const int pc = s->bin_pc[b];
        if (pc < 0)
            continue;
        const float re = s->tx_out[b].re, im = s->tx_out[b].im;
        s->acc[pc] += sqrt((double)re * re + (double)im * im);
    }
    s->acc_frames++;
    s->n_pushed++;

    if (s->acc_frames >= s->avg)
        emit_block(s);

    av_audio_fifo_drain(s->fifo, s->hop);
    return 0;
}

static int filter_frame(AVFilterLink *inlink, AVFrame *in)
{
    AVFilterContext *ctx = inlink->dst;
    AChromaContext *s = ctx->priv;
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

static av_cold void uninit(AVFilterContext *ctx)
{
    AChromaContext *s = ctx->priv;

    if (s->fifo) {
        while (av_audio_fifo_size(s->fifo) >= s->win_size)
            if (process_window(s) < 0)
                break;
    }
    if (s->avio) {
        if (s->acc_frames > 0)
            emit_block(s);
        avio_flush(s->avio);
        avio_closep(&s->avio);
    }

    av_tx_uninit(&s->tx);
    av_freep(&s->window);
    av_freep(&s->tx_in);
    av_freep(&s->tx_out);
    av_freep(&s->peek_buf);
    av_freep(&s->bin_pc);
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

const FFFilter ff_af_achroma = {
    .p.name        = "achroma",
    .p.description = NULL_IF_CONFIG_SMALL("Emit a normalised 12-bin chromagram as JSONL."),
    .p.priv_class  = &achroma_class,
    .priv_size     = sizeof(AChromaContext),
    .init          = init,
    .uninit        = uninit,
    FILTER_INPUTS(inputs),
    FILTER_OUTPUTS(ff_audio_default_filterpad),
    FILTER_QUERY_FUNC2(query_formats),
};
