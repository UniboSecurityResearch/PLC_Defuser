"""
Functional requirements (safety properties) of the controlled process.

A specification is a JSON file mapping program names to requirements::

    {"programs": {"PLC1": [{"id": "PLC1-R1", "formula": "low = (level <= low_1)",
                            "description": "..."}]}}

Formulas use Structured Text expression syntax. The model
checker target of a requirement is its negation. Two semantics are
available (``"semantics"`` at the top level or per requirement):

``rung`` (default)
    The requirements are the logical invariants of each rung (Section
    5.5): a formula ``x = expr`` must hold right after the rung that
    assigns ``x`` (its last assignment in the scan), with every other
    variable taken at that point and ``pre(x)`` the value of ``x`` before
    the assignment. This makes the property independent of the order of
    the rungs. A set/reset coil (``IF c THEN x := TRUE; END_IF``) is such a
    point in every scan in which its rung runs, energised or not. If no rung
    assigns ``x`` during a scan, the formula must hold at the end of the
    scan.
``scan``
    The formula must hold on the values at the end of every scan cycle;
    ``pre(x)`` is the value at the beginning of the scan.
"""

import json
import os
from dataclasses import dataclass

from ..st import ast as A
from ..st.parser import parse_expression

SPEC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'specs')


@dataclass
class Requirement:
    id: str
    program: str
    formula: str
    description: str = ''
    expr: object = None
    semantics: str = 'rung'

    @property
    def subject(self):
        e = self.expr
        if isinstance(e, A.BinOp) and e.op == '=' and isinstance(e.left, A.Var):
            return e.left.name
        return None


PROGRAM_SUFFIXES = ('.xml', '.st')


def load_spec(path_or_name, notes=None, prefer='xml', ld_order='rung'):
    """Loads a requirement specification: a JSON file, the name of a bundled
    spec such as ``swat``, or a legitimate PLC program (``.xml``/``.st`` file
    or sample directory) whose rung invariants are extracted automatically
    (:mod:`plc_defuser.formal.extraction`; its notes are appended to
    ``notes``; ``prefer`` and ``ld_order`` are passed to the loader)."""
    path = path_or_name
    if os.path.isdir(path) or (os.path.isfile(path) and path.lower().endswith(PROGRAM_SUFFIXES)):
        from ..loader import load_program
        from .extraction import extract_requirements
        reqs, extra = extract_requirements(load_program(path, prefer=prefer, ld_order=ld_order))
        if notes is not None:
            notes.extend(extra)
        return reqs
    if not os.path.exists(path):
        cand = os.path.join(SPEC_DIR, path_or_name + '.json')
        if os.path.exists(cand):
            path = cand
        else:
            bundled = sorted(f[:-5] for f in os.listdir(SPEC_DIR) if f.endswith('.json'))
            raise FileNotFoundError('specification %s not found: give a JSON file, a legitimate '
                                    'program (.xml, .st or sample directory), "benign" or a '
                                    'bundled name (%s)' % (path_or_name, ', '.join(bundled)))
    with open(path) as f:
        data = json.load(f)
    default_sem = data.get('semantics', 'rung')
    reqs = []
    for prog, items in data.get('programs', {}).items():
        for i, r in enumerate(items):
            reqs.append(Requirement(id=r.get('id', '%s-R%d' % (prog, i + 1)), program=prog,
                                    formula=r['formula'], description=r.get('description', ''),
                                    expr=parse_expression(r['formula']),
                                    semantics=r.get('semantics', default_sem)))
    return reqs


class RequirementEncoder:
    """Turns requirements into target terms over the transition system built
    by :class:`plc_defuser.formal.symexec.Executor`.

    :meth:`install` must be called before ``Executor.build()`` (it registers
    the rung hooks), :meth:`target` after it."""

    def __init__(self, executor, requirements):
        self.ex = executor
        self.tm = executor.tm
        self.reqs = [r for r in requirements if self.applicable(r)]
        # requirements of programs that the model does not execute
        self.skipped = [r for r in requirements if not self.applicable(r)]
        self.points = {}           # requirement id -> [(guard, violated)]
        self.errors = {}

    def applicable(self, req):
        return req.program.upper() in getattr(self.ex, 'frame_names', {})

    def _key(self, program, name):
        names = self.ex.frame_names[program.upper()]
        parts = name.upper().split('.')
        base = names.get(parts[0]) or self.ex.global_keys.get(parts[0])
        if base is None:
            raise KeyError('variable %s not found in program %s' % (name, program))
        key = '.'.join([base] + parts[1:])
        if key not in self.ex.sorts:
            raise KeyError('variable %s not found in program %s' % (name, program))
        return key

    # --------------------------------------------------------------- rungs
    def install(self):
        for req in self.reqs:
            if req.semantics != 'rung' or req.subject is None:
                continue
            try:
                key = self._key(req.program, req.subject)
                for v in A.expr_vars(req.expr):
                    self._key(req.program, v)
            except KeyError as e:
                self.errors[req.id] = e.args[0] if e.args else str(e)
                continue
            self.points[req.id] = []
            self.ex.assign_hooks.setdefault(key, []).append(self._hook(req, key))

    def _hook(self, req, key):
        def hook(guard, old, new):
            if req.id in self.errors:
                return
            env = dict(self.ex.env)
            env[key] = new
            try:
                rhs = self._ev(req.expr.right, req.program, env, pre={key: old})
            except (KeyError, ValueError) as e:
                # the requirement cannot be encoded: inconclusive (see target)
                self.errors[req.id] = e.args[0] if e.args else str(e)
                return
            ok = self._equal(new, rhs)
            self.points[req.id].append((guard, self.tm.not_(ok)))
        return hook

    def _equal(self, a, b):
        tm = self.tm
        if a.sort.is_bool and b.sort.is_bool:
            return tm.not_(tm.xor(a, b))
        return tm.eq(a, b)

    # -------------------------------------------------------------- target
    def target(self, req):
        """Term that holds in the scans violating ``req``."""
        if req.id in self.errors:
            raise KeyError(self.errors[req.id])
        tm = self.tm
        ts = self.ex.ts
        at_end = self._ev(req.expr, req.program, ts.values, pre=None)
        if req.semantics != 'rung' or req.id not in self.points:
            return tm.not_(at_end)
        pts = self.points[req.id]
        bad = []
        later = tm.false
        for guard, violated in reversed(pts):
            bad.append(tm.and_(guard, tm.not_(later), violated))
            later = tm.or_(later, guard)
        bad.append(tm.and_(tm.not_(later), tm.not_(at_end)))
        return tm.or_(*bad)

    # ---------------------------------------------------------- evaluation
    def _pre(self, key):
        """Value at the beginning of the scan: the state symbol, or an
        auxiliary latch storing the previous end-of-scan value."""
        ts = self.ex.ts
        if key in ts.states:
            return ts.states[key][0]
        aux = 'PRE.' + key
        if aux not in ts.states:
            sort = self.ex.sorts[key]
            ts.add_state(aux, sort, self.ex.inits.get(key, self.tm.default(sort)),
                         ts.values[key])
        return ts.states[aux][0]

    def _ev(self, e, program, env, pre):
        tm, ex = self.tm, self.ex
        if isinstance(e, A.Const):
            return ex.const(e)
        if isinstance(e, A.Var):
            return env[self._key(program, e.name)]
        if isinstance(e, A.Call) and e.name.upper() == 'PRE':
            arg = e.args[0].value
            if not isinstance(arg, A.Var):
                raise ValueError('pre() expects a variable')
            key = self._key(program, arg.name)
            if pre is not None and key in pre:
                return pre[key]
            if key in ex.ts.states:
                return ex.ts.states[key][0]
            if pre is not None:
                raise ValueError('pre(%s) is only available for state variables' % arg.name)
            return self._pre(key)
        if isinstance(e, A.UnOp):
            x = self._ev(e.operand, program, env, pre)
            return tm.not_(x) if e.op == 'NOT' else tm.neg(x)
        if isinstance(e, A.BinOp):
            a, b = ex.adapt_literals([e.left, e.right], [self._ev(e.left, program, env, pre),
                                                         self._ev(e.right, program, env, pre)])
            if e.op == '=':
                return self._equal(a, b)
            saved = ex.dz
            ex.dz = []
            r = ex.binop(e.op, a, b)
            ex.dz = saved
            return r
        raise ValueError('unsupported construct in requirement: %s' % e)
