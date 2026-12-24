/* SPDX-License-Identifier: GPL-3.0-or-later */
/* The machine that the translated code runs on: registers, flags, memory. */
#ifndef CPU_H
#define CPU_H
#include <stdint.h>
#include <string.h>

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef int8_t s8;
typedef int16_t s16;
typedef int32_t s32;

/* Little-endian hosts only (x86-64 and Apple silicon both are). */
typedef union { u16 w; struct { u8 l, h; } b; } reg16;
struct cpu {
    reg16 ax, bx, cx, dx;
    u16 si, di, bp, sp, ds, es, ss;
    u8 cf, zf, sf, of, af, df, iflag;
};
extern struct cpu cpu;
extern u8 mem[0x110000];

#define AX cpu.ax.w
#define BX cpu.bx.w
#define CX cpu.cx.w
#define DX cpu.dx.w
#define AL cpu.ax.b.l
#define AH cpu.ax.b.h
#define BL cpu.bx.b.l
#define BH cpu.bx.b.h
#define CL cpu.cx.b.l
#define CH cpu.cx.b.h
#define DL cpu.dx.b.l
#define DH cpu.dx.b.h
#define SI cpu.si
#define DI cpu.di
#define BP cpu.bp
#define SP cpu.sp
#define DS cpu.ds
#define ES cpu.es
#define SS cpu.ss
#define CF cpu.cf
#define ZF cpu.zf
#define SF cpu.sf
#define OF cpu.of
#define AF cpu.af
#define DF cpu.df
#define IF cpu.iflag

/* Video memory (A000-AFFF) goes through the VGA; everything else is RAM. */
u8 vga_read(u32 off);
void vga_write(u32 off, u8 v);
static inline u32 lin(u16 s, u16 o) { return ((u32)s << 4) + o; }
#define IS_VGA(a) ((u32)((a) - 0xA0000u) < 0x10000u)

static inline u8 R8(u16 s, u16 o)
{
    u32 a = lin(s, o);
    return IS_VGA(a) ? vga_read(a - 0xA0000) : mem[a];
}
static inline void W8(u16 s, u16 o, u8 v)
{
    u32 a = lin(s, o);
    if (IS_VGA(a)) vga_write(a - 0xA0000, v); else mem[a] = v;
}
static inline u16 R16(u16 s, u16 o)
{
    u32 a = lin(s, o);
    u16 v;
    if (IS_VGA(a) || o == 0xFFFF) return R8(s, o) | R8(s, (u16)(o + 1)) << 8;
    memcpy(&v, mem + a, 2);
    return v;
}
static inline void W16(u16 s, u16 o, u16 v)
{
    u32 a = lin(s, o);
    if (IS_VGA(a) || o == 0xFFFF) { W8(s, o, (u8)v); W8(s, (u16)(o + 1), v >> 8); return; }
    memcpy(mem + a, &v, 2);
}
static inline void PUSH(u16 v) { SP -= 2; W16(SS, SP, v); }
static inline u16 POP(void) { u16 v = R16(SS, SP); SP += 2; return v; }

/* Loops call POLL so that timer interrupts can be delivered. */
extern int poll_budget;
void poll_slow(void);
void speaker_play(u16 off, u16 seg, u16 bytes, u16 divisor, u8 times);
#define POLL() do { if (--poll_budget < 0) poll_slow(); } while (0)

struct func_entry { u32 addr; void (*fn)(void); const char *name; };
extern const struct func_entry func_table[];
extern const int func_count;
void dispatch(u16 seg, u16 off);
/* Code outside ckit.exe: a sound driver, loaded above the data group. */
int is_driver_code(u16 seg);
void interp(u16 seg, u16 off);
void bad_jump(u16 seg, u16 off);
void cpu_int(int n);
void dos_int(int n);
u16 get_flags(void);
void set_flags(u16 f);
void daa(void);
u8 port_in8(u16 port);
u16 port_in16(u16 port);
void port_out8(u16 port, u8 v);
void port_out16(u16 port, u16 v);

static inline void mul8(u8 v) { AX = (u16)(AL * v); CF = OF = AH != 0; }
static inline void mul16(u16 v) { u32 r = (u32)AX * v; AX = (u16)r; DX = r >> 16; CF = OF = DX != 0; }
static inline void imul8(u8 v) { s16 r = (s8)AL * (s8)v; AX = (u16)r; CF = OF = r != (s8)r; }
static inline void imul16(u16 v)
{
    s32 r = (s32)(s16)AX * (s16)v;
    AX = (u16)r; DX = (u16)((u32)r >> 16); CF = OF = r != (s16)r;
}
static inline void div8(u8 v)
{
    u16 a = AX;
    if (!v || a / v > 0xFF) { cpu_int(0); return; }
    AL = (u8)(a / v); AH = (u8)(a % v);
}
static inline void div16(u16 v)
{
    u32 a = (u32)DX << 16 | AX;
    if (!v || a / v > 0xFFFF) { cpu_int(0); return; }
    AX = (u16)(a / v); DX = (u16)(a % v);
}
static inline void idiv8(u8 v)
{
    s16 a = (s16)AX; int d = (s8)v, q;
    if (!d || (q = a / d) > 127 || q < -128) { cpu_int(0); return; }
    AL = (u8)q; AH = (u8)(a % d);
}
static inline void idiv16(u16 v)
{
    int64_t a = (s32)((u32)DX << 16 | AX), d = (s16)v, q;
    if (!d || (q = a / d) > 32767 || q < -32768) { cpu_int(0); return; }
    AX = (u16)q; DX = (u16)(a % d);
}

/* Shifts by a count. The 80286 and later use only the low five bits of it. */
#define SHIFTS(B, T, S) \
static inline void szf##B(T z) { ZF = z == 0; SF = z >> (B - 1); } \
static inline T shl##B(T x, u8 n) \
{ n &= 31; if (!n) return x; u32 r = n > B ? 0 : (u32)x << (n - 1); \
  CF = r >> (B - 1) & 1; T z = (T)(r << 1); OF = (z >> (B - 1)) ^ CF; szf##B(z); return z; } \
static inline T shr##B(T x, u8 n) \
{ n &= 31; if (!n) return x; u32 r = (u32)x >> (n - 1); \
  CF = r & 1; T z = (T)(r >> 1); OF = x >> (B - 1); szf##B(z); return z; } \
static inline T sar##B(T x, u8 n) \
{ n &= 31; if (!n) return x; s32 r = (s32)(S)x >> (n - 1); \
  CF = r & 1; T z = (T)(r >> 1); OF = 0; szf##B(z); return z; } \
static inline T rol##B(T x, u8 n) \
{ n &= 31; if (!n) return x; n %= B; if (n) x = (T)(x << n | x >> (B - n)); \
  CF = x & 1; OF = (x >> (B - 1)) ^ CF; return x; } \
static inline T ror##B(T x, u8 n) \
{ n &= 31; if (!n) return x; n %= B; if (n) x = (T)(x >> n | x << (B - n)); \
  CF = x >> (B - 1); OF = (x >> (B - 1) ^ x >> (B - 2)) & 1; return x; } \
static inline T rcl##B(T x, u8 n) \
{ for (n &= 31; n; n--) { u8 c = x >> (B - 1); x = (T)(x << 1 | CF); CF = c; \
  OF = (x >> (B - 1)) ^ CF; } return x; } \
static inline T rcr##B(T x, u8 n) \
{ for (n &= 31; n; n--) { u8 c = x & 1; x = (T)(x >> 1 | (T)CF << (B - 1)); CF = c; \
  OF = (x >> (B - 1) ^ x >> (B - 2)) & 1; } return x; }
SHIFTS(8, u8, s8)
SHIFTS(16, u16, s16)

/* String instructions. rep: 0 none, 1 REP/REPE, 2 REPNE. */
#define STRING_OPS(N, B, T) \
static inline void movs##N(u16 seg, int rep) \
{ u16 d = (u16)(DF ? -(B / 8) : B / 8); if (rep && !CX) return; \
  do { W##B(ES, DI, R##B(seg, SI)); SI += d; DI += d; } while (rep && --CX); } \
static inline void stos##N(u16 seg, int rep) \
{ u16 d = (u16)(DF ? -(B / 8) : B / 8); (void)seg; if (rep && !CX) return; \
  do { W##B(ES, DI, (T)AX); DI += d; } while (rep && --CX); } \
static inline void cmp_flags##N(T x, T y) \
{ T z = (T)(x - y); CF = x < y; ZF = z == 0; SF = z >> (B - 1); \
  OF = ((x ^ y) & (x ^ z)) >> (B - 1) & 1; } \
static inline void scas##N(u16 seg, int rep) \
{ u16 d = (u16)(DF ? -(B / 8) : B / 8); (void)seg; if (rep && !CX) return; \
  do { cmp_flags##N((T)AX, R##B(ES, DI)); DI += d; } \
  while (rep && --CX && ZF == (rep == 1)); } \
static inline void cmps##N(u16 seg, int rep) \
{ u16 d = (u16)(DF ? -(B / 8) : B / 8); if (rep && !CX) return; \
  do { cmp_flags##N(R##B(seg, SI), R##B(ES, DI)); SI += d; DI += d; } \
  while (rep && --CX && ZF == (rep == 1)); }
STRING_OPS(b, 8, u8)
STRING_OPS(w, 16, u16)
static inline void lodsb(u16 seg, int rep) { (void)rep; AL = R8(seg, SI); SI += (u16)(DF ? -1 : 1); }
static inline void lodsw(u16 seg, int rep) { (void)rep; AX = R16(seg, SI); SI += (u16)(DF ? -2 : 2); }
#endif
