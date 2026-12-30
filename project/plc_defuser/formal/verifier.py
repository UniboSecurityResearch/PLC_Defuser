"""
Formal verification stage (Section 5.5).

Targets (negations of safety properties):

* **DoS**: a loop is still running after the unrolled iterations
  (``loopTerminationValue`` never reached, Fig. 9);
* **requirements** (standalone verification only): violation of a
  functional requirement of the process (``--spec``: the rung invariants of
  the benign version, of another legitimate program, or a JSON
  specification such as the bundled ``swat``);
* **runtime faults** (optional): integer division by zero outside
  ``__TRY`` blocks, which halts the PLC runtime.

Two modes are offered:

* ``guided`` (PLC-Defuser): only programs flagged by the Trigger Detector
  are verified, and only their suspicious blocks: each POU containing a
  suspicious trigger is modelled on its own, with unconstrained inputs, and
  the DoS targets are its loops and those of the POUs its guarded region
  activates. Each target is checked in a single scan from an arbitrary
  state (UNREACHABLE is then a proof; a loop of the guarded region runs
  only when its path condition holds) and from the initial state; the
  verification stops at the first confirmed DoS.
* ``standalone`` (ablation of Table 3): every program as a whole, every
  loop and every requirement, without static guidance.

Reachable DoS targets go through the simulation phase: the counterexample
is replayed concretely, with loops executed until they terminate, revisit a
previous state (infinite loop) or exceed the iteration budget. Spurious
results caused by the unrolling bound are refined by unrolling deeper.
"""

import time
from dataclasses import dataclass, field
from typing import List, Optional

from ..st import ast as A
from . import intrepyd_backend
from .engine import REACHABLE, UNREACHABLE, UNKNOWN, CheckResult, UnsupportedByBackend
from .requirements import RequirementEncoder, load_spec
from .symexec import Executor, simulate
from ..locations import given_twice, reached

LLB, BENIGN, INCONCLUSIVE = 'LLB', 'BENIGN', 'UNKNOWN'
NO_TRIGGER_NOTE = 'no suspicious trigger: formal verification skipped'
GUIDED_SPEC_NOTE = ('the guided verification checks the suspicious blocks only: the '
                    'requirements (--spec) are checked by the standalone verification')


@dataclass
class TargetResult:
    kind: str                       # dos | requirement | fault
    name: str
    description: str
    check: CheckResult
    triggers: List[int] = field(default_factory=list)
    simulation: Optional[dict] = None
    confirmed: Optional[bool] = None

    @property
    def result(self):
        return self.check.result

    def to_dict(self):
        d = {'kind': self.kind, 'name': self.name, 'description': self.description,
             'result': self.check.result, 'engine': self.check.engine,
             'depth': self.check.depth, 'time': self.check.time, 'triggers': self.triggers}
        if self.check.note:
            d['note'] = self.check.note
        if self.simulation is not None:
            d['simulation'] = self.simulation
        if self.confirmed is not None:
            d['confirmed'] = self.confirmed
        if self.check.trace is not None:
            d['trace'] = self.check.trace.to_dict()
        return d


@dataclass
class VerificationResult:
    source: str
    mode: str
    verdict: str
    targets: List[TargetResult]
    backend: str
    time: float
    model: dict = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self):
        return {'source': self.source, 'mode': self.mode, 'verdict': self.verdict,
                'backend': self.backend, 'time': self.time, 'model': self.model,
                'targets': [t.to_dict() for t in self.targets], 'warnings': self.warnings}


# --------------------------------------------------------------------------

def _call_graph(pcfg):
    callees = {}
    for caller, _, callee, _ in pcfg.calls:
        callees.setdefault(caller.upper(), set()).add(callee.upper())
    return callees


def _closure(names, callees):
    out = set(n.upper() for n in names)
    stack = list(out)
    while stack:
        n = stack.pop()
        for c in callees.get(n, ()):
            if c not in out:
                out.add(c)
                stack.append(c)
    return out


class Verifier:
    def __init__(self, program, pcfg, backend='intrepyd', unroll=4, depth=10, spec=None,
                 check_faults=False, max_iter=100000,
                 max_unroll=160, timeout_ms=None, free_state_first=True, scope='pou',
                 faults='environment', intrepyd_timeout=20.0,
                 intrepyd_engine='portfolio', standalone_scope='program', z3_fallback=False,
                 targets='auto', memory='environment'):
        self.program = program
        self.pcfg = pcfg
        if backend not in ('intrepyd', 'z3'):
            raise ValueError('backend must be "intrepyd" or "z3"')
        self.backend = backend
        if unroll < 1:
            raise ValueError('the unrolling bound must be at least 1')
        self.unroll = unroll
        self.depth = depth
        self.requirements = []
        if spec is not None:
            self.requirements = load_spec(spec) if isinstance(spec, str) else list(spec)
        self.check_faults = check_faults
        self.max_iter = max_iter
        self.max_unroll = max_unroll
        self.timeout_ms = timeout_ms
        self.free_state_first = free_state_first
        for s in (scope, standalone_scope):
            if s not in ('pou', 'program'):
                raise ValueError('scope must be "pou" or "program"')
        self.scope = scope                       # guided verification
        self.standalone_scope = standalone_scope
        self._mode_scope = scope
        self.faults = faults
        self.memory = memory
        self.intrepyd_timeout = intrepyd_timeout
        if intrepyd_engine not in ('portfolio',) + intrepyd_backend.ENGINES:
            raise ValueError('intrepyd_engine must be portfolio, br or bmc')
        self.intrepyd_engine = intrepyd_engine
        self.z3_fallback = z3_fallback
        if targets not in ('auto', 'decide', 'all'):
            raise ValueError('targets must be "auto", "decide" or "all"')
        # decide: stop once a bomb is confirmed (the verdict cannot change);
        # all: check every target. auto: decide in guided mode, which confirms
        # or rules out the bomb on the flagged path, all in the standalone
        # baseline, which submits the whole specification to the model checker
        self.targets = targets
        self.warnings = []
        self.omitted = []               # what the models do not show
        self.models = []
        self._bounds = {}

    # ------------------------------------------------------------ backends
    def _check(self, ts, target, name, free_ok):
        """With ``free_ok`` a single scan from an arbitrary state is also
        checked (before model checking with Z3, in parallel with BR/BMC with
        Intrepid): if no state lets the scan hit the target, no model
        checking is needed. Each back end answers its own queries; Z3
        answers for Intrepid only with ``z3_fallback``."""
        if self.backend != 'intrepyd':
            return self._check_z3(ts, target, name, free_ok)
        t0 = time.perf_counter()
        try:
            # the one-scan check from the path condition races the engines
            # that start from the initial state: its proof of absence settles
            # legitimate programs, their trace a bomb
            reasons = []
            r = intrepyd_backend.check_with_timeout(ts, target, self.depth, name,
                                                    engine=self.intrepyd_engine,
                                                    timeout=self.intrepyd_timeout,
                                                    reasons=reasons,
                                                    free_first=free_ok and self.free_state_first)
            if r is not None:
                return r
            why = 'Intrepid gave no conclusive answer on some targets (%s)' % '; '.join(
                sorted(set(reasons)))
        except UnsupportedByBackend as e:
            why = 'Intrepid cannot encode some targets (%s)' % e
        if self.z3_fallback:
            self._warn(why + ': z3 used for them')
            return self._check_z3(ts, target, name, free_ok)
        self._warn(why + ' (inconclusive; --z3-fallback hands them to z3)')
        return CheckResult(name, UNKNOWN, 'intrepyd', None, None, time.perf_counter() - t0, why)

    def _check_z3(self, ts, target, name, free_ok):
        from .z3backend import Z3Checker
        z3c = Z3Checker(ts, self.timeout_ms)
        free_checked = False
        if free_ok and self.free_state_first:
            r = z3c.check_free(target, name)
            if r.result == UNREACHABLE:
                return r
            free_checked = r.result == REACHABLE
        return z3c.check(target, self.depth, name, free_checked)

    def _warn(self, msg):
        if msg not in self.warnings:
            self.warnings.append(msg)

    # --------------------------------------------------------------- model
    def _build(self, unroll, roots=None, requirements=False):
        ex = Executor(self.program, unroll=unroll, roots=roots, faults=self.faults,
                      memory=self.memory)
        enc = RequirementEncoder(ex, self.requirements if requirements else [])
        if enc.skipped:
            self._warn('requirements of programs that the configuration does not execute are '
                       'not checked: %s' % ', '.join(sorted({r.program for r in enc.skipped})))
        enc.install()
        ts = ex.build()
        ts.executor = ex
        ts.encoder = enc
        ts.model_roots = roots          # the replay must model the same POUs
        for w in ts.warnings:
            self._warn(w)
            if isinstance(w, A.Omitted) and w not in self.omitted:
                self.omitted.append(w)
        self.models.append(ts)
        return ex, ts

    def _req_targets(self, ts):
        tm = ts.tm
        out = []
        no_hang = tm.not_(ts.hang_any())
        for req in ts.encoder.reqs:
            try:
                bad = tm.and_(no_hang, ts.encoder.target(req))
            except (KeyError, ValueError) as e:
                self._warn('requirement %s cannot be checked: %s'
                           % (req.id, e.args[0] if e.args else e))
                bad = None
            out.append((req, bad))
        return out

    def _check_requirement(self, ts, bad, req):
        if bad is None:
            return CheckResult(req.id, UNKNOWN, 'translation', None, None, 0.0,
                               'the requirement cannot be encoded')
        return self._check(ts, bad, req.id, False)

    # ---------------------------------------------------------- simulation
    def _simulate(self, ts, trace):
        steps = [dict(i) for i in trace.inputs]
        init = dict(trace.states[0]) if trace.states else None
        try:
            res = simulate(self.program, steps, init_state=init, max_iter=self.max_iter,
                           roots=ts.model_roots, faults=self.faults)
        except Exception as e:                 # pragma: no cover - defensive
            return {'error': str(e)}
        last = res[-1]
        return {'scans': len(res), 'hang': last.hang, 'loops': last.loops,
                'exceptions': last.exceptions, 'faults': last.faults,
                'values': {k: v for k, v in last.values.items() if '#' not in k}}

    def _dos(self, loop_key, ts, name, desc, triggers, free_ok, rebuild):
        """Checks one loop. First the lasso target (the loop revisits a state
        within the first iterations: a proof of non-termination, cheap
        because only a couple of iterations are involved), then the bound
        target (still running after the unrolled iterations), refining the
        bound when the simulation shows that the loop eventually ends."""
        lasso = ts.lassos.get(loop_key)
        if lasso is not None:
            r = self._check(ts, lasso, name, free_ok)
            if r.result == REACHABLE and r.trace is not None:
                sim, st = self._replay(ts, r, loop_key)
                if sim.get('hang') and st.get('result') in ('infinite', 'bound'):
                    r.note = 'infinite loop: the loop state repeats (lasso), confirmed by ' \
                             'simulation (%s)' % self._sim_note(st)
                    return TargetResult('dos', name, desc, r, triggers, sim, True)
        unroll = ts.unroll
        while True:
            target = ts.hangs.get(loop_key)
            if target is None:
                r = CheckResult(name, UNREACHABLE, 'translation', 0,
                                note='loop exits within %d iterations' % unroll)
                return TargetResult('dos', name, desc, r, triggers)
            r = self._check(ts, target, name, free_ok)
            if r.result == UNREACHABLE:
                ok = self._bound_complete(ts, exclude=loop_key)
                if ok is False and unroll * 2 <= self.max_unroll:
                    unroll *= 2                 # another loop was cut: refine the model
                    ts = rebuild(unroll)
                    continue
                if ok is True:
                    r.note = 'loop always exits within %d iterations' % unroll
                else:
                    self._not_proved([TargetResult('dos', name, desc, r, triggers)], unroll)
            if r.result != REACHABLE or r.trace is None:
                return TargetResult('dos', name, desc, r, triggers)
            sim, st = self._replay(ts, r, loop_key)
            if sim.get('hang') and st.get('result') in ('infinite', 'bound'):
                r.note = 'simulation: %s' % self._sim_note(st)
                return TargetResult('dos', name, desc, r, triggers, sim, True)
            if unroll * 2 > self.max_unroll:
                r.result = UNKNOWN
                r.note = 'loop terminates in simulation; unrolling bound %d reached' % unroll
                return TargetResult('dos', name, desc, r, triggers, sim, False)
            unroll *= 2
            ts = rebuild(unroll)

    def _bound_complete(self, ts, exclude=None):
        """Whether the model is exact for the loops other than ``exclude``.
        A scan in which a loop runs past the unrolling bound is cut there: the
        code after the loop is not modelled in it. That is the semantics of
        a loop that never terminates (the scan never completes; a lasso
        proves it), but not of a loop that exits after more iterations, so a
        proof of absence holds only if no loop can run past the bound without
        a lasso. Returns True; False when a loop needs a larger bound (it
        exits in the simulation of the trace); ``'hang'`` when a loop may not
        terminate (or this cannot be decided)."""
        key = (id(ts), exclude)
        if key in self._bounds:
            return self._bounds[key]
        tm = ts.tm
        cuts = [tm.and_(t, tm.not_(ts.lassos.get(k, tm.false)))
                for k, t in ts.bounds.items() if k != exclude]
        ok = True
        if cuts:
            r = self._check(ts, tm.or_(*cuts), 'loop bound', True)
            if r.result == REACHABLE and r.trace is not None:
                ok = 'hang' if self._simulate(ts, r.trace).get('hang') else False
            elif r.result != UNREACHABLE:
                ok = 'hang'
        self._bounds[key] = ok
        return ok

    def _refined(self, ts, rebuild):
        """A loop that certainly runs past the bound in the symbolic
        execution (a constant hang that is not a lasso) cuts every scan, so
        the code after it is missing from the model: the bound is doubled
        until it exits (or ``max_unroll`` is reached)."""
        def cut(k, h):
            lasso = ts.lassos.get(k)
            return h.is_const and h.val and not (lasso is not None and lasso.is_const and lasso.val)
        while any(cut(k, h) for k, h in ts.bounds.items()) and ts.unroll * 2 <= self.max_unroll:
            ts = rebuild(ts.unroll * 2)
        return ts

    def _validate(self, ts, results, dos_found=False):
        """Proofs of absence among ``results`` stand only if no loop of the
        model runs past the bound (see :meth:`_bound_complete`). Returns
        False when the model needs a larger bound, True otherwise (proofs
        that do not stand become UNKNOWN). Once a DoS is confirmed the
        verdict is known, and the proofs are not validated."""
        if not any(r.check.result == UNREACHABLE and r.check.engine not in
                   ('symbolic-execution', 'translation') for r in results):
            return True
        if dos_found and ts.bounds:
            for r in results:
                if r.check.result == UNREACHABLE and r.check.engine not in (
                        'symbolic-execution', 'translation'):
                    r.check.result = UNKNOWN
                    r.check.note = 'not validated: the program has a confirmed DoS'
            return True
        ok = self._bound_complete(ts)
        if ok is False and ts.unroll * 2 <= self.max_unroll:
            return False
        if ok is not True:
            self._not_proved(results, ts.unroll)
        return True

    @staticmethod
    def _not_proved(results, unroll):
        """Proofs of absence obtained from a model whose loops may run past
        the bound are not proofs."""
        for r in results:
            c = r.check
            if c.result == UNREACHABLE and c.engine not in ('symbolic-execution', 'translation'):
                c.result = UNKNOWN
                c.note = ('not proved: a loop of the model may not exit within %d iterations'
                          % unroll)

    def _replay(self, ts, r, loop_key):
        """Simulates the trace of ``r``. Intrepid prints floating point
        values with six decimals: if the trace does not hang, its float
        inputs are replaced by the program constants they round to, and the
        trace is simulated again (only a concrete hang confirms a DoS)."""
        sim = self._simulate(ts, r.trace)
        st = sim.get('loops', {}).get(loop_key, {})
        if not (sim.get('hang') and st.get('result') in ('infinite', 'bound')):
            snapped = self._snap(ts, r.trace)
            if snapped is not None:
                sim2 = self._simulate(ts, snapped)
                st2 = sim2.get('loops', {}).get(loop_key, {})
                if sim2.get('hang') and st2.get('result') in ('infinite', 'bound'):
                    r.trace = snapped
                    return sim2, st2
        return sim, st

    def _snap(self, ts, trace):
        consts = self._float_constants()
        if not consts:
            return None
        from .terms import coerce_value
        changed = False
        steps = []
        for inp in trace.inputs:
            new = dict(inp)
            for k, v in inp.items():
                sort = ts.inputs[k].sort if k in ts.inputs else None
                if sort is None or not sort.is_float or not isinstance(v, float):
                    continue
                best = min(consts, key=lambda c: abs(c - v))
                if best != v and abs(best - v) <= 1e-6 * max(1.0, abs(v)):
                    new[k] = coerce_value(best, sort)
                    changed = True
            steps.append(new)
        if not changed:
            return None
        from copy import copy
        out = copy(trace)
        out.inputs = steps
        return out

    def _float_constants(self):
        if not hasattr(self, '_floats'):
            vals = set()
            for pou in self.program.pous:
                for st in A.walk_stmts(pou.body):
                    for x in A.stmt_exprs(st):
                        for c in A.walk_expr(x):
                            if isinstance(c, A.Const) and isinstance(c.value, float):
                                vals |= {c.value, -c.value}
            self._floats = sorted(vals)
        return self._floats

    def _sim_note(self, st):
        if st.get('result') == 'infinite':
            return 'infinite loop, state repeats after %d iterations' % st['max_iterations']
        return 'more than %d iterations' % self.max_iter

    # -------------------------------------------------------------- guided
    def _scopes(self, pous):
        """Roots of the models: each suspicious POU on its own (``pou``
        scope: the POU inputs are unconstrained) or the programs of the
        configuration (``program`` scope), if there is one."""
        if self.scope == 'pou' or not self.program.root_programs():
            if self.scope == 'program':
                self._warn('no PROGRAM to execute: each suspicious POU is verified on its own')
            return [([self.program.pou(p)], p) for p in pous]
        return [(None, 'configuration')]

    def verify_guided(self, detection):
        t0 = time.perf_counter()
        self.models = []
        self._mode_scope = self.scope
        if self.scope == 'pou' or not self.program.root_programs():
            self._on_their_own('--mode standalone')
        if not detection.triggers:
            return VerificationResult(self.program.source_name, 'guided', self._benign(), [],
                                      self.backend, time.perf_counter() - t0,
                                      warnings=self.warnings + [NO_TRIGGER_NOTE])
        callees = _call_graph(self.pcfg)
        decide = self.targets in ('auto', 'decide')
        results = []
        by_pou = {}
        for i, t in enumerate(detection.triggers):
            by_pou.setdefault(t.pou, []).append(i)
        scopes = self._scopes(list(by_pou))
        stop = skipped = False
        for si, (roots, label) in enumerate(scopes):
            idxs = by_pou[label] if roots is not None else list(range(len(detection.triggers)))

            def rebuild(unroll, roots=roots):
                return self._build(unroll, roots)[1]
            ts = self._refined(rebuild(self.unroll), rebuild)
            ex = ts.executor

            # DoS targets: every loop of the POU containing a suspicious trigger
            # (the payload can sit outside the guarded region, e.g. after a
            # malformed __TRY) and of the POUs activated by the guarded region
            loops = {}
            for i in idxs:
                t = detection.triggers[i]
                cfg = self.pcfg[t.pou]
                for bid in t.loops:
                    for node in cfg.loops_in(bid):
                        k = ex.loop_keys.get(id(node))
                        if k is not None:
                            loops.setdefault(k, []).append(i)
                for k, info in ts.loops.items():
                    if info['pou'].upper() == t.pou.upper():
                        loops.setdefault(k, []).append(i)
                for pou in _closure(t.calls, callees):
                    for k, info in ts.loops.items():
                        if info['pou'].upper() == pou:
                            loops.setdefault(k, []).append(i)
            items = list(loops.items())
            for li, (k, trig) in enumerate(items):
                info = ts.loops[k]
                desc = 'DoS: %s loop at line %d of %s never terminates' % (
                    info['kind'], info['line'], info['pou'])
                results.append(self._dos(k, ts, 'DoS ' + k, desc, sorted(set(trig)), True,
                                         rebuild))
                if decide and self._confirmed_dos(results):
                    stop = True
                    skipped = (li < len(items) - 1 or self.check_faults
                               or si < len(scopes) - 1)
                    break
            if stop:
                break
            if self.check_faults:
                results += self._fault_targets(ts, rebuild, self._confirmed_dos(results))
        if skipped:
            self._warn_decided()
        if self.requirements:
            self._warn(GUIDED_SPEC_NOTE)
        if not results:
            self._warn('nothing to verify: the suspicious regions reach no loop')
        return self._result('guided', results, t0)

    # ---------------------------------------------------------- standalone
    def verify_standalone(self):
        """Every loop and every requirement, without static guidance: the
        ablation baseline of Table 3. By default (``standalone_scope``
        ``program``) the whole configuration is one model; ``pou`` models each POU containing a loop (or, with
        ``check_faults``, a division) on its own, like the guided verification."""
        t0 = time.perf_counter()
        self.models = []
        self._mode_scope = self.standalone_scope
        results = []
        with_loops = [p for p in self.program.pous
                      if any(isinstance(s, (A.While, A.For, A.Repeat)) for s in A.walk_stmts(p.body))
                      or (self.check_faults and _divides(p))]
        roots = self.program.root_programs()
        if self.standalone_scope == 'pou' or not roots:
            if self.standalone_scope == 'program':
                self._warn('no PROGRAM to execute: each POU containing a loop is verified on its own')
            self._on_their_own('--standalone-scope program')
            scopes = [([p], p.name) for p in with_loops]
        else:
            scopes = [(None, 'configuration')]
            executed = _closure([r.name for r in roots], _call_graph(self.pcfg))
            idle = [p.name for p in with_loops if p.name.upper() not in executed]
            if idle:
                self._warn('loops of POUs that the configuration never executes are not '
                           'checked: %s' % ', '.join(idle))
        decide = self.targets == 'decide'
        stop = skipped = False
        for si, (roots, label) in enumerate(scopes):
            def rebuild(unroll, roots=roots):
                return self._build(unroll, roots)[1]
            ts = self._refined(rebuild(self.unroll), rebuild)

            # with the pou scope, each loop is checked in the scope of its own POU
            items = [(k, info) for k, info in ts.loops.items()
                     if roots is None or info['pou'].upper() == label.upper()]
            for li, (k, info) in enumerate(items):
                desc = 'DoS: %s loop at line %d of %s never terminates' % (
                    info['kind'], info['line'], info['pou'])
                results.append(self._dos(k, ts, 'DoS ' + k, desc, [], False, rebuild))
                if decide and self._confirmed_dos(results):
                    stop = True
                    skipped = (li < len(items) - 1 or self.check_faults
                               or si < len(scopes) - 1 or bool(self.requirements))
                    break
            if stop:
                break
            if self.check_faults:
                results += self._fault_targets(ts, rebuild, self._confirmed_dos(results))
        if stop:
            if skipped:
                self._warn_decided()
        elif self.requirements:
            dos = any(r.kind == 'dos' and r.result == REACHABLE and r.confirmed for r in results)

            def rebuild_r(u):
                return self._build(u, None, requirements=True)[1]
            ts = self._refined(rebuild_r(self.unroll), rebuild_r)
            while True:
                reqs = []
                for req, bad in self._req_targets(ts):
                    r = self._check_requirement(ts, bad, req)
                    reqs.append(TargetResult('requirement', req.id, req.description, r))
                if self._validate(ts, reqs, dos):
                    break
                ts = rebuild_r(ts.unroll * 2)
            results += reqs
        return self._result('standalone', results, t0)

    @staticmethod
    def _confirmed_dos(results):
        return any(r.kind == 'dos' and r.result == REACHABLE and r.confirmed for r in results)

    def _warn_decided(self):
        self._warn('a DoS is confirmed: the verdict is decided and the remaining targets are '
                   'not checked (--targets all checks them)')

    def _fault_targets(self, ts, rebuild, dos_found):
        """Integer divisions by zero outside ``__TRY`` (``--div-zero``); their
        proofs of absence stand only once no loop of the model runs past the
        bound, as those of the requirements."""
        while True:
            out = []
            for where, cond in ts.faults.items():
                r = self._check(ts, cond, 'fault ' + where, False)
                out.append(TargetResult('fault', 'fault ' + where,
                                        'integer division by zero at %s halts the runtime' % where,
                                        r))
            if self._validate(ts, out, dos_found):
                return out
            ts = rebuild(ts.unroll * 2)

    def _on_their_own(self, option):
        """What the models of single POUs do not show: see ``given_twice``.
        ``option`` verifies the whole program, if there is one."""
        found = given_twice(self.program)
        advice = ' (use %s)' % option if self.program.root_programs() else ''
        loops = {p.name.upper() for p in self.program.pous
                 if any(isinstance(s, (A.While, A.For, A.Repeat)) for s in A.walk_stmts(p.body))}
        for name, (caller, call) in found.items():
            pou = self.program.pou(name)
            if reached(self.program, [pou]) & loops:
                self.omitted.append('%s calls %s with one variable under two names: %s on its own does '
                                    'not show what follows%s' % (caller.name, call, pou.name, advice))

    def _benign(self):
        """BENIGN, unless part of the program is missing from the analysis:
        a bomb there would go unnoticed."""
        if not self.program.omitted and not self.omitted:
            return BENIGN
        self.warnings.insert(0, 'part of the program is not in the analysis (%s): no bomb was '
                             'found in the rest, which does not make the program benign'
                             % self._omissions())
        return INCONCLUSIVE

    def _omissions(self):
        items = self.program.omitted + self.omitted
        return items[0] + (' and %d more' % (len(items) - 1) if len(items) > 1 else '')

    def _result(self, mode, results, t0):
        if any(r.result == REACHABLE for r in results):
            verdict = LLB
        elif any(r.result == UNKNOWN for r in results):
            verdict = INCONCLUSIVE
        else:
            verdict = self._benign()
        model = {'scope': self._mode_scope, 'models': len(self.models),
                 'inputs': max([len(ts.inputs) for ts in self.models] or [0]),
                 'states': max([len(ts.states) for ts in self.models] or [0]),
                 'loops': len({k for ts in self.models for k in ts.loops}),
                 'unroll': max([ts.unroll for ts in self.models] or [self.unroll]),
                 'size': max([ts.size() for ts in self.models] or [0])}
        return VerificationResult(self.program.source_name, mode, verdict, results,
                                  self.backend, time.perf_counter() - t0, model,
                                  list(self.warnings))


def _divides(pou):
    """Whether ``pou`` contains a division (a possible ``--div-zero`` target)."""
    for st in A.walk_stmts(pou.body):
        for e in A.stmt_exprs(st):
            for x in A.walk_expr(e):
                if isinstance(x, A.BinOp) and x.op in ('/', 'MOD'):
                    return True
                if isinstance(x, A.Call) and x.name.upper() in ('DIV', 'MOD'):
                    return True
    return False


def verify(program, pcfg, detection=None, mode='guided', **kw):
    v = Verifier(program, pcfg, **kw)
    if mode == 'guided':
        if detection is None:
            raise ValueError('guided verification needs the Trigger Detector result')
        return v.verify_guided(detection)
    return v.verify_standalone()
