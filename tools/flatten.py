# SPDX-License-Identifier: GPL-3.0-or-later
"""Lay out the overlays of ckit.exe (Pocket Soft .RTLink/Plus) in one flat program.

Usage: flatten.py CKIT_EXE WORK_DIR
Writes WORK_DIR/ckit_flat.exe, which only the other tools here read.
"""
import pathlib
import struct
import sys

src = pathlib.Path(sys.argv[1]).read_bytes()

# Parse MZ header
e_magic, e_cblp, e_cp, e_crlc, e_cparhdr, e_minalloc, e_maxalloc, e_ss, e_sp, e_csum, e_ip, e_cs, e_lfarlc, e_ovno = struct.unpack_from("<14H", src, 0)
assert e_magic == 0x5A4D
hdr_bytes = e_cparhdr * 16
res_size = (e_cp - 1) * 512 + (e_cblp or 512) - hdr_bytes

# Parse 28 RTLINK sections at 0x1be81
secs = []
for i in range(28):
    p = 0x1be81 + i * 18
    sec, w1, load_seg, w3, file_para, flags, size_para, relocs, parent = struct.unpack_from("<9H", src, p)
    f_off = file_para * 16
    rel_bytes = ((relocs * 4 + 15) // 16) * 16
    code_off = f_off + rel_bytes
    secs.append({
        "idx": i,
        "load_seg": load_seg,
        "size_para": size_para,
        "code_off": code_off,
        "rel_off": f_off,
        "relocs": relocs,
        "parent": parent,
        "flags": flags,
    })

# Assign non-overlapping segments starting at 0x4000 for overlay sections 0..26
cur_seg = 0x4000
for s in secs[:27]:
    if s["size_para"] == 0:
        s["new_seg"] = 0
    else:
        s["new_seg"] = cur_seg
        cur_seg += s["size_para"]
secs[27]["new_seg"] = 0x30F4  # DGROUP stays at 0x30f4

# Total memory image size up to cur_seg paragraphs
img = bytearray(cur_seg * 16)

# 1. Copy resident image at 0x0000
img[0:res_size] = src[hdr_bytes : hdr_bytes + res_size]

# 2. Collect all relocations (seg, off) normalized to the flat image
all_relocs = []
for i in range(e_crlc):
    off, seg = struct.unpack_from("<HH", src, e_lfarlc + i * 4)
    all_relocs.append((seg, off))

# 2b. Remap resident-image words that point into overlay load segments.
# The MZ relocation list covers the resident image. RTLINK keeps overlay
# pointers there: the section table it copies into memory (27 entries at
# 18de:0ca5, stride 18 bytes, first word = load segment) and any other relocated
# resident word that holds an overlay load segment (handled in the loop below).
# Those words still hold the original overlay load segments; remap them to the
# new per-section segments so the flat image has no dangling pointers into the
# (now empty) original load area.
mz_reloc_count = e_crlc
handled_resident = set()
table_base_abs = (0x18DE << 4) + 0x0CA5
for i in range(27):
    pos = table_base_abs + i * 0x12
    val = struct.unpack_from("<H", img, pos)[0]
    assert val == secs[i]["load_seg"], f"section table entry {i}: {val:#x} != {secs[i]['load_seg']:#x}"
    struct.pack_into("<H", img, pos, secs[i]["new_seg"])
    handled_resident.add(pos)
thunk_base_abs = 0x18DE << 4
thunk_reloc_slots = set()
for off in range(0, 0x203A - 10 + 1):
    p = thunk_base_abs + off
    if img[p] == 0xE8 and img[p + 3] == 0xEA and ((off + 3 + struct.unpack_from("<h", img, p + 1)[0]) & 0xFFFF) == 0x05F8:
        thunk_reloc_slots.add(p + 6)

for seg_r, off_r in all_relocs[:mz_reloc_count]:
    pos = (seg_r << 4) + off_r
    if pos in handled_resident or pos in thunk_reloc_slots:
        continue
    val = struct.unpack_from("<H", img, pos)[0]
    if 0x1B41 <= val < 0x30F4:
        ptr_off = struct.unpack_from("<H", img, pos - 2)[0]
        cands = [
            s for s in secs[:27]
            if s["load_seg"] <= val < s["load_seg"] + s["size_para"]
            and (val - s["load_seg"]) * 16 + ptr_off < s["size_para"] * 16
        ]
        assert len(cands) == 1, f"resident reloc at {seg_r:#x}:{off_r:#x} val {val:#x} candidates {[c['idx'] for c in cands]}"
        t = cands[0]
        new_val = val + (t["new_seg"] - t["load_seg"])
        struct.pack_into("<H", img, pos, new_val)
        handled_resident.add(pos)
print(f"Remapped {len(handled_resident)} resident overlay pointers")

# 3. Copy DGROUP (sec 27) at 0x30f4 and apply its relocs (already in 0x30f4-based coords)
dgrp = secs[27]
dgrp_raw_len = len(src) - dgrp["code_off"]
dgrp_base = dgrp["new_seg"] << 4
img[dgrp_base : dgrp_base + dgrp_raw_len] = src[dgrp["code_off"] : dgrp["code_off"] + dgrp_raw_len]
for r in range(dgrp["relocs"]):
    off_r, seg_r = struct.unpack_from("<HH", src, dgrp["rel_off"] + r * 4)
    all_relocs.append((seg_r, off_r))

# 4. Copy overlay sections 0..26 to new_seg and rewrite their relocations
for s in secs[:27]:
    if s["size_para"] == 0:
        continue
    sz_bytes = s["size_para"] << 4
    dst_base = s["new_seg"] << 4
    img[dst_base : dst_base + sz_bytes] = src[s["code_off"] : s["code_off"] + sz_bytes]

    # Ancestor chain for resolving parent section pointers
    ancestors = [s["idx"]]
    cur = s["parent"]
    while cur != 0xFFFF:
        ancestors.append(cur)
        cur = secs[cur]["parent"]

    delta_self = s["new_seg"] - s["load_seg"]
    for r in range(s["relocs"]):
        off_r, seg_r = struct.unpack_from("<HH", src, s["rel_off"] + r * 4)
        new_loc_seg = seg_r + delta_self
        pos = (new_loc_seg << 4) + off_r
        val = struct.unpack_from("<H", img, pos)[0]
        if 0x1B41 <= val < 0x30F4:
            matched = [a for a in ancestors if secs[a]["load_seg"] <= val < secs[a]["load_seg"] + secs[a]["size_para"]]
            assert len(matched) == 1, f"Sec {s['idx']} reloc {val:#x} matched {matched}"
            target_sec = secs[matched[0]]
            val = val + (target_sec["new_seg"] - target_sec["load_seg"])
            struct.pack_into("<H", img, pos, val)
        all_relocs.append((new_loc_seg, off_r))

# 5. Patch all 409 RTLINK thunks in segment 0x18de (10-byte slots at 103f + k*10,
#    last one at 202f):
# Original 10-byte thunk: E8 disp16 (call 05f8) | EA off16 seg16 (jmp far) | sec_id16
# Replace with: EA off16 new_seg16 | 90 90 90 90 90 (direct jmp far at thunk entry!)
thunk_base = 0x18DE << 4
patched_thunks = 0
for off in range(0, 0x203A - 10 + 1):
    if img[thunk_base + off] == 0xE8 and img[thunk_base + off + 3] == 0xEA:
        disp = struct.unpack_from("<h", img, thunk_base + off + 1)[0]
        target = (off + 3 + disp) & 0xFFFF
        if target == 0x05F8:
            t_off, t_seg, t_sec = struct.unpack_from("<HHH", img, thunk_base + off + 4)
            s = secs[t_sec]
            new_t_seg = t_seg + (s["new_seg"] - s["load_seg"])
            # Update the MZ reloc entry that used to point to thunk+6 -> now thunk+3
            old_abs = thunk_base + off + 6
            new_abs = thunk_base + off + 3
            img[thunk_base + off : thunk_base + off + 10] = (
                struct.pack("<BHH", 0xEA, t_off, new_t_seg) + b"\x90\x90\x90\x90\x90"
            )
            # Fix reloc list entry pointing to old_abs
            for idx_r, (rs, ro) in enumerate(all_relocs):
                if (rs << 4) + ro == old_abs:
                    all_relocs[idx_r] = (0x18DE, off + 3)
                    break
            patched_thunks += 1

print(f"Patched {patched_thunks} RTLINK thunks; total relocs: {len(all_relocs)}")

# Write out ckit_flat.exe with standard MZ header
reloc_start = 0x20
reloc_bytes_len = len(all_relocs) * 4
hdr_total = ((reloc_start + reloc_bytes_len + 511) // 512) * 512
new_hdr_para = hdr_total // 16
total_file_size = hdr_total + len(img)
cp = (total_file_size + 511) // 512
cblp = total_file_size % 512

out = bytearray(total_file_size)
struct.pack_into(
    "<14H",
    out,
    0,
    0x5A4D,
    cblp,
    cp,
    len(all_relocs),
    new_hdr_para,
    e_minalloc,
    e_maxalloc,
    e_ss,
    e_sp,
    0,
    e_ip,
    e_cs,
    reloc_start,
    0,
)
for i, (seg, off) in enumerate(all_relocs):
    struct.pack_into("<HH", out, reloc_start + i * 4, off, seg)
out[hdr_total:] = img

out_path = pathlib.Path(sys.argv[2]) / "ckit_flat.exe"
out_path.write_bytes(out)

print(f"Wrote {out_path} ({len(out)} bytes)")
