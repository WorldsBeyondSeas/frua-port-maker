/* SPDX-License-Identifier: GPL-3.0-or-later */
/* A small 8086/80186 interpreter for the only code that is not part of
 * ckit.exe: the sound drivers (DISK1, .ADV files) that the game loads at run time. */
#include "cpu.h"
#include "host.h"
#include <stdio.h>

static u16 ip, cs;
static u8 parity;                     /* low byte of the last result */
static u16 *const regs16[8] = {&AX, &CX, &DX, &BX, &SP, &BP, &SI, &DI};
static u8 *const regs8[8] = {&AL, &CL, &DL, &BL, &AH, &CH, &DH, &BH};
static u16 *const sregs[4] = {&ES, &cs, &SS, &DS};

struct operand { int reg; u16 seg, off; };   /* reg < 0: memory */

static u8 fetch8(void) { return R8(cs, ip++); }
static u16 fetch16(void) { u16 v = R16(cs, ip); ip += 2; return v; }

static struct operand modrm(u8 b, int over, u16 cs_seg)
{
    struct operand o = {b & 7, 0, 0};
    int mod = b >> 6, rm = b & 7;
    if (mod == 3) return o;
    o.reg = -1;
    int use_ss = 0;
    switch (rm) {
    case 0: o.off = (u16)(BX + SI); break;
    case 1: o.off = (u16)(BX + DI); break;
    case 2: o.off = (u16)(BP + SI); use_ss = 1; break;
    case 3: o.off = (u16)(BP + DI); use_ss = 1; break;
    case 4: o.off = SI; break;
    case 5: o.off = DI; break;
    case 6: if (mod) { o.off = BP; use_ss = 1; } else o.off = fetch16(); break;
    case 7: o.off = BX; break;
    }
    if (mod == 1) o.off += (u16)(s8)fetch8();
    if (mod == 2) o.off += fetch16();
    o.seg = over == 1 ? cs_seg : over >= 0 ? *sregs[over] : use_ss ? SS : DS;
    return o;
}
static u16 get(struct operand o, int w)
{
    if (o.reg >= 0) return w ? *regs16[o.reg] : *regs8[o.reg];
    return w ? R16(o.seg, o.off) : R8(o.seg, o.off);
}
static void put(struct operand o, int w, u16 v)
{
    if (o.reg >= 0) { if (w) *regs16[o.reg] = v; else *regs8[o.reg] = (u8)v; }
    else if (w) W16(o.seg, o.off, v);
    else W8(o.seg, o.off, (u8)v);
}

static u16 result(u32 r, int w)
{
    u16 z = w ? (u16)r : (u8)r;
    ZF = z == 0; SF = z >> (w ? 15 : 7); parity = (u8)z;
    return z;
}
static u16 alu(int op, u16 x, u16 y, int w)
{
    int top = w ? 15 : 7;
    u32 r;
    switch (op) {
    case 0: case 2:
        r = (u32)x + y + (op == 2 ? CF : 0);
        CF = r >> (top + 1) & 1; OF = ((x ^ r) & (y ^ r)) >> top & 1; AF = (x ^ y ^ r) >> 4 & 1;
        break;
    case 3: case 5: case 7:
        r = (u32)x - y - (op == 3 ? CF : 0);
        CF = r >> (top + 1) & 1; OF = ((x ^ y) & (x ^ r)) >> top & 1; AF = (x ^ y ^ r) >> 4 & 1;
        break;
    default:
        r = op == 1 ? x | y : op == 4 ? x & y : x ^ y;
        CF = OF = 0;
    }
    return result(r, w);
}
static u16 shift(int op, u16 v, u8 n, int w)
{
    switch (op) {
    case 0: return w ? rol16(v, n) : rol8((u8)v, n);
    case 1: return w ? ror16(v, n) : ror8((u8)v, n);
    case 2: return w ? rcl16(v, n) : rcl8((u8)v, n);
    case 3: return w ? rcr16(v, n) : rcr8((u8)v, n);
    case 5: v = w ? shr16(v, n) : shr8((u8)v, n); break;
    case 7: v = w ? sar16(v, n) : sar8((u8)v, n); break;
    default: v = w ? shl16(v, n) : shl8((u8)v, n); break;
    }
    parity = (u8)v;
    return v;
}
static int cond(int c)
{
    int r = 0;
    switch (c >> 1) {
    case 0: r = OF; break;
    case 1: r = CF; break;
    case 2: r = ZF; break;
    case 3: r = CF | ZF; break;
    case 4: r = SF; break;
    case 5: r = !__builtin_parity(parity); break;
    case 6: r = SF != OF; break;
    case 7: r = ZF | (SF != OF); break;
    }
    return r ^ (c & 1);
}

_Noreturn static void unknown(u16 at, u8 op)
{
    fprintf(stderr, "frua: driver instruction %02x at %04x:%04x is not supported\n", op, cs, at);
    host_exit(1);
}

/* Call translated code from a driver, or carry on if the target is a driver. */
static void far_call(u16 s, u16 o)
{
    if (is_driver_code(s)) { cs = s; ip = o; return; }
    u16 rs = cs, ro = ip;
    dispatch(s, o);
    cs = rs; ip = ro;
}

/* Run from seg:off until the function there returns. */
void interp(u16 seg, u16 off)
{
    u16 save_cs = cs, save_ip = ip, start_sp = SP;
    cs = seg; ip = off;
    for (;;) {
        if (--poll_budget < 0) {      /* interrupts run on this same state */
            u16 c = cs, i = ip;
            u8 p = parity;
            poll_slow();
            cs = c; ip = i; parity = p;
        }
        u16 at = ip;
        int over = -1, rep = 0;
        u8 op;
        for (;;) {
            op = fetch8();
            if ((op & 0xE7) == 0x26) over = op >> 3 & 3;
            else if (op == 0xF3) rep = 1;
            else if (op == 0xF2) rep = 2;
            else break;
        }
        int w = op & 1;
        u16 dseg = over == 1 ? cs : over >= 0 ? *sregs[over] : DS;
        struct operand o;
        u8 b;
        u16 x, y;

        if (op < 0x40 && (op & 7) < 6) {
            int f = op >> 3;
            if ((op & 7) < 4) {
                b = fetch8(); o = modrm(b, over, cs);
                struct operand r = {b >> 3 & 7, 0, 0};
                if (op & 2) { x = alu(f, get(r, w), get(o, w), w); if (f != 7) put(r, w, x); }
                else { x = alu(f, get(o, w), get(r, w), w); if (f != 7) put(o, w, x); }
            } else {
                o = (struct operand){0, 0, 0};
                x = alu(f, get(o, w), w ? fetch16() : fetch8(), w);
                if (f != 7) put(o, w, x);
            }
            continue;
        }
        switch (op) {
        case 0x06: case 0x0E: case 0x16: case 0x1E: PUSH(*sregs[op >> 3]); break;
        case 0x07: case 0x17: case 0x1F: *sregs[op >> 3] = POP(); break;
        case 0x27: daa(); break;
        case 0x40: case 0x41: case 0x42: case 0x43: case 0x44: case 0x45: case 0x46: case 0x47:
        case 0x48: case 0x49: case 0x4A: case 0x4B: case 0x4C: case 0x4D: case 0x4E: case 0x4F: {
            u8 c = CF;
            *regs16[op & 7] = alu(op & 8 ? 5 : 0, *regs16[op & 7], 1, 1);
            CF = c;
            break;
        }
        case 0x50: case 0x51: case 0x52: case 0x53: case 0x54: case 0x55: case 0x56: case 0x57:
            x = *regs16[op & 7]; PUSH(x); break;
        case 0x58: case 0x59: case 0x5A: case 0x5B: case 0x5C: case 0x5D: case 0x5E: case 0x5F:
            x = POP(); *regs16[op & 7] = x; break;
        case 0x60: x = SP; PUSH(AX); PUSH(CX); PUSH(DX); PUSH(BX); PUSH(x); PUSH(BP); PUSH(SI); PUSH(DI); break;
        case 0x61: DI = POP(); SI = POP(); BP = POP(); POP(); BX = POP(); DX = POP(); CX = POP(); AX = POP(); break;
        case 0x68: x = fetch16(); PUSH(x); break;
        case 0x6A: x = (u16)(s8)fetch8(); PUSH(x); break;
        case 0x80: case 0x81: case 0x82: case 0x83:
            b = fetch8(); o = modrm(b, over, cs);
            y = op == 0x81 ? fetch16() : op == 0x83 ? (u16)(s8)fetch8() : fetch8();
            x = alu(b >> 3 & 7, get(o, w), y, w);
            if ((b >> 3 & 7) != 7) put(o, w, x);
            break;
        case 0x84: case 0x85:
            b = fetch8(); o = modrm(b, over, cs);
            alu(4, get(o, w), get((struct operand){b >> 3 & 7, 0, 0}, w), w);
            break;
        case 0x86: case 0x87: {
            b = fetch8(); o = modrm(b, over, cs);
            struct operand r = {b >> 3 & 7, 0, 0};
            x = get(o, w); put(o, w, get(r, w)); put(r, w, x);
            break;
        }
        case 0x88: case 0x89:
            b = fetch8(); o = modrm(b, over, cs);
            put(o, w, get((struct operand){b >> 3 & 7, 0, 0}, w));
            break;
        case 0x8A: case 0x8B:
            b = fetch8(); o = modrm(b, over, cs);
            put((struct operand){b >> 3 & 7, 0, 0}, w, get(o, w));
            break;
        case 0x8C: b = fetch8(); o = modrm(b, over, cs); put(o, 1, *sregs[b >> 3 & 3]); break;
        case 0x8D: b = fetch8(); o = modrm(b, over, cs); *regs16[b >> 3 & 7] = o.off; break;
        case 0x8E: b = fetch8(); o = modrm(b, over, cs); *sregs[b >> 3 & 3] = get(o, 1); break;
        case 0x8F: b = fetch8(); o = modrm(b, over, cs); x = POP(); put(o, 1, x); break;
        case 0x90: break;
        case 0x91: case 0x92: case 0x93: case 0x94: case 0x95: case 0x96: case 0x97:
            x = AX; AX = *regs16[op & 7]; *regs16[op & 7] = x; break;
        case 0x98: AX = (u16)(s8)AL; break;
        case 0x99: DX = AX & 0x8000 ? 0xFFFF : 0; break;
        case 0x9A: x = fetch16(); y = fetch16(); PUSH(cs); PUSH(ip); far_call(y, x); break;
        case 0x9C: PUSH(get_flags()); break;
        case 0x9D: x = POP(); set_flags(x); break;
        case 0x9E: CF = AH & 1; parity = AH & 4 ? 0 : 1; AF = AH >> 4 & 1; ZF = AH >> 6 & 1; SF = AH >> 7; break;
        case 0x9F: AH = (u8)get_flags(); break;
        case 0xA0: x = fetch16(); AL = R8(dseg, x); break;
        case 0xA1: x = fetch16(); AX = R16(dseg, x); break;
        case 0xA2: x = fetch16(); W8(dseg, x, AL); break;
        case 0xA3: x = fetch16(); W16(dseg, x, AX); break;
        case 0xA4: movsb(dseg, rep); break;
        case 0xA5: movsw(dseg, rep); break;
        case 0xA6: cmpsb(dseg, rep); break;
        case 0xA7: cmpsw(dseg, rep); break;
        case 0xA8: alu(4, AL, fetch8(), 0); break;
        case 0xA9: alu(4, AX, fetch16(), 1); break;
        case 0xAA: stosb(0, rep); break;
        case 0xAB: stosw(0, rep); break;
        case 0xAC: lodsb(dseg, 0); break;
        case 0xAD: lodsw(dseg, 0); break;
        case 0xAE: scasb(0, rep); break;
        case 0xAF: scasw(0, rep); break;
        case 0xB0: case 0xB1: case 0xB2: case 0xB3: case 0xB4: case 0xB5: case 0xB6: case 0xB7:
            *regs8[op & 7] = fetch8(); break;
        case 0xB8: case 0xB9: case 0xBA: case 0xBB: case 0xBC: case 0xBD: case 0xBE: case 0xBF:
            *regs16[op & 7] = fetch16(); break;
        case 0xC0: case 0xC1: case 0xD0: case 0xD1: case 0xD2: case 0xD3: {
            b = fetch8(); o = modrm(b, over, cs);
            u8 n = op < 0xD0 ? fetch8() : op < 0xD2 ? 1 : CL;
            put(o, w, shift(b >> 3 & 7, get(o, w), n, w));
            break;
        }
        case 0xC2: case 0xC3: x = op == 0xC2 ? fetch16() : 0; ip = POP(); SP += x; break;
        case 0xCA: case 0xCB:
            x = op == 0xCA ? fetch16() : 0;
            ip = POP(); cs = POP(); SP += x;
            if ((u16)(SP - start_sp) < 0x8000 && SP != start_sp) goto out;
            if (!is_driver_code(cs)) far_call(cs, ip);
            break;
        case 0xCF:
            ip = POP(); cs = POP(); x = POP(); set_flags(x);
            if ((u16)(SP - start_sp) < 0x8000 && SP != start_sp) goto out;
            break;
        case 0xC4: case 0xC5:
            b = fetch8(); o = modrm(b, over, cs);
            x = R16(o.seg, o.off); y = R16(o.seg, (u16)(o.off + 2));
            *regs16[b >> 3 & 7] = x;
            if (op == 0xC4) ES = y; else DS = y;
            break;
        case 0xC6: case 0xC7:
            b = fetch8(); o = modrm(b, over, cs);
            put(o, w, w ? fetch16() : fetch8());
            break;
        case 0xC9: SP = BP; BP = POP(); break;
        case 0xCD: x = fetch8(); y = cs; { u16 i = ip; dos_int(x); cs = y; ip = i; } break;
        case 0xD7: AL = R8(dseg, (u16)(BX + AL)); break;
        case 0xE0: case 0xE1: case 0xE2:
            x = (u16)(s8)fetch8();
            if (--CX && (op == 0xE2 || ZF == (op & 1))) ip += x;
            break;
        case 0xE3: x = (u16)(s8)fetch8(); if (!CX) ip += x; break;
        case 0xE4: AL = port_in8(fetch8()); break;
        case 0xE5: AX = port_in16(fetch8()); break;
        case 0xE6: port_out8(fetch8(), AL); break;
        case 0xE7: port_out16(fetch8(), AX); break;
        case 0xE8: x = fetch16(); PUSH(ip); ip += x; break;
        case 0xE9: x = fetch16(); ip += x; break;
        case 0xEA:
            x = fetch16(); y = fetch16();
            if (!is_driver_code(y)) { dispatch(y, x); goto out; }
            cs = y; ip = x;
            break;
        case 0xEB: x = (u16)(s8)fetch8(); ip += x; break;
        case 0xEC: AL = port_in8(DX); break;
        case 0xED: AX = port_in16(DX); break;
        case 0xEE: port_out8(DX, AL); break;
        case 0xEF: port_out16(DX, AX); break;
        case 0xF5: CF ^= 1; break;
        case 0xF6: case 0xF7:
            b = fetch8(); o = modrm(b, over, cs); x = get(o, w);
            switch (b >> 3 & 7) {
            case 0: case 1: alu(4, x, w ? fetch16() : fetch8(), w); break;
            case 2: put(o, w, (u16)~x); break;
            case 3: put(o, w, alu(5, 0, x, w)); break;
            case 4: if (w) mul16(x); else mul8((u8)x); break;
            case 5: if (w) imul16(x); else imul8((u8)x); break;
            case 6: if (w) div16(x); else div8((u8)x); break;
            case 7: if (w) idiv16(x); else idiv8((u8)x); break;
            }
            break;
        case 0xF8: CF = 0; break;
        case 0xF9: CF = 1; break;
        case 0xFA: IF = 0; break;
        case 0xFB: IF = 1; break;
        case 0xFC: DF = 0; break;
        case 0xFD: DF = 1; break;
        case 0xFE: case 0xFF: {
            b = fetch8(); o = modrm(b, over, cs);
            int f = b >> 3 & 7;
            x = get(o, w);
            if (f < 2) {
                u8 c = CF;
                put(o, w, alu(f ? 5 : 0, x, 1, w));
                CF = c;
            } else if (!w) unknown(at, op);
            else if (f == 2) { PUSH(ip); ip = x; }
            else if (f == 4) ip = x;
            else if (f == 6) PUSH(x);
            else {
                y = R16(o.seg, (u16)(o.off + 2));
                if (f == 3) { PUSH(cs); PUSH(ip); far_call(y, x); }
                else if (f == 5 && is_driver_code(y)) { cs = y; ip = x; }
                else if (f == 5) { dispatch(y, x); goto out; }
                else unknown(at, op);
            }
            break;
        }
        default:
            if ((op & 0xF0) == 0x70) { x = (u16)(s8)fetch8(); if (cond(op & 15)) ip += x; break; }
            unknown(at, op);
        }
    }
out:
    cs = save_cs; ip = save_ip;
}
