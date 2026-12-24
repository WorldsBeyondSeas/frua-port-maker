# SPDX-License-Identifier: GPL-3.0-or-later
"""Simplify lifted functions, find their if/while/switch shape and print C."""
from lift import C, INVERT, UNDEF, Bail, Block, isc, mk, rebuild, signed, subs, walk



EFFECT = {"st", "call", "copy", "poll"}


def exprs(s):
    """(index path, expression) of what a statement reads."""
    k = s[0]
    if k in ("tmp", "set"):
        return [s[3]]
    if k == "st":
        return [s[2], s[3], s[4]]
    if k == "call":
        return list(s[4])
    if k == "copy":
        return list(s[3])
    return []


def map_stmt(s, f):
    k = s[0]
    if k in ("tmp", "set"):
        s[3] = rebuild(s[3], f)
    elif k == "st":
        s[2:5] = [rebuild(e, f) for e in s[2:5]]
    elif k == "call":
        s[4] = [rebuild(e, f) for e in s[4]]
    elif k == "copy":
        s[3] = tuple(rebuild(e, f) for e in s[3])


def term_exprs(t):
    return [t[1]] if t[0] in ("if", "switch") or t[0] == "ret" and t[1] else []


def map_term(t, f):
    if t[0] in ("if", "switch") or t[0] == "ret" and t[1]:
        return (t[0], rebuild(t[1], f)) + t[2:]
    return t


def key_of(s):
    if s[0] == "tmp":
        return ("t", s[1])
    if s[0] == "set":
        return ("v", s[1])
    if s[0] == "call" and s[1]:
        return ("t", s[1])
    return None


def ref(e):
    return (e[0], e[2]) if e[0] in ("v", "t") else None


def disjoint(a, b):
    """Two memory operands (size, seg, off) that can not overlap."""
    (n, s, o), (m, r, q) = a, b
    if s != r:
        return False
    if o[0] == q[0] and o[0] in ("c", "fp"):
        x, y = o[2], q[2]
        return x + n // 8 <= y or y + m // 8 <= x
    return False


def conflict(e, s):
    """Would e change its value if it was computed after s instead of before?"""
    k = s[0]
    names = {ref(x) for x in walk(e) if ref(x)}
    if key_of(s) in names:
        return True
    loads = [x for x in walk(e) if x[0] == "ld"]
    calls = any(x[0] == "callx" for x in walk(e))
    if calls:
        return k in EFFECT or any(x[0] in ("ld", "callx") for y in exprs(s) for x in walk(y))
    if any(x[0] == "callx" for y in exprs(s) for x in walk(y)) and loads:
        return True
    if loads and k in EFFECT:
        if k == "st":
            return not all(disjoint(x[1:], (s[1], s[2], s[3])) for x in loads)
        return True
    return False


def size(e):
    return sum(1 for _ in walk(e))


class Tidy:
    def __init__(self, lift):
        self.l = lift
        self.blocks = {n: b for n, b in lift.blocks.items()}
        self.entry = lift.entry

    def preds(self):
        p = {n: 0 for n in self.blocks}
        p[self.entry] += 1
        for b in self.blocks.values():
            for s in b.succ():
                p[s] += 1
        return p

    def prune(self):
        seen, todo = set(), [self.entry]
        while todo:
            n = todo.pop()
            if n not in seen:
                seen.add(n)
                todo += self.blocks[n].succ()
        self.blocks = {n: b for n, b in self.blocks.items() if n in seen}

    def live(self):
        """Live variables at the end of each block."""
        use, dfn = {}, {}
        for n, b in self.blocks.items():
            u, d = set(), set()
            for s in b.stmts:
                for e in exprs(s):
                    u |= {x[2] for x in walk(e) if x[0] == "v"} - d
                if s[0] == "set":
                    d.add(s[1])
            for e in term_exprs(b.term):
                u |= {x[2] for x in walk(e) if x[0] == "v"} - d
            use[n], dfn[n] = u, d
        out = {n: set() for n in self.blocks}
        inn = {n: set(use[n]) for n in self.blocks}
        ch = True
        while ch:
            ch = False
            for n, b in self.blocks.items():
                o = set().union(*(inn[s] for s in b.succ())) if b.succ() else set()
                if o != out[n]:
                    out[n] = o
                    inn[n] = use[n] | (o - dfn[n])
                    ch = True
        self.livein = inn
        return out

    def prefer(self, b):
        """After "v = t" use v instead of t, as long as v keeps that value."""
        changed = False
        for i, s in enumerate(b.stmts):
            if s[0] == "tmp" and s[3][0] == "v":       # t is a copy of v: use v until it changes
                k, v, stop = ("t", s[1]), s[3], s[3][2]
            elif s[0] == "set" and s[3][0] == "t" and s[3][1] == s[2]:
                k, v, stop = ("t", s[3][2]), ("v", s[2], s[1]), s[1]
            else:
                continue
            f = lambda x: v if ref(x) == k else None
            for j in range(i + 1, len(b.stmts) + 1):
                es = exprs(b.stmts[j]) if j < len(b.stmts) else term_exprs(b.term)
                if any(ref(x) == k for e in es for x in walk(e)):
                    if j < len(b.stmts):
                        map_stmt(b.stmts[j], f)
                    else:
                        b.term = map_term(b.term, f)
                    changed = True
                if j < len(b.stmts) and b.stmts[j][0] == "set" and b.stmts[j][1] == stop:
                    break
        return changed

    def inline_block(self, b, out):
        changed = self.prefer(b)
        i = 0
        while i < len(b.stmts):
            s = b.stmts[i]
            k = key_of(s)
            if not k:
                i += 1
                continue
            is_call = s[0] == "call"
            e = ("callx", s[2], s[3], *s[4]) if is_call else s[3]
            uses, last, redefined = [], None, False
            for j in range(i + 1, len(b.stmts)):
                n = sum(1 for x in exprs(b.stmts[j]) for y in walk(x) if ref(y) == k)
                if n:
                    uses.append((j, n))
                if key_of(b.stmts[j]) == k:
                    redefined = True
                    break
            if not redefined:
                n = sum(1 for x in term_exprs(b.term) for y in walk(x) if ref(y) == k)
                if n:
                    uses.append((len(b.stmts), n))
                if k[0] == "v" and k[1] in out:
                    i += 1
                    continue
            total = sum(n for _, n in uses)
            if total == 0:
                if is_call:
                    s[1], s[2] = None, 0
                    i += 1
                else:
                    rest = just_calls(e)
                    if rest is None:
                        i += 1
                        continue
                    b.stmts[i:i + 1] = rest
                    changed = True
                continue
            trivial = not is_call and e[0] in ("c", "sym", "fp", "v", "t", "undef")
            if not trivial and not is_call and total <= 3 and size(e) <= 3 and e[0] in ("lo", "hi", "zx", "sx", "add") \
                    and not any(x[0] == "ld" for x in walk(e)) and False:
                trivial = True
            if total > 1 and not trivial:
                i += 1
                continue
            end = uses[-1][0]
            bad = any(conflict(e, b.stmts[j]) for j in range(i + 1, end))
            if not bad and is_call:
                rest = exprs(b.stmts[end]) if end < len(b.stmts) else term_exprs(b.term)
                bad = any(x[0] in ("ld", "callx") for y in rest for x in walk(y))
                if end < len(b.stmts) and b.stmts[end][0] == "copy":
                    bad = True
            elif not bad and any(x[0] == "callx" for x in walk(e)):
                rest = exprs(b.stmts[end]) if end < len(b.stmts) else term_exprs(b.term)
                bad = any(x[0] in ("ld", "callx") for y in rest for x in walk(y))
            elif not bad and any(x[0] == "ld" for x in walk(e)):
                rest = exprs(b.stmts[end]) if end < len(b.stmts) else term_exprs(b.term)
                bad = any(x[0] == "callx" for y in rest for x in walk(y))
            if bad:
                i += 1
                continue
            f = lambda x: e if ref(x) == k else None
            for j, _ in uses:
                if j < len(b.stmts):
                    map_stmt(b.stmts[j], f)
                else:
                    b.term = map_term(b.term, f)
            del b.stmts[i]
            changed = True
        return changed

    def dead(self, out):
        """Remove assignments to variables that nobody reads."""
        changed = False
        for n, b in self.blocks.items():
            lv = set(out[n])
            for e in term_exprs(b.term):
                lv |= {x[2] for x in walk(e) if x[0] == "v"}
            keep = []
            for s in reversed(b.stmts):
                if s[0] == "set":
                    if s[1] not in lv or s[3] == ("v", s[2], s[1]):
                        rest = just_calls(s[3])
                        if rest is None:
                            keep.append(s)
                            for e in exprs(s):
                                lv |= {x[2] for x in walk(e) if x[0] == "v"}
                            continue
                        changed = True
                        rest = rest[::-1]
                        for s in rest:
                            for e in exprs(s):
                                lv |= {x[2] for x in walk(e) if x[0] == "v"}
                        keep += rest
                        continue
                    lv.discard(s[1])
                for e in exprs(s):
                    lv |= {x[2] for x in walk(e) if x[0] == "v"}
                keep.append(s)
            b.stmts[:] = keep[::-1]
        return changed

    def join(self):
        """Merge straight lines, conditions and small choices of value."""
        p = self.preds()
        B = self.blocks
        for n in list(B):
            if n not in B:
                continue
            b = B[n]
            t = b.term
            if t[0] == "if" and t[2] == t[3]:
                rest = just_calls(t[1])
                if rest is not None:
                    b.stmts += rest
                    b.version += 1
                    b.term = ("goto", t[2])
                    return True
            if t[0] == "if" and t[1][0] == "c":
                b.term = ("goto", t[2] if t[1][2] else t[3])
                self.prune()
                return True
            if t[0] == "goto" and t[1] != n:
                s = B[t[1]]
                if p[t[1]] == 1 and t[1] != self.entry:
                    b.stmts += s.stmts
                    b.version += 1
                    b.term = s.term
                    del B[t[1]]
                    return True
                if not b.stmts and n != self.entry and s is not b:
                    for q in B.values():
                        q.retarget(n, t[1])
                    del B[n]
                    return True
            if t[0] == "if":
                x, y = B[t[2]], B[t[3]]
                # v = c ? a : b
                if p[t[2]] == 1 and p[t[3]] == 1 and x is not y and x.term == y.term and x.term[0] == "goto" \
                        and len(x.stmts) == len(y.stmts) == 1 and x.stmts[0][:3] == y.stmts[0][:3] \
                        and x.stmts[0][0] == "set":
                    b.stmts.append(["set", *x.stmts[0][1:3], mk_sel(x.stmts[0][2], t[1], x.stmts[0][3], y.stmts[0][3])])
                    b.term = x.term
                    del B[t[2]], B[t[3]]
                    return True
                for a, o, neg in ((t[2], t[3], False), (t[3], t[2], True)):
                    q = B[a]
                    if p[a] != 1 or q.stmts or q.term[0] != "if" or a == n or a == self.entry:
                        continue
                    c1 = mk("lnot", 1, t[1]) if neg else t[1]    # c1 leads to q
                    qt = q.term
                    if qt[3] == o:
                        b.term = ("if", mk("land", 1, c1, qt[1]), qt[2], o)
                    elif qt[2] == o:
                        b.term = ("if", mk("lor", 1, mk("lnot", 1, c1), qt[1]), o, qt[3])
                    else:
                        continue
                    del B[a]
                    return True
                # a range check before a switch
                for a, o, neg in ((t[2], t[3], False), (t[3], t[2], True)):
                    q = B[a]
                    if p[a] == 1 and not q.stmts and q.term[0] == "switch" and q.term[3] is None:
                        c = mk("lnot", 1, t[1]) if neg else t[1]
                        e, k = q.term[1], len({v for vs, _ in q.term[2] for v in vs})
                        idx = mk("shl", 16, c[2], C(8, 1)) if len(c) > 3 else None
                        if c[0] in ("ule", "ult") and c[3][0] == "c" and e == idx and \
                                c[3][2] + (c[0] == "ule") == k:
                            b.term = ("switch", c[2], [(tuple(v // 2 for v in vs), d) for vs, d in q.term[2]], o)
                            del B[a]
                            return True
        return False

    def returns(self):
        """What is returned was not set on some paths: 0 there. Never set: no result."""
        size, least = 0, 32
        rets = [b for b in self.blocks.values() if b.term[0] == "ret" and b.term[1]]
        zero = lambda x: C(x[1], 0) if x[0] == "undef" else None
        known, sure = set(), {}
        calls = {s[1]: s[3] for b in self.blocks.values() for s in b.stmts if s[0] == "call" and s[1]}

        def firm(e):
            """How many of the low bits of e are certain to have a value."""
            k = e[0]
            if k in ("t", "callx"):
                t = e[2] if k == "callx" else calls.get(e[2])
                return e[1] if t is None else min(e[1], self.l.env.sure.get(t.key, 32) if t.key else 32)
            if k == "undef":
                return 0
            if k == "lo":
                return min(e[1], firm(e[2]))
            if k == "cat":
                low = firm(e[3])
                return low if low < e[3][1] else low + firm(e[2])
            if k == "v":
                return min(e[1], sure.get(e[2], 32))
            if k == "sel":
                return min(firm(e[3]), firm(e[4]))
            return e[1] if all(firm(x) >= x[1] for x in subs(e)) else 0

        sets = []
        for b in self.blocks.values():
            for s in b.stmts:
                if s[0] == "set" and s[1] in ("ax", "dx"):
                    e = s[3]
                    if e[0] == "cat" and undef(e[2]) and not undef(e[3]):
                        known.add((s[1], "lo"))
                    elif not undef(e):
                        known |= {(s[1], "lo"), (s[1], "hi")}
                    sets.append((s[1], e))
                    s[3] = rebuild(e, zero)

        def never(x):
            if x[0] in ("lo", "hi") and x[2][0] == "v" and x[2][2] in ("ax", "dx") and (x[2][2], x[0]) not in known:
                return UNDEF(x[1])
            if x[0] == "v" and x[2] in ("ax", "dx") and (x[2], "hi") not in known:
                return mk("cat", 16, UNDEF(8), mk("lo", 8, x)) if (x[2], "lo") in known else UNDEF(16)
            return None

        for _ in range(4):
            for v, e in sets:
                sure[v] = min(sure.get(v, 32), firm(e))
        for b in rets:
            e = rebuild(b.term[1], never)
            size = max(size, defined(e))
            least = min(least, defined(e), firm(e))
            b.term = ("ret", rebuild(e, zero))
        self.supply = size              # the most that any path returns
        self.sure = least if rets else 0    # what every path returns

    def passes(self):
        """(function, argument, parameter): parameters that go on to another function."""
        out = set()

        def args(t, a):
            for n, x in enumerate(a):
                if x[0] == "v" and x[2][0] == "p" and t.key:
                    out.add((t.key, n, int(x[2][1:])))

        for b in self.blocks.values():
            for s in b.stmts:
                if s[0] == "call":
                    args(s[3], s[4])
                for e in exprs(s):
                    for x in walk(e):
                        if x[0] == "callx":
                            args(x[2], x[3:])
            for e in term_exprs(b.term):
                for x in walk(e):
                    if x[0] == "callx":
                        args(x[2], x[3:])
        return out

    def demand(self):
        """How much is used of each callee's result, and which parameters as a whole word."""
        rets, params = {}, set()
        if self.l.addr_params:          # they are read from memory
            params.update(range(self.l.env.params[self.l.key]))

        def see(e, bits):
            k = e[0]
            if k == "callx":
                note(e[2], bits)
                args(e[2], e[3:])
            elif k == "t":
                if e[2] in calls:
                    note(calls[e[2]], bits)
            elif k == "v":
                if e[2][0] == "p" and bits > 8:
                    params.add(int(e[2][1:]))
            elif k == "lo":
                see(e[2], e[1])
            else:
                for x in subs(e):
                    see(x, min(bits, x[1]) if k in ("add", "sub", "mul", "and", "or", "xor", "neg", "not") else x[1])

        def note(t, bits):
            if t.key:
                rets[t.key] = max(rets.get(t.key, 0), 32 if bits > 16 else 16 if bits > 8 else 8)

        def args(t, a):
            w = self.l.env.wide[t.key] if t.kind == "lifted" else []
            for n, x in enumerate(a):
                see(x, 8 if n < len(w) and not w[n] else x[1])

        for b in self.blocks.values():
            calls = {s[1]: s[3] for s in b.stmts if s[0] == "call" and s[1]}
            for s in b.stmts:
                if s[0] == "call":
                    args(s[3], s[4])
                else:
                    for e in exprs(s):
                        see(e, e[1])
            for e in term_exprs(b.term):
                see(e, e[1])
        return rets, params

    def run(self):
        self.prune()
        for b in self.blocks.values():
            for s in b.stmts:
                for e in exprs(s):
                    if any(x[0] == "entry" for x in walk(e)):
                        raise Bail("uses the caller's register")
        done = {}
        for _ in range(4000):
            out = self.live()
            ch = self.dead(out)
            for n, b in self.blocks.items():
                state = (b.version, len(b.stmts), b.term, frozenset(out[n]))
                if done.get(n) == state:
                    continue
                while self.inline_block(b, out[n]):
                    ch = True
                done[n] = (b.version, len(b.stmts), b.term, frozenset(out[n]))
            while self.join():
                ch = True
            if not ch:
                break
        else:
            raise Bail("does not settle")
        self.live()
        self.unset = {v for v in self.livein[self.entry] if not v.startswith("p")}
        if any(not v.startswith("l_") and v not in ("si", "di") for v in self.unset):
            raise Bail(f"reads before writing: {sorted(self.unset)}")
        self.returns()
        half = lambda x: mk("zx", x[1], x[3]) if x[0] == "cat" and x[2][0] == "undef" else None
        for b in self.blocks.values():
            for s in b.stmts:
                if s[0] == "call":          # half of a pushed byte is left to chance
                    map_stmt(s, half)
            for e in [e for s in b.stmts for e in exprs(s)] + term_exprs(b.term):
                if any(x[0] in ("undef", "entry") for x in walk(e)):
                    raise Bail("undefined value used")
        return self


def just_calls(e):
    """The statements that remain of a value nobody uses: its calls."""
    if e[0] in ("sel", "land", "lor") and any(x[0] == "callx" for a in e[3:] if isinstance(a, tuple) for x in walk(a)):
        return None
    if e[0] == "callx":
        return [["call", None, 0, e[2], list(e[3:])]]
    out = []
    for x in subs(e):
        s = just_calls(x)
        if s is None:
            return None
        out += s
    return out


def undef(e):
    return any(x[0] == "undef" for x in walk(e))


def defined(e):
    """How many of the low bits of e have a value."""
    if e[0] == "undef":
        return 0
    if e[0] == "cat":
        return e[1] if not undef(e[2]) or defined(e[2]) else defined(e[3])
    if e[0] == "lo" and e[2][0] == "undef":
        return 0
    return e[1]


def mk_sel(sz, c, a, b):
    if isc(a, 1) and isc(b, 0):
        return ("zx", sz, c)
    if isc(a, 0) and isc(b, 1):
        return ("zx", sz, mk("lnot", 1, c))
    return ("sel", sz, c, a, b)


# ---------- structure ----------

class Shape:
    """Turn the block graph into nested statements.

    A tree is a list of: ("s", stmt) ("if", cond, tree, tree) ("loop", tree)
    ("switch", expr, [(values, tree)], default tree or None)
    ("goto", b) ("label", b) ("break",) ("continue",) ("ret", expr)"""

    def __init__(self, tidy):
        self.B, self.entry = tidy.blocks, tidy.entry
        self.order()
        self.loops()
        self.place()
        self.used = set()
        self.tree = self.do(self.entry, None, None, None)

    def order(self):
        post, seen = [], set()
        stack = [(self.entry, iter(self.B[self.entry].succ()))]
        seen.add(self.entry)
        while stack:
            n, it = stack[-1]
            for s in it:
                if s not in seen:
                    seen.add(s)
                    stack.append((s, iter(self.B[s].succ())))
                    break
            else:
                post.append(n)
                stack.pop()
        self.rpo = post[::-1]
        self.num = {n: k for k, n in enumerate(self.rpo)}
        self.pred = {n: [] for n in self.rpo}
        for n in self.rpo:
            for s in self.B[n].succ():
                self.pred[s].append(n)
        idom = {self.entry: self.entry}
        ch = True
        while ch:
            ch = False
            for n in self.rpo[1:]:
                new = None
                for p in self.pred[n]:
                    if p in idom:
                        new = p if new is None else self.meet(idom, p, new)
                if idom.get(n) != new:
                    idom[n] = new
                    ch = True
        self.idom = idom

    def meet(self, idom, a, b):
        while a != b:
            while self.num[a] > self.num[b]:
                a = idom[a]
            while self.num[b] > self.num[a]:
                b = idom[b]
        return a

    def dominates(self, a, b):
        while self.num[b] > self.num[a]:
            b = self.idom[b]
        return a == b

    def loops(self):
        self.loop = {}
        for n in self.rpo:
            for s in self.B[n].succ():
                if self.num[s] <= self.num[n]:
                    if not self.dominates(s, n):
                        raise Bail("loop with two entries")
                    body = self.loop.setdefault(s, {s})
                    todo = [n]
                    while todo:
                        x = todo.pop()
                        if x not in body:
                            body.add(x)
                            todo += self.pred[x]

    def ends(self, n, seen=None):
        """Does everything from n on return without leaving the blocks n dominates?"""
        todo, seen, cost = [n], set(), 0
        while todo:
            x = todo.pop()
            if x in seen:
                continue
            seen.add(x)
            cost += len(self.B[x].stmts) + 1
            if not self.dominates(n, x) or x in self.loop or cost > 8:
                return False
            todo += self.B[x].succ()
        return True

    def place(self):
        """Children of each block in the nesting, and which of them need a label."""
        self.kids = {n: [] for n in self.rpo}
        self.after = {n: [] for n in self.rpo}      # code that follows a loop
        self.follow = set()
        for n in self.rpo[1:]:
            fwd = [p for p in self.pred[n] if self.num[p] < self.num[n]]
            par = self.idom[n]
            out = None
            q = par
            heads = [h for h, body in self.loop.items() if par in body and n not in body]
            if heads:
                out = min(heads, key=lambda h: self.num[h])
            small = len(fwd) == 1 and self.ends(n)
            if out is not None and not small:
                self.after[out].append(n)
                self.follow.add(n)
            else:
                self.kids[par].append(n)
                if len(fwd) > 1 and not (self.B[n].term[0] == "ret" and not self.B[n].stmts and
                                         simple(self.B[n].term[1])):
                    self.follow.add(n)

    def do(self, n, nxt, brk, cont):
        """Statements for n and all that is nested in it. nxt runs after them."""
        key = lambda x: self.num[x]
        if n in self.loop:
            aft = sorted(self.after[n], key=key)
            stop = aft[0] if aft else nxt
            body = self.inner(n, n, stop, n)
            tree = [("label", n), ("loop", body, n)]
            for k, a in enumerate(aft):
                tree += [("label", a)] + self.do(a, aft[k + 1] if k + 1 < len(aft) else nxt, brk, cont)
            return tree
        return self.inner(n, nxt, brk, cont)

    def inner(self, n, nxt, brk, cont):
        follow = sorted((k for k in self.kids[n] if k in self.follow), key=lambda x: self.num[x])
        b = self.B[n]
        t = b.term
        cases = []
        if t[0] == "switch":
            targets = [d for _, d in t[2]] + ([t[3]] if t[3] is not None else [])
            pd = None
            for k in reversed(follow):
                if k not in targets or k == t[3]:
                    pd = k
                    break
            cases = [k for k in follow if k in targets and k != pd]
            follow = [k for k in follow if k not in cases]
        first = follow[0] if follow else nxt
        tree = [("s", s) for s in b.stmts]
        if t[0] == "goto":
            tree += self.go(n, t[1], first, brk, cont)
        elif t[0] == "ret":
            tree.append(("ret", t[1]))
        elif t[0] == "if":
            tree.append(("if", t[1], self.go(n, t[2], first, brk, cont), self.go(n, t[3], first, brk, cont)))
        else:
            tree.append(self.switch(n, t, first, cont, cases))
        for k, a in enumerate(follow):
            tree += [("label", a)] + self.do(a, follow[k + 1] if k + 1 < len(follow) else nxt, brk, cont)
        return tree

    def switch(self, n, t, first, cont, shared):
        arms = {}
        for v, d in t[2]:
            arms.setdefault(d, []).extend(v)
        order = sorted(arms, key=lambda d: (min(arms[d]) if d not in shared else min(arms[d])))
        out = []
        for d in order:
            if d == t[3]:
                continue
            if d == first and d not in shared:
                out.append((tuple(sorted(arms[d])), [("break",)]))
                continue
            if d in shared:
                body = [("label", d)] + self.do(d, first, first, cont)
            else:
                body = self.go(n, d, first, first, cont)
            out.append((tuple(sorted(arms[d])), body + [("break",)]))
        dflt = None
        if t[3] is None:
            dflt = [("bad",)]
        elif t[3] != first:
            d = t[3]
            dflt = ([("label", d)] + self.do(d, first, first, cont)) if d in shared else self.go(n, d, first, first, cont)
            dflt = dflt + [("break",)]
        return ("switch", t[1], out, dflt)

    def go(self, n, t, nxt, brk, cont):
        if t == cont:
            return [] if t == nxt else [("continue",)]
        if t == nxt:
            return []
        if t == brk:
            return [("break",)]
        if t in self.kids[n] and t not in self.follow:
            fwd = [p for p in self.pred[t] if self.num[p] < self.num[t]]
            if len(fwd) == 1:
                return self.do(t, nxt, brk, cont)
        b = self.B[t]
        if b.term[0] == "ret" and not b.stmts and simple(b.term[1]):
            return [("ret", b.term[1])]
        self.used.add(t)
        return [("goto", t)]


def simple(e):
    return e is None or size(e) <= 3 and not any(x[0] == "callx" for x in walk(e))


def leaves(tree):
    """True if control never runs off the end of the tree."""
    if not tree:
        return False
    x = tree[-1]
    if x[0] in ("ret", "goto", "break", "continue"):
        return True
    if x[0] == "if":
        return leaves(x[2]) and leaves(x[3])
    if x[0] == "loop":
        return not has_break(x[1])
    return False


def has_break(tree):
    for x in tree:
        if x[0] == "break":
            return True
        if x[0] == "if" and (has_break(x[2]) or has_break(x[3])):
            return True
    return False


def has_continue(tree):
    for x in tree:
        if x[0] == "continue":
            return True
        if x[0] == "if" and (has_continue(x[2]) or has_continue(x[3])):
            return True
        if x[0] == "switch" and any(has_continue(b) for _, b in x[2] + [((), x[3] or [])]):
            return True
    return False


def polish(tree, used):
    """Drop unused labels and empty branches; find while and do-while."""
    out = []
    for x in tree:
        if x[0] == "label":
            if x[1] not in used:
                continue
            used.discard(x[1])      # a loop that others jump to is labelled twice
        if x[0] == "if":
            c, a, b = x[1], polish(x[2], used), polish(x[3], used)
            if not a and not b:
                out.append(("eval", c))
                continue
            if not a or (b and leaves(b) and not leaves(a)) or (a and b and leaves(a) and leaves(b)
                                                              and weight(b) < weight(a)):
                c, a, b = mk("lnot", 1, c), b, a
            if b and leaves(a):
                out.append(("if", c, a, []))
                out += b
                continue
            x = ("if", c, a, b)
        elif x[0] == "loop":
            body = polish(x[1], used)
            while body and body[-1] == ("continue",):
                body.pop()
            if body and body[0][0] == "if" and body[0][2] == [("break",)] and not body[0][3]:
                x = ("while", mk("lnot", 1, body[0][1]), body[1:])
            elif body and body[-1][0] == "if" and body[-1][2] == [("break",)] and not body[-1][3] \
                    and not has_continue(body[:-1]):
                x = ("dowhile", mk("lnot", 1, body[-1][1]), body[:-1])
            else:
                x = ("loop", body)
        elif x[0] == "switch":
            arms = []
            for v, b in x[2]:
                arms.append((v, unbreak(polish(b, used))))
            d = x[3]
            if d is not None and d != [("bad",)]:
                d = unbreak(polish(d, used))
                if d == [("break",)]:
                    d = None
            x = ("switch", x[1], arms, d)
        out.append(x)
    return out


def unbreak(b):
    if len(b) > 1 and b[-1] == ("break",) and leaves(b[:-1]):
        return b[:-1]
    return b


def weight(t):
    return sum(1 + (weight(x[2]) + weight(x[3]) if x[0] == "if" else 5 if x[0] in ("loop", "switch", "while") else 0)
               for x in t)


# ---------- C text ----------

BIN = {"mul": ("*", 12), "sdiv": ("/", 12), "udiv": ("/", 12), "srem": ("%", 12), "urem": ("%", 12),
       "add": ("+", 11), "sub": ("-", 11), "shl": ("<<", 10), "shr": (">>", 10), "sar": (">>", 10),
       "and": ("&", 7), "xor": ("^", 6), "or": ("|", 5)}
CMP = {"eq": ("==", 8), "ne": ("!=", 8)}
for _u in ("", "u"):
    CMP.update({_u + "lt": ("<", 9), _u + "le": ("<=", 9), _u + "gt": (">", 9), _u + "ge": (">=", 9)})


class Print:
    def __init__(self, lift, tidy, shape, names):
        self.l, self.t, self.sh, self.n = lift, tidy, shape, names
        self.tree = polish(shape.tree, set(shape.used))
        self.signs()

    def signs(self):
        """Variables that are mostly used as signed numbers are declared signed."""
        self.vote, self.decl = {}, {}

        def see(e, want=0):
            if e[0] in ("v", "t"):
                k = ref(e)
                self.vote[k] = self.vote.get(k, 0) + want
                self.decl[k] = max(e[1], self.decl.get(k, 0))
                return
            for n, x in enumerate(e[2:]):
                if not isinstance(x, tuple):
                    continue
                w = 0
                if e[0] in ("lt", "le", "gt", "ge", "sx", "sdiv", "srem", "Sdiv", "Srem", "sign") or e[0] == "sar" and n == 0:
                    w = 2
                elif e[0] in ("ult", "ule", "ugt", "uge", "zx", "udiv", "urem", "Udiv", "Urem", "hi") or e[0] == "shr" and n == 0:
                    w = -1
                see(x, w)

        for b in self.sh.B.values():
            for s in b.stmts:
                k = key_of(s)
                if k:
                    self.vote.setdefault(k, 0)
                    self.decl[k] = max(s[2], self.decl.get(k, 0))
                    if s[0] == "set" and s[3][0] in ("sx", "c") and s[3][0] == "sx":
                        self.vote[k] += 1
                for e in exprs(s):
                    see(e)
            for e in term_exprs(b.term):
                see(e)
        self.signed = {k for k, v in self.vote.items() if v > 0 and self.decl[k] >= 16}

    def vname(self, e):
        return f"t{e[2]}" if e[0] == "t" else e[2]

    def num(self, v, sz, ctx):
        s = signed(v, sz)
        if ctx == "s" or ctx == "m" and -256 <= s < 0:
            v = s
        return str(v) if -1000 < v < 256 else ("-0x%X" % -v if v < 0 else "0x%X" % v)

    def p(self, e, ctx, prec=0):
        t, q = self.x(e, ctx)
        return f"({t})" if q < prec else t

    def cast(self, sz, ctx, txt, q):
        ty = ("s" if ctx == "s" else "u") + str(sz)
        return f"({ty}){txt}" if q >= 13 else f"({ty})({txt})", 13

    def x(self, e, ctx):
        """Text and precedence. ctx: "u" exact unsigned value, "s" exact signed
        value, "m" only the low bits of the size matter."""
        k, sz = e[0], e[1]
        if k == "c":
            t = self.num(e[2], sz, ctx)
            if sz == 32 and not t.startswith("-") and e[2] > 0x7FFFFFFF:
                t += "u"
            return t, 14 if t[0] != "-" else 13
        if k in ("v", "t"):
            sg = ref(e) in self.signed
            full = self.decl.get(ref(e), sz)
            if full > sz:
                return self.cast(sz, ctx, self.vname(e), 14)
            if ctx == "m" or ctx == ("s" if sg else "u"):
                return self.vname(e), 14
            return self.cast(sz, ctx, self.vname(e), 14)
        if k == "ld":
            t = self.mem(sz, e[2], e[3])
            return self.cast(sz, "s", t, 14) if ctx == "s" else (t, 14)
        if k == "callx":
            t = self.call(e[2], e[3:])
            if e[2].kind != "lifted":
                if sz < 32:
                    return self.cast(sz, "s" if ctx == "s" else "u", t, 14)
            return self.cast(sz, "s", t, 14) if ctx == "s" else (t, 14)
        if k == "fp":
            t = "fp" if not e[2] else f"fp {'-' if e[2] < 0 else '+'} {abs(e[2])}"
            return (t, 11) if ctx == "m" else self.cast(16, ctx, t, 11 if e[2] else 14)
        if k == "sym":
            return e[2], 14
        if k in CMP:
            o, q = CMP[k]
            a, b = e[2], e[3]
            if k in ("eq", "ne"):
                c = "s" if ref(a) in self.signed or a[0] in ("sx",) or a[0] == "sar" else "u"
            else:
                c = "u" if k[0] == "u" else "s"
            if a[1] == 32:
                return f"({'s' if c == 's' else 'u'}32){self.p(a, 'm', 13)} {o} ({'s' if c == 's' else 'u'}32){self.p(b, 'm', 13)}", q
            return f"{self.p(a, c, q)} {o} {self.p(b, c, q + 1)}", q
        if k == "lnot":
            return "!" + self.p(e[2], "u", 13), 13
        if k in ("land", "lor"):
            o, q = ("&&", 4) if k == "land" else ("||", 3)
            f = lambda x: self.p(x, "u", 5 if x[0] in ("land", "lor") and x[0] != k else q)
            return f"{f(e[2])} {o} {f(e[3])}", q
        if k == "sel":
            return f"{self.p(e[2], 'u', 3)} ? {self.p(e[3], ctx, 3)} : {self.p(e[4], ctx, 2)}", 2
        if k == "zx":
            t, q = self.x(e[2], "u")
            if sz == 32 and e[2][1] == 16:
                return f"(u32){self.p(e[2], 'u', 13)}", 13
            return t, q
        if k == "sx":
            if sz == 32:
                return f"(s32){self.p(e[2], 's', 13)}", 13
            t, q = self.x(e[2], "s")
            return (t, q) if ctx != "u" else self.cast(sz, "u", t, q)
        if k == "abs":
            return f"abs({self.p(e[2], 's')})", 14
        if k == "sign":
            return f"{self.p(e[2], 's', 10)} < 0 ? {'0xFFFF' if ctx == 'u' else '-1'} : 0", 2
        if k == "lo":
            t, q = self.x(e[2], "m")
            return (t, q) if ctx == "m" and sz == 8 else self.cast(sz, ctx, t, q)
        if k == "hi":
            t = f"{self.p(e[2], 'u' if e[2][1] < 32 else 'm', 13)} >> {sz}"
            if e[2][1] == 32:
                t = f"(u32){self.p(e[2], 'm', 13)} >> 16"
            return (t, 10) if ctx != "s" else self.cast(sz, "s", t, 10)
        if k == "cat":
            f = "WORD" if sz == 16 else "LONG"
            t = f"{f}({self.p(e[2], 'm')}, {self.p(e[3], 'm')})"
            return (t, 14) if ctx != "s" else self.cast(sz, "s", t, 14)
        if k.lower() in ("sdiv", "udiv", "srem", "urem"):
            wide = "32" if sz == 32 and k[0].islower() else ""
            k = k.lower()
            c = k[0]
            b = e[3]
            if b[0] == "c" and b[2] and not (sz == 32 and False):
                a = self.p(e[2], c, 12) if sz < 32 else f"({c}32){self.p(e[2], 'm', 13)}"
                t, q = f"{a} {BIN[k][0]} {self.p(b, c, 13)}", 12
            else:
                a, d = (self.p(e[2], c), self.p(b, c)) if not wide else (self.p(e[2], "m"), self.p(b, "m"))
                t, q = f"{k}{wide}({a}, {d})", 14
            return (t, q) if ctx in (c, "m") else self.cast(sz, ctx, t, q)
        if k in ("shr", "sar"):
            c = "u" if k == "shr" else "s"
            a = self.p(e[2], c, 10) if sz < 32 else f"({c}32){self.p(e[2], 'm', 13)}"
            if e[3][0] != "c":
                t, q = f"{a} >> ({self.p(e[3], 'm')} & 31)", 10
            else:
                t, q = f"{a} >> {e[3][2]}", 10
            return (t, q) if ctx in (c, "m") else self.cast(sz, ctx, t, q)
        if k == "shl":
            a = self.p(e[2], "m", 10) if sz < 32 else f"(u32){self.p(e[2], 'm', 13)}"
            if e[3][0] != "c":
                t, q = f"{a} << ({self.p(e[3], 'm')} & 31)", 10
            elif e[3][2] <= 4 and sz < 32:
                t, q = f"{self.p(e[2], 'm', 12)} * {1 << e[3][2]}", 12
            else:
                t, q = f"{a} << {e[3][2]}", 10
            return (t, q) if ctx == "m" else self.cast(sz, ctx, t, q)
        if k in ("neg", "not"):
            t = ("-" if k == "neg" else "~") + self.p(e[2], "m", 14)
            return (t, 13) if ctx == "m" else self.cast(sz, ctx, t, 13)
        if k in ("add", "sub", "mul"):
            o, q = BIN[k]
            b = e[3]
            if k == "add" and b[0] == "c" and -0x1000 <= signed(b[2], sz) < 0:
                o, b = "-", C(sz, -b[2])
            t = f"{self.p(e[2], 'm', q)} {o} {self.p(b, 'm', q + 1)}"
            return (t, q) if ctx == "m" else self.cast(sz, ctx, t, q)
        if k in ("and", "or", "xor"):
            o, q = BIN[k]
            a, b = e[2], e[3]
            if ctx == "s":
                return self.cast(sz, "s", self.p(e, "m"), q)
            if k == "and" and b[0] == "c":
                return f"{self.p(a, 'm', 11)} {o} {self.p(b, 'u', 11)}", q
            return f"{self.p(a, ctx, 11 if a[0] != k else q)} {o} {self.p(b, ctx, 11)}", q
        raise Bail(f"cannot print {k}")

    def mem(self, sz, seg, off):
        w = "w" if sz == 16 else "b"
        if seg == ("sym", 16, "DS"):
            if off[0] == "c":
                return self.n.data(sz, off[2])
            return f"g{w}({self.p(off, 'm')})"
        if seg == ("sym", 16, "SS") and off[0] == "fp":
            return f"local_{w}({off[2]})"
        return f"R{sz}({self.p(seg, 'm')}, {self.p(off, 'm')})"

    def lvalue(self, sz, seg, off):
        return self.mem(sz, seg, off) if self.mem(sz, seg, off)[0] != "R" else None

    def call(self, target, args):
        a, n = [], 0
        while n < len(args):
            text = None
            if args[n][0] == "c" and n + 1 < len(args) and args[n + 1] == ("sym", 16, "DS") and n + 1 != target.extra:
                text = self.n.text(args[n][2])
            a.append(f"TEXT(0x{args[n][2]:04X}, {text})" if text else self.p(args[n], "m"))
            if text:
                a.append(None)
            n += 1 + bool(text)
        if target.kind == "lifted":
            if target.extra is not None:
                a[target.extra:] = [self.args(a[target.extra:])]
            return f"{self.n.func(target.key)}({', '.join(x for x in a if x is not None)})"
        if target.kind == "pointer":
            return f"call_pointer({a[0]}, {a[1]}, {self.args(a[2:])})"
        return f"{self.n.asm(target.key, len(a), target.key in self.l.env.pops)}({', '.join(x for x in a if x is not None)})"

    def args(self, a):
        return f"ARGS({', '.join(x for x in a if x is not None)})" if a else "NO_ARGS"

    def stmt(self, s):
        k = s[0]
        if k == "poll":
            return "POLL();"
        if k in ("tmp", "set"):
            name = f"t{s[1]}" if k == "tmp" else s[1]
            return self.assign(name, s[2], ("v" if k == "set" else "t", s[2], s[1]), s[3])
        if k == "st":
            l = self.lvalue(s[1], s[2], s[3])
            if l:
                return self.assign(l, s[1], ("ld", s[1], s[2], s[3]), s[4])
            return f"W{s[1]}({self.p(s[2], 'm')}, {self.p(s[3], 'm')}, {self.p(s[4], 'm')});"
        if k == "call":
            t = self.call(s[3], s[4])
            return (f"t{s[1]} = {t};" if s[1] else f"{t};")
        if k == "copy":
            return f"copy_far({', '.join(self.p(e, 'm') for e in s[3])});"
        raise Bail(k)

    def assign(self, name, sz, me, e):
        if e[0] in ("add", "sub", "or", "and", "xor", "mul") and e[2] == me:
            o, b = BIN[e[0]][0], e[3]
            if e[0] == "add" and b[0] == "c":
                v = signed(b[2], sz)
                if v in (1, -1):
                    return f"{name}{'++' if v == 1 else '--'};"
                if v < 0:
                    o, b = "-", C(sz, -v)
            return f"{name} {o}= {self.p(b, 'm')};"
        return f"{name} = {self.p(e, 'm')};"

    def lines(self, tree, d):
        ind = "    " * d
        out = []
        L = lambda n: "L_" + ("%04x" % n if isinstance(n, int) else "p%04x" % n[2])
        for x in tree:
            k = x[0]
            if k == "s":
                out.append(ind + self.stmt(x[1]))
            elif k == "eval":
                out.append(f"{ind}(void)({self.p(x[1], 'u')});")
            elif k == "label":
                out.append(f"{ind[:-4]}{L(x[1])}:;")
            elif k == "goto":
                out.append(f"{ind}goto {L(x[1])};")
            elif k in ("break", "continue"):
                out.append(f"{ind}{k};")
            elif k == "ret":
                out += [f"{ind}{y}" for y in self.ret(x[1])]
            elif k == "bad":
                out.append(f"{ind}bad_switch();")
            elif k == "if":
                self.cond_block(out, ind, d, "if", x)
            elif k == "while":
                body = self.lines(x[2], d + 1)
                out.append(f"{ind}while ({self.p(x[1], 'u')}) {{")
                out += body + [ind + "}"]
            elif k == "dowhile":
                out.append(f"{ind}do {{")
                out += self.lines(x[2], d + 1) + [f"{ind}}} while ({self.p(x[1], 'u')});"]
            elif k == "loop":
                out.append(f"{ind}for (;;) {{")
                out += self.lines(x[1], d + 1) + [ind + "}"]
            elif k == "switch":
                on, cases = x[1], x[2]
                twice = on[0] == "mul" and on[3] == ("c", 16, 2) or on[0] == "shl" and on[3][0] == "c" and on[3][2] == 1
                if twice and not any(y & 1 for v, _ in cases for y in v):
                    # The offset into a jump table; the range was tested just before.
                    on, cases = on[2], [([y // 2 for y in v], b) for v, b in cases]
                out.append(f"{ind}switch ({self.p(on, 'u')}) {{")
                for v, b in cases:
                    out.append(ind + " ".join(f"case {self.num(y, 16, 'u')}:" for y in v))
                    out += self.lines(b, d + 1)
                if x[3] is not None:
                    out.append(ind + "default:")
                    out += self.lines(x[3], d + 1)
                out.append(ind + "}")
        return out

    def cond_block(self, out, ind, d, word, x):
        c, a, b = x[1], x[2], x[3]
        out.append(f"{ind}{word} ({self.p(c, 'u')}) {{")
        out += self.lines(a, d + 1)
        if not b:
            out.append(ind + "}")
        elif len(b) == 1 and b[0][0] == "if":
            self.cond_block(out, ind, d, "} else if", b[0])
        else:
            out.append(ind + "} else {")
            out += self.lines(b, d + 1) + [ind + "}"]

    def ret(self, e):
        leave = ["LEAVE();"] if self.l.need_frame else []
        if e is None:
            return leave + ["return;"]
        if leave and any(x[0] in ("ld", "callx") for x in walk(e)):
            ty = f"u{self.l.env.ret[self.l.key]}"
            return ["{", f"    {ty} result = {self.p(e, 'm')};", "    LEAVE();", "    return result;", "}"]
        return leave + [f"return {self.p(e, 'm')};"]

    def signature(self):
        r = self.l.env.ret[self.l.key]
        n = self.l.env.params[self.l.key]
        w = self.l.env.wide[self.l.key]
        ps = [f"{'s' if ('v', f'p{k}') in self.signed else 'u'}{16 if w[k] else 8} p{k}" for k in range(n)]
        if self.l.key in self.l.env.varargs:
            ps.append("int more, const u16 *args")
        return f"{'void' if not r else f'u{r}'} {self.n.func(self.l.key)}({', '.join(ps) or 'void'})"

    def text(self):
        import re
        body = [re.sub(r"\(([us]8)\)\([us]16\)", r"(\1)", x) for x in self.lines(self.tree, 1)]
        if body and body[-1] == "    return;":
            body.pop()
        used = " ".join(body)
        words = set(re.findall(r"\b[a-z]\w*\b", used))
        groups = {}
        for k, sz in self.decl.items():
            name = f"t{k[1]}" if k[0] == "t" else k[1]
            if name in words and not name.startswith("p"):
                groups.setdefault(f"{'s' if k in self.signed else 'u'}{max(sz, 8)}", []).append(name)
        srt = lambda v: sorted(v, key=lambda x: (not x.startswith("l_"), len(x), x))
        dec = [f"    {ty} {', '.join(x + ' = 0' if x in self.t.unset else x for x in srt(v))};"
               for ty, v in sorted(groups.items())]
        if self.l.need_frame:
            n = self.l.env.params[self.l.key]
            if self.l.addr_params:
                more = "more, args" if self.l.key in self.l.env.varargs else "NO_ARGS"
                dec.append(f"    ENTER_ARGS({self.l.frame}, {self.args([f'p{k}' for k in range(n)])}, {more});")
            else:
                dec.append(f"    ENTER({self.l.frame});")
        return "\n".join([self.signature(), "{"] + dec + ([""] if dec else []) + body + ["}"])
