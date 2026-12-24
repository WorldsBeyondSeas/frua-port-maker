/* SPDX-License-Identifier: GPL-3.0-or-later */
/* The sound hardware of a 1993 PC: AdLib (OPL2) music chip, Sound Blaster
 * digital voice, and PC speaker.  The game's own .ADV drivers program these
 * through ports; this file turns that into samples. */
#include "cpu.h"
#include "host.h"
#ifdef CHECK
#include "check.h"
#endif
#include "emu8950/emu8950.h"
#include <stdio.h>
#include <stdlib.h>
#include <strings.h>

enum { SB_BASE = 0x220, SB_IRQ = 7, OPL_CLOCK = 3579545, PIT_HZ = 1193182 };

/* ---------- AdLib ---------- */

static OPL *opl;
static u8 opl_reg, opl_timer_ctl;
static u8 opl_timer[2];
static uint64_t opl_start[2];
static uint64_t opl_reads;            /* reading the chip took about 1 us; drivers use that as a delay */

static uint64_t opl_now(void) { return host_time() + opl_reads; }

static void opl_write(u8 v)
{
    if (trace_dos > 1) fprintf(stderr, "opl %02x %02x %llu\n", opl_reg, v, (unsigned long long)(host_time() / 1000));
    if (opl_reg == 2 || opl_reg == 3) opl_timer[opl_reg - 2] = v;
    if (opl_reg == 4) {
        if (v & 0x80) { opl_start[0] = opl_start[1] = opl_now(); return; }
        for (int i = 0; i < 2; i++)
            if (v >> i & 1 && !(opl_timer_ctl >> i & 1)) opl_start[i] = opl_now();
        opl_timer_ctl = v;
        return;
    }
    OPL_writeReg(opl, opl_reg, v);
}

static u8 opl_status(void)
{
    static const int unit[2] = {80, 320};
    u8 s = 0;
    opl_reads++;
    for (int i = 0; i < 2; i++)
        if (opl_timer_ctl >> i & 1 && !(opl_timer_ctl >> (6 - i) & 1)
            && opl_now() - opl_start[i] >= (uint64_t)(256 - opl_timer[i]) * unit[i])
            s |= 0x40 >> i;
    return s ? s | 0x80 : 0;
}

/* ---------- Sound Blaster ---------- */

static u8 dsp_reply, dsp_has_reply, dsp_cmd, dsp_args[2], dsp_reset;
static int dsp_need, dsp_got;
static int dsp_left;                  /* bytes still to play */
static int dsp_paused, dsp_silent, dsp_audible;
static int dsp_packed, dsp_nibble;    /* packed: two 4-bit differences in each byte */
static int adpcm_ref, adpcm_scale, adpcm_need_ref;
static double dsp_rate = 11000, dsp_pos;
static int dsp_level, dsp_prev;
static int dsp_irq;
static u8 pic_mask = 0xB8, pic2_mask = 0xFF;
static u16 dma_addr, dma_count;
static u8 dma_page, dma_flip, dma_masked = 1;

static void dsp_run_command(void)
{
    int n = dsp_args[0] | dsp_args[1] << 8;
    if (trace_dos && (dsp_cmd == 0x14 || dsp_cmd == 0x75))
        fprintf(stderr, "voice: %d bytes at %.0f per second, %llu ms\n", n + 1, dsp_rate,
                (unsigned long long)(host_time() / 1000));
    switch (dsp_cmd) {
    case 0x10: dsp_prev = dsp_level = dsp_args[0] - 128; break;
    case 0x74: case 0x75:
        dsp_left = n + 1; dsp_silent = 0; dsp_paused = 0; dsp_pos = 0;
        dsp_packed = 1; dsp_nibble = -1; adpcm_scale = 0; adpcm_need_ref = dsp_cmd & 1;
        break;
    case 0x14: dsp_packed = 0; dsp_left = n + 1; dsp_silent = 0; dsp_paused = 0; dsp_pos = 0; break;
    case 0x80: dsp_left = n + 1; dsp_silent = 1; dsp_paused = 0; dsp_pos = 0; break;
    case 0x40: dsp_rate = 1000000.0 / (256 - dsp_args[0]); break;
    case 0xD0: dsp_paused = 1; break;
    case 0xD4: dsp_paused = 0; break;
    case 0xD1: dsp_audible = 1; break;
    case 0xD3: dsp_audible = 0; break;
    case 0xF2: dsp_irq = 1; break;
    default:
        if (trace_dos) fprintf(stderr, "Sound Blaster command %02x ignored\n", dsp_cmd);
    }
}

static void dsp_write(u8 v)
{
    if (dsp_got < dsp_need) dsp_args[dsp_got++] = v;
    else {
        dsp_cmd = v;
        dsp_got = 0;
        dsp_need = v == 0x14 || v == 0x74 || v == 0x75 || v == 0x80 ? 2 : v == 0x10 || v == 0x40 ? 1 : 0;
    }
    if (dsp_got == dsp_need) { dsp_run_command(); dsp_need = dsp_got = 0; }
}

/* Creative's 4-bit ADPCM: each nibble is a sign and a step, and the step size adapts. */
static int adpcm(int nibble)
{
    static const u8 unit[4] = {0, 1, 2, 4};
    int size = adpcm_scale, step = nibble & 7;
    int diff = size ? unit[size] * (2 * step + 1) : step;
    adpcm_ref += nibble & 8 ? -diff : diff;
    adpcm_ref = adpcm_ref < 0 ? 0 : adpcm_ref > 255 ? 255 : adpcm_ref;
    if (step >= 5 && size < 3) adpcm_scale++;
    if (step == 0 && size > 0) adpcm_scale--;
    return adpcm_ref - 128;
}

static u8 dma_read(void)
{
    u8 v = mem[(u32)(dma_page & 15) << 16 | dma_addr];
    dma_addr++;
    dma_count--;
    return v;
}

static void dsp_next_sample(void)
{
    dsp_prev = dsp_level;
    if (!dsp_silent && dma_masked) return;
    if (dsp_silent) dsp_level = 0;
    else if (!dsp_packed) dsp_level = dma_read() - 128;
    else {
        if (dsp_nibble >= 0) {
            dsp_level = adpcm(dsp_nibble);
            dsp_nibble = -1;
            if (--dsp_left == 0) dsp_irq = 1;
            return;
        }
        if (adpcm_need_ref) {
            adpcm_need_ref = 0;
            adpcm_ref = dma_read();
            if (--dsp_left == 0) { dsp_irq = 1; return; }
        }
        u8 v = dma_read();
        dsp_level = adpcm(v >> 4);
        dsp_nibble = v & 15;
        return;
    }
    if (--dsp_left == 0) dsp_irq = 1;
}

static int dsp_sample(void)
{
    if (dsp_left && !dsp_paused) {
        dsp_pos += dsp_rate / SOUND_RATE;
        while (dsp_pos >= 1 && dsp_left) { dsp_pos -= 1; dsp_next_sample(); }
    } else if (dsp_level | dsp_prev) {   /* fall back to silence without a click */
        dsp_level -= (dsp_level > 0) - (dsp_level < 0);
        dsp_prev = dsp_level;
        dsp_pos = 0;
    }
    if (!dsp_audible) return 0;
    return (int)((dsp_prev + (dsp_level - dsp_prev) * (dsp_pos < 1 ? dsp_pos : 1)) * 150);
}

int sound_irq(void)
{
    if (!dsp_irq || pic_mask >> SB_IRQ & 1) return -1;
    dsp_irq = 0;
    return 8 + SB_IRQ;
}

/* ---------- PC speaker ---------- */

static u8 speaker_ctl, pit2_lo, pit2_state;
static u32 pit2_div = 0x10000;
static double speaker_phase, speaker_dc, effect_pos;

/* A sound effect: every byte holds two samples of 4 bits, the low half first. The
 * speaker is on for a part of each sample that grows with its value. */
static struct { u16 seg, off; u32 samples; double rate; int on; } effect;

static int speaker_sample(void)
{
    double level = 0;
    if (effect.on) {
        u32 n = (u32)effect_pos;
        effect_pos += effect.rate / SOUND_RATE;
        if (n < effect.samples) {
            u8 b = mem[(u32)effect.seg * 16 + (u16)(effect.off + n / 2)];
            level = (n & 1 ? b >> 4 : b & 15) / 15.0;
        }
    } else if ((speaker_ctl & 3) == 3) {
        for (int i = 0; i < 8; i++) {
            speaker_phase += (double)PIT_HZ / pit2_div / SOUND_RATE / 8;
            speaker_phase -= (int)speaker_phase;
            level += speaker_phase < 0.5 ? 0.125 : 0;
        }
    } else level = speaker_ctl >> 1 & 1;
    speaker_dc += (level - speaker_dc) * 0.002;
    return (int)((level - speaker_dc) * 8000);
}

/* The program does nothing else while an effect plays, and interrupts are off. */
void speaker_play(u16 off, u16 seg, u16 bytes, u16 divisor, u8 times)
{
#ifdef CHECK
    if (checking) check_abort(STOP_IO);
#endif
    divisor = divisor & 0xFF ? divisor & 0xFF : 0x100;      /* the program sets only the low byte */
    IF = 0;
    for (int i = 0; i < (times ? times : 1) && bytes; i++) {
        sound_run();
        effect.seg = seg; effect.off = off; effect.samples = bytes * 2u;
        effect.rate = (double)PIT_HZ / divisor;
        effect_pos = 0; effect.on = 1;
        uint64_t end = host_time() + (uint64_t)(effect.samples / effect.rate * 1e6);
        while (host_time() < end) { host_idle(); poll_slow(); }
        sound_run();
        effect.on = 0;
    }
    IF = 1;
}

/* ---------- ports ---------- */

int sound_port_in(u16 port, u8 *v)
{
    switch (port) {
    case 0x21: *v = pic_mask; return 1;
    case 0xA1: *v = pic2_mask; return 1;
    case 0x61: { static u8 refresh; refresh ^= 0x10; *v = refresh | speaker_ctl; return 1; }
    case 0x388: case SB_BASE + 8: *v = opl_status(); return 1;
    case SB_BASE + 0xA: *v = dsp_reply; dsp_has_reply = 0; return 1;
    case SB_BASE + 0xC: *v = 0x7F; return 1;                    /* ready for a command */
    case SB_BASE + 0xE: *v = dsp_has_reply ? 0xFF : 0x7F; return 1;
    }
    return 0;
}

void sound_port_out(u16 port, u8 v)
{
    sound_run();                      /* what was set until now lasts until now */
    switch (port) {
    case 0x02: case 0x03: {
        u16 *r = port == 2 ? &dma_addr : &dma_count;
        *r = dma_flip ? (u16)((*r & 0xFF) | v << 8) : (u16)((*r & 0xFF00) | v);
        dma_flip ^= 1;
        break;
    }
    case 0x0A: if ((v & 3) == 1) dma_masked = v >> 2 & 1; break;
    case 0x0C: dma_flip = 0; break;
    case 0x83: dma_page = v; break;
    case 0x21: pic_mask = v; break;
    case 0xA1: pic2_mask = v; break;
    case 0x42:
        if (!pit2_state) { pit2_lo = v; pit2_state = 1; break; }
        pit2_state = 0;
        pit2_div = (u32)v << 8 | pit2_lo;
        if (!pit2_div) pit2_div = 0x10000;
        break;
    case 0x43: if (v >> 6 == 2) pit2_state = 0; break;
    case 0x61: speaker_ctl = v & 3; break;
    case 0x388: case SB_BASE + 8: opl_reg = v; break;
    case 0x389: case SB_BASE + 9: opl_write(v); break;
    case SB_BASE + 6:
        if (dsp_reset && !v) {
            dsp_reply = 0xAA; dsp_has_reply = 1;
            dsp_left = dsp_need = dsp_got = dsp_irq = dsp_paused = dsp_audible = 0;
        }
        dsp_reset = v & 1;
        break;
    case SB_BASE + 0xC: dsp_write(v); break;
    }
}

/* ---------- output ---------- */

void sound_run(void)
{
    static uint64_t done;             /* samples made since start */
    static int16_t buf[1024];
    uint64_t due = host_time() * SOUND_RATE / 1000000;
    if (!opl) { opl = OPL_new(OPL_CLOCK, SOUND_RATE); OPL_setChipType(opl, 2); done = due; }
    if (due > done + SOUND_RATE) done = due - SOUND_RATE;   /* the program was stopped for a while */
    while (done < due) {
        int n = due - done < 1024 ? (int)(due - done) : 1024;
        for (int i = 0; i < n; i++) {
            int s = OPL_calc(opl) * 2 + dsp_sample() + speaker_sample();
            buf[i] = (int16_t)(s > 32767 ? 32767 : s < -32768 ? -32768 : s);
        }
        host_audio(buf, n);
        done += (uint64_t)n;
    }
}

/* Choose the sound card the way the original SOUND.EXE did: a number in CKIT.CFG. */
int sound_choose(const char *game_dir, const char *name)
{
    static const struct { const char *name; u8 number; } cards[] = {
        {"speaker", 0}, {"adlib", 1}, {"sb", 2}, {"none", 5}};
    char path[1100];
    for (unsigned i = 0; i < sizeof cards / sizeof *cards; i++) {
        if (strcasecmp(name, cards[i].name)) continue;
        snprintf(path, sizeof path, "%s/DISK1/CKIT.CFG", game_dir);
        FILE *f = fopen(path, "r+b");
        if (!f) { perror(path); return 0; }
        fseek(f, 2, SEEK_SET);
        fputc(cards[i].number, f);
        fputc(0, f);
        return !fclose(f);
    }
    fprintf(stderr, "frua: unknown sound card '%s'; use sb, adlib, speaker or none\n", name);
    return 0;
}
