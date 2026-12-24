# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the same keys through the port and through the original in DOSBox, and
compare the screens.  For Linux: needs dosbox, xvfb-run, xdotool
and ImageMagick.

usage: walk.py OUT_DIR PORT_GAME_DIR DOSBOX_GAME_DIR KEY...
KEY is an X key name, optionally "m:X,Y" for a click at 320x200 coordinates."""
import subprocess, sys, pathlib, time, shutil
out, g1, g2, keys = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4:]
out.mkdir(parents=True, exist_ok=True)
SCAN = {"space": (0x39, 32), "Return": (0x1C, 13), "Escape": (1, 27), "Up": (0x48, 0),
        "Down": (0x50, 0), "Left": (0x4B, 0), "Right": (0x4D, 0), "Home": (0x47, 0),
        "End": (0x4F, 0), "Prior": (0x49, 0), "Next": (0x51, 0), "BackSpace": (0x0E, 8)}
for row, base in (("1234567890", 2), ("qwertyuiop", 0x10), ("asdfghjkl", 0x1E), ("zxcvbnm", 0x2C)):
    SCAN.update({c: (base + i, ord(c)) for i, c in enumerate(row)})
s = ["wait 4000"]
for n, k in enumerate(keys):
    s.append(f"shot {out}/p{n:02}.ppm")
    if k.startswith("m:"):
        x, y = k[2:].split(",")
        s += [f"mouse {x} {y} 0", "wait 200", f"mouse {x} {y} 1", "wait 150", f"mouse {x} {y} 0"]
    elif k != "-":
        s.append("key %d %d" % SCAN[k])
    s.append("wait 1500")
s += [f"shot {out}/p{len(keys):02}.ppm", "quit"]
(out / "script").write_text("\n".join(s) + "\n")
here = pathlib.Path(__file__).resolve().parent.parent
port = subprocess.Popen([here / "work/build/frua-headless", g1, out / "script"], stderr=open(out / "port.log", "w"))
conf = out / "dosbox.conf"
conf.write_text(f"""[sdl]
output=surface
[dosbox]
machine=svga_s3
captures={out}
[render]
aspect=false
scaler=none
[cpu]
cycles=fixed 40000
[mixer]
nosound=true
[autoexec]
mount c {g2}
c:
ckit
""")
if shutil.which("dosbox") and g2 != "-":
    sh = [f"dosbox -conf {conf} >/dev/null 2>&1 & P=$!; sleep 6"]
    for n, k in enumerate(keys):
        sh.append(f"import -window root {out}/d{n:02}.png")
        if k.startswith("m:"):
            x, y = map(int, k[2:].split(","))
            sh.append(f"xdotool mousemove {240 + x} {200 + y} sleep 0.2 mousedown 1 sleep 0.15 mouseup 1")
        elif k != "-":
            sh.append(f"xdotool keydown {k} sleep 0.05 keyup {k}")
        sh.append("sleep 1.5")
    sh.append(f"import -window root {out}/d{len(keys):02}.png; kill $P")
    subprocess.run(["xvfb-run", "-a", "-s", "-screen 0 800x600x24", "bash", "-c", "\n".join(sh)], stderr=subprocess.DEVNULL)
port.wait(60)
for n in range(len(keys) + 1):
    d, p = out / f"d{n:02}.png", out / f"p{n:02}.ppm"
    if not d.exists() or not p.exists():
        print(n, "missing"); continue
    subprocess.run(["convert", d, "-crop", "320x200+80+100", "+repage", f"{out}/d{n:02}.ppm"])
    r = subprocess.run(["compare", "-metric", "AE", out / f"d{n:02}.ppm", p, "null:"], capture_output=True, text=True)
    print(n, keys[n - 1] if n else "start", "differing pixels:", r.stderr.strip())
subprocess.run(f"montage {out}/p??.ppm -tile 4x -geometry +3+3 {out}/port.png; montage {out}/d??.ppm -tile 4x -geometry +3+3 {out}/dos.png", shell=True)
