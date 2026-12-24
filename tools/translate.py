# SPDX-License-Identifier: GPL-3.0-or-later
"""Translate the flat program into C, one C function per original function.

decompile.py uses this for the plain translation. Needs `capstone`; reads
ckit_flat.exe and entries.tsv from the work directory, the first argument.

f_SSSS_OOOO is the function at that segment and offset (0x1000 added to the
segment). Registers, memory and the stack behave as on the original CPU. The
overlay code itself is never placed in memory, so overlay segment values are
tokens (OVL_SEG + n) that only identify a code segment.
"""
import pathlib
import struct
import sys

import capstone
from capstone import x86

import explore as pa

WORK = pathlib.Path(sys.argv[1])

LOAD_SEG = 0x0200   # where the runtime loads the program
OVL_SEG = 0xE000    # first overlay token
RESIDENT_END, DGROUP_SEG = 0x1B41, 0x30F4
THUNK_SEG, THUNK_FIRST, THUNK_COUNT = 0x18DE, 0x103F, 409
FLAGS = "CZSO"

MD = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_16)
MD.detail = True
IM = pa.IM
RELOC_AT = {s * 16 + o for o, s in pa.RELOCS}
OVL_TOKENS = {s: OVL_SEG + i for i, s in
              enumerate(x for x in pa.SEGS if x >= RESIDENT_END and x != DGROUP_SEG)}

SWITCH = {d["seg"] * 16 + d["jmp"]: d["targets"] for d in pa.DENSE}
# Value-search switches, keyed by the start of their search loop.
SEARCH = {s["seg"] * 16 + s["start"]: s for s in pa.SEARCH}

JCC = {"je": ("Z", "ZF"), "jne": ("Z", "!ZF"), "jb": ("C", "CF"), "jae": ("C", "!CF"),
       "jbe": ("CZ", "(CF|ZF)"), "ja": ("CZ", "!(CF|ZF)"), "js": ("S", "SF"), "jns": ("S", "!SF"),
       "jl": ("SO", "(SF!=OF)"), "jge": ("SO", "(SF==OF)"),
       "jle": ("ZSO", "(ZF|(SF!=OF))"), "jg": ("ZSO", "!(ZF|(SF!=OF))")}
ENDS = {"ret", "retf", "iret", "jmp", "ljmp", "switch", "search"}


def segval(flat):
    """Run-time value of a segment word from the flat image."""
    if flat in OVL_TOKENS:
        return OVL_TOKENS[flat]
    assert flat < RESIDENT_END or flat >= DGROUP_SEG, hex(flat)
    return LOAD_SEG + flat


def fname(key):
    return f"f_{key[0] + 0x1000:04x}_{key[1]:04x}"


def thunk_target(seg, off):
    k = off - THUNK_FIRST
    if seg == THUNK_SEG and 0 <= k < 10 * THUNK_COUNT and k % 10 == 0:
        p = seg * 16 + off
        assert IM[p] == 0xEA
        o, s = struct.unpack_from("<HH", IM, p + 1)
        return thunk_target(s, o)
    return seg, off


class Ins:
    __slots__ = ("off", "size", "m", "ops", "op", "raw", "succ", "call", "defs", "uses", "live",
                 "prefix", "text", "tail", "segov")


def decode(seg, off):
    lin = seg * 16 + off
    c = next(MD.disasm(IM[lin:lin + 16], off), None)
    assert c, f"{seg:04x}:{off:04x}"
    i = Ins()
    i.off, i.size, i.raw, i.ops = off, c.size, bytes(c.bytes), c.operands
    i.text = f"{c.mnemonic} {c.op_str}".strip()
    m = c.mnemonic.split()
    i.prefix = m[0] if m[0].startswith("rep") else ""
    i.m = m[-1]
    i.segov = next((s for b, s in ((0x26, "ES"), (0x2E, "CS"), (0x36, "SS"), (0x3E, "DS"))
                    if c.prefix[1] == b), None)
    k = 0
    while i.raw[k] in (0x26, 0x2E, 0x36, 0x3E, 0xF2, 0xF3):
        k += 1
    i.op = i.raw[k]
    i.call = i.tail = None
    nxt = (off + c.size) & 0xFFFF
    i.succ = [] if i.m in ENDS else [nxt]
    if i.op == 0x98:
        i.m = "cbw"
    elif i.op == 0x99:
        i.m = "cwd"
    if lin in SWITCH:
        i.m, i.succ = "switch", SWITCH[lin]
    elif lin in SEARCH:
        i.m, i.succ = "search", [t for _, t in SEARCH[lin]["cases"]] + [SEARCH[lin]["default"]]
    elif seg == pa.MIDI_SEG and i.raw[:5] == b"\x2e\xff\xa7\x9f\x10":
        i.m, i.succ = "switch", pa.MIDI
    elif i.op == 0xE8:
        i.call = (seg, i.ops[0].imm & 0xFFFF)
    elif i.op in (0x9A, 0xEA):
        o, s = struct.unpack_from("<HH", i.raw, k + 1)
        if i.op == 0x9A:
            i.call = (s, o)
        else:
            i.tail = (s, o)
    elif i.m in ("jmp",) and i.ops[0].type == x86.X86_OP_IMM:
        i.succ = [i.ops[0].imm & 0xFFFF]
    elif i.m in JCC or i.m in ("loop", "jcxz"):
        i.succ = [nxt, i.ops[0].imm & 0xFFFF]
    flags(i)
    return i


def flags(i):
    m = i.m
    d, u = "", ""
    if m in ("add", "sub", "cmp", "and", "or", "xor", "test", "neg"):
        d = "CZSO"
    elif m in ("adc", "sbb"):
        d, u = "CZSO", "C"
    elif m in ("inc", "dec"):
        d = "ZSO"
    elif m in ("shl", "shr", "sar", "rol", "ror", "rcl", "rcr"):
        d = "CO" if m in ("rol", "ror", "rcl", "rcr") else "CZSO"
        if m in ("rcl", "rcr"):
            u = "C"
        if i.op in (0xD2, 0xD3):     # count in CL may be zero: flags may survive
            u += d
    elif m in ("mul", "imul"):
        d = "CO"
    elif m == "daa":
        d, u = "CZS", "C"
    elif m in ("cmpsb", "cmpsw", "scasb", "scasw"):
        d = "CZSO"
        if i.prefix:
            u = "CZSO"              # CX may be zero
    elif m in ("clc", "stc"):
        d = "C"
    elif m == "pushf" or m == "int":
        u = "CZSO"
        d = "CZSO" if m == "int" else ""
    elif m == "popf":
        d = "CZSO"
    elif m == "lahf":
        u = "CZS"
    elif m == "sahf":
        d = "CZS"
    elif m in JCC:
        u = JCC[m][0]
    i.defs, i.uses = set(d), set(u)


class Func:
    def __init__(self, key):
        self.key = key
        seg, off = key
        self.ins = {}
        todo = [off]
        while todo:
            o = todo.pop()
            if o in self.ins:
                continue
            i = self.ins[o] = decode(seg, o)
            todo += i.succ
        self.order = sorted(self.ins)
        self.callees = {thunk_target(*x) for i in self.ins.values() for x in (i.call, i.tail) if x}
        self.has_daa = any(i.m == "daa" for i in self.ins.values())
        self.livein, self.retlive = set(), set()

    def liveness(self, funcs):
        """Backward flag liveness; returns callee -> flags needed after calls."""
        live = {o: set() for o in self.ins}
        need = {}
        change = True
        while change:
            change = False
            for o in reversed(self.order):
                i = self.ins[o]
                if i.m in ("ret", "retf"):
                    out = set(self.retlive)
                elif i.m == "iret":
                    out = set()
                elif i.tail or i.m in ("jmp", "ljmp") and not i.succ:
                    out = set(self.retlive)
                else:
                    out = set().union(*(live[s] for s in i.succ)) if i.succ else set()
                i.live = out
                if i.call or i.tail:
                    t = thunk_target(*(i.call or i.tail))
                    if not out <= need.setdefault(t, set()):
                        need[t] |= out
                    inn = set(funcs[t].livein)
                elif i.m in ("call", "lcall", "jmp", "ljmp") and not i.succ:
                    inn = set()
                elif i.m in ("call", "lcall"):
                    inn = set()
                else:
                    inn = (out - i.defs) | i.uses
                    if i.m in ("add", "sub", "adc", "sbb", "shl", "shr", "sar", "rol", "ror",
                               "rcl", "rcr") and not out & i.defs and i.m not in ("adc", "sbb", "rcl", "rcr"):
                        inn = out - i.defs
                if inn != live[o]:
                    live[o] = inn
                    change = True
        entry = live[self.key[1]]
        grew = not entry <= self.livein
        self.livein |= entry
        return need, grew


R8 = {"al", "ah", "bl", "bh", "cl", "ch", "dl", "dh"}


class Emit:
    def __init__(self, f):
        self.f = f
        self.seg = f.key[0]
        self.cs = segval(self.seg)

    def sreg(self, name):
        return f"0x{self.cs:04X}" if name.upper() == "CS" else name.upper()

    def mem(self, i, op):
        m = op.mem
        parts = [i_name(r) for r in (m.base, m.index) if r]
        disp = m.disp & 0xFFFF
        if not parts:
            off = f"0x{disp:04X}"
        elif disp >= 0x8000 and parts[0] in ("BP",):
            off = f"(u16)({'+'.join(parts)}-0x{0x10000 - disp:X})"
        elif disp:
            off = f"(u16)({'+'.join(parts)}+0x{disp:X})"
        elif len(parts) > 1:
            off = f"(u16)({'+'.join(parts)})"
        else:
            off = parts[0]
        s = i.segov or ("SS" if m.base and i_name(m.base) == "BP" else "DS")
        if s == "CS" and self.seg in OVL_TOKENS:
            raise SystemExit(f"data read from overlay code at {fname(self.f.key)} {i.off:04x} {i.text}")
        return self.sreg(s), off

    def rd(self, i, op):
        if op.type == x86.X86_OP_REG:
            return self.sreg(i_name(op.reg)) if i_name(op.reg) == "CS" else i_name(op.reg)
        if op.type == x86.X86_OP_IMM:
            v = op.imm & (0xFF if op.size == 1 else 0xFFFF)
            lin = self.seg * 16 + i.off
            for p in range(lin + 1, lin + i.size - 1):
                if p in RELOC_AT:
                    v = segval(v)
            return f"0x{v:X}"
        s, o = self.mem(i, op)
        return f"R{op.size * 8}({s},{o})"

    def wr(self, i, op, val):
        if op.type == x86.X86_OP_REG:
            return f"{i_name(op.reg)}={val};"
        s, o = self.mem(i, op)
        return f"W{op.size * 8}({s},{o},{val});"

    def goto(self, i, t):
        return f"{{POLL();goto L_{t:04x};}}" if t <= i.off else f"goto L_{t:04x};"

    def call(self, key):
        return f"{fname(thunk_target(*key))}();"

    def one(self, i):
        m, ops, live = i.m, i.ops, i.live
        b = ops[0].size * 8 if ops else 16
        ty = f"u{b}"
        nxt = (i.off + i.size) & 0xFFFF
        rd = lambda k: self.rd(i, ops[k])
        w0 = lambda v: self.wr(i, ops[0], v)
        fl = lambda **k: "".join(f"{n}F={v};" for n, v in k.items() if n in live)
        szf = lambda: fl(Z="z_==0", S=f"z_>>{b - 1}")
        sg = b - 1

        if m == "mov":
            if ops[0].type == x86.X86_OP_REG and i_name(ops[0].reg) == "CS":
                raise SystemExit("mov cs")
            return w0(rd(1))
        if m in ("add", "adc"):
            c = "+CF" if m == "adc" else ""
            af = "AF=((x_&15)+(y_&15)%s)>15;" % c if self.f.has_daa and b == 8 else ""
            return (f"{{{ty} x_={rd(0)},y_={rd(1)};u32 t_=(u32)x_+y_{c};{ty} z_=({ty})t_;{af}"
                    f"{fl(C=f't_>>{b}', O=f'((x_^z_)&(y_^z_))>>{sg}&1')}{szf()}{w0('z_')}}}")
        if m in ("sub", "sbb", "cmp"):
            c = "-CF" if m == "sbb" else ""
            cc = f"(u32)x_<(u32)y_{'+CF' if c else ''}"
            return (f"{{{ty} x_={rd(0)},y_={rd(1)};{ty} z_=({ty})(x_-y_{c});"
                    f"{fl(C=cc, O=f'((x_^y_)&(x_^z_))>>{sg}&1')}{szf()}"
                    f"{w0('z_') if m != 'cmp' else ''}}}").replace("(void)0", "")
        if m in ("and", "or", "xor", "test"):
            if m == "xor" and ops[0].type == ops[1].type == x86.X86_OP_REG and ops[0].reg == ops[1].reg:
                return w0("0") + fl(C="0", O="0", Z="1", S="0")
            o = {"and": "&", "test": "&", "or": "|", "xor": "^"}[m]
            return (f"{{{ty} z_={rd(0)}{o}{rd(1)};{fl(C='0', O='0')}{szf()}"
                    f"{w0('z_') if m != 'test' else ''}}}")
        if m in ("inc", "dec"):
            o, lim = ("+", 1 << sg) if m == "inc" else ("-", (1 << sg) - 1)
            return f"{{{ty} z_=({ty})({rd(0)}{o}1);{fl(O=f'z_==0x{lim:X}')}{szf()}{w0('z_')}}}"
        if m == "neg":
            return (f"{{{ty} x_={rd(0)};{ty} z_=({ty})-x_;{fl(C='x_!=0', O=f'x_==0x{1 << sg:X}')}"
                    f"{szf()}{w0('z_')}}}")
        if m == "not":
            return w0(f"({ty})~{rd(0)}")
        if m in ("shl", "shr", "sar", "rol", "ror", "rcl", "rcr"):
            n = rd(1) if len(ops) > 1 and i.op not in (0xD0, 0xD1) else "1"
            if n == "1" and m == "shl":
                return (f"{{{ty} x_={rd(0)};{ty} z_=({ty})(x_<<1);"
                        f"{fl(C=f'x_>>{sg}', O=f'((x_^z_)>>{sg})&1')}{szf()}{w0('z_')}}}")
            if n == "1" and m == "shr":
                return f"{{{ty} x_={rd(0)};{ty} z_=x_>>1;{fl(C='x_&1', O=f'x_>>{sg}')}{szf()}{w0('z_')}}}"
            return w0(f"{m}{b}({rd(0)},{n})")
        if m in ("mul", "imul", "div", "idiv"):
            assert len(ops) == 1
            return f"{m}{b}({rd(0)});"
        if m == "cbw":
            return "AX=(u16)(s8)AL;"
        if m == "cwd":
            return "DX=(AX&0x8000)?0xFFFF:0;"
        if m == "push":
            return f"PUSH({rd(0)});"
        if m == "pop":
            return f"{{u16 z_=POP();{w0('z_')}}}"
        if m == "lea":
            return w0(self.mem(i, ops[1])[1])
        if m in ("les", "lds"):
            s, o = self.mem(i, ops[1])
            return (f"{{u16 o_={o},s_={s};{w0('R16(s_,o_)')}"
                    f"{'ES' if m == 'les' else 'DS'}=R16(s_,(u16)(o_+2));}}")
        if m == "xchg":
            return f"{{{ty} x_={rd(0)},y_={rd(1)};{w0('y_')}{self.wr(i, ops[1], 'x_')}}}"
        if m == "switch":
            cases = "".join(f"case {2 * k}:{self.goto(i, t)}" for k, t in enumerate(i.succ))
            return f"switch(BX){{{cases}default:bad_jump(0x{self.cs:04X},0x{i.off:04X});}}"
        if m == "search":
            s, seen, cases = SEARCH[self.seg * 16 + i.off], set(), ""
            for v, t in s["cases"]:
                if v not in seen:     # the original loop takes the first match
                    cases += f"case 0x{v:X}:{self.goto(i, t)}"
                seen.add(v)
            return f"switch(AX){{{cases}default:{self.goto(i, s['default'])}}}"
        if i.call:
            far = i.op == 0x9A
            return (f"PUSH(0x{self.cs:04X});" if far else "") + f"PUSH(0x{nxt:04X});" + self.call(i.call)
        if i.tail:
            return self.call(i.tail) + "return;"
        if m in ("lcall", "ljmp"):
            s, o = self.mem(i, ops[0])
            t = f"u16 o_={o},s_={s};u16 to_=R16(s_,o_),ts_=R16(s_,(u16)(o_+2));"
            if m == "lcall":
                return f"{{{t}PUSH(0x{self.cs:04X});PUSH(0x{nxt:04X});dispatch(ts_,to_);}}"
            return f"{{{t}dispatch(ts_,to_);return;}}"
        if m == "call":
            return f"{{u16 to_={rd(0)};PUSH(0x{nxt:04X});dispatch(0x{self.cs:04X},to_);}}"
        if m == "jmp" and not i.succ:
            return f"dispatch(0x{self.cs:04X},{rd(0)});return;"
        if m == "jmp":
            return self.goto(i, i.succ[0])
        if m in JCC:
            return f"if({JCC[m][1]}){self.goto(i, i.succ[1])}"
        if m == "loop":
            return f"if(--CX){self.goto(i, i.succ[1])}"
        if m == "jcxz":
            return f"if(!CX){self.goto(i, i.succ[1])}"
        if m == "retf" and IM[self.seg * 16 + i.off - 2:self.seg * 16 + i.off] == b"\x52\x50":
            # PUSH DX; PUSH AX; RETF is a jump to DX:AX (into the sound driver).
            return "{u16 o_=POP(),s_=POP();dispatch(s_,o_);return;}"
        if m in ("ret", "retf"):
            n = (2 if m == "ret" else 4) + (ops[0].imm if ops else 0)
            return f"SP+={n};return;"
        if m == "iret":
            return "SP+=4;set_flags(POP());return;"
        if m == "pushf":
            return "PUSH(get_flags());"
        if m == "popf":
            return "set_flags(POP());"
        if m in ("clc", "stc"):
            return f"CF={int(m == 'stc')};"
        if m in ("cld", "std"):
            return f"DF={int(m == 'std')};"
        if m in ("cli", "sti"):
            return f"IF={int(m == 'sti')};"
        if m in ("nop",):
            return ""
        if m == "daa":
            return "daa();"
        if m == "lahf":
            return "AH=(u8)get_flags();"
        if m == "sahf":
            return "set_flags((get_flags()&0xFF00)|AH);"
        if m == "int3":
            return "dos_int(3);"
        if m == "int":
            return f"dos_int(0x{ops[0].imm:02X});"
        if m == "in":
            return w0(f"port_in{b}({rd(1)})")
        if m == "out":
            return f"port_out{ops[1].size * 8}({rd(0)},{rd(1)});"
        if m[:4] in ("movs", "stos", "lods", "scas", "cmps"):
            src = self.sreg(i.segov or "DS")
            r = {"": 0, "rep": 1, "repe": 1, "repne": 2}[i.prefix]
            return f"{m}({src},{r});"
        raise SystemExit(f"unhandled: {i.text} at {fname(self.f.key)} {i.off:04x}")

    # 10d7:10df plays a sound effect on the PC speaker by switching it on and off
    # in a loop that counts on the speed of a PC. src/sound.c does it instead.
    BY_HAND = {(0xD7, 0x10DF): "speaker_play(R16(SS,(u16)(SP+4)),R16(SS,(u16)(SP+6)),R16(SS,(u16)(SP+8)),"
                               "R16(SS,(u16)(SP+10)),R8(SS,(u16)(SP+12)));"}

    def body(self):
        if self.f.key in self.BY_HAND:
            n = fname(self.f.key)
            return f"/* {self.f.key[0] + 0x1000:04x}:{self.f.key[1]:04x} */\nvoid {n}(void)\n{{\n  {self.BY_HAND[self.f.key]}\n  SP+=4;\n}}\n"
        f = self.f
        labels = set()
        for k, o in enumerate(f.order):
            i = f.ins[o]
            nxt = f.order[k + 1] if k + 1 < len(f.order) else None
            if i.m in ("jmp", "switch", "search"):
                labels.update(i.succ)
            elif len(i.succ) == 2:
                labels.add(i.succ[1])
            if i.m not in ENDS and i.succ[0] != nxt:
                labels.add(i.succ[0])
        out = [f"/* {f.key[0] + 0x1000:04x}:{f.key[1]:04x} */", f"void {fname(f.key)}(void)", "{"]
        if f.order[0] != f.key[1]:
            labels.add(f.key[1])
            out.append(f"  goto L_{f.key[1]:04x};")
        for k, o in enumerate(f.order):
            i = f.ins[o]
            if o in labels:
                out.append(f"L_{o:04x}:;")
            code = self.one(i)
            if code:
                out.append("  " + code)
            nxt = f.order[k + 1] if k + 1 < len(f.order) else None
            if i.m not in ENDS and i.succ[0] != nxt:
                out.append(f"  goto L_{i.succ[0]:04x};")
        out.append("}")
        return "\n".join(out)


def i_name(reg):
    return MD.reg_name(reg).upper()


def write(path, text):
    """Leave unchanged files alone, so that make does not rebuild them."""
    if not path.exists() or path.read_text() != text:
        path.write_text(text)

