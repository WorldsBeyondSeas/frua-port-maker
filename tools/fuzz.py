# SPDX-License-Identifier: GPL-3.0-or-later
"""Press random keys and buttons in many headless runs and report any crash.
usage: fuzz.py GAME_DIR RUNS KEYS_PER_RUN [FIRST_SEED [KEY,KEY,...]]
It works on copies of GAME_DIR, which stay in work/. With a list of keys, every run starts by
pressing those at the main menu and then plays instead of editing."""
import random, subprocess, sys, pathlib, tempfile, shutil, concurrent.futures as cf
game, runs, nkeys = pathlib.Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
first = int(sys.argv[4]) if len(sys.argv) > 4 else 0
start = sys.argv[5].split(",") if len(sys.argv) > 5 else None
here = pathlib.Path(__file__).resolve().parent.parent
K = {"ret": (0x1C, 13), "esc": (1, 27), "up": (0x48, 0), "down": (0x50, 0), "left": (0x4B, 0),
     "right": (0x4D, 0), "space": (0x39, 32), "home": (0x47, 0), "end": (0x4F, 0), "pgup": (0x49, 0), "pgdn": (0x51, 0)}
for row, base in (("1234567890", 2), ("qwertyuiop", 0x10), ("asdfghjkl", 0x1E), ("zxcvbnm", 0x2C)):
    K.update({c: (base + i, ord(c)) for i, c in enumerate(row)})
LETTERS = [k for k in K if len(k) == 1]
MOVES = ["up", "up", "up", "left", "right", "down"]

def script(seed, d):
    r = random.Random(seed)
    keys = ["space"] * 5 + ["ret"]
    mode = 0 if start else seed % 4
    if start: keys += start
    elif mode < 2: keys += ["p", "l", "a", "b"]
    s = ["wait %d" % (4000 + seed * 37 % 500)]
    for k in keys: s += ["key %d %d" % K[k], "wait 1200"]
    for n in range(nkeys):
        if start:       # wander, fight on automatic, answer prompts
            k = r.choice(["up"] * 9 + ["left", "right"] * 2 + ["ret"] * 3 + ["q", "q", "d", "n", "e"])
            s += ["key %d %d" % K[k], "wait %d" % r.choice([150, 300])]
            if n % (nkeys // 12) == 0: s.append(f"shot {d}/s{n:04}.ppm")
            continue
        x = r.random()
        if x < .2: s += ["mouse %d %d 0" % (a := (r.randrange(320), r.choice([r.randrange(200), 195, 4]))), "wait 60", "mouse %d %d 1" % a, "wait 60", "mouse %d %d 0" % a]
        elif x < .45: s.append("key %d %d" % K["ret"])
        elif x < .75: s.append("key %d %d" % K[r.choice(MOVES)])
        elif x < .8 and mode != 0: s.append("key %d %d" % K["esc"])
        else: s.append("key %d %d" % K[r.choice(LETTERS if mode else "acmtyesnvgqdu")])
        s.append("wait %d" % r.choice([100, 300, 700]))
        if n % (nkeys // 6) == 0: s.append(f"shot {d}/s{n:04}.ppm")
    return "\n".join(s + [f"shot {d}/zend.ppm", "quit"]) + "\n"

def one(seed):
    d = pathlib.Path(tempfile.mkdtemp(prefix=f"fuzz{seed}_", dir=here / "work"))
    shutil.copytree(game, d / "g")
    (d / "script").write_text(script(seed, d))
    try:
        p = subprocess.run([here / "work/build/frua-headless", d / "g", d / "script"], capture_output=True, text=True, errors="replace", timeout=50)
        rc, err = p.returncode, p.stderr
    except subprocess.TimeoutExpired as e:
        rc, err = "timeout", (e.stderr or b"").decode(errors="replace")
    return seed, d, rc, [l.split("/")[-1] for l in err.splitlines() if "/lib/" not in l][-14 if rc else -1:]

with cf.ThreadPoolExecutor(4) as ex:
    for seed, d, rc, log in ex.map(one, range(first, first + runs)):
        print(seed, "rc", rc, d, "\n   ".join(log) if rc else log[-1:])
