/* SPDX-License-Identifier: GPL-3.0-or-later */
/* What the readable code in code/ is written with. */
#ifndef CODE_H
#define CODE_H
#include "cpu.h"
#include <stdlib.h>

/* The game's data segment. gw_1234 is the word at offset 1234 (hexadecimal),
 * gb_1234 the byte there; gw(x) and gb(x) take a computed offset. */
typedef u16 __attribute__((aligned(1), may_alias)) word_in_memory;
enum { DATA_SEGMENT = 0x32F4 };
#define gb(off) (mem[DATA_SEGMENT * 16 + (u16)(off)])
#define gw(off) (*(word_in_memory *)&gb(off))

/* Some functions pass addresses of their variables around, so those variables
 * live on the game's own stack, below fp. */
#define local_b(at) (mem[SS * 16 + (u16)(fp + (at))])
#define local_w(at) (*(word_in_memory *)&local_b(at))
#ifdef CHECK                            /* the same start for both versions of a function */
extern int clear_byte;
#define CLEAR(size) memset(mem + SS * 16 + SP, clear_byte, size)
#include <string.h>
#else
#define CLEAR(size)
#endif
#define ENTER(size) u16 old_sp = SP, fp = SP; SP -= (size); CLEAR(size)
#define ENTER_ARGS(size, ...) u16 old_sp = SP, fp = enter_args(size, __VA_ARGS__)
#define LEAVE() (SP = old_sp)

#define ARGS(...) (int)(sizeof((const u16[]){__VA_ARGS__}) / 2), (const u16[]){__VA_ARGS__}
#define NO_ARGS 0, (const u16 *)0

/* A far pointer to a text in the data segment: its offset and segment. The
 * text itself is only shown here for the reader. */
#define TEXT(at, text) (at), DATA_SEGMENT

#define WORD(high, low) ((u16)((u8)(high) << 8 | (u8)(low)))
#define LONG(high, low) ((u32)(u16)(high) << 16 | (u16)(low))

/* Call a function that takes its arguments from the game's stack. The result
 * is DX:AX. With pops the function removes the arguments itself. */
u32 call_asm(void (*f)(void), int n, const u16 *args, int pops);
u32 call_pointer(u16 seg, u16 off, int n, const u16 *args);
u16 enter_args(int size, int n, const u16 *args, int more, const u16 *extra);
void copy_far(u16 to_seg, u16 to_off, u16 from_seg, u16 from_off, u16 size);
_Noreturn void bad_switch(void);

/* Division as the processor does it: stops the game on division by zero. */
int sdiv(int a, int b);
int srem(int a, int b);
u32 udiv(u32 a, u32 b);
u32 urem(u32 a, u32 b);
/* Long division as the C library of the game does it. */
u32 sdiv32(u32 a, u32 b);
u32 srem32(u32 a, u32 b);
u32 udiv32(u32 a, u32 b);
u32 urem32(u32 a, u32 b);
#endif
