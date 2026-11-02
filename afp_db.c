/*
 * afp_db - SQLite ingest/lookup for af_afingerprint JSONL landmark streams.
 *
 *   afp_db ingest <db> <jsonl|-> <source> <video_id> <title>
 *   afp_db lookup <db> <jsonl|-> [hop_seconds]
 *
 * tracks are keyed by a UNIQUE video_id (youtube id, zophar path, local file
 * path, ...) so ingest is idempotent: re-ingesting a known video_id is a no-op
 * (content/id-level dedup). JSONL lines come from `-af afingerprint=...`; only
 * the "hash" and "frame" fields are consumed.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <sqlite3.h>

static const char *SCHEMA =
    "PRAGMA journal_mode=WAL;"
    "CREATE TABLE IF NOT EXISTS tracks("
    "  id       INTEGER PRIMARY KEY,"
    "  video_id TEXT UNIQUE,"
    "  title    TEXT,"
    "  source   TEXT);"
    "CREATE TABLE IF NOT EXISTS fingerprints("
    "  hash     INTEGER NOT NULL,"
    "  track_id INTEGER NOT NULL,"
    "  offset   INTEGER NOT NULL);"
    "CREATE INDEX IF NOT EXISTS idx_fp_hash ON fingerprints(hash);";

static int field_u(const char *line, const char *key, uint64_t *out)
{
    char pat[32]; const char *p;
    snprintf(pat, sizeof(pat), "\"%s\":", key);
    if (!(p = strstr(line, pat))) return -1;
    *out = strtoull(p + strlen(pat), NULL, 10);
    return 0;
}

/* Hot-hash guard — drop dominant/low-discriminative landmarks at ingest.
 * hash = (f1<<22)|(f2<<12)|dt.  MUST match afp_pl.c key_is_hot exactly. */
static inline int is_hot_hash(uint32_t hash)
{
    int f1 = (int)((hash >> 22) & 0x3FF);
    int f2 = (int)((hash >> 12) & 0x3FF);
    if (f1 < 8 || f2 < 8) return 1;
    int d = f2 - 2 * f1; if (d < 0) d = -d;
    return d <= 1;
}

static int parse_line(const char *line, uint32_t *hash, int64_t *frame)
{
    uint64_t h, f;
    if (field_u(line, "hash", &h) < 0 || field_u(line, "frame", &f) < 0) return -1;
    *hash = (uint32_t)h; *frame = (int64_t)f;
    return 0;
}

static int cmd_ingest(sqlite3 *db, const char *path, const char *source,
                      const char *video_id, const char *title)
{
    FILE *fp;
    sqlite3_stmt *ins = NULL, *t;
    char line[512];
    long count = 0;
    int64_t track_id;

    /* dedup: known video_id → skip entirely (no download already happened by
     * the enroller, but guard here too in case of direct re-ingest) */
    sqlite3_prepare_v2(db, "SELECT id FROM tracks WHERE video_id=?", -1, &t, NULL);
    sqlite3_bind_text(t, 1, video_id, -1, SQLITE_STATIC);
    if (sqlite3_step(t) == SQLITE_ROW) {
        fprintf(stderr, "skip (dup video_id): %s\n", video_id);
        sqlite3_finalize(t);
        return 0;
    }
    sqlite3_finalize(t);

    fp = strcmp(path, "-") ? fopen(path, "r") : stdin;
    if (!fp) { perror(path); return 1; }

    sqlite3_exec(db, "BEGIN", NULL, NULL, NULL);

    sqlite3_prepare_v2(db, "INSERT INTO tracks(video_id,title,source) VALUES(?,?,?)", -1, &t, NULL);
    sqlite3_bind_text(t, 1, video_id, -1, SQLITE_STATIC);
    sqlite3_bind_text(t, 2, title,    -1, SQLITE_STATIC);
    sqlite3_bind_text(t, 3, source,   -1, SQLITE_STATIC);
    sqlite3_step(t);
    sqlite3_finalize(t);
    track_id = sqlite3_last_insert_rowid(db);

    sqlite3_prepare_v2(db, "INSERT INTO fingerprints(hash, track_id, offset) VALUES(?,?,?)", -1, &ins, NULL);
    while (fgets(line, sizeof(line), fp)) {
        uint32_t hash; int64_t frame;
        if (parse_line(line, &hash, &frame) < 0) continue;
        if (is_hot_hash(hash)) continue;   /* skip bass/octave (see afp_pl.c) */
        sqlite3_bind_int64(ins, 1, (int64_t)hash);
        sqlite3_bind_int64(ins, 2, track_id);
        sqlite3_bind_int64(ins, 3, frame);
        sqlite3_step(ins); sqlite3_reset(ins);
        count++;
    }
    sqlite3_finalize(ins);
    sqlite3_exec(db, "COMMIT", NULL, NULL, NULL);
    if (fp != stdin) fclose(fp);

    fprintf(stderr, "ingested %ld landmarks into track #%lld (%s) [%s]\n",
            count, (long long)track_id, title, source);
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

static int cmd_lookup(sqlite3 *db, const char *path, double hop_seconds)
{
    FILE *fp = strcmp(path, "-") ? fopen(path, "r") : stdin;
    sqlite3_stmt *q = NULL;
    char line[512];
    Match *m = NULL; size_t n = 0, cap = 0;

    if (!fp) { perror(path); return 1; }
    sqlite3_prepare_v2(db, "SELECT track_id, offset FROM fingerprints WHERE hash=?", -1, &q, NULL);

    while (fgets(line, sizeof(line), fp)) {
        uint32_t hash; int64_t frame;
        if (parse_line(line, &hash, &frame) < 0) continue;
        sqlite3_bind_int64(q, 1, (int64_t)hash);
        while (sqlite3_step(q) == SQLITE_ROW) {
            if (n == cap) { cap = cap ? cap*2 : 1<<16; m = realloc(m, cap*sizeof(*m)); }
            m[n].track_id = sqlite3_column_int64(q, 0);
            m[n].delta    = sqlite3_column_int64(q, 1) - frame;
            n++;
        }
        sqlite3_reset(q);
    }
    sqlite3_finalize(q);
    if (fp != stdin) fclose(fp);

    if (!n) { printf("no match (0 landmarks hit)\n"); free(m); return 0; }
    qsort(m, n, sizeof(*m), cmp_match);

    /* pass 1: tallest (track,delta) run overall */
    size_t best_len = 0, run = 1, best_i = 0;
    for (size_t i = 1; i <= n; i++) {
        if (i < n && m[i].track_id == m[i-1].track_id && m[i].delta == m[i-1].delta) run++;
        else { if (run > best_len) { best_len = run; best_i = i - run; } run = 1; }
    }
    int64_t best_track = m[best_i].track_id;

    /* pass 2: tallest run belonging to a DIFFERENT track (the runner-up) */
    size_t second_len = 0; run = 1;
    for (size_t i = 1; i <= n; i++) {
        if (i < n && m[i].track_id == m[i-1].track_id && m[i].delta == m[i-1].delta) run++;
        else { if (m[i-1].track_id != best_track && run > second_len) second_len = run; run = 1; }
    }

    /* confidence: enough absolute votes AND a clear lead over the runner-up */
    const char *mv = getenv("AFP_MINVOTES");
    size_t min_votes = mv ? (size_t)strtoul(mv, NULL, 10) : 20;
    double margin = 2.0;
    int confident = best_len >= min_votes &&
                    (second_len == 0 || (double)best_len >= margin * (double)second_len);

    sqlite3_stmt *t;
    const char *title = "?";
    sqlite3_prepare_v2(db, "SELECT title FROM tracks WHERE id=?", -1, &t, NULL);
    sqlite3_bind_int64(t, 1, best_track);
    if (sqlite3_step(t) == SQLITE_ROW) title = (const char *)sqlite3_column_text(t, 0);
    if (!title) title = "?";

    if (!confident) {
        printf("no confident match (best was track #%lld \"%s\" with only %zu votes, "
               "runner-up %zu)\n", (long long)best_track, title, best_len, second_len);
        sqlite3_finalize(t); free(m); return 0;
    }

    printf("best match: track #%lld \"%s\"  votes=%zu  total_hits=%zu  delta=%lld hops",
           (long long)best_track, title, best_len, n, (long long)m[best_i].delta);
    if (hop_seconds > 0.0) {
        double off = m[best_i].delta * hop_seconds;
        long mm = (long)(off < 0 ? 0 : off) / 60;
        double ss = off - mm * 60;
        printf("  offset=%.2fs (%ld:%05.2f)", off, mm, ss);
    }
    putchar('\n');
    sqlite3_finalize(t);
    free(m);
    return 0;
}

int main(int argc, char **argv)
{
    sqlite3 *db; int rc;
    if (argc < 3) {
        fprintf(stderr,
            "usage:\n"
            "  %s ingest <db> <jsonl|-> <source> <video_id> <title>\n"
            "  %s lookup <db> <jsonl|-> [hop_seconds]\n", argv[0], argv[0]);
        return 2;
    }
    if (sqlite3_open(argv[2], &db) != SQLITE_OK) { fprintf(stderr, "open db: %s\n", sqlite3_errmsg(db)); return 1; }
    sqlite3_exec(db, SCHEMA, NULL, NULL, NULL);

    if (!strcmp(argv[1], "ingest") && argc == 7)
        rc = cmd_ingest(db, argv[3], argv[4], argv[5], argv[6]);
    else if (!strcmp(argv[1], "lookup") && (argc == 4 || argc == 5))
        rc = cmd_lookup(db, argv[3], argc == 5 ? atof(argv[4]) : 0.0);
    else { fprintf(stderr, "bad arguments\n"); rc = 2; }

    sqlite3_close(db);
    return rc;
}
