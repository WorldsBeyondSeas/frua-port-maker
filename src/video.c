/* SPDX-License-Identifier: GPL-3.0-or-later */
/* The parts of a VGA that the game uses: 256-colour modes, chained or planar. */
#include "cpu.h"
#include "host.h"

static u8 vram[4][0x10000], latch[4];
static u8 seq[8], gc[16], crtc[32], attr[32];
static u8 seq_i, gc_i, crtc_i, attr_i, attr_flip;
static u8 dac[768], dac_mask = 0xFF;
static int dac_r, dac_w, mode = 3;

void video_set_mode(int m)
{
    if (!(m & 0x80)) memset(vram, 0, sizeof vram);
    mode = m & 0x7F;
    memset(seq, 0, sizeof seq);
    memset(gc, 0, sizeof gc);
    memset(crtc, 0, sizeof crtc);
    seq[2] = 0x0F;
    seq[4] = mode == 0x13 ? 0x0E : 0x06;
    gc[5] = mode == 0x13 ? 0x40 : 0;
    gc[8] = 0xFF;
    crtc[9] = 0x41;
    crtc[0x13] = 0x28;
    static const u8 ega[16][3] = {
        {0,0,0},{0,0,42},{0,42,0},{0,42,42},{42,0,0},{42,0,42},{42,21,0},{42,42,42},
        {21,21,21},{21,21,63},{21,63,21},{21,63,63},{63,21,21},{63,21,63},{63,63,21},{63,63,63}};
    memset(dac, 0, sizeof dac);
    memcpy(dac, ega, sizeof ega);
}

int video_get_mode(void) { return mode; }

u8 vga_read(u32 off)
{
    if (seq[4] & 8) return vram[off & 3][off & 0xFFFC];
    for (int p = 0; p < 4; p++) latch[p] = vram[p][off];
    if (gc[5] & 8) {
        u8 r = 0xFF;
        for (int p = 0; p < 4; p++)
            if (gc[7] >> p & 1) r &= (u8)~(latch[p] ^ (gc[2] >> p & 1 ? 0xFF : 0));
        return r;
    }
    return latch[gc[4] & 3];
}

static u8 logic(u8 v, u8 l)
{
    switch (gc[3] >> 3 & 3) {
    case 1: return v & l;
    case 2: return v | l;
    case 3: return v ^ l;
    }
    return v;
}

void vga_write(u32 off, u8 v)
{
    if (seq[4] & 8) {
        if (seq[2] >> (off & 3) & 1) vram[off & 3][off & 0xFFFC] = v;
        return;
    }
    int wm = gc[5] & 3, rot = gc[3] & 7;
    u8 r = (u8)(v >> rot | v << (8 - rot));
    for (int p = 0; p < 4; p++) {
        if (!(seq[2] >> p & 1)) continue;
        u8 m = gc[8], x;
        switch (wm) {
        case 0: x = gc[1] >> p & 1 ? (gc[0] >> p & 1 ? 0xFF : 0) : r; break;
        case 1: vram[p][off] = latch[p]; continue;
        case 2: x = v >> p & 1 ? 0xFF : 0; break;
        default: x = gc[0] >> p & 1 ? 0xFF : 0; m &= r; break;
        }
        vram[p][off] = (logic(x, latch[p]) & m) | (latch[p] & (u8)~m);
    }
}

u8 video_port_in(u16 port)
{
    switch (port) {
    case 0x3C0: return attr_i;
    case 0x3C1: return attr[attr_i & 31];
    case 0x3C4: return seq_i;
    case 0x3C5: return seq[seq_i & 7];
    case 0x3C6: return dac_mask;
    case 0x3C9: { u8 v = dac[dac_r]; dac_r = (dac_r + 1) % 768; return v; }
    case 0x3CC: return 0x63;
    case 0x3CE: return gc_i;
    case 0x3CF: return gc[gc_i & 15];
    case 0x3D4: return crtc_i;
    case 0x3D5: return crtc[crtc_i & 31];
    case 0x3DA: {
        /* 70 Hz: 14286 us a frame, the last 1.3 ms or so are the retrace. */
        uint64_t t = host_time();
        attr_flip = 0;
        return t % 14286 > 12900 ? 9 : t / 16 & 1;
    }
    }
    return 0xFF;
}

void video_port_out(u16 port, u8 v)
{
    switch (port) {
    case 0x3C0:
        if (!attr_flip) attr_i = v; else attr[attr_i & 31] = v;
        attr_flip ^= 1;
        break;
    case 0x3C4: seq_i = v; break;
    case 0x3C5: seq[seq_i & 7] = v; break;
    case 0x3C6: dac_mask = v; break;
    case 0x3C7: dac_r = v * 3; break;
    case 0x3C8: dac_w = v * 3; break;
    case 0x3C9: dac[dac_w] = v & 63; dac_w = (dac_w + 1) % 768; break;
    case 0x3CE: gc_i = v; break;
    case 0x3CF: gc[gc_i & 15] = v; break;
    case 0x3D4: crtc_i = v; break;
    case 0x3D5: crtc[crtc_i & 31] = v; break;
    }
}

void video_render(uint32_t *out)
{
    uint32_t pal[256];
    for (int i = 0; i < 256; i++) {
        const u8 *c = dac + (i & dac_mask) * 3;
        pal[i] = 0xFF000000u | (uint32_t)(c[0] << 2 | c[0] >> 4) << 16
               | (uint32_t)(c[1] << 2 | c[1] >> 4) << 8 | (uint32_t)(c[2] << 2 | c[2] >> 4);
    }
    if (mode != 0x13) {
        memset(out, 0, 320 * 200 * 4);
        return;
    }
    u32 start = crtc[0x0C] << 8 | crtc[0x0D], pitch = crtc[0x13] * 2;
    int chain = seq[4] & 8;
    for (int y = 0; y < 200; y++)
        for (int x = 0; x < 320; x++) {
            u32 a = chain ? (start * 4 + (u32)y * pitch * 4 + (x & ~3)) & 0xFFFC
                          : (start + (u32)y * pitch + (x >> 2)) & 0xFFFF;
            out[y * 320 + x] = pal[vram[x & 3][a]];
        }
}

/* For tests: keep a copy of the state (1) or go back to it (0); describe it. */
#define STATE(F) F(vram) F(latch) F(seq) F(gc) F(crtc) F(attr) F(seq_i) F(gc_i) F(crtc_i) F(attr_i) \
    F(attr_flip) F(dac) F(dac_mask) F(dac_r) F(dac_w) F(mode)
static uint8_t kept[1 << 19];
size_t video_state(uint8_t *to)
{
    uint8_t *p = to;
#define PUT(x) memcpy(p, &x, sizeof x); p += sizeof x;
    STATE(PUT)
    return (size_t)(p - to);
}
void video_keep(int keep)
{
    if (keep) { video_state(kept); return; }
    uint8_t *p = kept;
#define GET(x) memcpy(&x, p, sizeof x); p += sizeof x;
    STATE(GET)
}
