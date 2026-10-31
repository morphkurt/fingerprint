/*
 * chroma_match - cover/version matching over af_achroma JSONL chromagrams.
 *
 *   chroma_match <query.jsonl> <ref1.jsonl> [ref2.jsonl ...]
 *
 * For each reference, the shorter of (query, reference) is treated as a pattern
 * and located inside the longer one via subsequence DTW with a per-cell cosine
 * distance. All 12 circular transpositions of the pattern are tried (key
 * invariance) and the best is kept. Results are printed sorted by similarity.
 *
 * This is deliberately a different pipeline from the hash fingerprinter: it
 * targets "same song, different performance", which exact-hash matching cannot
 * do. Treat the scores as relative rankings, not calibrated probabilities.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>

#define NCHROMA 12

typedef struct { float v[NCHROMA]; } Vec;

typedef struct { Vec *v; int n; } Seq;

static int load_seq(const char *path, Seq *s)
{
    FILE *fp = fopen(path, "r");
    char *line = NULL;
    size_t cap = 0;
    int n = 0, alloc = 0;
    Vec *v = NULL;

    if (!fp) { perror(path); return -1; }

    while (getline(&line, &cap, fp) > 0) {
        char *p = strstr(line, "\"c\":[");
        if (!p) continue;
        p += 5;
        Vec cur;
        double norm = 0.0;
        int k;
        for (k = 0; k < NCHROMA; k++) {
            char *end;
            double d = strtod(p, &end);
            if (end == p) break;
            cur.v[k] = (float)d;
            norm += d * d;
            p = end;
            while (*p == ',' || *p == ' ') p++;
        }
        if (k != NCHROMA) continue;
        norm = sqrt(norm);
        if (norm > 0.0)
            for (k = 0; k < NCHROMA; k++) cur.v[k] /= norm;   /* re-normalise */
        if (n == alloc) {
            alloc = alloc ? alloc * 2 : 1024;
            v = realloc(v, alloc * sizeof(*v));
        }
        v[n++] = cur;
    }
    free(line);
    fclose(fp);
    s->v = v; s->n = n;
    return n > 0 ? 0 : -1;
}

/* cosine similarity between a transposed A-vector and a B-vector (both
 * L2-normalised, chroma >= 0, so the result is in [0,1]) */
static inline double csim(const Vec *a, int shift, const Vec *b)
{
    double dot = 0.0;
    for (int k = 0; k < NCHROMA; k++)
        dot += a->v[(k + shift) % NCHROMA] * b->v[k];
    return dot;
}

static int cmp_double(const void *a, const void *b)
{
    double x = *(const double*)a, y = *(const double*)b;
    return x < y ? -1 : x > y ? 1 : 0;
}

/*
 * Qmax-style cover similarity (after Serrà et al.).
 *
 * Build the cross-similarity matrix between A (transposed by `shift`) and B,
 * binarise it by keeping only the top `keep` fraction of pairs (a cross-
 * recurrence plot), then score the longest diagonally-consistent alignment
 * with an affine gap model. Unrelated pieces produce only short diagonals;
 * genuine versions produce long ones, so the max accumulated value separates
 * them far better than average DTW cost. Returned score is normalised by the
 * shorter sequence length.
 */
#define GAP_ONSET 1.5
#define GAP_EXT   0.3

static double qmax(const Seq *A, const Seq *B, int shift, double keep)
{
    const int m = A->n, n = B->n;
    double *S  = malloc((size_t)m * n * sizeof(double));
    double *vals = malloc((size_t)m * n * sizeof(double));
    double *Qp = calloc(n + 2, sizeof(double));   /* Q[i-1][*], offset by +2 */
    double *Qpp= calloc(n + 2, sizeof(double));   /* Q[i-2][*]               */
    double *Qc = calloc(n + 2, sizeof(double));   /* Q[i][*]                 */
    double best = 0.0, tau;

    for (int i = 0; i < m; i++)
        for (int j = 0; j < n; j++)
            vals[i*n + j] = S[i*n + j] = csim(&A->v[i], shift, &B->v[j]);

    /* threshold = (1-keep) quantile of all similarities */
    qsort(vals, (size_t)m * n, sizeof(double), cmp_double);
    {
        long idx = (long)((1.0 - keep) * (m * n - 1));
        if (idx < 0) idx = 0;
        tau = vals[idx];
    }

    for (int i = 0; i < m; i++) {
        for (int j = 0; j < n; j++) {
            int match = S[i*n + j] >= tau;
            /* predecessors along the three allowed slopes (1,1),(2,1),(1,2),
             * indices shifted by +2 so i-2 / j-2 stay in-bounds */
            double d11 = Qp [j + 1];
            double d21 = Qpp[j + 1];
            double d12 = Qp [j + 0];
            double q;
            if (match) {
                double mx = d11 > d21 ? d11 : d21;
                if (d12 > mx) mx = d12;
                q = mx + 1.0;
            } else {
                double a = d11 - GAP_ONSET;
                double b = d21 - GAP_EXT;
                double c = d12 - GAP_EXT;
                double mx = a > b ? a : b;
                if (c > mx) mx = c;
                q = mx > 0.0 ? mx : 0.0;
            }
            Qc[j + 2] = q;
            if (q > best) best = q;
        }
        double *t = Qpp; Qpp = Qp; Qp = Qc; Qc = t;
        for (int j = 0; j < n + 2; j++) Qc[j] = 0.0;
    }

    free(S); free(vals); free(Qp); free(Qpp); free(Qc);
    return best / (m < n ? m : n);         /* normalise by shorter length */
}

typedef struct { const char *name; double sim; int shift; } Result;

static int cmp_res(const void *a, const void *b)
{
    double x = ((const Result*)a)->sim, y = ((const Result*)b)->sim;
    return x < y ? 1 : x > y ? -1 : 0;     /* descending similarity */
}

int main(int argc, char **argv)
{
    if (argc < 3) {
        fprintf(stderr, "usage: %s <query.jsonl> <ref1.jsonl> [ref2 ...]\n", argv[0]);
        return 2;
    }

    Seq q;
    if (load_seq(argv[1], &q) < 0) { fprintf(stderr, "empty query\n"); return 1; }

    int nref = argc - 2;
    Result *res = calloc(nref, sizeof(*res));

    for (int r = 0; r < nref; r++) {
        Seq ref;
        res[r].name = argv[2 + r];
        res[r].sim  = 0.0;
        if (load_seq(argv[2 + r], &ref) < 0)
            continue;

        double best = 0.0; int best_shift = 0;
        for (int sh = 0; sh < NCHROMA; sh++) {
            double c = qmax(&q, &ref, sh, 0.10);   /* keep top 10% of pairs */
            if (c > best) { best = c; best_shift = sh; }
        }
        res[r].sim   = best;
        res[r].shift = best_shift;
        free(ref.v);
    }

    qsort(res, nref, sizeof(*res), cmp_res);
    printf("query: %s  (%d frames)\n", argv[1], q.n);
    for (int r = 0; r < nref; r++)
        printf("  sim=%.4f  transpose=%+d  %s\n",
               res[r].sim, res[r].shift, res[r].name);

    free(res); free(q.v);
    return 0;
}
