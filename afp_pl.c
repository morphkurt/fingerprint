/*
 * afp_pl - (f1,f2)-keyed inverted index with posting lists for the fingerprint DB.
 *
 *   afp_pl build  <db>                       build 'postings' from 'fingerprints'
 *   afp_pl lookup <db> <jsonl|-> [hopsec] [dt_tol]
 *
 * Posting-list layout: key = (f1<<10 | f2); value = packed list of postings,
 * each 10 bytes = track_id(u32) + dt(u16) + offset(u32). At lookup, each query
 * landmark fetches its (f1,f2) bucket in ONE row read, keeps postings whose dt
 * is within dt_tol of the query's dt, and votes on (track, offset - qoffset).
 *
 * dt_tol = 0 reproduces exact-hash behaviour; dt_tol > 0 gives graceful dt /
 * tempo slack. Source fields come straight from the existing hash:
 *   f1 = (hash>>22)&1023,  f2 = (hash>>12)&1023,  dt = hash&4095.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <math.h>
#include <sqlite3.h>

#define POST_SZ 10   /* track_id(4) + dt(2) + offset(4) */

static void put_posting(uint8_t *p, uint32_t tid, uint16_t dt, uint32_t off)
{
    memcpy(p,   &tid, 4);
    memcpy(p+4, &dt,  2);
    memcpy(p+6, &off, 4);
}

/* Hot-hash prune, applied at build time so the posting-list is born lean.
 * key = hash>>12 = (f1<<10)|f2.  Dropped:
 *   bass   - f1<8 or f2<8          (dominant low-freq buckets, ~3.3% of rows)
 *   octave - |f2 - 2*f1| <= 1      (harmonic doublings, non-discriminative)
 * MUST stay identical to the ingest-side guard in afp_db.c (is_hot_hash). */
static inline int key_is_hot(int64_t key)
{
    int f1 = (int)((key >> 10) & 0x3FF);
    int f2 = (int)(key & 0x3FF);
    if (f1 < 8 || f2 < 8) return 1;
    int d = f2 - 2 * f1; if (d < 0) d = -d;
    return d <= 1;
}

static int cmd_build(sqlite3 *db)
{
    sqlite3_stmt *sel, *ins;
    int64_t cur_key = -1;
    int have = 0;
    uint8_t *buf = NULL;
    size_t cap = 0, len = 0;
    long keys = 0, posts = 0, pruned = 0;

    /* dst gets its own postings + a copy of the source tracks dimension table.
     * Every name is schema-qualified (main. = dst, src. = attached source) so
     * an unqualified DROP can NEVER resolve to the source and delete it. */
    sqlite3_exec(db, "DROP TABLE IF EXISTS main.postings;", 0, 0, 0);
    sqlite3_exec(db, "CREATE TABLE main.postings(key INTEGER PRIMARY KEY, data BLOB NOT NULL);", 0, 0, 0);
    sqlite3_exec(db, "DROP TABLE IF EXISTS main.tracks;", 0, 0, 0);
    sqlite3_exec(db, "CREATE TABLE main.tracks AS SELECT * FROM src.tracks;", 0, 0, 0);
    sqlite3_exec(db, "BEGIN;", 0, 0, 0);

    /* ORDER BY hash uses idx_fp_hash (no temp sort); since hash = key<<12 | dt,
     * rows arrive grouped by key already. Read-only from the attached source. */
    sqlite3_prepare_v2(db, "SELECT hash, track_id, offset FROM src.fingerprints ORDER BY hash;", -1, &sel, 0);
    sqlite3_prepare_v2(db, "INSERT INTO main.postings(key,data) VALUES(?,?);", -1, &ins, 0);

    while (sqlite3_step(sel) == SQLITE_ROW) {
        int64_t h   = sqlite3_column_int64(sel, 0);
        uint32_t tid= (uint32_t)sqlite3_column_int64(sel, 1);
        uint32_t off= (uint32_t)sqlite3_column_int64(sel, 2);
        int64_t key = h >> 12;
        uint16_t dt = (uint16_t)(h & 4095);

        if (key_is_hot(key)) { pruned++; continue; }   /* prune bass/octave as we build */

        if (have && key != cur_key) {
            sqlite3_bind_int64(ins, 1, cur_key);
            sqlite3_bind_blob(ins, 2, buf, len, SQLITE_STATIC);
            sqlite3_step(ins); sqlite3_reset(ins);
            keys++; len = 0;
        }
        cur_key = key; have = 1;
        if (len + POST_SZ > cap) { cap = cap ? cap * 2 : 1 << 16; buf = realloc(buf, cap); }
        put_posting(buf + len, tid, dt, off);
        len += POST_SZ; posts++;
    }
    if (have) {
        sqlite3_bind_int64(ins, 1, cur_key);
        sqlite3_bind_blob(ins, 2, buf, len, SQLITE_STATIC);
        sqlite3_step(ins); sqlite3_reset(ins);
        keys++;
    }
    sqlite3_finalize(sel); sqlite3_finalize(ins);
    sqlite3_exec(db, "COMMIT;", 0, 0, 0);
    free(buf);
    fprintf(stderr, "built %ld keys / %ld postings (pruned %ld hot rows)\n", keys, posts, pruned);
    return 0;
}

/* ---- query-side (mirrors afp_db) ---- */
static int field_u(const char *line, const char *k, uint64_t *out)
{
    char pat[32]; const char *p;
    snprintf(pat, sizeof(pat), "\"%s\":", k);
    if (!(p = strstr(line, pat))) return -1;
    *out = strtoull(p + strlen(pat), NULL, 10);
    return 0;
}

typedef struct { int64_t track_id, delta; } Match;
static int cmp_match(const void *a, const void *b)
{
    const Match *x = a, *y = b;
    if (x->track_id != y->track_id) return x->track_id < y->track_id ? -1 : 1;
    if (x->delta    != y->delta)    return x->delta    < y->delta    ? -1 : 1;
    return 0;
}

static int cmd_lookup(sqlite3 *db, const char *path, double hop, int dt_tol)
{
    FILE *fp = strcmp(path, "-") ? fopen(path, "r") : stdin;
    sqlite3_stmt *q;
    char line[512];
    Match *m = NULL; size_t n = 0, cap = 0;

    if (!fp) { perror(path); return 1; }
    sqlite3_prepare_v2(db, "SELECT data FROM postings WHERE key=?", -1, &q, 0);

    while (fgets(line, sizeof(line), fp)) {
        uint64_t hash, frame;
        if (field_u(line, "hash", &hash) < 0 || field_u(line, "frame", &frame) < 0) continue;
        int64_t key = (int64_t)(hash >> 12);
        int dt_q = (int)(hash & 4095);

        sqlite3_bind_int64(q, 1, key);
        if (sqlite3_step(q) == SQLITE_ROW) {
            const uint8_t *d = sqlite3_column_blob(q, 0);
            int bytes = sqlite3_column_bytes(q, 0);
            for (int i = 0; i + POST_SZ <= bytes; i += POST_SZ) {
                uint32_t tid, off; uint16_t dt;
                memcpy(&tid, d+i, 4); memcpy(&dt, d+i+4, 2); memcpy(&off, d+i+6, 4);
                if (abs((int)dt - dt_q) > dt_tol) continue;      /* dt gate */
                if (n == cap) { cap = cap ? cap*2 : 1<<16; m = realloc(m, cap*sizeof(*m)); }
                m[n].track_id = tid;
                m[n].delta    = (int64_t)off - (int64_t)frame;
                n++;
            }
        }
        sqlite3_reset(q);
    }
    sqlite3_finalize(q);
    if (fp != stdin) fclose(fp);

    if (!n) { printf("no confident match (0 landmarks hit)\n"); free(m); return 0; }
    qsort(m, n, sizeof(*m), cmp_match);

    /* pass 1: tallest (track,delta) run overall */
    size_t best_len = 0, run = 1, best_i = 0;
    for (size_t i = 1; i <= n; i++) {
        if (i < n && m[i].track_id == m[i-1].track_id && m[i].delta == m[i-1].delta) run++;
        else { if (run > best_len) { best_len = run; best_i = i - run; } run = 1; }
    }
    int64_t best_track = m[best_i].track_id;

    /* pass 2: tallest run belonging to a DIFFERENT track (runner-up) */
    size_t second_len = 0; run = 1;
    for (size_t i = 1; i <= n; i++) {
        if (i < n && m[i].track_id == m[i-1].track_id && m[i].delta == m[i-1].delta) run++;
        else { if (m[i-1].track_id != best_track && run > second_len) second_len = run; run = 1; }
    }

    /* confidence gate (mirrors afp_db): vote floor + 2x margin over runner-up */
    long minv = 20; { const char *e = getenv("AFP_MINVOTES"); if (e && atoi(e) > 0) minv = atoi(e); }
    if ((long)best_len < minv || !(second_len == 0 || (double)best_len >= 2.0 * second_len)) {
        printf("no confident match (best was track #%lld with only %zu votes, runner-up %zu)\n",
               (long long)best_track, best_len, second_len);
        free(m); return 0;
    }
    sqlite3_stmt *t; const char *name = "?";
    sqlite3_prepare_v2(db, "SELECT title FROM tracks WHERE id=?", -1, &t, 0);
    sqlite3_bind_int64(t, 1, m[best_i].track_id);
    if (sqlite3_step(t) == SQLITE_ROW) name = (const char*)sqlite3_column_text(t, 0);
    printf("best match: track #%lld \"%s\"  votes=%zu  total_hits=%zu  delta=%lld hops",
           (long long)m[best_i].track_id, name, best_len, n, (long long)m[best_i].delta);
    if (hop > 0) printf("  offset=%.2fs", m[best_i].delta * hop);
    putchar('\n');
    sqlite3_finalize(t);
    free(m);
    return 0;
}

/* tempo-robust match: scan tempo factors r; for each, gate postings by
 * dt_db ≈ r·dt_q, rescale the query offset by r, and vote on the constant
 * delta. The r giving the tallest spike is the detected tempo. */
typedef struct { int64_t key; int dt; int64_t off; } QL;

static int cmd_tmatch(sqlite3 *db, const char *path, double hop)
{
    FILE *fp = strcmp(path, "-") ? fopen(path, "r") : stdin;
    QL *ql = NULL; size_t qn = 0, qcap = 0; char line[512];
    if (!fp) { perror(path); return 1; }
    while (fgets(line, sizeof line, fp)) {
        uint64_t hash, frame;
        if (field_u(line, "hash", &hash) < 0 || field_u(line, "frame", &frame) < 0) continue;
        if (qn == qcap) { qcap = qcap ? qcap*2 : 4096; ql = realloc(ql, qcap*sizeof(*ql)); }
        ql[qn].key = (int64_t)(hash >> 12);
        ql[qn].dt  = (int)(hash & 4095);
        ql[qn].off = (int64_t)frame;
        qn++;
    }
    if (fp != stdin) fclose(fp);
    if (!qn) { printf("no match (0 landmarks)\n"); free(ql); return 0; }

    sqlite3_stmt *q;
    sqlite3_prepare_v2(db, "SELECT data FROM postings WHERE key=?", -1, &q, 0);

    const double DT_TOL = 1.5;   /* dt_db within ~1 frame of r·dt_q      */
    const int    W      = 4;     /* delta bin (frames) to absorb rounding */
    long  best_votes = 0; double best_r = 1.0; int64_t best_track = -1;
    Match *m = NULL; size_t mcap = 0;

    for (int gi = -12; gi <= 12; gi++) {          /* r = 0.88 .. 1.12, step 1% */
        double r = 1.0 + gi * 0.01;
        size_t mn = 0;
        for (size_t i = 0; i < qn; i++) {
            sqlite3_bind_int64(q, 1, ql[i].key);
            if (sqlite3_step(q) == SQLITE_ROW) {
                const uint8_t *d = sqlite3_column_blob(q, 0);
                int bytes = sqlite3_column_bytes(q, 0);
                for (int b = 0; b + POST_SZ <= bytes; b += POST_SZ) {
                    uint32_t tid, off; uint16_t dt;
                    memcpy(&tid, d+b, 4); memcpy(&dt, d+b+4, 2); memcpy(&off, d+b+6, 4);
                    if (fabs((double)dt - r * ql[i].dt) > DT_TOL) continue;
                    long delta = (long)off - lround(r * (double)ql[i].off);
                    if (mn == mcap) { mcap = mcap ? mcap*2 : 1<<16; m = realloc(m, mcap*sizeof(*m)); }
                    m[mn].track_id = tid;
                    m[mn].delta    = (long)floor((double)delta / W);  /* binned */
                    mn++;
                }
            }
            sqlite3_reset(q);
        }
        if (!mn) continue;
        qsort(m, mn, sizeof(*m), cmp_match);
        size_t run = 1, bl = 0, bi = 0;
        for (size_t i = 1; i <= mn; i++) {
            if (i < mn && m[i].track_id == m[i-1].track_id && m[i].delta == m[i-1].delta) run++;
            else { if (run > bl) { bl = run; bi = i - run; } run = 1; }
        }
        if ((long)bl > best_votes) { best_votes = bl; best_r = r; best_track = m[bi].track_id; }
    }
    sqlite3_finalize(q);

    const char *name = "?"; sqlite3_stmt *t;
    sqlite3_prepare_v2(db, "SELECT title FROM tracks WHERE id=?", -1, &t, 0);
    sqlite3_bind_int64(t, 1, best_track);
    if (sqlite3_step(t) == SQLITE_ROW) name = (const char*)sqlite3_column_text(t, 0);
    if (!name) name = "?";

    const char *mv = getenv("AFP_MINVOTES");
    long min_votes = mv ? strtol(mv, NULL, 10) : 20;
    if (best_votes < min_votes) {
        printf("no confident match (best was track #%lld \"%s\" with only %ld votes)\n",
               (long long)best_track, name, best_votes);
    } else {
        printf("best match: track #%lld \"%s\"  votes=%ld  tempo=%+.0f%%\n",
               (long long)best_track, name, best_votes, (best_r - 1.0) * 100);
    }
    sqlite3_finalize(t);
    free(m); free(ql);
    return 0;
}

int main(int argc, char **argv)
{
    sqlite3 *db; int rc;
    if (argc < 4) {
        fprintf(stderr, "usage:\n"
                        "  %s build  <src.db> <dst.db>          (reads src read-only)\n"
                        "  %s lookup <dst.db> <jsonl|-> [hopsec] [dt_tol]\n", argv[0], argv[0]);
        return 2;
    }

    if (!strcmp(argv[1], "build") && argc == 4) {
        char att[2048];
        if (sqlite3_open(argv[3], &db) != SQLITE_OK) { fprintf(stderr, "open dst: %s\n", sqlite3_errmsg(db)); return 1; }
        snprintf(att, sizeof(att), "ATTACH DATABASE '%s' AS src;", argv[2]);
        if (sqlite3_exec(db, att, 0, 0, 0) != SQLITE_OK) { fprintf(stderr, "attach src: %s\n", sqlite3_errmsg(db)); return 1; }
        rc = cmd_build(db);
    } else if (!strcmp(argv[1], "lookup") && argc >= 4) {
        if (sqlite3_open(argv[2], &db) != SQLITE_OK) { fprintf(stderr, "open: %s\n", sqlite3_errmsg(db)); return 1; }
        rc = cmd_lookup(db, argv[3], argc > 4 ? atof(argv[4]) : 0.0, argc > 5 ? atoi(argv[5]) : 0);
    } else if (!strcmp(argv[1], "tmatch") && argc >= 4) {
        if (sqlite3_open(argv[2], &db) != SQLITE_OK) { fprintf(stderr, "open: %s\n", sqlite3_errmsg(db)); return 1; }
        rc = cmd_tmatch(db, argv[3], argc > 4 ? atof(argv[4]) : 0.0);
    } else { fprintf(stderr, "bad args\n"); rc = 2; }

    sqlite3_close(db);
    return rc;
}
