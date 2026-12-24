/* SPDX-License-Identifier: GPL-3.0-or-later */
/* Support for the readable code in code/. */
#include "code.h"
#include <stdio.h>
#include "host.h"

u32 call_asm(void (*f)(void), int n, const u16 *args, int pops)
{
    for (int i = n; i--;) PUSH(args[i]);
    PUSH(0); PUSH(0);
    f();
    if (!pops) SP += (u16)(2 * n);
    return LONG(DX, AX);
}

u32 call_pointer(u16 seg, u16 off, int n, const u16 *args)
{
    for (int i = n; i--;) PUSH(args[i]);
    PUSH(0); PUSH(0);
    dispatch(seg, off);
    SP += (u16)(2 * n);
    return LONG(DX, AX);
}

u16 enter_args(int size, int n, const u16 *args, int more, const u16 *extra)
{
    for (int i = more; i--;) PUSH(extra[i]);
    for (int i = n; i--;) PUSH(args[i]);
    SP -= 6;
    u16 fp = SP;
    SP -= (u16)size;
    CLEAR(size);
    return fp;
}

void f_10d7_2b3e(void);
void copy_far(u16 to_seg, u16 to_off, u16 from_seg, u16 from_off, u16 size)
{
    CX = size;
    call_asm(f_10d7_2b3e, ARGS(from_off, from_seg, to_off, to_seg), 1);
}

_Noreturn void bad_switch(void)
{
    fprintf(stderr, "frua: a switch got a value it has no case for\n");
    host_exit(1);
}

static void zero(int b) { if (!b) cpu_int(0); }
int sdiv(int a, int b) { zero(b); return a / b; }
int srem(int a, int b) { zero(b); return a % b; }
u32 udiv(u32 a, u32 b) { zero(b != 0); return a / b; }
u32 urem(u32 a, u32 b) { zero(b != 0); return a % b; }

u32 udiv32(u32 a, u32 b) { return b ? a / b : 0xFFFFFFFF; }
u32 urem32(u32 a, u32 b) { return b ? a % b : a; }
static u32 size32(u32 a) { return a >> 31 ? -a : a; }
u32 sdiv32(u32 a, u32 b)
{
    u32 q = udiv32(size32(a), size32(b));
    return (a ^ b) >> 31 ? -q : q;
}
u32 srem32(u32 a, u32 b)              /* the game's library gives this sign, not that of a */
{
    u32 r = urem32(size32(a), size32(b));
    return (a ^ b) >> 31 ? -r : r;
}
