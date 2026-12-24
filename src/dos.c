/* SPDX-License-Identifier: GPL-3.0-or-later */
/* DOS, BIOS and mouse services, written for the calls the game makes. */
#include "cpu.h"
#include "host.h"
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <strings.h>
#include <time.h>
#include <unistd.h>
#ifdef _WIN32
#include "win_posix.h"
#else
#define O_BINARY 0
#endif
#ifdef CHECK
#include "check.h"
#define CHECKING() do { if (checking) check_abort(STOP_IO); } while (0)
#else
#define CHECKING() ((void)0)
#endif

struct cpu cpu;
u8 mem[0x110000];
int poll_budget, trace_dos;
u8 bios_shift;

enum { ENV_SEG = 0x01C0, PSP_SEG = 0x01F0, LOAD_SEG = 0x0200, MEM_TOP = 0xA000 };
enum { RESIDENT_PARAS = 0x1B41, DGROUP_PARA = 0x30F4 };

static char root[1024], cwd[128];     /* cwd: DOS form, no drive, no leading \ */
static u16 dta_seg = PSP_SEG, dta_off = 0x80;

_Noreturn static void die(const char *what)
{
    fprintf(stderr, "frua: %s\n", what);
    host_exit(1);
}

/* ---------- interrupts, time ---------- */

int is_driver_code(u16 seg) { return seg >= LOAD_SEG + 0x3F68 && seg < MEM_TOP; }

static u32 pit_div = 0x10000;
static u8 pit_lo, pit_state, pit_mode;
static uint64_t next_tick;            /* in 1/1193182 s */
static int in_poll;

static uint64_t pit_now(void) { return host_time() * 1193182 / 1000000; }

void dispatch(u16 seg, u16 off)
{
    if (seg == 0xF000) {              /* default interrupt vector */
        int n = off;
        if (n == 8) {
            u32 t;
            memcpy(&t, mem + 0x46C, 4); t++; memcpy(mem + 0x46C, &t, 4);
        }
        SP += 4;
        set_flags(POP());
        return;
    }
    if (is_driver_code(seg)) { CHECKING(); interp(seg, off); return; }
    u32 key = (u32)seg << 16 | off;
    int lo = 0, hi = func_count - 1;
    while (lo <= hi) {
        int mid = (lo + hi) / 2;
        if (func_table[mid].addr == key) { if (trace_dos > 2) fprintf(stderr, "dispatch %s\n", func_table[mid].name); func_table[mid].fn(); return; }
        if (func_table[mid].addr < key) lo = mid + 1; else hi = mid - 1;
    }
    fprintf(stderr, "frua: call to %04x:%04x, which is not a known function\n", seg, off);
    host_exit(1);
}

void bad_jump(u16 seg, u16 off)
{
    CHECKING();
    fprintf(stderr, "frua: switch out of range at %04x:%04x, BX=%04x\n", seg, off, BX);
    host_exit(1);
}

void cpu_int(int n)
{
    CHECKING();
    u16 o = R16(0, (u16)(n * 4)), s = R16(0, (u16)(n * 4 + 2));
    if (n == 0 && s == 0xF000) die("divide error");
    PUSH(get_flags());
    PUSH(0); PUSH(0);
    IF = 0;
    dispatch(s, o);
}

static void deliver(int n)
{
    struct cpu save = cpu;
    cpu_int(n);
    cpu = save;
}

static void mouse_callback(void);

void poll_slow(void)
{
    poll_budget = 2000;
#ifdef CHECK
    if (checking) { if (--check_loops < 0) check_abort(STOP_STUCK); return; }
#endif
    if (in_poll) return;
    in_poll = 1;
    host_poll();
    sound_run();
    in_poll = 0;
    uint64_t now = pit_now();
    if (!IF) {                            /* the PC remembers only one tick */
        while (next_tick + pit_div <= now) next_tick += pit_div;
        return;
    }
    if (now > next_tick + 1193182 / 4) next_tick = now - 1193182 / 4;
    while (next_tick <= now) {
        next_tick += pit_div;
        deliver(8);
    }
    int irq = sound_irq();
    if (irq >= 0) deliver(irq);
    mouse_callback();
}

/* ---------- flags ---------- */

u16 get_flags(void)
{
    return (u16)(0xF002 | CF | AF << 4 | ZF << 6 | SF << 7 | IF << 9 | DF << 10 | OF << 11);
}

void set_flags(u16 f)
{
    CF = f & 1; AF = f >> 4 & 1; ZF = f >> 6 & 1; SF = f >> 7 & 1;
    IF = f >> 9 & 1; DF = f >> 10 & 1; OF = f >> 11 & 1;
}

void daa(void)
{
    u8 old = AL, c = CF;
    CF = 0;
    if ((AL & 15) > 9 || AF) { CF = c || AL > 0xF9; AL += 6; AF = 1; } else AF = 0;
    if (old > 0x99 || c) { AL += 0x60; CF = 1; } else CF = 0;
    ZF = AL == 0; SF = AL >> 7;
}

/* ---------- ports ---------- */

u8 port_in8(u16 port)
{
    static u8 toggle;
    if (port >= 0x3C0 && port <= 0x3DF) {
        if (port == 0x3DA) POLL();
        return video_port_in(port);
    }
    u8 r;
    CHECKING();
    if (sound_port_in(port, &r)) return r;
    switch (port) {
    case 0x40: case 0x42: {
        u16 v = (u16)(0 - pit_now());
        toggle ^= 1;
        return toggle ? (u8)v : v >> 8;
    }
    case 0x201: return 0xFF;
    }
    return 0xFF;
}

void port_out8(u16 port, u8 v)
{
    if (port >= 0x3C0 && port <= 0x3DF) { video_port_out(port, v); return; }
    CHECKING();
    sound_port_out(port, v);
    if (port == 0x43 && v >> 6 == 0) { pit_mode = v; pit_state = 0; }
    if (port == 0x40) {
        if (!pit_state) { pit_lo = v; pit_state = 1; return; }
        pit_state = 0;
        pit_div = (u32)v << 8 | pit_lo;
        if (!pit_div) pit_div = 0x10000;
        next_tick = pit_now() + pit_div;
    }
}

u16 port_in16(u16 port) { u16 l = port_in8(port); return (u16)(l | port_in8((u16)(port + 1)) << 8); }
void port_out16(u16 port, u16 v) { port_out8(port, (u8)v); port_out8((u16)(port + 1), v >> 8); }

/* ---------- keyboard and mouse ---------- */

static u16 keys[64];
static int key_head, key_tail;
static int mx = 160, my = 100, mb, mdx, mdy, mevents, mpress[3], mrelease[3];
static int mminx, mmaxx = 639, mminy, mmaxy = 199;
static u16 mmask, mcb_seg, mcb_off;

void key_event(u8 scan, u8 ascii)
{
    int n = (key_tail + 1) % 64;
    if (n != key_head) { keys[key_tail] = (u16)(scan << 8 | ascii); key_tail = n; }
}

/* x is 0..319 and y 0..199. The game reads the mouse in units of its own: it
 * asks the driver for a range of 0..2559 by 0..1599, or 8 steps a pixel. */
void mouse_event(int x, int y, int buttons)
{
    x = mminx + (x * 2 + 1) * (mmaxx - mminx + 1) / 640;
    y = mminy + (y * 2 + 1) * (mmaxy - mminy + 1) / 400;
    if (x != mx || y != my) mevents |= 1;
    for (int b = 0; b < 3; b++) {
        int was = mb >> b & 1, is = buttons >> b & 1;
        if (is && !was) { mevents |= 2 << (2 * b); mpress[b]++; }
        if (!is && was) { mevents |= 4 << (2 * b); mrelease[b]++; }
    }
    mdx += x - mx; mdy += y - my;
    mx = x; my = y; mb = buttons;
}

static int clampi(int v, int a, int b) { return v < a ? a : v > b ? b : v; }

static void mouse_callback(void)
{
    int ev = mevents & mmask;
    mevents = 0;
    if (!ev || !mcb_seg) return;
    struct cpu save = cpu;
    AX = (u16)ev; BX = (u16)mb;
    CX = (u16)clampi(mx, mminx, mmaxx); DX = (u16)clampi(my, mminy, mmaxy);
    SI = (u16)mdx; DI = (u16)mdy;
    PUSH(0); PUSH(0);
    dispatch(mcb_seg, mcb_off);
    cpu = save;
}

static void int33(void)
{
    if (trace_dos > 1) fprintf(stderr, "int33 ax=%x cx=%x dx=%x\n", AX, CX, DX);
    switch (AX) {
    case 0: case 0x21: AX = 0xFFFF; BX = 2; mminx = mminy = 0; mmaxx = 639; mmaxy = 199; mmask = 0; break;
    case 3: BX = (u16)mb; CX = (u16)clampi(mx, mminx, mmaxx); DX = (u16)clampi(my, mminy, mmaxy); break;
    case 4: mx = CX; my = DX; break;
    case 5: case 6: {
        int *p = AX == 5 ? mpress : mrelease, b = BX < 3 ? BX : 0;
        AX = (u16)mb; BX = (u16)p[b]; p[b] = 0; CX = (u16)mx; DX = (u16)my;
        break;
    }
    case 7: mminx = CX; mmaxx = DX; break;
    case 8: mminy = CX; mmaxy = DX; break;
    case 0xB: CX = (u16)mdx; DX = (u16)mdy; mdx = mdy = 0; break;
    case 0xC: mmask = CX; mcb_seg = ES; mcb_off = DX; break;
    }
}

static void int16(void)
{
    poll_slow();
    switch (AH & 0xEF) {
    case 0:
        while (key_head == key_tail) { IF = 1; host_idle(); poll_slow(); }
        AX = keys[key_head]; key_head = (key_head + 1) % 64;
        break;
    case 1:
        ZF = key_head == key_tail;
        if (!ZF) AX = keys[key_head]; else host_idle();
        break;
    case 2: AL = bios_shift; break;
    }
}

static void int10(void)
{
    if (trace_dos) fprintf(stderr, "int10 ax=%x bx=%x\n", AX, BX);
    switch (AH) {
    case 0: video_set_mode(AL); break;
    case 0x0F: AL = (u8)video_get_mode(); AH = 40; BH = 0; break;
    case 0x12: if (BL == 0x10) { BH = 0; BL = 3; CX = 9; } break;
    case 0x1A: AL = 0x1A; BX = 8; break;
    }
}

/* ---------- memory ---------- */

struct block { u16 seg, size; };
static struct block blocks[256];
static int nblocks;

static u16 gap_after(int k, u16 *start)
{
    u16 a = k < 0 ? PSP_SEG : (u16)(blocks[k].seg + blocks[k].size);
    u16 b = k + 1 < nblocks ? (u16)(blocks[k + 1].seg - 1) : MEM_TOP;
    *start = (u16)(a + 1);            /* one paragraph for the DOS block header */
    return b > *start ? (u16)(b - *start) : 0;
}

static void mem_alloc(void)
{
    u16 best = 0, s;
    for (int k = -1; k < nblocks; k++) {
        u16 g = gap_after(k, &s);
        if (g > best) best = g;
        if (g >= BX && nblocks < 256) {
            memmove(blocks + k + 2, blocks + k + 1, (size_t)(nblocks - k - 1) * sizeof *blocks);
            blocks[k + 1] = (struct block){s, BX};
            nblocks++;
            AX = s; CF = 0;
            return;
        }
    }
    CF = 1; AX = 8; BX = best;
}

static void mem_free(void)
{
    for (int k = 0; k < nblocks; k++)
        if (blocks[k].seg == ES) {
            memmove(blocks + k, blocks + k + 1, (size_t)(--nblocks - k) * sizeof *blocks);
            CF = 0;
            return;
        }
    CF = 1; AX = 9;
}

static void mem_resize(void)
{
    for (int k = 0; k < nblocks; k++)
        if (blocks[k].seg == ES) {
            u16 end = k + 1 < nblocks ? (u16)(blocks[k + 1].seg - 1) : MEM_TOP;
            if (ES + BX > end) { CF = 1; AX = 8; BX = (u16)(end - ES); return; }
            blocks[k].size = BX; CF = 0;
            return;
        }
    CF = 1; AX = 9;
}

/* ---------- files ---------- */

static int handles[32];

static void get_str(u16 s, u16 o, char *out, int n)
{
    int i = 0;
    while (i < n - 1 && (out[i] = (char)R8(s, (u16)(o + i)))) i++;
    out[i] = 0;
}

/* Absolute DOS path without drive: "DISK1\TITLE.TLB". */
static void normalise(const char *in, char *out)
{
    char tmp[300], *part[40];
    int n = 0;
    if (in[0] && in[1] == ':') in += 2;
    if (*in == '\\' || *in == '/') snprintf(tmp, sizeof tmp, "%s", in + 1);
    else snprintf(tmp, sizeof tmp, "%s\\%s", cwd, in);
    for (char *p = strtok(tmp, "\\/"); p; p = strtok(NULL, "\\/")) {
        if (!strcmp(p, ".")) continue;
        if (!strcmp(p, "..")) { if (n) n--; continue; }
        if (n < 40) part[n++] = p;
    }
    out[0] = 0;
    for (int i = 0; i < n; i++) {
        if (i) strcat(out, "\\");
        strcat(out, part[i]);
    }
    for (char *p = out; *p; p++) *p = (char)toupper((unsigned char)*p);
}

/* Host path for a DOS path, matching names without regard to case. */
static void host_path(const char *dos, char *out, size_t cap)
{
    char norm[300];
    normalise(dos, norm);
    snprintf(out, cap, "%s", root);
    for (char *p = strtok(norm, "\\"); p; p = strtok(NULL, "\\")) {
        size_t len = strlen(out);
        DIR *d = opendir(out);
        const char *name = p;
        struct dirent *e = NULL;
        if (d) while ((e = readdir(d))) if (!strcasecmp(e->d_name, p)) { name = e->d_name; break; }
        snprintf(out + len, cap - len, "/%s", name);
        if (d) closedir(d);
    }
}

static void fail(int code) { CF = 1; AX = (u16)code; }

static int dos_error(void)
{
    switch (errno) {
    case ENOENT: return 2;
    case ENOTDIR: return 3;
    case EMFILE: return 4;
    case EBADF: return 6;
    }
    return 5;
}

static void path_arg(char *out, size_t cap)
{
    char s[128];
    get_str(DS, DX, s, sizeof s);
    host_path(s, out, cap);
    if (trace_dos) fprintf(stderr, "int21 ax=%04x %s -> %s\n", AX, s, out);
}

static void open_file(int flags)
{
    char p[1400];
    struct stat st;
    path_arg(p, sizeof p);
    int h = 5;
    while (h < 32 && handles[h] >= 0) h++;
    if (h == 32) { fail(4); return; }
    if (!(flags & O_CREAT) && !stat(p, &st) && S_ISDIR(st.st_mode)) { fail(5); return; }
    flags |= O_BINARY;
    int fd = open(p, flags, 0644);
    if (fd < 0 && errno == EACCES && !(flags & O_CREAT)) fd = open(p, O_RDONLY | O_BINARY);
    if (fd < 0) {
        int code = dos_error();
        *strrchr(p, '/') = 0;
        fail(code == 2 && stat(p, &st) ? 3 : code);
        return;
    }
    handles[h] = fd;
    AX = (u16)h; CF = 0;
}

static int handle(int h) { return h < 32 ? handles[h] : -1; }

static void rw_file(int write_it)
{
    int fd = handle(BX);
    if (fd < 0) { fail(6); return; }
    static u8 buf[0x10000];
    if (write_it) {
        for (u32 i = 0; i < CX; i++) buf[i] = R8(DS, (u16)(DX + i));
        if (!CX) { if (ftruncate(fd, lseek(fd, 0, SEEK_CUR))) { fail(5); return; } AX = 0; CF = 0; return; }
        ssize_t n = write(fd, buf, CX);
        if (n < 0) { fail(5); return; }
        AX = (u16)n;
    } else {
        ssize_t n = read(fd, buf, CX);
        if (n < 0) { fail(5); return; }
        for (ssize_t i = 0; i < n; i++) W8(DS, (u16)(DX + i), buf[i]);
        AX = (u16)n;
    }
    CF = 0;
}

static struct { char dir[1300], pat[16]; u16 attr; int next; int used; } finds[16];
static int find_slot;

static int match83(const char *pat, const char *name)
{
    char a[12], b[12];
    for (int k = 0; k < 2; k++) {
        const char *s = k ? name : pat;
        char *d = k ? b : a;
        int i = 0;
        memset(d, ' ', 11);
        for (; *s && *s != '.'; s++) {
            if (*s == '*') { while (i < 8) d[i++] = '?'; continue; }
            if (i >= 8) { if (k) return 0; continue; }
            d[i++] = (char)toupper((unsigned char)*s);
        }
        if (*s == '.') s++;
        for (i = 8; *s; s++) {
            if (*s == '*') { while (i < 11) d[i++] = '?'; continue; }
            if (i >= 11 || (k && *s == '.')) { if (k) return 0; continue; }
            d[i++] = (char)toupper((unsigned char)*s);
        }
    }
    for (int i = 0; i < 11; i++) if (a[i] != '?' && a[i] != b[i]) return 0;
    return 1;
}

static int name_cmp(const struct dirent **a, const struct dirent **b)
{
    return strcasecmp((*a)->d_name, (*b)->d_name);
}

static void find_next(int slot)
{
    struct dirent **list;
    int n = scandir(finds[slot].dir, &list, NULL, name_cmp), found = 0;
    for (int i = finds[slot].next; i < n && !found; i++) {
        char p[1700];
        struct stat st;
        const char *nm = list[i]->d_name;
        finds[slot].next = i + 1;
        if (nm[0] == '.' || !match83(finds[slot].pat, nm)) continue;
        snprintf(p, sizeof p, "%s/%s", finds[slot].dir, nm);
        if (stat(p, &st)) continue;
        if (S_ISDIR(st.st_mode) && !(finds[slot].attr & 0x10)) continue;
        struct tm *t = localtime(&st.st_mtime);
        W8(dta_seg, dta_off, (u8)slot);
        W8(dta_seg, (u16)(dta_off + 0x15), S_ISDIR(st.st_mode) ? 0x10 : 0x20);
        W16(dta_seg, (u16)(dta_off + 0x16), (u16)(t->tm_hour << 11 | t->tm_min << 5 | t->tm_sec / 2));
        W16(dta_seg, (u16)(dta_off + 0x18), (u16)((t->tm_year - 80) << 9 | (t->tm_mon + 1) << 5 | t->tm_mday));
        W16(dta_seg, (u16)(dta_off + 0x1A), (u16)st.st_size);
        W16(dta_seg, (u16)(dta_off + 0x1C), (u16)(st.st_size >> 16));
        for (int k = 0; k < 13; k++) {
            char c = k < (int)strlen(nm) ? (char)toupper((unsigned char)nm[k]) : 0;
            W8(dta_seg, (u16)(dta_off + 0x1E + k), (u8)c);
        }
        found = 1;
    }
    for (int i = 0; i < n; i++) free(list[i]);
    if (n >= 0) free(list);
    if (found) CF = 0; else fail(18);
}

static void find_first(void)
{
    char s[128], norm[300];
    get_str(DS, DX, s, sizeof s);
    if (trace_dos) fprintf(stderr, "find %s attr %x\n", s, CX);
    normalise(s, norm);
    char *slash = strrchr(norm, '\\');
    const char *pat = slash ? slash + 1 : norm;
    char dir[310] = "\\";
    if (slash) { strncat(dir, norm, (size_t)(slash - norm)); }
    int k = find_slot = (find_slot + 1) % 16;
    snprintf(finds[k].pat, sizeof finds[k].pat, "%.15s", pat);
    host_path(dir, finds[k].dir, sizeof finds[k].dir);
    /* The game tells "no such folder" (3) from "nothing in it" (18). */
    struct stat st;
    if (stat(finds[k].dir, &st) || !S_ISDIR(st.st_mode)) { fail(3); return; }
    finds[k].attr = CX;
    finds[k].next = 0;
    find_next(k);
}

static struct tm *clock_now(void)
{
    time_t now = time(NULL);
    return localtime(&now);
}

static void int21(void)
{
    char p[1400], q[1400], s[128];
    struct stat st;
    struct tm *t;
    int ah = AH, fd;
    if (trace_dos > 1) fprintf(stderr, "int21 ax=%04x bx=%04x cx=%04x dx=%04x\n", AX, BX, CX, DX);
    switch (ah) {
    case 0x02: fputc(DL, stderr); break;
    case 0x06:
        if (DL != 0xFF) { fputc(DL, stderr); break; }
        /* fall through */
    case 0x0B: case 0x07: case 0x08: case 0x01:
        poll_slow();
        if (ah == 0x0B) { AL = key_head != key_tail ? 0xFF : 0; break; }
        if (ah == 6 && key_head == key_tail) { ZF = 1; AL = 0; break; }
        while (key_head == key_tail) { IF = 1; host_idle(); poll_slow(); }
        ZF = 0; AL = (u8)keys[key_head]; key_head = (key_head + 1) % 64;
        break;
    case 0x09:
        for (u16 i = DX; R8(DS, i) != '$'; i++) fputc(R8(DS, i), stderr);
        break;
    case 0x0E: AL = 5; break;
    case 0x19: AL = 2; break;
    case 0x1A: dta_seg = DS; dta_off = DX; break;
    case 0x25: W16(0, (u16)(AL * 4), DX); W16(0, (u16)(AL * 4 + 2), DS); break;
    case 0x2A: t = clock_now(); CX = (u16)(t->tm_year + 1900); DH = (u8)(t->tm_mon + 1); DL = (u8)t->tm_mday; AL = (u8)t->tm_wday; break;
    case 0x2C: t = clock_now(); CH = (u8)t->tm_hour; CL = (u8)t->tm_min; DH = (u8)t->tm_sec; DL = (u8)(host_time() / 10000 % 100); break;
    case 0x2F: ES = dta_seg; BX = dta_off; break;
    case 0x30: AX = 5; BX = 0; CX = 0; break;
    case 0x33: if (!AL) DL = 0; break;
    case 0x35: BX = R16(0, (u16)(AL * 4)); ES = R16(0, (u16)(AL * 4 + 2)); break;
    case 0x36: AX = 8; BX = 0x4000; CX = 512; DX = 0x8000; break;
    case 0x39: path_arg(p, sizeof p); if (mkdir(p, 0755)) fail(dos_error()); else CF = 0; break;
    case 0x3A: path_arg(p, sizeof p); if (rmdir(p)) fail(dos_error()); else CF = 0; break;
    case 0x3B:
        path_arg(p, sizeof p);
        if (stat(p, &st) || !S_ISDIR(st.st_mode)) { fail(3); break; }
        get_str(DS, DX, s, sizeof s);
        normalise(s, p);
        snprintf(cwd, sizeof cwd, "%.127s", p);
        CF = 0;
        break;
    case 0x3C: case 0x5B: open_file(O_RDWR | O_CREAT | (ah == 0x3C ? O_TRUNC : O_EXCL)); break;
    case 0x3D: open_file((AL & 3) == 0 ? O_RDONLY : O_RDWR); break;
    case 0x3E:
        if ((fd = handle(BX)) < 0) { fail(6); break; }
        if (BX > 4) { close(fd); handles[BX] = -1; }
        CF = 0;
        break;
    case 0x3F: rw_file(0); break;
    case 0x40: rw_file(1); break;
    case 0x41: path_arg(p, sizeof p); if (unlink(p)) fail(dos_error()); else CF = 0; break;
    case 0x42: {
        if ((fd = handle(BX)) < 0) { fail(6); break; }
        off_t r = lseek(fd, (s32)((u32)CX << 16 | DX), AL == 0 ? SEEK_SET : AL == 1 ? SEEK_CUR : SEEK_END);
        if (r < 0) { fail(25); break; }
        AX = (u16)r; DX = (u16)(r >> 16); CF = 0;
        break;
    }
    case 0x43:
        path_arg(p, sizeof p);
        if (stat(p, &st)) { fail(dos_error()); break; }
        if (!AL) CX = S_ISDIR(st.st_mode) ? 0x10 : 0x20;
        CF = 0;
        break;
    case 0x44: DX = BX < 5 ? 0x80D3 : 2; CF = 0; break;
    case 0x47:
        for (int i = 0; i <= (int)strlen(cwd); i++) W8(DS, (u16)(SI + i), (u8)cwd[i]);
        CF = 0;
        break;
    case 0x48: mem_alloc(); break;
    case 0x49: mem_free(); break;
    case 0x4A: mem_resize(); break;
    case 0x4C: host_exit(AL);
    case 0x4E: find_first(); break;
    case 0x4F: find_next(R8(dta_seg, dta_off) & 15); break;
    case 0x54: AL = 0; break;
    case 0x56:
        path_arg(p, sizeof p);
        get_str(ES, DI, s, sizeof s);
        host_path(s, q, sizeof q);
        if (!stat(q, &st)) { fail(5); break; }
        if (rename(p, q)) fail(dos_error()); else CF = 0;
        break;
    case 0x57: if (!AL) { CX = 0; DX = 0x21; } CF = 0; break;
    case 0x62: BX = PSP_SEG; break;
    default:
        fprintf(stderr, "frua: DOS call %04x is not supported\n", AX);
        host_exit(1);
    }
}

void dos_int(int n)
{
    CHECKING();
    if (R16(0, (u16)(n * 4 + 2)) != 0xF000) { cpu_int(n); return; }
    switch (n) {
    case 0x10: int10(); break;
    case 0x16: int16(); break;
    case 0x1A: { u32 t; memcpy(&t, mem + 0x46C, 4); poll_slow(); CX = (u16)(t >> 16); DX = (u16)t; AL = 0; break; }
    case 0x20: host_exit(0);
    case 0x21: int21(); break;
    case 0x33: int33(); break;
    default:
        fprintf(stderr, "frua: interrupt %02x is not supported\n", n);
        host_exit(1);
    }
}

/* ---------- loading ---------- */

/* Read the resident code and the data group out of the user's own ckit.exe. */
static void load_program(void)
{
    char p[1400];
    host_path("\\CKIT.EXE", p, sizeof p);
    FILE *f = fopen(p, "rb");
    if (!f) die("ckit.exe was not found in the game folder");
    static u8 exe[700000];
    size_t n = fread(exe, 1, sizeof exe, f);
    fclose(f);
#define E16(o) ((u32)exe[o] | (u32)exe[(o) + 1] << 8)
    if (n != 587843 || E16(0) != 0x5A4D) die("this is not the ckit.exe the port was made from");
    u32 hdr = E16(8) * 16, image = (E16(4) - 1) * 512 + E16(2) - hdr;
    memcpy(mem + LOAD_SEG * 16, exe + hdr, image);
    /* Section 27 of the overlay table holds the initialised data. */
    u32 sec = 0x1BE81 + 27 * 18, fo = E16(sec + 8) * 16, nrel = E16(sec + 14);
    u32 data = fo + (nrel * 4 + 15) / 16 * 16;
    memcpy(mem + (LOAD_SEG + DGROUP_PARA) * 16, exe + data, n - data);
    for (int pass = 0; pass < 2; pass++) {
        u32 tab = pass ? fo : E16(24), cnt = pass ? nrel : E16(6);
        for (u32 i = 0; i < cnt; i++) {
            u32 a = (LOAD_SEG + E16(tab + i * 4 + 2)) * 16 + E16(tab + i * 4);
            u16 v;
            memcpy(&v, mem + a, 2);
            v += LOAD_SEG;
            memcpy(mem + a, &v, 2);
        }
    }
}

void dos_init(const char *game_dir, const char *args)
{
    snprintf(root, sizeof root, "%s", game_dir);
#ifdef _WIN32                         /* stat() there fails on a folder that ends in a slash */
    for (size_t n = strlen(root); n > 1 && strchr("/\\", root[n - 1]) && root[n - 2] != ':'; n--) root[n - 1] = 0;
#endif
    for (int i = 0; i < 32; i++) handles[i] = i < 5 ? 2 : -1;
    for (int i = 0; i < 256; i++) { W16(0, (u16)(i * 4), (u16)i); W16(0, (u16)(i * 4 + 2), 0xF000); }
    load_program();

    static const char env[] = "PATH=C:\\\0\0\1\0C:\\CKIT.EXE";
    memcpy(mem + ENV_SEG * 16, env, sizeof env);
    W16(PSP_SEG, 0, 0x20CD);
    W16(PSP_SEG, 2, MEM_TOP);
    W16(PSP_SEG, 0x2C, ENV_SEG);
    int n = (int)strlen(args);
    W8(PSP_SEG, 0x80, (u8)(n ? n + 1 : 0));
    W8(PSP_SEG, 0x81, ' ');
    for (int i = 0; i < n; i++) W8(PSP_SEG, (u16)(0x82 + i), (u8)args[i]);
    W8(PSP_SEG, (u16)(0x81 + (n ? n + 1 : 0)), 13);
    blocks[nblocks++] = (struct block){PSP_SEG, MEM_TOP - PSP_SEG};

    W16(0x40, 0x10, 0x4021);
    W16(0x40, 0x13, 640);
    W8(0x40, 0x49, 3);
    W16(0x40, 0x4A, 80);
    W16(0x40, 0x63, 0x3D4);
    DS = ES = PSP_SEG;
    SS = LOAD_SEG + 0x3F68;
    SP = 0x406;
    IF = 1;
    video_set_mode(3);
    next_tick = pit_now() + pit_div;
}
