# SPDX-License-Identifier: GPL-3.0-or-later
"""Write readable C for the functions that came from the original C compiler.

Usage: decompile.py WORK_DIR
Reads what flatten.py and explore.py left in WORK_DIR and writes code/, gen/ and
check/ there.
"""
import collections
import gc
import multiprocessing
import pathlib
import re
import sys

import translate as T
from capstone import x86
from lift import HELPERS, LDIV, LMUL, LSHL, LSHR, COPY, SCRATCH, Bail, Lift, signed
from tidy import Print, Shape, Tidy

PARTS = {"AX": ("al", "ah"), "BX": ("bl", "bh"), "CX": ("cl", "ch"), "DX": ("dl", "dh"),
         "SI": ("si",), "DI": ("di",), "ES": ("es",)}
for _r in ("AL", "AH", "BL", "BH", "CL", "CH", "DL", "DH"):
    PARTS[_r] = (_r.lower(),)
RUNTIME = {0x00D7, 0x000C}      # hand-written assembly: C library, sound library
AX, DX = {"al", "ah"}, {"dl", "dh"}
# Library helpers that take values in registers.
READS = {LMUL: AX | DX | {"bl", "bh", "cl", "ch"}, LSHL: AX | DX | {"cl"}, LSHR: AX | DX | {"cl"},
         COPY: {"cl", "ch"}}


def load():
    """Every function that can be reached. The timer callback (10d7:0009) is only
    named in a data table. The overlay loader and its library are not needed."""
    roots = {(0, 0), (0xD7, 9)}
    for line in (T.WORK / "entries.tsv").read_text().splitlines():
        if not line.startswith("#"):
            s, o = line.split(":")
            roots.add(T.thunk_target(int(s, 16) - 0x1000, int(o, 16)))
    roots |= {T.thunk_target(T.THUNK_SEG, T.THUNK_FIRST + 10 * k) for k in range(T.THUNK_COUNT)}
    todo, funcs = [r for r in roots if r[0] not in (T.THUNK_SEG, 0x1AE1)], {}
    while todo:
        k = todo.pop()
        if k not in funcs:
            funcs[k] = T.Func(k)
            todo += funcs[k].callees
    return funcs


def regs(i):
    if i.m == "cbw":
        return {"al"}, {"ah"}
    if i.m == "cwd":
        return {"al", "ah"}, {"dl", "dh"}
    c = next(T.MD.disasm(i.raw, i.off))
    r, w = c.regs_access()
    f = lambda v: {b for x in v for b in PARTS.get(T.i_name(x), ())}
    r, w = f(r), f(w)
    if i.m in ("xor", "sub") and i.ops[0].type == i.ops[1].type == x86.X86_OP_REG and i.ops[0].reg == i.ops[1].reg:
        r -= w
    return r, w


class Env:
    def __init__(self, funcs):
        self.funcs = funcs
        self.why = {}
        for k, f in funcs.items():
            if k[0] in RUNTIME:
                self.why[k] = "assembly library"
        self.regs = {k: {o: regs(i) for o, i in f.ins.items()} for k, f in funcs.items()}
        self.callers = collections.defaultdict(set)
        for k, f in funcs.items():
            for t in f.callees:
                self.callers[t].add(k)
        self.pops, self.fixed, self.isfar = {}, {}, {}
        for k, f in funcs.items():
            rets = [i for i in f.ins.values() if i.m in ("ret", "retf")]
            self.isfar[k] = not any(i.m == "ret" for i in rets)
            for i in rets:
                if i.ops:
                    self.pops[k] = i.ops[0].imm // 2
            top = 0
            by_sp = f.ins[k[1]].text == "mov bx, sp"
            for i in f.ins.values():
                for op in i.ops:
                    if op.type == x86.X86_OP_MEM and op.mem.base and not op.mem.index:
                        d = signed(op.mem.disp & 0xFFFF, 16)
                        wide = 2 if i.m in ("les", "lds") else 0
                        if T.i_name(op.mem.base) == "BP" and d >= 6:
                            top = max(top, (d + wide - 6) // 2 + 1)
                        elif by_sp and i.segov == "SS" and T.i_name(op.mem.base) == "BX" and d >= 4:
                            top = max(top, (d + wide - 4) // 2 + 1)
            self.fixed[k] = top
        self.params = dict(self.fixed)
        # A function that takes the address of a parameter and gets a varying number of them.
        self.varargs = {}
        for k, f in funcs.items():
            lea = [signed(i.ops[1].mem.disp & 0xFFFF, 16) for i in f.ins.values()
                   if i.m == "lea" and i.ops[1].mem.base and T.i_name(i.ops[1].mem.base) == "BP"]
            lea = [d for d in lea if d >= 6]
            n = (max(lea) - 6) // 2 if lea else 0
            passed = self.passed(k) if lea and n + 1 == self.fixed[k] else ()
            if passed and (n >= min(passed) or max(passed) > n + 1):
                self.varargs[k] = self.params[k] = (max(lea) - 6) // 2

    def passed(self, k):
        """The numbers of arguments that callers remove after calling k."""
        out = set()
        for c in self.callers[k]:
            f = self.funcs[c]
            for i in f.ins.values():
                if i.call and T.thunk_target(*i.call) == k:
                    n, o = 0, i.succ[0]
                    while o in f.ins:
                        j = f.ins[o]
                        if j.text == "mov sp, bp":
                            n = self.pushed(f, i)
                            break
                        if j.text == "pop cx":
                            n += 1
                        elif j.text.startswith("add sp, "):
                            n += j.ops[1].imm // 2
                            break
                        else:
                            break
                        o = j.succ[0]
                    if n:
                        out.add(n)
        return out

    def pushed(self, f, i):
        """The number of words pushed just before a call."""
        n, o = 0, f.order.index(i.off) - 1
        while o >= 0:
            j = f.ins[f.order[o]]
            if j.call or j.m == "pop" or j.text in ("mov sp, bp", "push bp", "mov bp, sp") or j.text.startswith("add sp"):
                break
            n += j.m == "push" and j.text not in ("push cs", "push si", "push di")
            o -= 1
        return n

    def pointers(self, passes):
        """Which parameters are the segment half of a far pointer."""
        seg = self.segs = {}
        for k, f in self.funcs.items():
            seg[k] = s = set()
            for i in f.ins.values():
                if i.m in ("les", "lds") or i.m == "mov" and i.ops[0].type == x86.X86_OP_REG and T.i_name(i.ops[0].reg) == "ES":
                    op = i.ops[1]
                    if op.type == x86.X86_OP_MEM and op.mem.base and T.i_name(op.mem.base) == "BP" and not op.mem.index:
                        d = signed(op.mem.disp & 0xFFFF, 16) + (0 if i.m == "mov" else 2)
                        if d >= 6 and d % 2 == 0 and (d - 6) // 2 < self.params[k]:
                            s.add((d - 6) // 2)
        change = True
        while change:
            change = False
            for k, p in passes.items():
                for t, n, m in p:
                    if n in seg.get(t, ()) and m not in seg[k]:
                        seg[k].add(m)
                        change = True

    def far(self, k):
        return self.isfar[k]

    def lifted(self, k):
        return k not in self.why

    def start(self):
        """First guess: every function returns DX:AX and reads whole parameters."""
        self.ptr = {k for k in self.funcs if self.pointer(k)}
        self.ret = {k: 32 for k in self.funcs}
        self.asm_results()
        self.sure = dict(self.ret)
        self.wide = {k: [True] * max(self.params[k], 1) for k in self.funcs}
        self.live, self.livein, self.lived = {}, {}, {}

    def asm_results(self):
        """The part of DX:AX that an assembly routine sets on every path."""
        asm = [k for k in self.funcs if not self.lifted(k)]
        sets = {k: AX | DX for k in asm}
        change = True
        while change:
            change = False
            for k in asm:
                f, keep = self.funcs[k], {}         # registers that may still be untouched
                todo = [(k[1], frozenset(AX | DX))]
                out = set()
                while todo:
                    o, old = todo.pop()
                    if old <= keep.get(o, set()) and o in keep:
                        continue
                    keep[o] = keep.get(o, set()) | old
                    i = f.ins[o]
                    left = set(keep[o]) - self.regs[k][o][1]
                    if i.call or i.tail:
                        left -= sets.get(T.thunk_target(*(i.call or i.tail)), AX | DX)
                    if i.m in ("int", "lcall", "ljmp"):
                        left = set()
                    if not i.succ:
                        out |= left
                    todo += [(n, frozenset(left)) for n in i.succ]
                if sets[k] - out != sets[k]:
                    sets[k] = sets[k] - out
                    change = True
        for k in asm:
            s = sets[k]
            self.ret[k] = 0 if "al" not in s else 8 if "ah" not in s else 32 if DX <= s else 16

    def liveness(self, k):
        """Registers and flags live after each instruction of k."""
        if self.lived.get(k) == self.ret[k]:
            return
        self.lived[k] = self.ret[k]
        f = self.funcs[k]
        live, liv = self.live.setdefault(k, {}), {}
        self.livein[k] = liv
        result = {0: set(), 8: {"al"}, 16: AX, 32: AX | DX}[self.ret[k]]
        change = True
        while change:
            change = False
            for o in reversed(f.order):
                i = f.ins[o]
                if i.succ:
                    out = set().union(*(liv.get(s, set()) for s in i.succ))
                elif i.m in ("ret", "retf"):
                    out = set(result)
                else:
                    out = set()
                live[o] = out
                if i.call:
                    inn = (out - SCRATCH) | READS.get(T.thunk_target(*i.call), set())
                elif i.m in ("lcall", "call"):
                    inn = (out - SCRATCH) | self.regs[k][o][0]
                else:
                    r, w = self.regs[k][o]
                    inn = (out - w - (i.defs - i.uses)) | r | (i.uses & out if i.op in (0xD2, 0xD3) else i.uses)
                if inn != liv.get(o):
                    liv[o] = inn
                    change = True

    def pointer(self, k):
        """May be called through a pointer or a table (no direct caller, or an exported address)."""
        return not self.callers[k] or k in self.taken


def taken(funcs):
    """Functions whose far address appears in data or as an immediate pair."""
    out = set()
    segs = collections.defaultdict(list)
    for p in T.RELOC_AT:
        s = int.from_bytes(T.IM[p:p + 2], "little")
        o = int.from_bytes(T.IM[p - 2:p], "little")
        if p >= T.DGROUP_SEG * 16:
            t = T.thunk_target(s, o)
            if t in funcs:
                out.add(t)
    for k, f in funcs.items():
        for n, o in enumerate(f.order):
            i = f.ins[o]
            lin = k[0] * 16 + o
            if i.call or i.tail:
                continue
            if "cs" in re.findall(r"\w+", i.text) and not (
                    i.text == "push cs" and n + 1 < len(f.order) and f.ins[f.order[n + 1]].call):
                for q in f.order[max(0, n - 6):n + 7]:      # an address in its own segment
                    out |= {(k[0], op.imm & 0xFFFF) for op in f.ins[q].ops
                            if op.type == x86.X86_OP_IMM and (k[0], op.imm & 0xFFFF) in funcs}
            for p in range(lin + 1, lin + i.size - 1):
                if p in T.RELOC_AT:
                    s = int.from_bytes(T.IM[p:p + 2], "little")
                    for q in f.order[max(0, n - 4):n + 5]:
                        for op in f.ins[q].ops:
                            if op.type == x86.X86_OP_IMM:
                                try:
                                    t = T.thunk_target(s, op.imm & 0xFFFF)
                                except AssertionError:
                                    continue
                                if t in funcs:
                                    out.add(t)
    return out


class Names:
    """What things are called. tools/names.txt gives names to functions
    (1234_5678) and to data (w_1234 for a word, b_1234 for a byte)."""
    known, notes = {}, {}

    @classmethod
    def load(cls, path):
        for line in path.read_text().splitlines():
            line, _, note = line.partition("#")
            if line.split():
                k, name = line.split()
                assert k not in cls.known and name not in cls.known.values(), line
                cls.known[k] = name
                cls.notes[k] = note.strip()

    def __init__(self):
        self.globals = {}
        self.asms = {}

    def func(self, k):
        return self.known.get(T.fname(k)[2:]) or "fn" + T.fname(k)[1:]

    def asm(self, k, n, pop):
        name = self.known.get(T.fname(k)[2:]) or "asm" + T.fname(k)[1:]
        self.asms.setdefault(k, (name, set(), pop))[1].add(n > 0)
        return name

    @staticmethod
    def text(off):
        """The C string at a place in the data segment, if it looks like text."""
        p = T.DGROUP_SEG * 16 + off
        s = T.IM[p:p + 200].split(b"\0")[0]
        if not 1 <= len(s) < 200 or any(c > 126 or c < 32 and c not in b"\n\r\t" for c in s):
            return None
        s = s.decode().replace("\\", "\\\\").replace('"', '\\"')
        return '"' + s.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t") + '"'

    def data(self, sz, off):
        n = f"{'w' if sz == 16 else 'b'}_{off:04x}"
        n = self.known.get(n) or "g" + n
        self.globals[n] = (sz, off)
        return n


def one(k):
    ENV.liveness(k)
    names = Names()
    try:
        l = Lift(FUNCS[k], ENV).run()
        t = Tidy(l).run()
        Shape(t)
        return k, "ok", (t.supply, t.sure), t.demand()
    except Bail as e:
        return k, "bail", str(e), None


def final(k):
    ENV.liveness(k)
    names = Names()
    l = Lift(FUNCS[k], ENV).run()
    t = Tidy(l).run()
    p = Print(l, t, Shape(t), names)
    return k, (p.text(), p.signature(), names.globals, min(t.sure, ENV.ret[k]), t.passes(), names.asms)


def spread(f, todo, n):
    gc.freeze()
    with multiprocessing.get_context("fork").Pool() as pool:
        yield from pool.imap_unordered(f, todo, n)


def decompile(funcs, log=None):
    """Lift all functions. What a function returns and which parameters are only
    bytes follows from how all others use it, so repeat until nothing changes.
    Functions that then still fail stay as they are."""
    global ENV, FUNCS
    FUNCS, ENV = funcs, Env(funcs)
    E = ENV
    E.taken = taken(funcs)
    E.start()
    cache = {}
    while True:
        todo = [k for k in sorted(funcs) if E.lifted(k)]
        state = {k: (E.ret[k], tuple(E.wide[k]), tuple((t, E.ret[t], E.sure[t], tuple(E.wide[t]), E.lifted(t))
                 for t in sorted(funcs[k].callees))) for k in todo}
        for x in spread(one, [k for k in todo if cache.get(k, (0,))[0] != state[k]], 4):
            cache[x[0]] = (state[x[0]], x)
        res = {k: cache[k][1] for k in todo}
        bad = {k: r[2] for k, r in res.items() if r[1] == "bail"}
        want = {k: 0 for k in funcs}
        wide = {k: [False] * len(E.wide[k]) for k in funcs}
        for k in funcs:
            if k in res and res[k][1] == "ok":
                rets, params = res[k][3]
                for t, n in rets.items():
                    want[t] = max(want[t], n)
                for n in params:
                    if n < len(wide[k]):
                        wide[k][n] = True
            else:
                for t in funcs[k].callees:
                    want[t] = 32
                wide[k] = [True] * len(wide[k])
            if k in E.ptr:
                sure = res[k][2][1] if k in res and res[k][1] == "ok" else 32
                want[k] = max(want[k], sure)
        changed = 0
        for k in funcs:
            n = min(E.ret[k], want[k])
            if k in res and res[k][1] == "ok":
                n = min(n, res[k][2][0])
            w = [a and b for a, b in zip(wide[k], E.wide[k])]
            sure = min(E.sure[k], n, res[k][2][1]) if k in res and res[k][1] == "ok" else E.sure[k]
            changed += (n, w, sure) != (E.ret[k], E.wide[k], E.sure[k])
            E.ret[k], E.wide[k], E.sure[k] = n, w, sure
        if log:
            log(len(todo), "bad", len(bad), "changed", changed)
        if changed:
            continue
        E.why.update(bad)
        if not bad:
            break
        E.asm_results()
    names, text, passes = Names(), {}, {}
    for k, r in spread(final, todo, 8):
        text[k] = r[:2]
        E.sure[k] = r[3]
        names.globals.update(r[2])
        passes[k] = r[4]
        for t, (n, some, pop) in r[5].items():
            names.asms.setdefault(t, (n, set(), pop))[1].update(some)
    E.pointers(passes)
    return E, names, text


def plain(funcs, keys, rename=None):
    """Plain translation of some functions, by segment."""
    segs = collections.defaultdict(list)
    for k in sorted(keys):
        t = T.Emit(funcs[k]).body()
        if rename and k in rename:
            t = t.replace(f"void {T.fname(k)}(void)", f"void r{T.fname(k)[1:]}(void)")
            t = re.sub(r"\{u16 x_=SP,y_=(\w+);u16 z_=\(u16\)\(x_-y_\);SP=z_;\}", r"\g<0> memset(mem+SS*16+SP,0,\1);", t)
        segs[k[0]].append(t)
    return segs


def flags_across(funcs):
    """Which flags the plain translation has to compute."""
    change = True
    while change:
        change = False
        for f in funcs.values():
            need, grew = f.liveness(funcs)
            change |= grew
            for t, n in need.items():
                if not n <= funcs[t].retlive:
                    funcs[t].retlive |= n
                    change = True


def stub(env, names, k):
    """The function with its arguments on the game's stack, for assembly and pointers."""
    n, r = env.params[k], env.ret[k]
    args = [f"R16(SS, (u16)(SP + {4 + 2 * j}))" for j in range(n)]
    if k in env.varargs:
        args += ["64", "(const u16 *)(mem + SS * 16 + (u16)(SP + %d))" % (4 + 2 * n)]
    call = f"{names.func(k)}({', '.join(args)})"
    if r == 32:
        body = f"u32 r = {call}; AX = (u16)r; DX = (u16)(r >> 16);"
    elif r:
        body = f"{'AL' if r == 8 else 'AX'} = {call};"
    else:
        body = f"{call};"
    return f"{{ {body} SP += 4; }}"


HEAD = "/* Generated by tools/decompile.py. */\n"


def main():
    code, gen, check = (T.WORK / d for d in ("code", "gen", "check"))
    funcs = load()
    Names.load(pathlib.Path(__file__).with_name("names.txt"))
    env, names, text = decompile(funcs, lambda *a: print(*a, file=sys.stderr))
    c = collections.Counter(re.sub(r"[0-9a-f]{3,}|\d+", "N", w) for w in env.why.values())
    print(*c.most_common(40), sep="\n", file=sys.stderr)
    ins = sum(len(funcs[k].ins) for k in text)
    print("readable", len(text), "functions", ins, "instructions", file=sys.stderr)
    flags_across(funcs)
    for d in (code, gen, check):
        d.mkdir(exist_ok=True)
    segs = collections.defaultdict(list)
    for k in sorted(text):
        segs[k[0]].append(f"/* {k[0] + 0x1000:04x}:{k[1]:04x} */\n{text[k][0]}\n")
    for s, v in segs.items():
        T.write(code / f"seg_{s + 0x1000:04x}.c",
                '#include "code.h"\n#include "functions.h"\n#include "globals.h"\n\n' + "\n".join(v))
    protos = "".join(f"{text[k][1]};\n" for k in sorted(text))
    asm = "".join(f"void {T.fname(k)}(void);\n" for k in sorted(funcs) if k not in text)
    T.write(code / "functions.h", HEAD + '#include "cpu.h"\n' + protos + "\n/* Assembly routines: arguments on the game's stack. */\n" + asm + "".join(
        f"#define {n}({'...' if True in some else ''}) call_asm({T.fname(k)}, {'ARGS(__VA_ARGS__)' if True in some else 'NO_ARGS'}, {int(pop)})\n"
        for k, (n, some, pop) in sorted(names.asms.items())))
    T.write(code / "globals.h", HEAD + "".join(
        f"#define {n} {'gw' if sz == 16 else 'gb'}(0x{o:04X})\n" for n, (sz, o) in sorted(names.globals.items())))
    table = {(T.segval(s) << 16 | o): T.fname((s, o)) for s, o in funcs}
    for j in range(T.THUNK_COUNT):
        s, o = T.THUNK_SEG, T.THUNK_FIRST + 10 * j
        table[T.segval(s) << 16 | o] = T.fname(T.thunk_target(s, o))
    allf = "".join(f"void {T.fname(k)}(void);\n" for k in sorted(funcs))
    disp = (HEAD + '#include "cpu.h"\n#include "plain.h"\nconst struct func_entry func_table[] = {\n'
            + "".join(f'{{0x{k:08X},{v},"{v}"}},\n' for k, v in sorted(table.items()))
            + f"}};\nconst int func_count = {len(table)};\n")
    inc = HEAD + '#include "cpu.h"\n#include "plain.h"\n'
    for d, keys, rename in ((gen, [k for k in funcs if k not in text], None), (check, list(funcs), text)):
        T.write(d / "plain.h", HEAD + allf)
        T.write(d / "dispatch.c", disp)
        for s, v in plain(funcs, keys, rename).items():
            T.write(d / f"seg_{s + 0x1000:04x}.c", inc + "\n".join(v) + "\n")
        st = [HEAD + '#include "cpu.h"\n#include "plain.h"\n#include "../code/functions.h"' + ('\n#include "check.h"' if rename else "")]
        tests = []
        for k in sorted(text):
            f = T.fname(k)
            if rename:
                st.append(f"void r{f[1:]}(void);\nstatic void s{f[1:]}(void) {stub(env, names, k)}\n"
                          f"void {f}(void) {{ check_run(&check_table[{len(tests)}]); }}")
                tests.append(f'    {{ "{f}", s{f[1:]}, r{f[1:]}, {env.sure[k]}, {env.params[k]}, {sum(1 << n for n in env.segs[k])} }},')
            else:
                st.append(f"void {f}(void) {stub(env, names, k)}")
        if rename:
            st += ["struct check check_table[] = {"] + tests + ["};", "const int check_count = %d;" % len(tests)]
        T.write(d / "stubs.c", "\n".join(st) + "\n")
    for d, now in ((code, segs), (gen, {k[0] for k in funcs if k not in text}), (check, {k[0] for k in funcs})):
        for p in d.glob("seg_*.c"):        # left from an earlier run
            if int(p.stem[4:], 16) - 0x1000 not in now:
                p.unlink()


if __name__ == "__main__":
    main()
