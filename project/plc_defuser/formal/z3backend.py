"""
Z3 back end: bounded model checking, k-induction and the single-scan check
from an unconstrained state used by the guided mode.

Integers are bit-vectors of the declared width, REAL/LREAL are IEEE floating
point numbers, so the encoding is bit-precise and matches the concrete
semantics of :mod:`plc_defuser.formal.terms`, with two exceptions: SMT-LIB
leaves the conversion of an out-of-range float to an integer unspecified, so
Z3 may pick any value there (an over-approximation), and REAL ``MOD``, which
IEC 61131-3 defines only on integers, is computed with rounded operations.
"""

import math
import time
from fractions import Fraction

import z3

from .engine import CheckResult, Trace, REACHABLE, UNREACHABLE, UNKNOWN
from .terms import coerce_value

RNE = z3.RNE()
RTZ = z3.RTZ()


def _sort(s):
    if s.is_bool:
        return z3.BoolSort()
    if s.is_float:
        return z3.Float32() if s.width == 32 else z3.Float64()
    return z3.BitVecSort(s.width)


class Z3Translator:
    def __init__(self, ts):
        self.ts = ts
        self.cache = {}
        self.syms = {}
        self.alias = {}

    def var(self, name, sort, k):
        key = (name, k)
        v = self.syms.get(key)
        if v is None:
            v = z3.Const('%s@%d' % (self._z3name(name), k), _sort(sort))
            self.syms[key] = v
        return v

    def _z3name(self, name):
        # nondeterministic choices are named by their code location
        # (``__FAULT@MAIN.F:12#1``); Z3's running time depends on the names
        # of the variables, so they get short unique ones, numbered in order
        if '@' not in name:
            return name
        alias = self.alias.get(name)
        if alias is None:
            alias = self.alias[name] = '%s%d' % (name.split('@')[0], len(self.alias) + 1)
        return alias

    def tr(self, term, k):
        """Z3 expression of ``term`` at step ``k``."""
        stack = [term]
        cache = self.cache
        while stack:
            t = stack[-1]
            key = (t.tid, k if not t.is_const else -1)
            if key in cache:
                stack.pop()
                continue
            pending = [a for a in t.args if (a.tid, k if not a.is_const else -1) not in cache]
            if pending:
                stack.extend(pending)
                continue
            stack.pop()
            args = [cache[(a.tid, k if not a.is_const else -1)] for a in t.args]
            cache[key] = self._node(t, args, k)
        return cache[(term.tid, k if not term.is_const else -1)]

    def _const(self, t):
        s = t.sort
        if s.is_bool:
            return z3.BoolVal(bool(t.val))
        if s.is_float:
            zs = _sort(s)
            v = t.val
            if math.isnan(v):
                return z3.fpNaN(zs)
            if math.isinf(v):
                return z3.fpPlusInfinity(zs) if v > 0 else z3.fpMinusInfinity(zs)
            return z3.FPVal(v, zs)
        return z3.BitVecVal(t.val & ((1 << s.width) - 1), s.width)

    def _node(self, t, a, k):
        op = t.op
        if op == 'const':
            return self._const(t)
        if op == 'sym':
            return self.var(t.val, t.sort, k)
        if op == 'not':
            return z3.Not(a[0])
        if op == 'and':
            return z3.And(a[0], a[1])
        if op == 'or':
            return z3.Or(a[0], a[1])
        if op == 'xor':
            return z3.Xor(a[0], a[1])
        if op == 'ite':
            return z3.If(a[0], a[1], a[2])
        s = t.args[0].sort if t.args else t.sort
        if op == 'eq':
            return z3.fpEQ(a[0], a[1]) if s.is_float else a[0] == a[1]
        if op in ('lt', 'le'):
            if s.is_float:
                return z3.fpLT(a[0], a[1]) if op == 'lt' else z3.fpLEQ(a[0], a[1])
            if s.signed:
                return a[0] < a[1] if op == 'lt' else a[0] <= a[1]
            return z3.ULT(a[0], a[1]) if op == 'lt' else z3.ULE(a[0], a[1])
        if op in ('add', 'sub', 'mul'):
            if s.is_float:
                f = {'add': z3.fpAdd, 'sub': z3.fpSub, 'mul': z3.fpMul}[op]
                return f(RNE, a[0], a[1])
            return {'add': lambda x, y: x + y, 'sub': lambda x, y: x - y,
                    'mul': lambda x, y: x * y}[op](a[0], a[1])
        if op == 'div':
            if s.is_float:
                return z3.fpDiv(RNE, a[0], a[1])
            zero = z3.BitVecVal(0, s.width)
            q = a[0] / a[1] if s.signed else z3.UDiv(a[0], a[1])
            return z3.If(a[1] == zero, zero, q)
        if op == 'mod':
            if s.is_float:
                q = z3.fpRoundToIntegral(RTZ, z3.fpDiv(RNE, a[0], a[1]))
                return z3.fpSub(RNE, a[0], z3.fpMul(RNE, a[1], q))
            zero = z3.BitVecVal(0, s.width)
            r = z3.SRem(a[0], a[1]) if s.signed else z3.URem(a[0], a[1])
            return z3.If(a[1] == zero, zero, r)
        if op == 'neg':
            return z3.fpNeg(a[0]) if t.sort.is_float else -a[0]
        if op == 'rint':
            return z3.fpRoundToIntegral(RNE, a[0])
        if op == 'cast':
            return self._cast(a[0], t.args[0].sort, t.sort)
        raise ValueError('cannot translate %s' % op)

    @staticmethod
    def _cast(x, src, dst):
        if src.is_int and dst.is_int:
            if dst.width > src.width:
                ext = z3.SignExt if src.signed else z3.ZeroExt
                return ext(dst.width - src.width, x)
            if dst.width < src.width:
                return z3.Extract(dst.width - 1, 0, x)
            return x
        if src.is_int and dst.is_float:
            f = z3.fpSignedToFP if src.signed else z3.fpUnsignedToFP
            return f(RNE, x, _sort(dst))
        if src.is_float and dst.is_int:
            # through 64 bits: a value that does not fit in a smaller type
            # wraps around, as in the simulation (SMT-LIB leaves it open)
            conv = z3.Extract(dst.width - 1, 0, z3.fpToSBV(RTZ, x, z3.BitVecSort(64)))
            if dst.width == 64 and not dst.signed:
                conv = z3.If(z3.fpGEQ(x, z3.FPVal(2.0 ** 63, x.sort())),
                             z3.fpToUBV(RTZ, x, z3.BitVecSort(64)), conv)
            bad = z3.Or(z3.fpIsNaN(x), z3.fpIsInf(x))
            return z3.If(bad, z3.BitVecVal(0, dst.width), conv)
        if src.is_float and dst.is_float:
            return z3.fpFPToFP(RNE, x, _sort(dst))
        raise ValueError('unsupported cast %r -> %r' % (src, dst))

    # ------------------------------------------------------------- values
    @staticmethod
    def value(model, expr, sort):
        v = model.eval(expr, model_completion=True)
        if sort.is_bool:
            return z3.is_true(v)
        if sort.is_float:
            if v.isNaN():
                return math.nan
            if v.isInf():
                return math.inf if v.isPositive() else -math.inf
            r = z3.simplify(z3.fpToReal(v))
            fr = Fraction(r.numerator_as_long(), r.denominator_as_long())
            return coerce_value(float(fr), sort)
        return coerce_value(v.as_long(), sort)


class Z3Checker:
    """Reachability of a target in a transition system."""

    name = 'z3'

    def __init__(self, ts, timeout_ms=None):
        self.ts = ts
        self.tr = Z3Translator(ts)
        self.timeout_ms = timeout_ms
        # Z3 solves floating point (REAL) models several times faster with a
        # fresh solver per query than incrementally (push/pop switches it to
        # its incremental core); integer and Boolean models the other way round
        self.incremental = not any(
            sym.sort.is_float for sym in list(ts.inputs.values())
            + [sym for sym, _ in ts.states.values()])

    def _solver(self):
        # the QF_BVFP solver is an order of magnitude faster than the default
        # one on the floating point models of REAL variables
        s = z3.SolverFor('QF_BVFP')
        if self.timeout_ms:
            s.set('timeout', int(self.timeout_ms))
        return s

    def _init(self, s):
        for name, (sym, init) in self.ts.states.items():
            if init is not None:
                s.add(self.tr.tr(sym, 0) == self.tr.tr(init, 0)
                      if not sym.sort.is_float else
                      z3.fpToIEEEBV(self.tr.tr(sym, 0)) == z3.fpToIEEEBV(self.tr.tr(init, 0)))

    def _trans(self, s, k):
        """Constraints linking step k to step k+1."""
        for name, (sym, _) in self.ts.states.items():
            cur = self.tr.tr(sym, k + 1)
            nxt = self.tr.tr(self.ts.next[name], k)
            if sym.sort.is_float:
                s.add(z3.fpToIEEEBV(cur) == z3.fpToIEEEBV(nxt))
            else:
                s.add(cur == nxt)

    def _trace(self, model, depth):
        tr = Trace()
        for k in range(depth + 1):
            tr.inputs.append({n: Z3Translator.value(model, self.tr.var(n, sym.sort, k), sym.sort)
                              for n, sym in self.ts.inputs.items()})
            tr.states.append({n: Z3Translator.value(model, self.tr.var(n, sym.sort, k), sym.sort)
                              for n, (sym, _) in self.ts.states.items()})
        return tr

    def check_free(self, target, name='target'):
        """Single scan from an arbitrary state: UNREACHABLE is a proof that no
        scan, from any state, can hit the target."""
        t0 = time.perf_counter()
        s = self._solver()
        s.add(self.tr.tr(target, 0))
        r = s.check()
        res = UNREACHABLE if r == z3.unsat else REACHABLE if r == z3.sat else UNKNOWN
        trace = self._trace(s.model(), 0) if r == z3.sat else None
        return CheckResult(name, res, 'z3-free-state', 0, trace, time.perf_counter() - t0)

    def bmc(self, target, depth, name='target'):
        t0 = time.perf_counter()
        s = self._solver()
        self._init(s)
        for k in range(depth + 1):
            if self.incremental:
                if k > 0:
                    self._trans(s, k - 1)
                s.push()
            else:                               # no push: it would make Z3 incremental
                s = self._solver()
                self._init(s)
                for j in range(k):
                    self._trans(s, j)
            s.add(self.tr.tr(target, k))
            r = s.check()
            if r == z3.sat:
                tr = self._trace(s.model(), k)
                return CheckResult(name, REACHABLE, 'z3-bmc', k, tr, time.perf_counter() - t0)
            if self.incremental:
                s.pop()
            if r == z3.unknown:
                return CheckResult(name, UNKNOWN, 'z3-bmc', k, None, time.perf_counter() - t0,
                                   'solver returned unknown')
        return CheckResult(name, UNKNOWN, 'z3-bmc', depth, None, time.perf_counter() - t0,
                           'no counterexample up to depth %d' % depth)

    def induction(self, target, depth, name='target', first=0):
        """k-induction step for ``NOT target``: if no path of k+1 scans from
        an arbitrary state avoids the target for k scans and hits it at
        scan k, the target is unreachable (given a clean BMC of depth k).
        Steps below ``first`` are known to fail and are not solved."""
        t0 = time.perf_counter()
        s = self._solver()
        for k in range(depth + 1):
            if k < first:
                if self.incremental and k > 0:
                    self._trans(s, k - 1)
                    s.add(z3.Not(self.tr.tr(target, k - 1)))
                continue
            if self.incremental:
                if k > 0:
                    self._trans(s, k - 1)
                    s.add(z3.Not(self.tr.tr(target, k - 1)))
                s.push()
            else:
                s = self._solver()
                for j in range(k):
                    self._trans(s, j)
                    s.add(z3.Not(self.tr.tr(target, j)))
            s.add(self.tr.tr(target, k))
            r = s.check()
            if self.incremental:
                s.pop()
            if r == z3.unsat:
                return CheckResult(name, UNREACHABLE, 'z3-k-induction', k, None,
                                   time.perf_counter() - t0)
        return CheckResult(name, UNKNOWN, 'z3-k-induction', depth, None, time.perf_counter() - t0)

    def check(self, target, depth=10, name='target', free_checked=False):
        """BMC up to ``depth`` and k-induction: REACHABLE with a trace,
        UNREACHABLE with a proof, or UNKNOWN. ``free_checked``: the target
        is already known to be reachable from a free state (``check_free``),
        which is the 0-induction step."""
        t0 = time.perf_counter()
        if not free_checked:
            ind = self.induction(target, 0, name)
            if ind.result == UNREACHABLE:
                ind.time = time.perf_counter() - t0
                return ind
        res = self.bmc(target, depth, name)
        if res.result == REACHABLE:
            res.time = time.perf_counter() - t0
            return res
        # the k-induction step k is a proof only if BMC excluded scans 0..k-1:
        # when the solver gave up at scan res.depth, stop there
        ind = self.induction(target, res.depth, name, first=1)
        ind.time = time.perf_counter() - t0
        if ind.result == UNREACHABLE:
            return ind
        res.time = ind.time
        return res
