# SPDX-License-Identifier: GPL-3.0-or-later
"""Lift compiled functions from x86 to small expression trees and tidy them.

Only functions that the original C compiler made are lifted. Anything unusual
raises Bail, and the caller keeps the plain translation of that function.

Expressions are tuples: (kind, size in bits, ...).
  c value | v name | t id | ld seg off | fp disp | sym name | undef
  add sub mul and or xor shl shr sar sdiv udiv srem urem (Sdiv..: 32 by 16 bits), neg not
  lo hi (half of the double size), cat high low, zx sx (extend)
  eq ne lt le gt ge (signed) ult ule ugt uge, land lor lnot
"""
from capstone import x86

import translate as T

REGS16 = {"AX": ("al", "ah"), "BX": ("bl", "bh"), "CX": ("cl", "ch"), "DX": ("dl", "dh")}
HALF = {"AL": "al", "AH": "ah", "BL": "bl", "BH": "bh", "CL": "cl", "CH": "ch", "DL": "dl", "DH": "dh"}
WIDE = {b: r for r, p in REGS16.items() for b in p}
SCRATCH = {"al", "ah", "bl", "bh", "cl", "ch", "dl", "dh", "es", "C", "Z", "S", "O"}
KEPT = {"si", "di"}
UNDEF = lambda sz: ("undef", sz)
SWAP = {"eq": "eq", "ne": "ne", "lt": "gt", "gt": "lt", "le": "ge", "ge": "le",
        "ult": "ugt", "ugt": "ult", "ule": "uge", "uge": "ule"}
INVERT = {"eq": "ne", "ne": "eq", "lt": "ge", "ge": "lt", "gt": "le", "le": "gt",
          "ult": "uge", "uge": "ult", "ugt": "ule", "ule": "ugt"}


class Bail(Exception):
    pass


def C(sz, v):
    return ("c", sz, v & ((1 << sz) - 1))


def isc(e, v=None):
    return e[0] == "c" and (v is None or e[2] == v & ((1 << e[1]) - 1))


def signed(v, sz):
    return v - (1 << sz) if v >> (sz - 1) & 1 else v


def subs(e):
    return [x for x in e[2:] if isinstance(x, tuple)]


def walk(e):
    yield e
    for x in subs(e):
        yield from walk(x)


def mk(op, sz, *a):
    """Build an expression, folding the simple cases."""
    if op in ("add", "sub"):
        x, y = a
        if op == "sub" and y[0] == "c":
            op, y = "add", C(sz, -y[2])
        if op == "add":
            if x[0] == "c" and y[0] != "c":
                x, y = y, x
            if isc(y, 0):
                return x
            if x[0] == "c" and y[0] == "c":
                return C(sz, x[2] + y[2])
            if y[0] == "c" and x[0] == "fp":
                return ("fp", 16, signed(x[2] + y[2] & 0xFFFF, 16))
            if y[0] == "c" and x[0] == "add" and x[3][0] == "c":
                return mk("add", sz, x[2], C(sz, x[3][2] + y[2]))
        elif x == y:
            return C(sz, 0)
        elif y[0] == "sign" and x == mk("xor", sz, y[2], y):
            return ("abs", sz, y[2])
        elif isc(x, 0):
            return ("neg", sz, y)
        return (op, sz, x, y)
    if op in ("shl", "shr", "sar"):
        x, n = a
        if n[0] == "c":
            k = n[2] & 31
            if k == 0:
                return x
            if x[0] == "c":
                v = signed(x[2], sz) if op == "sar" else x[2]
                return C(sz, v << k if op == "shl" else v >> k)
            if op == "shl" and x[0] == "shl" and x[3][0] == "c" and x[3][2] + k < sz:
                return mk("shl", sz, x[2], C(8, x[3][2] + k))
            if op == "shl" and x[0] == "mul" and x[3][0] == "c":
                return mk("mul", sz, x[2], C(sz, x[3][2] << k))
            if op == "shr" and x[0] == op and x[3][0] == "c" and x[3][2] + k < sz:
                return mk(op, sz, x[2], C(8, x[3][2] + k))
        return (op, sz, x, n)
    if op == "mul":
        x, y = a
        if x[0] == "c":
            x, y = y, x
        if x[0] == "c":
            return C(sz, x[2] * y[2])
        if isc(y, 1):
            return x
        if y[0] == "c" and x[0] == "mul" and x[3][0] == "c":
            return mk("mul", sz, x[2], C(sz, x[3][2] * y[2]))
        if y[0] == "c" and x[0] == "shl" and x[3][0] == "c":
            return mk("mul", sz, x[2], C(sz, y[2] << x[3][2]))
        return (op, sz, x, y)
    if op in ("and", "or", "xor"):
        x, y = a
        if x[0] == "c":
            x, y = y, x
        if x[0] == "c":
            return C(sz, {"and": x[2] & y[2], "or": x[2] | y[2], "xor": x[2] ^ y[2]}[op])
        if x == y:
            return C(sz, 0) if op == "xor" else x
        if y[0] == "c":
            if y[2] == 0:
                return y if op == "and" else x
            if y[2] == (1 << sz) - 1 and op == "and":
                return x
            if op == "and" and x[0] == "zx" and y[2] & 0xFF == 0xFF:
                return x
        return (op, sz, x, y)
    if op in ("neg", "not"):
        x, = a
        if x[0] == "c":
            return C(sz, -x[2] if op == "neg" else ~x[2])
        return (op, sz, x)
    if op == "lo":
        x, = a
        if x[0] == "c":
            return C(sz, x[2])
        if x[0] == "cat":
            return x[3]
        if x[0] in ("zx", "sx") and x[2][1] == sz:
            return x[2]
        if x[0] in ("zx", "sx") and x[2][1] < sz:
            return (x[0], sz, x[2])
        if x[0] == "undef":
            return UNDEF(sz)
        if x[0] == "sel":
            return mk("sel", sz, x[2], mk("lo", sz, x[3]), mk("lo", sz, x[4]))
        if x[0] in ("and", "or", "xor", "add", "sub") and sz == 8:
            if x[0] in ("and", "or", "xor") or all(k[0] in ("c", "zx", "sx") for k in x[2:]):
                return mk(x[0], sz, mk("lo", sz, x[2]), mk("lo", sz, x[3]))
        return (op, sz, x)
    if op == "hi":
        x, = a
        if x[0] == "c":
            return C(sz, x[2] >> sz)
        if x[0] == "cat":
            return x[2]
        if x[0] == "zx" and x[2][1] <= sz:
            return C(sz, 0)
        if x[0] == "undef":
            return UNDEF(sz)
        return (op, sz, x)
    if op == "sign":
        x, = a
        return C(sz, 0) if x[0] == "zx" and x[2][1] < x[1] else (op, sz, x)
    if op == "cat":
        h, l = a
        n = l[1]
        if h[0] == "c" and l[0] == "c":
            return C(sz, h[2] << n | l[2])
        if isc(h, 0):
            return mk("zx", sz, l)
        if h[0] == "hi" and l[0] == "lo" and h[2] == l[2]:
            return h[2]
        if h[0] == "hi" and h[2][0] == "sx" and h[2][2] == l:
            return h[2]
        if h == ("sign", n, l):
            return mk("sx", sz, l)
        if h[0] == "undef" and l[0] == "undef":
            return UNDEF(sz)
        return (op, sz, h, l)
    if op in ("zx", "sx"):
        x, = a
        if x[1] == sz:
            return x
        if x[0] == "c":
            return C(sz, signed(x[2], x[1]) if op == "sx" else x[2])
        if x[0] == "zx" or (x[0] == "sx" and op == "sx"):
            return (x[0], sz, x[2])
        return (op, sz, x)
    if op in ("land", "lor"):
        x, y = a
        for u, v in ((x, y), (y, x)):
            if u[0] == "c":
                if u[2] == (op == "land"):
                    return v
                if u is x or not any(k[0] == "callx" for k in walk(v)):
                    return C(1, op == "lor")
        return (op, 1, x, y)
    if op == "lnot":
        x, = a
        if x[0] == "c":
            return C(1, not x[2])
        if x[0] in INVERT:
            return (INVERT[x[0]],) + x[1:]
        if x[0] == "lnot":
            return x[2]
        if x[0] in ("land", "lor"):
            return ("lor" if x[0] == "land" else "land", 1, mk("lnot", 1, x[2]), mk("lnot", 1, x[3]))
        return (op, 1, x)
    if op in INVERT:
        x, y = a
        if x[0] == "c" and y[0] != "c":
            op, x, y = SWAP[op], y, x
        if x == y and not any(k[0] in ("ld", "callx", "undef") for k in walk(x)):
            return C(1, op in ("eq", "le", "ge", "ule", "uge"))
        if isc(y, 0) and (op in ("ult", "uge") or op in ("lt", "ge") and x[0] == "zx"):
            return C(1, op in ("uge", "ge"))
        if x[0] == "c" and y[0] == "c":
            p, q = (x[2], y[2]) if op[0] == "u" or op in ("eq", "ne") else (signed(x[2], x[1]), signed(y[2], y[1]))
            return C(1, {"eq": p == q, "ne": p != q, "lt": p < q, "le": p <= q, "gt": p > q, "ge": p >= q}
                     [op[1:] if op[0] == "u" else op])
        if y[0] == "c" and op in ("eq", "ne"):
            # Compare the narrow value when the widened one was compared.
            if x[0] in ("zx", "sx"):
                n = x[2][1]
                v = signed(y[2], y[1]) if x[0] == "sx" else y[2]
                if (-(1 << n - 1) <= v < 1 << n - 1) if x[0] == "sx" else 0 <= v < 1 << n:
                    return mk(op, 1, x[2], C(n, v))
            if y[2] == 0 and x[0] == "or" and x[2][0] == "hi" and x[3][0] == "lo" and x[2][2] == x[3][2]:
                return mk(op, 1, x[2][2], C(x[2][2][1], 0))
        return (op, 1, x, y)
    return (op, sz) + a


def rebuild(e, f):
    """Apply f to the leaves of e (f returns a node or None) and fold again."""
    r = f(e)
    if r is not None:
        return r
    if not subs(e):
        return e
    return mk(e[0], e[1], *[rebuild(x, f) if isinstance(x, tuple) else x for x in e[2:]])


class Target:
    """What a call goes to: "lifted" or "plain" with a key, or "pointer"."""

    def __init__(self, kind, key=None, extra=None):
        self.kind, self.key, self.extra = kind, key, extra   # extra: arguments after this one vary

    def __eq__(self, o):
        return isinstance(o, Target) and (self.kind, self.key) == (o.kind, o.key)

    def __hash__(self):
        return hash((self.kind, self.key))


class Block:
    def __init__(self, name):
        self.name = name
        self.stmts = []
        self.version = 0
        self.term = None    # ("goto", b) ("if", cond, b, b) ("switch", expr, [(vals, b)], default) ("ret", expr)

    def succ(self):
        t = self.term
        if t[0] == "goto":
            return [t[1]]
        if t[0] == "if":
            return [t[2], t[3]]
        if t[0] == "switch":
            return list(dict.fromkeys([b for _, b in t[2]] + ([t[3]] if t[3] is not None else [])))
        return []

    def retarget(self, old, new):
        t = self.term
        f = lambda b: new if b == old else b
        if t[0] == "goto":
            self.term = ("goto", f(t[1]))
        elif t[0] == "if":
            self.term = ("if", t[1], f(t[2]), f(t[3]))
        elif t[0] == "switch":
            self.term = ("switch", t[1], [(v, f(b)) for v, b in t[2]], f(t[3]))


# Helpers of the compiler's run-time library: name -> (kind, stack words)
LMUL, LSHR, LSHL, COPY = (0xD7, 0x2ACE), (0xD7, 0x2B01), (0xD7, 0x2AE2), (0xD7, 0x2B3E)
LDIV = {(0xD7, 0x2A47): "sdiv", (0xD7, 0x2A4B): "udiv", (0xD7, 0x2A50): "srem", (0xD7, 0x2A55): "urem"}
HELPERS = {LMUL, LSHR, LSHL, COPY, *LDIV}


class Lift:
    """One function. env gives what is known about the others:
    env.ret[key] in {0, 8, 16, 32}, env.params[key], env.lifted(key)."""

    def __init__(self, func, env):
        self.f, self.env, self.key = func, env, func.key
        self.seg = func.key[0]
        self.emit = T.Emit(func)
        self.ntmp = 0
        self.frame = 0          # bytes of locals
        self.params_used = set()
        self.need_frame = False
        self.addr_params = False

    # ---------- analysis before lifting ----------

    def leaders(self):
        f = self.f
        lead = {f.key[1]}
        for o, i in f.ins.items():
            if len(i.succ) > 1 or i.m in ("jmp", "switch", "search"):
                lead.update(i.succ)
        self.preds = {o: 0 for o in lead}
        return lead

    def cleanup(self, i):
        """Bytes of arguments that the caller removes after call i."""
        o, n = i.succ[0], 0
        while o not in self.lead:
            j = self.f.ins[o]
            if j.text == "mov sp, bp" and not n:
                return 2 * len(self.stack)
            if j.m == "add" and j.text.startswith("add sp, "):
                return n + j.ops[1].imm
            if j.m == "pop" and j.text == "pop cx":
                n += 2
            elif not (j.m == "mov" and n == 0 and j.text.split(",")[0] != "mov sp"
                      and j.ops[1].type == x86.X86_OP_REG and False):
                break
            o = j.succ[0]
        return n

    def access(self):
        """How the frame is used: sizes of direct accesses and escaping addresses."""
        self.direct, self.escape, self.pushed = {}, set(), set()
        has_bp = False
        for i in self.f.ins.values():
            for n, op in enumerate(i.ops):
                if op.type != x86.X86_OP_MEM or not op.mem.base or T.i_name(op.mem.base) != "BP":
                    continue
                d = op.mem.disp
                d = signed(d & 0xFFFF, 16)
                has_bp = True
                if i.m == "lea" or op.mem.index:
                    self.escape.add(d)
                elif i.segov and i.segov != "SS":
                    raise Bail("frame pointer with other segment")
                elif i.m == "push" and d < 0:
                    self.pushed.add(d)
                else:
                    sz = 4 if i.m in ("les", "lds") or i.m == "lcall" else op.size
                    for k in range(0, sz, 2):
                        self.direct.setdefault(d + k, set()).add(min(sz, 2))
        for d in self.pushed:           # a byte is pushed as a word with junk in the high half
            if self.direct.get(d) != {1}:
                self.direct.setdefault(d, set()).add(2)
        lowest = min((d for d in self.escape if d < 0), default=0)
        self.promoted = {}
        for d, szs in self.direct.items():
            if d >= 6:
                continue
            if d >= 0:
                raise Bail("reads its return address")
            if self.escape and d >= lowest and lowest < 0:
                self.need_frame = True
                continue
            if 2 in self.direct.get(d - 1, ()):
                if szs != {1}:
                    raise Bail("overlapping locals")
                continue                    # the high half of a word
            self.promoted[d] = 16 if 2 in szs else 8
        if any(d < 0 for d in self.escape):
            self.need_frame = True
        if any(d >= 6 for d in self.escape):
            self.need_frame = self.addr_params = True
        if any(0 <= d < 6 for d in self.escape):
            raise Bail("address of the return address")
        for d, szs in self.direct.items():
            if d >= 6:
                if (d - 6) & 1 and not self.addr_params:
                    if 2 in szs:
                        raise Bail("odd parameter")
                self.params_used.add((d - 6) // 2)

    def lvars(self, d):
        return f"l_{-d:x}"

    # ---------- lifting ----------

    def tmp(self, e, keep=False):
        if not keep and e[0] in ("c", "t", "fp", "sym", "undef"):
            return e
        self.ntmp += 1
        self.out.append(["tmp", self.ntmp, e[1], e])
        return ("t", e[1], self.ntmp)

    def var(self, name, sz=16):
        return ("v", sz, name)

    def get(self, name):
        if name in ("BP", "SP"):
            if name == "BP" and self.bp:
                return ("fp", 16, 0)
            raise Bail(f"reads {name}")
        if name == "DS":
            return ("sym", 16, "DS")
        if name == "SS":
            return ("sym", 16, "SS")
        if name == "CS":
            return C(16, self.emit.cs)
        if name in HALF:
            return self.st[HALF[name]]
        if name in REGS16:
            l, h = REGS16[name]
            return mk("cat", 16, self.st[h], self.st[l])
        if name in ("SI", "DI"):
            if self.st[name.lower()] is not None:
                return self.st[name.lower()]
            return self.tmp(self.var(name.lower()))
        return self.st[name.lower()]

    def put(self, name, e):
        if name in HALF:
            self.st[HALF[name]] = e
        elif name in REGS16:
            l, h = REGS16[name]
            self.st[l], self.st[h] = mk("lo", 8, e), mk("hi", 8, e)
        elif name in ("SI", "DI"):
            n = name.lower()
            if e == ("entry", 16, n):
                self.st[n] = e
            else:
                self.st[n] = None
                self.out.append(["set", n, 16, e])
        elif name == "ES":
            self.st["es"] = e
        else:
            raise Bail(f"writes {name}")

    def addr(self, i, op):
        m = op.mem
        off = C(16, m.disp)
        for r in (m.base, m.index):
            if r:
                off = mk("add", 16, off, self.get(T.i_name(r))) if off[0] != "c" or off[2] == 0 else \
                    mk("add", 16, self.get(T.i_name(r)), off)
        s = i.segov or ("SS" if m.base and T.i_name(m.base) == "BP" else "DS")
        if s == "CS" and self.seg in T.OVL_TOKENS:
            raise Bail("data in overlay code")
        return self.get(s), off

    def slot(self, i, op):
        """The local or parameter that a frame operand names, or None."""
        m = op.mem
        if not m.base or T.i_name(m.base) != "BP" or m.index:
            return None
        if not self.bp:
            raise Bail("no frame")
        d = signed(m.disp & 0xFFFF, 16)
        if d < 0 and -d > self.frame:
            raise Bail("local below the frame")
        if d >= 6:
            if self.addr_params:
                return None
            k = (d - 6) // 2
            return f"p{k}", 16 if self.env.wide[self.key][k] else 8, (d - 6) & 1
        if d in self.promoted:
            return self.lvars(d), self.promoted[d], 0
        if self.promoted.get(d - 1) == 16:
            return self.lvars(d - 1), 16, 1
        return None

    def rd(self, i, op):
        if op.type == x86.X86_OP_REG:
            return self.get(T.i_name(op.reg))
        if op.type == x86.X86_OP_IMM:
            v = op.imm & (0xFF if op.size == 1 else 0xFFFF)
            lin = self.seg * 16 + i.off
            for p in range(lin + 1, lin + i.size - 1):
                if p in T.RELOC_AT:
                    if v == T.DGROUP_SEG:
                        return ("sym", 16, "DS")
                    v = T.segval(v)
            return C(op.size * 8, v)
        s = self.slot(i, op)
        if s:
            t = self.tmp(self.var(s[0], s[1]))
            if op.size == 2 and s[1] == 8:
                return mk("cat", 16, UNDEF(8), t)       # a byte passed on as a word
            if op.size == 1 and s[2] and s[1] == 8:
                raise Bail("high half of a byte parameter")
            if op.size == 1 and s[1] == 16:
                return mk("hi" if s[2] else "lo", 8, t)
            return t
        return self.load(op.size * 8, *self.addr(i, op))

    def load(self, sz, s, o):
        return self.tmp(("ld", sz, s, o))

    def wr(self, i, op, e):
        if op.type == x86.X86_OP_REG:
            self.put(T.i_name(op.reg), e)
            return
        s = self.slot(i, op)
        if s:
            if op.size == 1 and s[1] == 16:
                old = self.tmp(self.var(s[0]))
                e = mk("cat", 16, e, mk("lo", 8, old)) if s[2] else mk("cat", 16, mk("hi", 8, old), e)
            elif op.size == 2 and s[1] == 8:
                e = mk("lo", 8, e)
            self.out.append(["set", s[0], s[1], e])
            return
        a = self.addr(i, op)
        self.out.append(["st", op.size * 8, *a, e])

    def alu(self, sz, e):
        """Results are temporaries until we know how often they are used."""
        return self.tmp(e)

    def flag(self, names, what):
        for n in names:
            self.st[n] = what

    def cond(self, m):
        """Condition of a jump, from what set the flags."""
        base = {"je": "eq", "jne": "ne", "jb": "ult", "jae": "uge", "jbe": "ule", "ja": "ugt",
                "jl": "lt", "jge": "ge", "jle": "le", "jg": "gt", "js": "S", "jns": "NS"}[m]
        need = T.JCC[m][0]
        src = [self.st[n] for n in need]
        if any(s is None or not isinstance(s, tuple) or s[0] not in ("cmp", "res", "carry", "inc") for s in src):
            raise Bail(f"flags of {m} come from elsewhere")
        s = src[0]
        if any(x != s for x in src):
            raise Bail("mixed flags")
        if s[0] == "cmp":
            _, x, y, z = s
            if base in ("S", "NS"):
                if z is None:
                    z = mk("sub", x[1], x, y)
                return mk("lt" if base == "S" else "ge", 1, z, C(x[1], 0))
            if base in ("eq", "ne") and z is not None:
                return mk(base, 1, z, C(z[1], 0))
            return mk(base, 1, x, y)
        if s[0] == "res":        # logic result: C = O = 0
            z = s[1]
            zero = C(z[1], 0)
            if base in ("eq", "ne"):
                return mk(base, 1, z, zero)
            if base in ("S", "NS", "lt", "ge", "le", "gt"):
                return mk({"S": "lt", "NS": "ge"}.get(base, base), 1, z, zero)
            if base == "ule":
                return mk("eq", 1, z, zero)
            if base == "ugt":
                return mk("ne", 1, z, zero)
            return C(1, base == "uge")
        if s[0] == "inc":        # result of add, inc, dec, shift: Z and S only
            z = s[1]
            if base in ("eq", "ne"):
                return mk(base, 1, z, C(z[1], 0))
            if base in ("S", "NS"):
                return mk("lt" if base == "S" else "ge", 1, z, C(z[1], 0))
            raise Bail(f"{m} after arithmetic")
        if base == "ult":
            return s[1]
        if base == "uge":
            return mk("lnot", 1, s[1])
        raise Bail(f"{m} after carry")

    def call(self, i):
        t = T.thunk_target(*i.call)
        if i.op == 0xE8:
            if not self.env.far(t):
                raise Bail("near call")
            if not self.stack or not (self.stack[-1][0] == "c" and self.stack[-1][2] == self.emit.cs):
                raise Bail("near call without CS")
            self.stack.pop()
        if t in HELPERS:
            self.helper(t)
            return
        env = self.env
        n = self.cleanup(i) // 2
        want = env.params[t] if env.lifted(t) else n
        if not env.lifted(t) and not n:
            want = env.fixed[t]
        if want > len(self.stack) and not (0 < n < want and env.lifted(t)):
            raise Bail(f"{T.fname(t)} needs {want} arguments, has {len(self.stack)}")
        extra = None
        if env.lifted(t) and t in env.varargs:
            extra, want = want, max(want, n)
        if 0 < n < want and env.lifted(t):
            args = self.stack[len(self.stack) - n:][::-1]
        else:
            args = self.stack[len(self.stack) - want:][::-1] if want else []
        if n and want > n and env.lifted(t) and extra is None:
            args = args[:n] + [C(16, 0)] * (want - n)       # an optional argument that is not there
        wide = env.wide[t] if env.lifted(t) else []
        for k, a in enumerate(args):
            if k < len(wide) and not wide[k]:
                args[k] = mk("lo", 8, a)
            else:                           # half of a pushed byte is left to chance
                args[k] = rebuild(a, lambda x: C(x[1], 0) if x[0] == "undef" else None)
        if t in env.pops:
            del self.stack[len(self.stack) - env.pops[t]:]
        self.finish_call(["call", None, 0, Target("lifted" if env.lifted(t) else "plain", t, extra), args], env.ret[t])

    def finish_call(self, stmt, ret):
        for r in SCRATCH:
            self.st[r] = UNDEF(8 if r in WIDE else 16) if r in WIDE or r == "es" else None
        stmt[2] = ret
        self.out.append(stmt)
        if ret:
            self.ntmp += 1
            stmt[1] = self.ntmp
            r = ("t", ret, self.ntmp)
            if ret == 8:
                self.st["al"] = r
            elif ret == 16:
                self.put("AX", r)
            else:
                self.put("AX", mk("lo", 16, r))
                self.put("DX", mk("hi", 16, r))

    def helper(self, t):
        ax, dx = (mk("cat", 16, self.st[p + "h"], self.st[p + "l"]) for p in "ad")
        if t == LMUL:
            v = mk("mul", 32, mk("cat", 32, dx, ax), mk("cat", 32, self.get("CX"), self.get("BX")))
        elif t in (LSHR, LSHL):
            n = self.st["cl"]
            v = mk("sar" if t == LSHR else "shl", 32, mk("cat", 32, dx, ax), n)
        elif t == COPY:
            src_o, src_s, dst_o, dst_s = self.stack[-1], self.stack[-2], self.stack[-3], self.stack[-4]
            del self.stack[-4:]
            self.finish_call(["copy", None, 0, (dst_s, dst_o, src_s, src_o, self.get("CX"))], 0)
            return
        else:
            a_o, a_s, b_o, b_s = self.stack[-1], self.stack[-2], self.stack[-3], self.stack[-4]
            del self.stack[-4:]
            v = mk(LDIV[t], 32, mk("cat", 32, a_s, a_o), mk("cat", 32, b_s, b_o))
        v = self.tmp(v)
        for r in SCRATCH:
            self.st[r] = UNDEF(8 if r in WIDE else 16) if r in WIDE or r == "es" else None
        self.put("AX", mk("lo", 16, v))
        self.put("DX", mk("hi", 16, v))

    def one(self, i):
        m, ops = i.m, i.ops
        sz = ops[0].size * 8 if ops else 16
        text = i.text
        # the stack and the frame
        if m == "push":
            if text == "push bp":
                self.stack.append(("entry", 16, "bp") if not self.bp else None)
                if self.bp:
                    raise Bail("pushes BP")
                return
            if text in ("push si", "push di"):
                n = text[5:]
                if self.st[n] == ("entry", 16, n):
                    self.stack.append(self.st[n])
                    return
            e = self.rd(i, ops[0])
            self.stack.append(e)
            return
        if text == "mov bp, sp":
            if self.stack != [("entry", 16, "bp")]:
                raise Bail("odd frame")
            self.bp, self.stack = True, []
            return
        if m in ("sub", "add", "dec", "inc") and ops[0].type == x86.X86_OP_REG and T.i_name(ops[0].reg) == "SP":
            n = {"dec": -1, "inc": 1}.get(m) or signed(ops[1].imm & 0xFFFF, 16) * (1 if m == "add" else -1)
            if n < 0:
                if self.stack or not self.bp:
                    raise Bail("stack grows in the middle")
                self.frame_now -= n
                return
            if n & 1 or n // 2 > len(self.stack):
                raise Bail("removes too much from the stack")
            del self.stack[len(self.stack) - n // 2:]
            return
        if text == "mov sp, bp":
            self.stack, self.frame_now = [], 0
            return
        if m == "pop":
            if text == "pop bp":
                if self.stack == [("entry", 16, "bp")]:
                    self.stack = []
                elif self.stack or self.frame_now or not self.bp:
                    raise Bail("odd end of frame")
                self.bp = None
                return
            if not self.stack:
                raise Bail("pops from an empty stack")
            e = self.stack.pop()
            self.wr(i, ops[0], e)
            return
        if i.tail:
            raise Bail("tail jump")
        if m in ("ret", "retf"):
            if m == "ret" or ops or self.stack or self.bp or self.frame_now:
                raise Bail("odd return")
            for r in KEPT:
                if self.st[r] != ("entry", 16, r):
                    raise Bail(f"does not restore {r}")
            r = self.env.ret[self.key]
            e = None
            if r == 8:
                e = self.st["al"]
            elif r == 16:
                e = self.get("AX")
            elif r == 32:
                e = mk("cat", 32, self.get("DX"), self.get("AX"))
            self.blk.term = ("ret", e)
            return
        if i.call:
            self.call(i)
            return
        if m == "lcall":
            n = self.cleanup(i) // 2
            if n > len(self.stack):
                raise Bail("indirect call arguments")
            s, o = self.addr(i, ops[0])
            slot = self.slot(i, ops[0])
            if slot:
                d = signed(ops[0].mem.disp & 0xFFFF, 16)
                hi = f"p{(d - 4) // 2}" if d > 0 else self.lvars(d + 2)
                to, ts = self.tmp(self.var(slot[0])), self.tmp(self.var(hi))
            else:
                to, ts = self.load(16, s, o), self.load(16, s, mk("add", 16, o, C(16, 2)))
            args = self.stack[len(self.stack) - n:][::-1] if n else []
            self.finish_call(["call", None, 0, Target("pointer"), [ts, to] + args], 32)
            return
        if m == "mov":
            self.wr(i, ops[0], self.rd(i, ops[1]))
            return
        if m == "lea":
            _, o = self.addr(i, ops[1])
            self.put(T.i_name(ops[0].reg), self.alu(16, o))
            return
        if m == "les":
            slot = self.slot(i, ops[1])
            if slot:
                d = signed(ops[1].mem.disp & 0xFFFF, 16)
                hi = f"p{(d - 4) // 2}" if d > 0 else self.lvars(d + 2)
                o, s = self.tmp(self.var(slot[0])), self.tmp(self.var(hi))
            else:
                s0, o0 = self.addr(i, ops[1])
                o, s = self.load(16, s0, o0), self.load(16, s0, mk("add", 16, o0, C(16, 2)))
            self.put(T.i_name(ops[0].reg), o)
            self.st["es"] = s
            return
        if m == "xchg":
            a, b = self.rd(i, ops[0]), self.rd(i, ops[1])
            self.wr(i, ops[0], b)
            self.wr(i, ops[1], a)
            return
        if m in ("cbw", "cwd"):
            if m == "cbw":
                self.put("AX", mk("sx", 16, self.st["al"]))
            else:
                self.put("DX", mk("sign", 16, self.get("AX")))
            return
        if m in ("xor", "sub") and ops[0].type == ops[1].type == x86.X86_OP_REG and ops[0].reg == ops[1].reg:
            self.put(T.i_name(ops[0].reg), C(sz, 0))
            self.flag("CZSO", ("res", C(sz, 0)))
            return
        if m == "cmp":
            self.flag("CZSO", ("cmp", self.rd(i, ops[0]), self.rd(i, ops[1]), None))
            return
        if m in ("and", "or", "xor", "test"):
            a = self.rd(i, ops[0])
            z = self.alu(sz, mk("and" if m == "test" else m, sz, a, self.rd(i, ops[1])))
            self.flag("CZSO", ("res", z))
            if m != "test" and z != a:
                self.wr(i, ops[0], z)
            return
        if m in ("add", "sub", "adc", "sbb"):
            a, b = self.rd(i, ops[0]), self.rd(i, ops[1])
            if m in ("adc", "sbb"):
                cf = self.st["C"]
                if cf is None or cf[0] not in ("carry", "cmp"):
                    raise Bail("carry from elsewhere")
                c = cf[1] if cf[0] == "carry" else mk("ult", 1, cf[1], cf[2])
                z = self.alu(sz, mk("add" if m == "adc" else "sub", sz,
                                    mk("add" if m == "adc" else "sub", sz, a, b), ("zx", sz, c)))
                self.flag("ZS", ("inc", z))
                self.flag("CO", None)
            else:
                z = self.alu(sz, mk(m, sz, a, b))
                if m == "sub":
                    self.flag("CZSO", ("cmp", a, b, z))
                elif b[0] == "c" and b[2] != 1 << (sz - 1):
                    self.flag("ZSO", ("cmp", a, C(sz, -b[2]), z))
                    self.st["C"] = ("carry", mk("ult", 1, z, a), None)
                else:
                    self.flag("ZS", ("inc", z))
                    self.st["C"] = ("carry", mk("ult", 1, z, a), None)
                    self.st["O"] = None
            self.wr(i, ops[0], z)
            return
        if m in ("inc", "dec"):
            a, d = self.rd(i, ops[0]), 1 if m == "inc" else -1
            z = self.alu(sz, mk("add", sz, a, C(sz, d)))
            self.flag("ZSO", ("cmp", a, C(sz, -d), z))
            self.wr(i, ops[0], z)
            return
        if m in ("neg", "not"):
            a = self.rd(i, ops[0])
            z = self.alu(sz, mk(m, sz, a))
            if m == "neg":
                self.flag("CZSO", ("cmp", C(sz, 0), a, z))
            self.wr(i, ops[0], z)
            return
        if m in ("shl", "shr", "sar"):
            n = C(8, 1) if i.op in (0xD0, 0xD1) else self.rd(i, ops[1])
            a = self.rd(i, ops[0])
            if n[0] == "c":
                z = self.alu(sz, mk(m, sz, a, n))
                self.flag("ZS", ("inc", z))
                self.st["C"] = ("carry", mk("ne", 1, mk("and", sz, a, C(sz, 1 << (sz - 1) if m == "shl" else 1)),
                                            C(sz, 0)), None) if n[2] == 1 else None
                self.st["O"] = None
            else:
                z = self.alu(sz, (m, sz, a, n))
                self.flag("CZSO", None)
            self.wr(i, ops[0], z)
            return
        if m in ("rcl", "rcr") and i.op in (0xD0, 0xD1):
            cf = self.st["C"]
            if cf is None or cf[0] != "carry":
                raise Bail("carry from elsewhere")
            a = self.rd(i, ops[0])
            one = C(8, 1)
            if m == "rcl":
                z = mk("or", sz, mk("shl", sz, a, one), ("zx", sz, cf[1]))
                c = mk("ne", 1, mk("and", sz, a, C(sz, 1 << (sz - 1))), C(sz, 0))
            else:
                z = mk("or", sz, mk("shr", sz, a, one), mk("shl", sz, ("zx", sz, cf[1]), C(8, sz - 1)))
                c = mk("ne", 1, mk("and", sz, a, C(sz, 1)), C(sz, 0))
            z = self.alu(sz, z)
            self.flag("ZSO", None)
            self.st["C"] = ("carry", c, None)
            self.wr(i, ops[0], z)
            return
        if m in ("mul", "imul"):
            b = self.rd(i, ops[0])
            ext = "zx" if m == "mul" else "sx"
            if sz == 8:
                self.put("AX", self.alu(16, mk("mul", 16, mk(ext, 16, self.st["al"]), mk(ext, 16, b))))
            else:
                a = self.get("AX")
                hi_live = {"dl", "dh"} & self.livebytes(i)
                if hi_live:
                    z = self.alu(32, mk("mul", 32, mk(ext, 32, a), mk(ext, 32, b)))
                    self.put("AX", mk("lo", 16, z))
                    self.put("DX", mk("hi", 16, z))
                else:
                    self.put("AX", self.alu(16, mk("mul", 16, a, b)))
                    self.put("DX", UNDEF(16))
            self.flag("CZSO", None)
            return
        if m in ("div", "idiv"):
            b = self.rd(i, ops[0])
            s = "s" if m == "idiv" else "u"
            ext = "sx" if m == "idiv" else "zx"
            if sz == 8:
                a = self.get("AX")
                n, lo, hi = 16, "AL", "AH"
            else:
                a = mk("cat", 32, self.get("DX"), self.get("AX"))
                n, lo, hi = 32, "AX", "DX"
            if a[0] == ext and a[2][1] == sz:      # both sides fit in the small size
                a, n = a[2], sz
                q, r = (s + "div", sz, a, b), (s + "rem", sz, a, b)
            else:
                b, s = mk(ext, n, b), s.upper()     # the processor's division, not the library's
                q, r = mk("lo", sz, (s + "div", n, a, b)), mk("lo", sz, (s + "rem", n, a, b))
            live = self.livebytes(i)
            q = self.alu(sz, q)
            r = self.alu(sz, r)
            self.put(lo, q)
            self.put(hi, r)
            self.flag("CZSO", None)
            return
        if m in ("nop", "cld"):
            return
        if m in ("clc", "stc"):
            self.st["C"] = ("carry", C(1, m == "stc"), None)
            return
        raise Bail(f"instruction {text}")

    def livebytes(self, i):
        return self.env.live[self.key].get(i.off, set())

    def merge_stack(self, a, b, o):
        if len(a) != len(b):
            raise Bail("stack differs where paths meet")
        return [x if x == y else ("v", 16, f"arg{k}") for k, (x, y) in enumerate(zip(a, b))]

    def run(self):
        f = self.f
        self.lead = lead = self.leaders()
        self.access()
        npred = {o: 0 for o in lead}
        npred[f.key[1]] += 1
        for o, i in f.ins.items():
            for s in i.succ:
                if s in lead and not (len(i.succ) == 1 and i.m not in ("jmp",) and False):
                    npred[s] += 1
        # First pass: the shape of the stack at each block.
        entry0 = (None, 0, [])
        self.shape = {f.key[1]: entry0}
        self.frame = max((-signed(i.ops[1].imm & 0xFFFF, 16) if i.m == "add" else i.ops[1].imm & 0xFFFF
                          for i in f.ins.values()
                          if i.m in ("sub", "add") and i.text[4:8] == "sp, " and
                          (i.m == "sub" or signed(i.ops[1].imm & 0xFFFF, 16) < 0)), default=0)
        self.frame = max(self.frame, sum(1 for i in f.ins.values() if i.text == "dec sp"))
        self.names = {o: f"L_{o:04x}" for o in lead}
        for attempt in range(6):
            self.ntmp = 0
            shapes = dict(self.shape)
            self.blocks = {}
            changed = False
            self.inflag = getattr(self, "inflag", {})
            order, seen = [f.key[1]], {f.key[1]}
            while order:
                o0 = order.pop()
                b = self.lift_block(o0, npred)
                for s, sh in self.exits:
                    old = shapes.get(s)
                    if old is None:
                        shapes[s] = sh
                        changed = True
                    elif old != sh:
                        if old[:2] != sh[:2]:
                            raise Bail("frame differs where paths meet")
                        new = (old[0], old[1], self.merge_stack(old[2], sh[2], s))
                        if new != old:
                            shapes[s] = new
                            changed = True
                    self.shape = shapes
                    if s not in seen:
                        seen.add(s)
                        order.append(s)
            self.shape = shapes
            if not changed:
                break
        else:
            raise Bail("stack shape does not settle")
        self.entry = f.key[1]
        return self

    def lift_block(self, o0, npred):
        f = self.f
        bp, fr, stack = self.shape[o0]
        self.blk = b = self.blocks[o0] = Block(o0)
        self.out = b.stmts
        self.bp, self.frame_now, self.stack = bp, fr, list(stack)
        self.st = {}
        for r in ("ax", "bx", "cx", "dx"):
            v = self.var(r)
            self.st[r[0] + "l"], self.st[r[0] + "h"] = mk("lo", 8, v), mk("hi", 8, v)
        self.st["es"] = self.var("es")
        for r in "CZSO":
            self.st[r] = None
        for r in KEPT:
            self.st[r] = self.entry_state.get((o0, r)) if hasattr(self, "entry_state") else None
        if o0 == f.key[1]:
            for r in SCRATCH - set("CZSO"):
                self.st[r] = UNDEF(16 if r == "es" else 8)
            for r in KEPT:
                self.st[r] = ("entry", 16, r)
        if o0 in self.inflag:
            self.st.update(self.inflag[o0])
        o = o0
        self.exits = []
        while True:
            i = f.ins[o]
            nxt = i.succ[0] if i.succ else None
            if i.m in T.JCC or i.m == "switch" or i.m == "search" or i.m == "jmp":
                self.terminate(i, npred)
                break
            if i.m in ("loop", "jcxz"):
                raise Bail(i.m)
            self.one(i)
            if b.term:
                break
            if nxt in self.lead:
                self.flow([nxt], npred, i)
                b.term = ("goto", nxt)
                break
            o = nxt
        return b

    def terminate(self, i, npred):
        b = self.blk
        poll = lambda t: t <= i.off
        if i.m == "jmp":
            if not i.succ:
                raise Bail("indirect jump")
            self.flow(i.succ, npred, i)
            b.term = ("goto", self.edge(i, i.succ[0]))
            return
        if i.m in T.JCC:
            c = self.cond(i.m)
            c = self.stable(c)
            self.flow(i.succ, npred, i)
            b.term = ("if", c, self.edge(i, i.succ[1]), i.succ[0])
            return
        if i.m == "switch":
            e = self.tmp(self.get("BX"))
            self.flow(list(dict.fromkeys(i.succ)), npred, i)
            b.term = ("switch", e, [((2 * k,), self.edge(i, t)) for k, t in enumerate(i.succ)], None)
            self.group()
            return
        s = T.SEARCH[self.seg * 16 + i.off]
        e = self.tmp(self.get("AX"))
        self.flow(list(dict.fromkeys(i.succ)), npred, i)
        seen, cases = set(), []
        for v, t in s["cases"]:
            if v not in seen:
                cases.append(((v,), self.edge(i, t)))
            seen.add(v)
        b.term = ("switch", e, cases, self.edge(i, s["default"]))
        self.group()

    def group(self):
        k, e, cases, d = self.blk.term
        g = {}
        for v, t in cases:
            g.setdefault(t, []).extend(v)
        self.blk.term = (k, e, [(tuple(v), t) for t, v in g.items()], d)

    def stable(self, c):
        """Name the values in a condition, so that the end of the block can not change them."""
        if c[0] in INVERT:
            return mk(c[0], 1, self.tmp(c[2]), self.tmp(c[3]))
        if c[0] == "c":
            return c
        return self.tmp(c)

    def edge(self, i, t):
        """A jump back goes through a small block that lets time pass."""
        if t > i.off:
            return t
        n = ("poll", i.off, t)
        p = self.blocks[n] = Block(n)
        p.stmts, p.term = [["poll"]], ("goto", t)
        return n

    def flow(self, succ, npred, i):
        """Write live registers to their variables at the end of the block."""
        live = self.env.live[self.key].get(i.off, set())
        flags = live & set("CZSO")
        if flags:
            kinds = {self.st[x] for x in flags}
            for s in succ:
                want = {x for x in flags if x in self.env.livein[self.key].get(s, set())}
                if not want:
                    continue
                if npred[s] != 1 or len({self.st[x] for x in want}) != 1:
                    raise Bail("flags live where paths meet")
                k = self.st[next(iter(want))]
                if k is None:
                    raise Bail("unknown flags live")
                parts = []
                for n, e in enumerate(k[1:]):
                    if isinstance(e, tuple) and e[0] not in ("c", "sym"):
                        name = f"k{n}_{i.off:x}" if e[0] != "v" or not e[2].startswith("k") else e[2]
                        if e != ("v", e[1], name):
                            self.out.append(["set", name, e[1], e])
                        e = ("v", e[1], name)
                    parts.append(e)
                new = {x: (k[0], *parts) for x in want}
                self.inflag[s] = new
        moves = []
        for r in ("ax", "bx", "cx", "dx"):
            l, h = r[0] + "l" in live, r[0] + "h" in live
            if not (l or h):
                continue
            lo, hi = self.st[r[0] + "l"], self.st[r[0] + "h"]
            e = mk("cat", 16, hi, lo) if l and h else mk("zx", 16, lo) if l else mk("cat", 16, hi, C(8, 0))
            if e != self.var(r) and not (l and not h and lo == ("lo", 8, self.var(r))) \
                    and not (h and not l and hi == ("hi", 8, self.var(r))):
                moves.append((r, e))
        if "es" in live and self.st["es"] != self.var("es"):
            moves.append(("es", self.st["es"]))
        stack = list(self.stack)
        for k, e in enumerate(stack):
            if e[0] in ("c", "entry", "fp", "sym"):
                continue
            v = ("v", 16, f"arg{k}")
            if e != v:
                moves.append((v[2], e))
                stack[k] = v
        # where two paths bring different constants
        for s in succ:
            old = self.shape.get(s)
            if old and len(old[2]) == len(stack):
                for k, (x, y) in enumerate(zip(old[2], stack)):
                    if x != y and x == ("v", 16, f"arg{k}") and (x[2], y) not in moves:
                        moves.append((x[2], y))
        if len(moves) == 1:
            r, e = moves[0]
            self.out.append(["set", r, 16, e])
        elif moves:
            ts = [(r, self.tmp(e, keep=e[0] not in ("c", "sym", "fp", "undef", "t"))) for r, e in moves]
            self.out += [["set", r, 16, t] for r, t in ts]
        for r in KEPT:
            if self.st[r] == ("entry", 16, r):
                for s in succ:
                    self.saved(s, r, True)
            else:
                for s in succ:
                    self.saved(s, r, False)
        self.exits = [(s, (self.bp, self.frame_now, stack)) for s in succ]

    def saved(self, s, r, yes):
        """Is the register still the caller's at the start of s?"""
        if not hasattr(self, "entry_state"):
            self.entry_state, self.lost = {}, set()
        if yes and (s, r) not in self.lost:
            self.entry_state[s, r] = ("entry", 16, r)
        elif not yes:
            self.lost.add((s, r))
            self.entry_state.pop((s, r), None)
