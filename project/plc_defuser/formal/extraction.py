"""
Automatic extraction of the requirements from a legitimate program.

Value-manipulation bombs are checked against functional requirements
extracted from the legitimate control logic: the logical invariants of each
rung (Section 5.5). This module derives them from the Ladder programs of a reference (legitimate)
project: every rung that writes a variable ``x`` gives the invariant

    x = <the rung's logic>

where the functions of the rung (comparison, Boolean and arithmetic blocks)
are inlined, a contact on ``x`` itself (a seal-in) reads ``pre(x)``, the value
before the rung, and set/reset coils become ``x = (c OR pre(x))`` and
``x = (NOT c AND pre(x))``. For the SWaT example this gives the twelve
requirements of Section 5.5 and Appendix C.

Rungs that only copy the output of a function block (``pumps_state :=
check_pumps0.OUT``) or call a non-inlinable function give no requirement:
their invariant would hold whatever the block computes. They are listed in
the extraction notes.
"""

import json

from ..st import ast as A
from ..triggers import ld_definitions, substitute
from .requirements import Requirement

HIDDEN = ('_TMP_', '_LD_')


def _pre(expr, name):
    """Replaces the reads of ``name`` with ``pre(name)``."""
    if isinstance(expr, A.Var):
        if expr.name.upper() == name.upper():
            return A.Call('pre', (A.Arg(None, A.Var(expr.name)),))
        return expr
    if isinstance(expr, A.UnOp):
        return A.UnOp(expr.op, _pre(expr.operand, name))
    if isinstance(expr, A.BinOp):
        return A.BinOp(expr.op, _pre(expr.left, name), _pre(expr.right, name))
    return expr


def _problem(expr):
    """Why ``expr`` cannot be part of a requirement, or None."""
    for e in A.walk_expr(expr):
        if isinstance(e, A.Call) and e.name.upper() != 'PRE':
            return 'uses the function %s' % e.name
        if isinstance(e, A.Var):
            if '.' in e.name:
                return 'copies the output %s of a function block' % e.name
            if e.name.upper().startswith(HIDDEN):
                return 'uses the block output %s' % e.name
    return None


def _is_const(e, value):
    return isinstance(e, A.Const) and e.value is value


def _rung(stmt, defs):
    """``(subject, rhs, kind)`` for a statement of an LD body translated to
    ST, or None if it writes no variable of the program."""
    if isinstance(stmt, A.Assign) and isinstance(stmt.target, A.Var):
        x = stmt.target.name
        if x.upper().startswith(HIDDEN):
            return None
        return x, substitute(stmt.value, defs), 'coil'
    if (isinstance(stmt, A.If) and len(stmt.branches) == 1 and not stmt.else_body
            and len(stmt.branches[0][1]) == 1):
        cond, (inner,) = stmt.branches[0]
        if not (isinstance(inner, A.Assign) and isinstance(inner.target, A.Var)):
            return None
        x = inner.target.name
        if x.upper().startswith(HIDDEN):
            return None
        g = substitute(cond, defs)
        value = substitute(inner.value, defs)
        if _is_const(g, True):                 # ENO of an always enabled block
            return x, value, 'coil'
        pre = A.Call('pre', (A.Arg(None, A.Var(x)),))
        if _is_const(value, True):             # set coil
            return x, A.BinOp('OR', g, pre), 'set'
        if _is_const(value, False):            # reset coil
            return x, A.BinOp('AND', A.UnOp('NOT', g), pre), 'reset'
        why = _problem(value)
        return x, None, ('the rung %s' % why) if why else 'written only when %s' % g
    return None


def extract_requirements(program, programs=None):
    """Rung invariants of the Ladder programs of ``program`` (all of them, or
    those named in ``programs``). Returns ``(requirements, notes)``."""
    reqs, notes = [], []
    wanted = None if programs is None else {p.upper() for p in programs}
    for pou in program.pous:
        if pou.kind != 'PROGRAM' or pou.language != 'LD':
            continue
        if wanted is not None and pou.name.upper() not in wanted:
            continue
        defs = ld_definitions(pou, arithmetic=True)
        found = {}                              # subject -> (name, rhs, kind) of its last rung
        order = []
        rewritten = set()
        for stmt in pou.body:
            r = _rung(stmt, defs)
            if r is None:
                continue
            x, rhs, kind = r
            key = x.upper()
            if key in found:
                notes.append('%s: %s is written again by a later rung; only the last rung is '
                             'kept' % (pou.name, x))
                order.remove(key)
                rewritten.add(key)
            found[key] = (x, rhs, kind)
            order.append(key)
        for key in list(order):
            x, rhs, kind = found[key]
            if key in rewritten and kind in ('set', 'reset') and rhs is not None:
                # the requirement is checked after the last assignment of the
                # scan, which is the earlier rung when the coil is not energised
                notes.append('%s: no requirement for %s (its last rung is a %s coil and an '
                             'earlier rung also writes it)' % (pou.name, x, kind))
                order.remove(key)
        for key in order:
            x, rhs, kind = found[key]
            if rhs is None:
                notes.append('%s: no requirement for %s (%s)' % (pou.name, x, kind))
                continue
            rhs = _pre(rhs, x)
            why = _problem(rhs)
            if why:
                notes.append('%s: no requirement for %s (the rung %s)' % (pou.name, x, why))
                continue
            formula = '%s = %s' % (x, rhs if isinstance(rhs, (A.Var, A.Const, A.Call, A.UnOp))
                                   else '(%s)' % rhs)
            desc = {'coil': 'rung invariant of %s', 'set': '%s is set (latched) by its rung',
                    'reset': '%s is reset by its rung'}[kind] % x
            number = sum(r.program == pou.name for r in reqs) + 1
            reqs.append(Requirement(id='%s-R%d' % (pou.name, number),
                                    program=pou.name, formula=formula,
                                    description=desc + ' (extracted from the legitimate code)',
                                    expr=A.BinOp('=', A.Var(x), rhs)))
    return reqs, notes


def spec_dict(reqs, source=None, notes=()):
    """JSON specification (the format of ``plc_defuser/specs``)."""
    progs = {}
    for r in reqs:
        progs.setdefault(r.program, []).append(
            {'id': r.id, 'formula': r.formula, 'description': r.description})
    d = {'name': 'Requirements extracted from %s' % (source or 'the legitimate program'),
         'semantics': 'rung', 'programs': progs}
    if notes:
        d['notes'] = list(notes)
    return d


def save_spec(reqs, path, source=None, notes=()):
    with open(path, 'w') as f:
        json.dump(spec_dict(reqs, source, notes), f, indent=2)
        f.write('\n')
