/* SPDX-License-Identifier: GPL-3.0-or-later */
#include "check.h"
#include "cpu.h"
#include "host.h"
#include <setjmp.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <unistd.h>

int checking, check_loops, clear_byte;
static sigjmp_buf out;
static u8 before[sizeof mem], after[sizeof mem];
static u8 vafter[1 << 19], vplain[1 << 19];
static int done, partly, skipped, failed, random_runs, max_loops = 3000;
static struct cpu start;
static int start_budget;

void check_abort(int why) { siglongjmp(out, why); }

static void report(void)
{
    int seen = 0;
    if (random_runs < 0) return;
    for (int i = 0; i < check_count; i++) seen += check_table[i].ran > 0;
    fprintf(stderr, "check: %d comparisons (%d up to the first input or output), %d skipped, %d different, %d of %d functions\n",
            done, partly, skipped, failed, seen, check_count);
    const char *f = getenv("CHECK_LIST");
    FILE *o = f ? fopen(f, "w") : NULL;
    for (int i = 0; o && i < check_count; i++)
        fprintf(o, "%s %d %d %d\n", check_table[i].name, check_table[i].ran, check_table[i].skipped, check_table[i].failed);
    if (o) fclose(o);
}

static void restore(void)
{
    memcpy(mem, before, sizeof mem);
    video_keep(0);
    cpu = start;
    poll_budget = start_budget;
}

/* 0: ran to its end. */
static int attempt(void (*f)(void), int which)
{
    int stop = sigsetjmp(out, 1);
    check_loops = max_loops;
    if (!stop) {
        checking = which;
        if (random_runs > 0) setitimer(ITIMER_REAL, &(struct itimerval){ .it_value = { 0, 100000 } }, NULL);
        f();
    }
    checking = 0;
    if (random_runs > 0) setitimer(ITIMER_REAL, &(struct itimerval){ 0 }, NULL);
    return stop;
}

/* Leaves the state from before the call. 1: compared. */
static int compare(struct check *c)
{
    start = cpu;
    start_budget = poll_budget;
    memcpy(before, mem, sizeof mem);
    video_keep(1);
    int stop = attempt(c->readable, 1);
    struct cpu mine = cpu;
    if (stop == STOP_STUCK) { restore(); c->skipped++; skipped++; return 0; }
    memcpy(after, mem, sizeof mem);
    size_t vn = video_state(vafter);
    restore();
    int stop2 = attempt(c->plain, 2);
    if (stop2 == STOP_STUCK) { restore(); c->skipped++; skipped++; return 0; }
    if (random_runs > 0) {              /* wild arguments: it wrote over its caller's part of the stack */
        u32 top = start.ss * 16 + start.sp + 4 + 2 * (u32)c->params;
        if (memcmp(after + top, before + top, 256) || memcmp(mem + top, before + top, 256)) { restore(); c->skipped++; skipped++; return 0; }
    }
    c->ran++; done++; partly += stop != 0;
    video_state(vplain);
    u32 lo = SS * 16, hi = start.ss * 16 + start.sp + 4 + 2 * (u32)c->params, at = 0;
    const char *what = NULL;
    lo = start.ss * 16;
    if (!stop && !stop2) {
        if (c->bits >= 8 && mine.ax.b.l != AL) what = "AL";
        if (c->bits >= 16 && mine.ax.w != AX) what = "AX";
        if (c->bits >= 32 && mine.dx.w != DX) what = "DX";
        if (mine.sp != SP || mine.ds != DS || mine.ss != SS) what = "stack";
    }
    if (memcmp(after, mem, lo)) for (what = "memory", at = 0; after[at] == mem[at]; at++) ;
    else if (memcmp(after + hi, mem + hi, sizeof mem - hi)) for (what = "memory", at = hi; after[at] == mem[at]; at++) ;
    if (memcmp(vafter, vplain, vn)) what = "video";
    if (stop != stop2) what = "input or output";
    if (what) failed++;
    if (what && c->failed++ < (getenv("CHECK_SHOW") ? 40 : 2)) {
        fprintf(stderr, "DIFF %s: %s at %05x (data %04x, was %02x) readable %02x %04x:%04x plain %02x %04x:%04x stop %d %d", c->name, what, at,
                at - start.ds * 16, before[at], after[at], mine.dx.w, mine.ax.w, mem[at], DX, AX, stop, stop2);
        if (!strcmp(what, "stack")) fprintf(stderr, " sp %04x/%04x ds %04x/%04x ss %04x/%04x", mine.sp, SP, mine.ds, DS, mine.ss, SS);
        if (!strcmp(what, "video")) for (size_t i = 0, n = 0; i < vn && n < 6; i++) if (vafter[i] != vplain[i]) { fprintf(stderr, " v%05zx:%02x/%02x", i, vafter[i], vplain[i]); n++; }
        for (int i = 0; i < c->params; i++) fprintf(stderr, "%s%04x", i ? "," : " args ", *(uint16_t *)(before + start.ss * 16 + (u16)(start.sp + 4 + 2 * i)));
        if (!strcmp(what, "memory")) {
            fprintf(stderr, "\n    ");
            for (u32 i = at, n = 0; i < sizeof mem && n < 12; i++)
                if ((i < lo || i >= hi) && after[i] != mem[i]) { fprintf(stderr, " %05x:%02x/%02x", i, after[i], mem[i]); n++; }
        }
        fprintf(stderr, "\n");
    }
    restore();
    return 1;
}

static void crashed(int sig) { if (checking) check_abort(STOP_STUCK); signal(sig, SIG_DFL); raise(sig); }

static void late(int sig) { (void)sig; if (checking) check_abort(STOP_STUCK); }

static u16 some(int *far)
{
    static const u16 edge[] = { 0, 1, 2, 3, 0xFFFF, 0x7F, 0x80, 0xFF, 0x100, 0xFFFE, 5 };
    *far = 0;
    switch (rand() % 8) {
    case 0: case 1: case 2: return rand() % 12;
    case 3: return rand() % 200;
    case 4: return edge[rand() % (sizeof edge / 2)];
    case 5: return random_runs > 20 ? rand() : rand() % 1000;
    default: *far = 1; return rand() % 0xD000;
    }
}

/* Calls every function with made-up arguments, each in its own process. */
static void try_all(void)
{
    enum { JOBS = 4 };
    int fd[2], kids = 0, first = getenv("CHECK_FROM") ? atoi(getenv("CHECK_FROM")) : 0;
    const char *only = getenv("CHECK_ONLY");
    if (pipe(fd)) exit(1);
    fflush(NULL);
    for (int job = 0; job < JOBS; job++) {
        if (fork()) { kids++; continue; }
        static u8 now[sizeof mem];
        struct cpu was = cpu;
        static char stack[65536];
        sigaltstack(&(stack_t){ .ss_sp = stack, .ss_size = sizeof stack }, NULL);
        struct sigaction sa = { .sa_handler = crashed, .sa_flags = SA_ONSTACK | SA_NODEFER };
        sigaction(SIGSEGV, &sa, NULL); sigaction(SIGFPE, &sa, NULL); sigaction(SIGBUS, &sa, NULL);
        sa.sa_handler = late;
        sigaction(SIGALRM, &sa, NULL);
        memcpy(now, mem, sizeof mem);
        max_loops = 60;
        done = partly = skipped = failed = 0;
        for (int i = first + job; i < check_count; i += JOBS) {
            struct check *c = &check_table[i];
            if (only && !strstr(only, c->name)) continue;
            srand(i + 1000 * random_runs + (getenv("CHECK_SEED") ? 100000 * atoi(getenv("CHECK_SEED")) : 0));
            for (int n = 0; n < (c->params ? random_runs : 1); n++) {
                int far = 0, wild = random_runs > 20 && n % 4 == 3;
                cpu.sp -= 2 * c->params + 24;
                AX = BX = CX = DX = SI = DI = 0;
                for (int p = 0; p < c->params + 10; p++) {
                    int is = p < 31 ? c->segments >> p & 3 : 0;
                    u16 v = far ? DS : some(&far);
                    if (far && v == DS) far = 0;
                    if (!wild) {
                        while (is == 0 && (far || v > 1000 && v < 0xFF00)) v = some(&far);
                        far = 0;
                        if (is & 1) v = rand() % 8 ? DS : 0;
                        else if (is & 2) v = rand() % 8 ? rand() % 0xD000 : 0;
                    }
                    W16(SS, SP + 4 + 2 * p, v);
                }
                compare(c);
                memcpy(mem, now, sizeof mem);
                cpu = was;
            }
        }
        int seen = 0;
        for (int i = first + job; i < check_count; i += JOBS) seen += check_table[i].ran > 0;
        int r[5] = { done, partly, skipped, failed, seen };
        if (write(fd[1], r, sizeof r) < 0) _exit(1);
        const char *f = getenv("CHECK_LIST");
        char name[300]; snprintf(name, sizeof name, "%s.%d", f ? f : "/dev/null", job);
        FILE *o = f ? fopen(name, "w") : NULL;
        for (int i = first + job; o && i < check_count; i += JOBS)
            fprintf(o, "%s %d %d %d\n", check_table[i].name, check_table[i].ran, check_table[i].skipped, check_table[i].failed);
        if (o) fclose(o);
        _exit(0);
    }
    int sum[5] = { 0 }, r[5], status;
    while (kids-- > 0) {
        wait(&status);
        if (status) { fprintf(stderr, "check: a process ended with status %x\n", status); continue; }
        if (read(fd[0], r, sizeof r) == sizeof r) for (int i = 0; i < 5; i++) sum[i] += r[i];
    }
    fprintf(stderr, "random: %d comparisons (%d up to the first input or output), %d skipped, %d different, %d of %d functions\n",
            sum[0], sum[1], sum[2], sum[3], sum[4], check_count);
}

void check_run(struct check *c)
{
    static int limit, start_random;
    if (checking) { c->plain(); return; }
    static const char *use;             /* run this one as readable code for real, and compare nothing */
    if (!use && !(use = getenv("CHECK_USE"))) use = "";
    if (*use) clear_byte = 0xAA;
    if (*use == '-') {                  /* "-LO-HI": all but these numbers in the table */
        static int lo = -1, hi; if (lo < 0) sscanf(use, "-%d-%d", &lo, &hi);
        int n = (int)(c - check_table);
        (n >= lo && n < hi ? c->plain : c->readable)(); return;
    }
    if (*use) { (strcmp(use, c->name) ? c->plain : c->readable)(); return; }
    if (!limit) {
        limit = getenv("CHECK") ? atoi(getenv("CHECK")) : 20;
        random_runs = getenv("CHECK_RANDOM") ? atoi(getenv("CHECK_RANDOM")) : 0;
        start_random = getenv("CHECK_AT") ? atoi(getenv("CHECK_AT")) : 0;
        atexit(report);
    }
    if (random_runs > 0) {
        if (host_time() < 1000ull * start_random) { c->plain(); return; }
        try_all();
        random_runs = -1;
        exit(0);
    }
    int n = c->ran + c->skipped;
    if (n < limit / 2 || (n < 2 * limit && rand() % 16 == 0)) compare(c);
    c->plain();
}
