"""
Sequential function charts (IEC 61131-3, section 6.7), written as text:
``STEP``, ``TRANSITION`` and ``ACTION`` elements.

:func:`lower` replaces a chart with the ST statements that execute one scan of
it, so that the CFG builder, the Trigger Detector and the formal model need
to know nothing about charts. The statements follow the code that matiec, the
compiler of OpenPLC, generates (``generate_c_sfc.cc``):

1. the elapsed time of the active steps is updated;
2. the transitions whose steps are all active are tested, those with a
   ``PRIORITY`` in that order: when one fires, its steps are left at once,
   so the following ones cannot fire. Without priorities every
   transition whose condition holds fires, also from the same step;
3. the steps of the transitions that fired are left, then the next ones are
   entered;
4. the qualifiers of the actions are evaluated, step by step;
5. the active actions are executed, once each, in the order of the text.

Two consequences of matiec's code are kept on purpose: the action of a step is
not executed a last time when the step is left, and a ``P`` (or ``P1``) action
of the initial step is not executed in the first scan, since the step is
already active when the scan begins.

Names of the variables added to the POU: ``_SFC_X_<step>`` (step active),
``_SFC_T_<step>`` (timer of the step, only when its time is used),
``_SFC_S_<action>`` (action set by ``S``, ``SL``, ``SD`` or ``DS``) and the
temporaries ``_TMP_SFC_...``. ``<step>.X`` and ``<step>.T`` in the program are
read from the first two.
"""

from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from . import ast as A
from .exprutil import is_true, is_false, negate

# preset of the timers that only measure a time: close to the longest TIME of
# 32 bits, 24.8 days
MAX_TIME = A.Const(2073600000.0, 'TIME', 'T#24d')
QUALIFIERS = ('N', 'R', 'S', 'L', 'D', 'P', 'P0', 'P1', 'SD', 'DS', 'SL')
TIMED = ('L', 'D', 'SD', 'DS', 'SL')


@dataclass
class Association:
    """An action of a step: ``action(qualifier, duration);``."""
    action: str
    qualifier: str = 'N'
    duration: Optional[A.Expr] = None
    line: int = 0


@dataclass
class Step:
    name: str
    initial: bool = False
    actions: List[Association] = field(default_factory=list)
    line: int = 0


@dataclass
class Transition:
    sources: List[str]
    targets: List[str]
    condition: A.Expr
    before: List[A.Stmt] = field(default_factory=list)      # statements that compute the condition
    priority: Optional[int] = None
    line: int = 0


@dataclass
class Chart:
    steps: List[Step] = field(default_factory=list)
    transitions: List[Transition] = field(default_factory=list)
    actions: List[Tuple[str, List[A.Stmt], int]] = field(default_factory=list)


def step_flag(name):
    return '_SFC_X_' + name


def step_timer(name):
    return '_SFC_T_' + name


def _and(a, b):
    if is_false(a) or is_false(b):
        return A.FALSE
    if is_true(a):
        return b
    return a if is_true(b) else A.BinOp('AND', a, b)


def _or(a, b):
    if is_true(a) or is_true(b):
        return A.TRUE
    if is_false(a):
        return b
    return a if is_false(b) else A.BinOp('OR', a, b)


def _any(items):
    out = A.FALSE
    for i in items:
        out = _or(out, i)
    return out


def _all(items):
    out = A.TRUE
    for i in items:
        out = _and(out, i)
    return out


def _has_effects(e):
    """Whether evaluating ``e`` in a scan in which its transition is not
    enabled could matter: it calls something, or divides."""
    return any(isinstance(x, A.Call) or (isinstance(x, A.BinOp) and x.op in ('/', 'MOD'))
               for x in A.walk_expr(e))


class _Lowering:
    def __init__(self, chart, variables, timed, warn):
        self.chart = chart
        self.warn = warn
        self.names = {v.name.upper() for v in variables}        # variables of the POU
        self.steps = {s.name.upper(): s for s in chart.steps}
        self.bodies = {n.upper() for n, _, _ in chart.actions}
        self.decls = []
        self.out = []
        self.timed = set(timed)             # steps (upper case) whose time is read
        for s in chart.steps:
            if any(a.qualifier in ('L', 'D') for a in s.actions):
                self.timed.add(s.name.upper())

    # ------------------------------------------------------------- helpers
    def declare(self, name, vtype, klass=A.LOCAL, init=None):
        if name.upper() not in {d.name.upper() for d in self.decls}:
            self.decls.append(A.VarDecl(name=name, type=vtype, klass=klass, init=init,
                                        line=self.line))
        return A.Var(name)

    def temp(self, name, vtype='BOOL'):
        return self.declare('_TMP_SFC_' + name, vtype, A.TEMP)

    def emit(self, stmt):
        stmt.line = self.line
        self.out.append(stmt)

    def assign(self, var, value):
        self.emit(A.Assign(var, value))

    def when(self, cond, body):
        for s in body:
            s.line = s.line or self.line
        self.emit(A.If([(cond, body)], None, end_line=self.line))

    def timer(self, name, enabled, running, pt=MAX_TIME):
        """Calls a TON when ``enabled``: its ET is the time since it was
        restarted (see :meth:`restart`), counted between the calls."""
        self.declare(name, 'TON')
        self.emit(A.CallStmt(name, (A.Arg('EN', enabled), A.Arg('IN', running), A.Arg('PT', pt))))

    def restart(self, name, cond):
        self.timer(name, cond, A.FALSE)
        self.timer(name, cond, A.TRUE)

    def x(self, step):
        return A.Var(step_flag(self.steps[step.upper()].name))

    def was(self, step):
        return A.Var('_TMP_SFC_P_' + self.steps[step.upper()].name)

    # ---------------------------------------------------------------- scan
    def run(self):
        c = self.chart
        self.line = c.steps[0].line if c.steps else 0
        for s in c.steps:
            self.line = s.line
            self.declare(step_flag(s.name), 'BOOL', init=A.TRUE if s.initial else None)
        self.begin()
        self.transitions()
        self.qualifiers()
        self.execute()
        return self.out, self.decls

    def begin(self):
        for s in self.chart.steps:
            self.line = s.line
            if s.actions:
                self.assign(self.temp('P_' + s.name), self.x(s.name))
            if s.name.upper() in self.timed:
                self.timer(step_timer(s.name), self.x(s.name), A.TRUE)
        # SD, DS and SL: the time left before the action is set or reset
        self.expired = {}
        for s in self.chart.steps:
            for a in s.actions:
                if a.qualifier not in ('SD', 'DS', 'SL'):
                    continue
                kind = 'L' if a.qualifier == 'SL' else 'D'
                key = (kind, a.action.upper())
                if key in self.expired:
                    continue
                self.line = a.line
                base = '_SFC_%s_%s' % (kind, _word(a.action))
                on = self.declare(base + '_ON', 'BOOL')
                pt = self.declare(base + '_PT', 'TIME')
                self.timer(base, on, A.TRUE)
                done = self.temp('%s_%s' % (kind, _word(a.action)))
                self.assign(done, _and(on, A.BinOp('>=', A.Var(base + '.ET'), pt)))
                self.assign(on, _and(on, negate(done)))
                self.expired[key] = done

    def transitions(self):
        known = []
        for i, t in enumerate(self.chart.transitions, 1):
            missing = [n for n in t.sources + t.targets if n.upper() not in self.steps]
            if missing:
                self.warn('transition to or from %s, which is not a step, ignored'
                          % ', '.join(missing), t.line)
            else:
                known.append((i, t))
        # matiec's order: those with a priority follow the ones, already in
        # the list, whose priority is lower, equal or missing
        order = []
        for i, t in known:
            k = len(order)
            if t.priority is not None:
                k = 0
                while k < len(order) and (order[k][1].priority or 0) <= t.priority:
                    k += 1
            order.insert(k, (i, t))
        fired = {}
        for i, t in order:
            self.line = t.line
            f = fired[i] = self.temp('F%d' % i)
            enabled = _all(self.x(n) for n in t.sources)
            if t.before or _has_effects(t.condition):
                self.assign(f, A.FALSE)
                self.when(enabled, t.before + [A.Assign(f, t.condition)])
            else:
                self.assign(f, _and(enabled, t.condition))
            if t.priority is not None:
                self.leave(t, f)
        for i, t in known:
            if t.priority is None:
                self.line = t.line
                self.leave(t, fired[i])
        for s in self.chart.steps:
            entered = [fired[i] for i, t in known if s.name.upper() in [n.upper() for n in t.targets]]
            if entered:
                self.line = s.line
                self.assign(self.x(s.name), _any([self.x(s.name)] + entered))
                if s.name.upper() in self.timed:
                    self.restart(step_timer(s.name), _any(entered))

    def leave(self, t, fired):
        for n in t.sources:
            self.assign(self.x(n), _and(self.x(n), negate(fired)))

    def qualifiers(self):
        self.active, self.set, self.reset = {}, {}, {}
        for (kind, action), done in self.expired.items():
            (self.set if kind == 'D' else self.reset)[action] = done
        self.stored = [a.action for s in self.chart.steps for a in s.actions
                       if a.qualifier in ('S', 'R', 'SD', 'DS', 'SL')]
        for s in self.chart.steps:
            for a in s.actions:
                self.line = a.line
                self.associate(s, a)

    def associate(self, s, a):
        name, q = a.action.upper(), a.qualifier
        x, was = self.x(s.name), self.was(s.name)
        entered, left = _and(x, negate(was)), _and(was, negate(x))
        body = name in self.bodies
        if not body and name.split('.')[0] not in self.names:
            self.warn('action %s of step %s is neither an action nor a variable of the block: '
                      'ignored' % (a.action, s.name), a.line)
            return
        if q in TIMED and a.duration is None:
            self.warn('action %s of step %s has no duration: T#0s' % (a.action, s.name), a.line, str)
            a.duration = A.Const(0.0, 'TIME', 'T#0s')
        state = self.active.get(name, A.FALSE) if body else A.Var(a.action)
        new = None
        if q == 'N':
            new = _or(x, _and(state, negate(was)))
        elif q in ('P', 'P1'):
            new = entered
        elif q == 'P0':
            new = left
        elif q in ('L', 'D'):
            late = A.BinOp('>=', A.Var(step_timer(self.steps[s.name.upper()].name) + '.ET'),
                           a.duration)
            if q == 'D':
                new = _or(_and(x, late), _and(state, negate(left)))
            else:
                new = _or(_and(x, negate(late)), _and(state, negate(_or(x, was))))
        elif q == 'S':
            self.set[name] = _or(self.set.get(name, A.FALSE), x)
        elif q == 'R':
            self.reset[name] = _or(self.reset.get(name, A.FALSE), x)
        else:                                               # SL, SD, DS
            kind = 'L' if q == 'SL' else 'D'
            base = '_SFC_%s_%s' % (kind, _word(a.action))
            if q == 'SL':
                self.set[name] = _or(self.set.get(name, A.FALSE), entered)
            self.when(entered, [A.Assign(A.Var(base + '_PT'), a.duration),
                                A.Assign(A.Var(base + '_ON'), A.TRUE)])
            self.restart(base, entered)
            if q == 'DS':
                self.assign(A.Var(base + '_ON'), _and(A.Var(base + '_ON'), negate(left)))
        if new is not None:
            if body:
                self.active[name] = new
            else:
                self.assign(state, new)

    def execute(self):
        done = set()
        for name in self.stored:
            key = name.upper()
            if key in done or (key not in self.set and key not in self.reset):
                continue
            done.add(key)
            on, off = self.set.get(key, A.FALSE), self.reset.get(key, A.FALSE)
            if ('D', key) in self.expired:
                run = A.Var('_SFC_D_%s_ON' % _word(name))
                self.assign(run, _and(run, negate(on)))
            if ('L', key) in self.expired:
                run = A.Var('_SFC_L_%s_ON' % _word(name))
                self.assign(run, _and(run, negate(off)))
            if key in self.bodies:
                kept = self.declare('_SFC_S_' + _word(name), 'BOOL')
            else:
                kept = A.Var(name)
            self.assign(kept, _and(_or(kept, on), negate(off)))
            if key in self.bodies:
                self.active[key] = _or(self.active.get(key, A.FALSE), kept)
        guards = []
        for name, body, line in self.chart.actions:
            self.line = line
            cond = self.active.get(name.upper())
            if cond is None or not body:
                continue
            # evaluated for every action before the first one is executed
            flag = self.temp('A_' + _word(name))
            self.assign(flag, cond)
            guards.append((flag, body, line))
        for flag, body, line in guards:
            self.line = line
            self.when(flag, body)


def _word(name):
    return name.replace('.', '_')


def lower(chart, variables, timed, warn):
    """The statements that execute one scan of ``chart``, and the variables
    they need. ``variables`` are those of the POU, ``timed`` the steps (upper
    case) whose ``.T`` the program reads; ``warn(message, line, kind)``."""
    return _Lowering(chart, variables, timed, warn).run()
