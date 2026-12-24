# SPDX-License-Identifier: GPL-3.0-or-later
"""Find the functions and switches of the flat program by following its code.

Usage: explore.py WORK_DIR
Reads WORK_DIR/ckit_flat.exe and writes WORK_DIR/entries.tsv, the function entry
points. translate.py imports this file for the switches.

Needs the `capstone` package. Segments here are the flat program's own; names
of functions have 0x1000 added.
"""
import pathlib
import re
import struct
import sys

import capstone

WORK = pathlib.Path(sys.argv[1])
FLAT = (WORK / "ckit_flat.exe").read_bytes()
HDR = struct.unpack_from("<H", FLAT, 8)[0] * 16
IM = FLAT[HDR:]
MD = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_16)

DGROUP = (0x30F40, 0x3FA90)       # linear range of the data segment
MIDI_SEG, MIDI_TABLE = 0xD7, 0x109F  # hand-written 32-entry table in 10d7
THUNKS = [(0x18DE, 0x103F + 10 * k) for k in range(409)]
# Loader, runtime and data segments: unreached bytes there are not functions.
NO_GAPS = {0x1AE1, 0x3FA9, 0x18C9, 0x18DE, 0x30F4}
# The C runtime hides an IRET inside `OR BH,0`, so its code overlaps itself.
OVERLAP_OK = {0xC}


def word(pos):
    return struct.unpack_from("<H", IM, pos)[0]


def name(seg, off):
    return f"{seg + 0x1000:04x}:{off:04x}"


RELOCS = [struct.unpack_from("<HH", FLAT, struct.unpack_from("<H", FLAT, 24)[0] + 4 * i)
          for i in range(struct.unpack_from("<H", FLAT, 6)[0])]
SEGS = sorted({word(s * 16 + o) for o, s in RELOCS})


def seg_of(lin):
    return max(s for s in SEGS if s * 16 <= lin)


def find_dense():
    """CMP AX,n / JBE|JA / MOV BX,AX / SHL BX,1 / JMP CS:[BX+table]"""
    out = []
    pat = re.compile(rb"\x3d(..)(?:\x76.\xe9..|\x77.)\x8b\xd8\xd1\xe3\x2e\xff\xa7(..)", re.S)
    for m in pat.finditer(IM):
        seg = seg_of(m.start())
        count = struct.unpack("<H", m[1])[0] + 1
        table = struct.unpack("<H", m[2])[0]
        out.append({"seg": seg, "jmp": m.end() - 5 - seg * 16, "table": table,
                    "targets": [word(seg * 16 + table + 2 * i) for i in range(count)]})
    return out


def find_search():
    """MOV CX,n / MOV BX,values / loop: CMP CS:[BX],AX ... JMP CS:[BX+2n]"""
    out = []
    pat = re.compile(rb"\xb9(..)\xbb(..)\x2e\x3b\x07\x74(.)\x43\x43\xe2."
                     rb"(\xe9..|\xeb.)\x2e\xff(\x67.|\xa7..)", re.S)
    for m in pat.finditer(IM):
        seg = seg_of(m.start())
        count, table = struct.unpack("<HH", m[1] + m[2])
        jmp = m.end() - len(m[5]) - 2
        gap = m[5][1] if m[5][0] == 0x67 else struct.unpack("<H", m[5][1:])[0]
        assert gap == 2 * count and m.start() + 11 + m[3][0] == jmp
        rel = struct.unpack("<b" if m[4][0] == 0xEB else "<h", m[4][1:])[0]
        base = seg * 16 + table
        out.append({"seg": seg, "start": m.start() - seg * 16, "jmp": jmp - seg * 16,
                    "table": table, "table_end": base + 4 * count,
                    "default": (jmp - seg * 16 + rel) & 0xFFFF,
                    "cases": [(word(base + 2 * i), word(base + 2 * count + 2 * i))
                              for i in range(count)]})
    return out


DENSE, SEARCH = find_dense(), find_search()
JUMPS = {d["seg"] * 16 + d["jmp"]: d["targets"] for d in DENSE}
JUMPS.update({s["seg"] * 16 + s["jmp"]: [t for _, t in s["cases"]] for s in SEARCH})
MIDI = [word(MIDI_SEG * 16 + MIDI_TABLE + 2 * k) for k in range(32)]


def trace(todo, seen, calls):
    """Follow control flow; seen maps linear address -> (segment, length)."""
    bad = []
    todo = list(todo)
    while todo:
        seg, off = todo.pop()
        while seg * 16 + off not in seen:
            lin = seg * 16 + off
            ins = next(MD.disasm(IM[lin:lin + 16], off), None)
            if ins is None:
                bad.append(name(seg, off))
                break
            seen[lin] = (seg, ins.size)
            mn, b = ins.mnemonic, ins.bytes
            targets = JUMPS.get(lin, [])
            if seg == MIDI_SEG and b[:5] == b"\x2e\xff\xa7\x9f\x10":
                targets = MIDI
            todo += [(seg, t) for t in targets]
            if (mn == "call" and b[0] == 0xE8) or (
                    (mn[0] == "j" or mn.startswith("loop")) and ins.op_str.startswith("0x")):
                t = int(ins.op_str, 16) & 0xFFFF
                todo.append((seg, t))
                if mn == "call":
                    calls.add((seg, t))
            if b[0] in (0x9A, 0xEA):
                o, s = struct.unpack_from("<HH", b, 1)
                todo.append((s, o))
                if b[0] == 0x9A:
                    calls.add((s, o))
            if mn in ("ret", "retf", "iret", "jmp", "ljmp"):
                break
            off = (off + ins.size) & 0xFFFF
    return bad


def try_entry(entry, seen, calls, overlap_ok=False):
    """Accept an entry only if tracing it stays clean and overlaps nothing."""
    s2, c2 = dict(seen), set()
    bad = trace([entry], s2, c2)
    fresh = [x for x in s2 if x not in seen]
    overlap = any(x + y in s2 for x in fresh for y in range(1, s2[x][1]))
    if bad or (overlap and not overlap_ok):
        return False
    seen.update(s2)
    calls |= c2 | {entry}
    return True


def main():
    start = (struct.unpack_from("<H", FLAT, 22)[0], struct.unpack_from("<H", FLAT, 20)[0])
    seen, calls = {}, {start}
    bad = trace([start] + THUNKS, seen, calls)

    # Far pointers to functions, stored next to their relocated segment word.
    ptrs = set()
    for o, s in RELOCS:
        p = s * 16 + o
        if p < 2 or p in seen or word(p) == 0x30F4:
            continue
        lin = word(p) * 16 + word(p - 2)
        if lin not in seen and IM[lin:lin + 3].startswith((b"\x55\x8b\xec", b"\xc8")):
            ptrs.add((word(p), word(p - 2)))
    calls |= ptrs
    bad += trace(ptrs, seen, calls)

    # Functions reached only indirectly: unreached prologues, then gaps.
    rejected = []
    for m in re.finditer(rb"\x55\x8b\xec", IM):
        lin = m.start()
        if lin not in seen and not DGROUP[0] <= lin < DGROUP[1]:
            e = (seg_of(lin), lin - seg_of(lin) * 16)
            if not try_entry(e, seen, calls, overlap_ok=e[0] in OVERLAP_OK):
                rejected.append(name(*e))
    tables = {d["seg"] * 16 + d["table"]: 2 * len(d["targets"]) for d in DENSE}
    tables.update({s["seg"] * 16 + s["table"]: 4 * len(s["cases"]) for s in SEARCH})
    tables[MIDI_SEG * 16 + MIDI_TABLE] = 64
    tried, progress = set(), True
    while progress:
        progress = False
        cov = bytearray(len(IM))
        for x, n in [(x, z) for x, (_, z) in seen.items()] + list(tables.items()):
            cov[x:x + n] = b"\1" * n
        i = 1
        while i < len(IM):
            if cov[i] or IM[i] == 0 or seg_of(i) in NO_GAPS or (not cov[i - 1] and IM[i - 1]):
                i += 1
                continue
            end = i
            while end < len(IM) and not cov[end]:
                end += 1
            if end - i >= 3 and i not in tried:
                tried.add(i)
                e = (seg_of(i), i - seg_of(i) * 16)
                before = set(seen)
                if try_entry(e, seen, calls):
                    progress = True
                    for x in seen.keys() - before:
                        cov[x:x + seen[x][1]] = b"\1" * seen[x][1]
                else:
                    rejected.append(name(*e))
            i = end

    missed = [name(x["seg"], x["jmp"]) for x in DENSE + SEARCH
              if x["seg"] * 16 + x["jmp"] not in seen]
    assert not bad and not missed, (bad, missed)

    (WORK / "entries.tsv").write_text(
        "# function entry\n" + "".join(name(*c) + "\n" for c in sorted(calls)))
    print(f"instructions={len(seen)} entries={len(calls)} "
          f"dense switches={len(DENSE)} search switches={len(SEARCH)} rejected={rejected}")


if __name__ == "__main__":
    main()
