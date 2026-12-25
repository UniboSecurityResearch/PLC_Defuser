"""
Translation of a PLC program into a transition system (one transition = one
PLC scan cycle), by predicated symbolic execution of the Structured Text AST.

* Every statement executes under a *guard* (the condition under which
  control reaches it); an assignment ``x := e`` becomes
  ``x' = ite(guard, e, x)``. IF/CASE branches refine the guard, so no state
  is duplicated, and EXIT/RETURN/exceptions are abort flags folded into the
  guard of the statements that follow.
* Function blocks are flattened into the state (``PLC1.LE_00.OUT``),
  functions are inlined, standard function blocks (timers, counters, edge
  detectors, latches) and standard functions are modelled explicitly.
  Timers use a nondeterministic time elapsed since the previous scan
  (``__DT``), which over-approximates every real scheduling.
* Loops are unrolled ``n`` times (the translation of WHILE loops of
  Fig. 9); a loop whose condition still holds after the last unrolled
  iteration sets its *hang* flag: that is the DoS target. In concrete mode
  (simulation) loops run until they terminate, revisit a previous state
  (proof of an infinite loop) or exceed an iteration budget.
* Inside ``__TRY`` blocks integer division by zero and floating point
  overflow/invalid results raise the exception flag and divert control to
  ``__CATCH``; outside, an integer division by zero is a runtime fault.
"""

import re
import struct
from dataclasses import dataclass, field
from typing import Dict, List

from ..st import ast as A
from ..stdlib import STD_FB_MEMBERS, TIMER_FBS, COUNTER_FBS, FB_INPUT_ALIASES
from .terms import (TermManager, BOOL, I32, I64, F32, F64, iec_sort, default_value,
                    coerce_value)

DT = '__DT'                 # time elapsed since the previous scan (ms)
DEFAULT_SCAN_MS = 20

_CMP_FUNCS = {'GT': 'gt', 'GE': 'ge', 'EQ': 'eq', 'LE': 'le', 'LT': 'lt', 'NE': 'ne'}
_ARITH_FUNCS = {'ADD': 'add', 'SUB': 'sub', 'MUL': 'mul', 'DIV': 'div', 'MOD': 'mod'}
_BOOL_FUNCS = {'AND', 'OR', 'XOR', 'NOT'}
_FLOAT_FUNCS = {'SQRT', 'LN', 'LOG', 'EXP', 'SIN', 'COS', 'TAN', 'ASIN', 'ACOS', 'ATAN',
                'EXPT'}

FLOAT_MAX = {32: struct.unpack('<f', b'\xff\xff\x7f\x7f')[0], 64: 1.7976931348623157e+308}


def _is_literal(e):
    """An untyped numeric literal (``0.3``, ``-5``), whose type follows the
    other operand."""
    while isinstance(e, A.UnOp) and e.op == '-':
        e = e.operand
    return isinstance(e, A.Const) and not isinstance(e.value, bool) \
        and isinstance(e.value, (int, float)) and (e.type or '').upper() in ('', 'ANY_REAL', 'ANY_INT')


def _pous_in_model(program, roots):
    """Names (upper case) of the POUs executed by ``roots``: their function
    block instances and the functions they call, transitively."""
    out, todo = set(), list(roots)
    while todo:
        pou = todo.pop()
        if pou.name.upper() in out:
            continue
        out.add(pou.name.upper())
        names = [v.type for v in pou.vars if v.type]
        for st in A.walk_stmts(pou.body):
            names += A.stmt_calls(st) if isinstance(st, (A.Assign, A.CallStmt)) else []
            for e in A.stmt_exprs(st):
                names += [c.name for c in A.walk_expr(e) if isinstance(c, A.Call)]
        for n in names:
            p = program.pou(n)
            if p is not None and p.name.upper() not in out:
                todo.append(p)
    return out


def _written_globals(pou):
    """Names (upper case) assigned by ``pou`` that are not its own locals."""
    local = {v.name.upper() for v in pou.vars if v.klass != A.EXTERNAL}
    out = set()
    for st in A.walk_stmts(pou.body):
        targets = []
        if isinstance(st, A.Assign):
            targets.append(st.target)
            if isinstance(st.value, A.Call):
                targets += [a.value for a in st.value.args if a.output]
        elif isinstance(st, A.CallStmt):
            targets += [a.value for a in st.args if a.output]
        for t in targets:
            while isinstance(t, A.Index):
                t = t.base
            if isinstance(t, A.Var) and t.name.split('.')[0].upper() not in local:
                out.add(t.name.split('.')[0].upper())
    return out


class Flag:
    __slots__ = ('term',)

    def __init__(self, term):
        self.term = term


class Frame:
    def __init__(self, pou, prefix, names, tm):
        self.pou = pou
        self.prefix = prefix
        self.names = names
        self.ret = Flag(tm.false)
        self.loops = []          # per loop: [EXIT flag, CONTINUE flag of the current iteration]


@dataclass
class TransitionSystem:
    tm: TermManager
    inputs: Dict[str, object] = field(default_factory=dict)       # name -> sym
    states: Dict[str, tuple] = field(default_factory=dict)        # name -> (sym, init)
    next: Dict[str, object] = field(default_factory=dict)
    values: Dict[str, object] = field(default_factory=dict)       # end-of-scan values
    hangs: Dict[str, object] = field(default_factory=dict)
    lassos: Dict[str, object] = field(default_factory=dict)       # proofs of infinite loops
    bounds: Dict[str, object] = field(default_factory=dict)       # still running at the bound
    faults: Dict[str, object] = field(default_factory=dict)
    exceptions: Dict[str, object] = field(default_factory=dict)
    loops: Dict[str, dict] = field(default_factory=dict)
    roots: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    unroll: int = 0

    def add_state(self, name, sort, init, nxt):
        sym = self.tm.sym(name, sort)
        self.states[name] = (sym, init)
        self.next[name] = nxt
        return sym

    def hang_any(self):
        return self.tm.or_(*self.hangs.values()) if self.hangs else self.tm.false

    def size(self):
        from .terms import dag_size
        return dag_size(list(self.next.values()) + list(self.hangs.values()))


class Executor:
    """Symbolic (``concrete=False``) or concrete execution of scan cycles."""

    def __init__(self, program, unroll=4, concrete=False, max_iter=100000, roots=None,
                 tm=None, lasso=2, faults='environment'):
        self.program = program
        self.tm = tm or TermManager()
        self.unroll = max(unroll, lasso)
        self.lasso = lasso
        if faults not in ('environment', 'code'):
            raise ValueError("faults must be 'environment' or 'code'")
        # 'environment': besides the exceptions raised by the code (division
        # by zero, ...), a __TRY body can be aborted at any scan by a runtime
        # fault (I/O, memory, watchdog): a nondeterministic input per __TRY
        self.faults = faults
        self.concrete = concrete
        self.max_iter = max_iter
        self.ts = TransitionSystem(self.tm, unroll=self.unroll)
        self.sorts = {}
        self.kinds = {}                           # key -> state | input | temp
        self.inits = {}
        self.env = {}
        self.instances = []                       # (prefix, pou)
        self.global_keys = {}
        self.site = ''
        self.site_counts = {}
        self.iter_path = []
        self.init_nd = 0                          # see _init_term
        self.in_init = False
        self.call_counter = 0
        self.exc_stack = []
        self.hang = Flag(self.tm.false)
        self.dz = []
        self.write_log = None
        self.loop_stats = {}
        self.warned = set()
        self.loop_keys = {}
        self.assign_hooks = {}                    # key -> callbacks(guard, old, new)
        self._declare_all(roots)

    # ------------------------------------------------------------ utilities
    def warn(self, msg):
        if msg not in self.warned:
            self.warned.add(msg)
            self.ts.warnings.append(msg)

    def nondet(self, sort, hint='nd'):
        if self.in_init:
            # a choice made while evaluating an initial value, which is then
            # discarded: not an input, and the scan numbering stays the same
            # in symbolic and concrete runs
            self.init_nd += 1
            return self.tm.sym('__INIT_%s%d' % (hint.upper(), self.init_nd), sort)
        # named by the code location (POU instance, line, loop iterations)
        # and the occurrence there, not by a running counter: the concrete
        # replay skips the branches not taken, and must read the same names
        site = '%s%s' % (self.site, ''.join('.%d' % i for i in self.iter_path))
        key = (hint, site)
        self.site_counts[key] = self.site_counts.get(key, 0) + 1
        name = '__%s@%s#%d' % (hint.upper(), site, self.site_counts[key])
        sym = self.tm.sym(name, sort)
        self.ts.inputs[name] = sym
        self.sorts[name] = sort
        if self.concrete:
            v = self.concrete_inputs.get(name, default_value(sort))
            return self.tm.const(v, sort)
        return sym

    def to_bool(self, t):
        return t if t.sort.is_bool else self.tm.cast(t, BOOL)

    # --------------------------------------------------------- declarations
    def _declare_all(self, roots):
        prog = self.program
        gvars = list(prog.global_vars)
        for conf in prog.configurations:
            gvars += conf.global_vars
        outside = set()
        if roots is not None:
            roots = [prog.pou(r) if isinstance(r, str) else r for r in roots]
            # a POU modelled on its own: the globals that the rest of the
            # program writes can hold any value at every scan
            inside = _pous_in_model(prog, [r for r in roots if r is not None])
            for pou in prog.pous:
                if pou.name.upper() not in inside:
                    outside |= _written_globals(pou)
        for v in gvars:
            key = 'G.' + v.name.upper()
            self.global_keys[v.name.upper()] = key
            loc = (v.location or '').upper()
            kind = 'input' if loc.startswith('%I') or loc.startswith('%M') \
                or v.name.upper() in outside else 'state'
            self._declare(key, v, kind, None)
        if roots is None:
            roots = prog.root_programs()
        self.roots = []
        for r in roots:                 # a name declared twice is one program: the first
            if r is not None and r.name.upper() not in [p.name.upper() for p in self.roots]:
                self.roots.append(r)
        for p in self.roots:
            self.ts.roots.append(p.name)
            self._declare_instance(p, p.name.upper(), program=True)

    def _init_term(self, decl, sort, names=None):
        if decl.init is None:
            return self.tm.default(sort)
        saved = self.dz
        self.dz = []
        self.in_init = True
        try:
            t = self.ev(decl.init, Frame(None, '', names or {}, self.tm), self.tm.true)
            if t.is_const:
                return self.tm.cast(t, sort)
        except Exception:
            pass
        finally:
            self.dz = saved
            self.in_init = False
        self.warn('non-constant initial value of %s ignored' % decl.name)
        return self.tm.default(sort)

    def _declare(self, key, decl, kind, names):
        t = (decl.type or '').upper()
        sort = iec_sort(t)
        if sort is None and 'EXCEPTION' in t:
            sort = I32
        if sort is not None:
            self.sorts[key] = sort
            self.kinds[key] = kind
            self.inits[key] = self._init_term(decl, sort, names)
            return
        if t in STD_FB_MEMBERS:
            self._declare_std_fb(key, t)
            return
        fb = self.program.pou(t)
        if fb is not None and fb.kind == 'FUNCTION_BLOCK':
            self._declare_instance(fb, key)
            return
        self.warn('unsupported type %s of %s: modelled as a free 32-bit integer' % (t, key))
        self.sorts[key] = I32
        self.kinds[key] = 'input'
        self.inits[key] = self.tm.default(I32)

    def _declare_std_fb(self, key, t):
        for m, mt in STD_FB_MEMBERS[t].items():
            s = iec_sort(mt) or I32
            self.sorts['%s.%s' % (key, m)] = s
            self.kinds['%s.%s' % (key, m)] = 'state'
            self.inits['%s.%s' % (key, m)] = self.tm.default(s)
        for m in ('__PREV', '__PREV2', 'ENO', 'EN'):
            self.sorts['%s.%s' % (key, m)] = BOOL
            self.kinds['%s.%s' % (key, m)] = 'state'
            self.inits['%s.%s' % (key, m)] = self.tm.false
        if t in TIMER_FBS and t != 'RTC':
            # time elapsed since the last call of the timer (the runtime's
            # clock advances once per scan, whether the timer is called or not)
            self.sorts['%s.__PEND' % key] = I32
            self.kinds['%s.__PEND' % key] = 'state'
            self.inits['%s.__PEND' % key] = self.tm.const(0, I32)
        self.std_types = getattr(self, 'std_types', {})
        self.std_types[key] = t

    def _declare_instance(self, pou, prefix, program=False):
        names = {}
        for v in pou.vars:
            if v.klass == A.EXTERNAL and v.name.upper() in self.global_keys:
                names[v.name.upper()] = self.global_keys[v.name.upper()]
            else:
                names[v.name.upper()] = '%s.%s' % (prefix, v.name.upper())
        self.instances.append((prefix, pou))
        self.frame_names = getattr(self, 'frame_names', {})
        self.frame_names[prefix] = names
        is_function = pou.kind == 'FUNCTION'
        if program and is_function:
            # a function analysed on its own: its result is a temporary
            rkey = '%s.%s' % (prefix, pou.name.upper())
            names[pou.name.upper()] = rkey
            rs = iec_sort((pou.return_type or '').upper()) or I32
            self.sorts[rkey], self.kinds[rkey], self.inits[rkey] = rs, 'temp', self.tm.default(rs)
        for v in pou.vars:
            if v.klass == A.EXTERNAL and v.name.upper() in self.global_keys:
                continue
            key = names[v.name.upper()]
            loc = (v.location or '').upper()
            if v.klass == A.TEMP or v.name.upper().startswith('_TMP_') or (
                    is_function and v.klass not in (A.INPUT, A.INOUT)):
                kind = 'temp'
            elif program and (v.klass in (A.INPUT, A.INOUT) or loc.startswith('%I')
                              or loc.startswith('%M')):
                kind = 'input'
            else:
                kind = 'state'
            self._declare(key, v, kind, names)
        for key in self._free_loop_variables(pou, names, prefix):
            self.sorts[key], self.kinds[key], self.inits[key] = I32, 'input', self.tm.default(I32)
        if not program or pou.kind == 'FUNCTION_BLOCK':
            for m in ('EN', 'ENO'):
                key = '%s.%s' % (prefix, m)
                self.sorts[key] = BOOL
                self.kinds[key] = 'state'
                self.inits[key] = self.tm.true if m == 'EN' else self.tm.false

    def _free_loop_variables(self, pou, names, prefix):
        """Keys of the FOR variables of ``pou`` without a usable declaration
        (e.g. a global variable declared in another file). They are added to
        ``names`` and become integers with any value before the loop."""
        out = []
        for s in A.walk_stmts(pou.body):
            if not isinstance(s, A.For):
                continue
            parts = s.var.upper().split('.')
            base = names.get(parts[0]) or self.global_keys.get(parts[0])
            if base is None:
                base = names[parts[0]] = '%s.%s' % (prefix, parts[0])
            key = '.'.join([base] + parts[1:])
            if key not in self.sorts and key not in out:
                self.warn('loop variable %s of %s is not declared as a number: modelled as a '
                          'DINT with any value before the loop' % (s.var, pou.name))
                out.append(key)
        return out

    # ------------------------------------------------------------ scan cycle
    def start_scan(self, state_values=None, input_values=None):
        """Initialises the environment: symbols (symbolic mode) or the given
        concrete values."""
        tm = self.tm
        self.concrete_inputs = input_values or {}
        self.site = ''
        self.site_counts = {}
        self.iter_path = []
        self.env = {}
        self.hang = Flag(tm.false)
        self.exc_stack = []
        self.dz = []
        self.loop_stats = {}
        for key, sort in self.sorts.items():
            kind = self.kinds.get(key)
            if kind is None:
                continue
            if kind == 'temp':
                self.env[key] = self.inits[key]
            elif self.concrete:
                src = state_values if kind == 'state' else self.concrete_inputs
                if src is not None and key in src:
                    self.env[key] = tm.const(src[key], sort)
                else:
                    self.env[key] = self.inits[key]
            else:
                sym = tm.sym(key, sort)
                self.env[key] = sym
                if kind == 'state':
                    self.ts.states[key] = (sym, self.inits[key])
                else:
                    self.ts.inputs[key] = sym
        # the scan time is a TIME (32-bit, ms); a negative value means 0
        if self.concrete:
            dt = self.concrete_inputs.get(DT, DEFAULT_SCAN_MS)
            raw = tm.const(dt, I32)
        else:
            raw = tm.sym(DT, I32)
            self.ts.inputs[DT] = raw
        self.dt = tm.ite(tm.lt(raw, tm.const(0, I32)), tm.const(0, I32), raw)

    def run_scan(self):
        tm = self.tm
        top = tm.const(2 ** 31 - 1, I32)
        for key, t in getattr(self, 'std_types', {}).items():
            pk = '%s.__PEND' % key
            if pk in self.env:
                pend = self.env[pk]
                self.env[pk] = tm.ite(tm.lt(pend, tm.const(0, I32)), self.dt,
                                      tm.ite(tm.ge(self.dt, tm.sub(top, pend)), top,
                                             tm.add(pend, self.dt)))
        for p in self.roots:
            prefix = p.name.upper()
            frame = Frame(p, prefix, self.frame_names[prefix], self.tm)
            self.exec_block(p.body, frame, self.tm.true)

    def build(self):
        """Symbolic execution of one scan: returns the transition system."""
        self.start_scan()
        self.run_scan()
        ts = self.ts
        for key, (sym, init) in list(ts.states.items()):
            ts.next[key] = self.env[key]
        for key in self.sorts:
            if key in self.env:
                ts.values[key] = self.env[key]
        return ts

    # ------------------------------------------------------------- variables
    def resolve(self, frame, name):
        parts = name.upper().split('.')
        root = parts[0]
        base = frame.names.get(root)
        if base is None:
            base = self.global_keys.get(root)
        if base is None:
            return None
        return '.'.join([base] + parts[1:])

    def read(self, frame, name):
        key = self.resolve(frame, name)
        if key is not None and key in self.env:
            return self.env[key]
        if key is not None and key in self.sorts:
            return self.inits[key]
        self.warn('unknown variable %s in %s: modelled as a free input'
                  % (name, frame.pou.name if frame.pou else '?'))
        return self.nondet(I32, 'unk')

    def write(self, key, value, guard):
        sort = self.sorts.get(key)
        if sort is None:
            self.warn('assignment to unknown variable %s ignored' % key)
            return
        old = self.env.get(key, self.inits.get(key))
        self.env[key] = self.tm.ite(guard, self.tm.cast(value, sort), old)
        if self.write_log is not None:
            self.write_log.add(key)

    def write_var(self, frame, target, value, guard):
        if isinstance(target, A.Var):
            key = self.resolve(frame, target.name)
            if key is None:
                self.warn('assignment to unknown variable %s ignored' % target.name)
                return
            self.write(key, value, guard)
        else:
            self.warn('assignment to %s (arrays/structures) not modelled' % target)

    # ------------------------------------------------------------ expressions
    def ev(self, e, frame, g):
        tm = self.tm
        if isinstance(e, A.Const):
            return self.const(e)
        if isinstance(e, A.Var):
            return self.read(frame, e.name)
        if isinstance(e, A.UnOp):
            x = self.ev(e.operand, frame, g)
            if e.op == 'NOT':
                if x.sort.is_bool:
                    return tm.not_(x)
                self.warn('bitwise NOT on integers not modelled')
                return self.nondet(x.sort)
            return tm.neg(x)
        if isinstance(e, A.BinOp):
            a, b = self.adapt_literals([e.left, e.right],
                                       [self.ev(e.left, frame, g), self.ev(e.right, frame, g)])
            return self.binop(e.op, a, b)
        if isinstance(e, A.Call):
            return self.call_expr(e, frame, g)
        if isinstance(e, A.Index):
            self.warn('array access %s not modelled (free value)' % e)
            return self.nondet(I32, 'arr')
        raise TypeError('cannot translate expression %r' % e)

    def adapt_literals(self, exprs, vals):
        """IEC 61131-3: an untyped literal takes the type of the other operand
        (``IN1 = 0.3`` with ``IN1 : REAL`` compares two REALs). The term
        manager does the same when the other operand is symbolic; doing it
        here on the source keeps a simulation, whose operands are all
        constants, faithful to the model."""
        lits = [_is_literal(e) for e in exprs]
        typed = [v for v, lit in zip(vals, lits) if not lit]
        if not typed or len(typed) == len(vals):
            return vals
        # the type of the first typed operand that is not a selector (the G
        # of SEL is BOOL)
        s = next((v.sort for v in typed if not v.sort.is_bool), None)
        if s is None:
            return vals
        return [self.tm.cast(v, s) if lit and v.sort != s and not (v.sort.is_float and s.is_int)
                else v for v, lit in zip(vals, lits)]

    def const(self, c):
        tm = self.tm
        t = (c.type or '').upper()
        if t == 'BOOL' or isinstance(c.value, bool):
            return tm.bool(bool(c.value))
        if t == 'ANY_REAL' or (t == '' and isinstance(c.value, float)):
            return tm.const(c.value, F64)
        if t == 'ANY_INT':
            return tm.const(c.value, I64)
        s = iec_sort(t)
        if s is None:
            if isinstance(c.value, (int, float)):
                return tm.const(c.value, F64 if isinstance(c.value, float) else I64)
            self.warn('literal %s not modelled' % c)
            return self.nondet(I32)
        return tm.const(c.value, s)

    def binop(self, op, a, b):
        tm = self.tm
        if op in ('AND', 'OR', 'XOR'):
            if a.sort.is_bool and b.sort.is_bool:
                return {'AND': tm.and_, 'OR': tm.or_, 'XOR': tm.xor}[op](a, b)
            self.warn('bitwise %s on integers not modelled' % op)
            return self.nondet(tm.unify(a, b)[0].sort)
        if op == '=':
            return tm.eq(a, b)
        if op == '<>':
            return tm.ne(a, b)
        if op == '<':
            return tm.lt(a, b)
        if op == '<=':
            return tm.le(a, b)
        if op == '>':
            return tm.gt(a, b)
        if op == '>=':
            return tm.ge(a, b)
        if op in ('+', '-', '*', '/', 'MOD'):
            name = {'+': 'add', '-': 'sub', '*': 'mul', '/': 'div', 'MOD': 'mod'}[op]
            return self.arith(name, a, b)
        if op == '**':
            self.warn('exponentiation not modelled')
            return self.nondet(F64)
        raise TypeError('unknown operator %s' % op)

    def arith(self, name, a, b):
        tm = self.tm
        a, b = tm.unify(a, b, arith=True)
        r = getattr(tm, name)(a, b)
        if a.sort.is_int and name in ('div', 'mod'):
            self.dz.append(('int', tm.is_zero(b)))
        elif a.sort.is_float and self.exc_stack:
            # FPU exceptions (overflow, invalid, division by zero) are only
            # observable inside __TRY blocks
            self.dz.append(('float', tm.and_(self._finite(a), self._finite(b),
                                             tm.not_(self._finite(r)))))
        return r

    def _finite(self, x):
        # -MAX <= x <= MAX (false for NaN and the infinities), written
        # without infinite constants: Intrepid cannot handle them
        tm = self.tm
        big = tm.const(FLOAT_MAX[x.sort.width], x.sort)
        return tm.and_(tm.le(x, big), tm.le(tm.neg(big), x))

    def flush_exceptions(self, frame, guard, line):
        """Consumes the division-by-zero/FPU conditions collected while
        evaluating the expressions of a statement. Inside __TRY they raise
        the exception flag; returns the condition under which the statement
        is aborted."""
        tm = self.tm
        if not self.dz:
            return tm.false
        conds = self.dz
        self.dz = []
        where = '%s@%d' % (frame.pou.name if frame.pou else '?', line)
        if self.exc_stack:
            c = tm.and_(guard, tm.or_(*[c for _, c in conds]))
            flag = self.exc_stack[-1]
            flag.term = tm.or_(flag.term, c)
            self.ts.exceptions[where] = tm.or_(self.ts.exceptions.get(where, tm.false), c)
            return c
        ints = [c for k, c in conds if k == 'int']
        if ints:
            c = tm.and_(guard, tm.or_(*ints))
            self.ts.faults[where] = tm.or_(self.ts.faults.get(where, tm.false), c)
        return tm.false

    # ---------------------------------------------------------------- calls
    @staticmethod
    def _positional(args):
        return [a.value for a in args if a.name is None and not a.output]

    def _named(self, args, name):
        for a in args:
            if a.name is not None and not a.output and a.name.upper() == name:
                return a.value
        return None

    def call_expr(self, call, frame, g, outputs=True):
        tm = self.tm
        name = call.name.upper()
        en_e = self._named(call.args, 'EN')
        en = self.to_bool(self.ev(en_e, frame, g)) if en_e is not None else tm.true
        pou = self.program.pou(name)
        if pou is not None and pou.kind == 'FUNCTION':
            result = self.call_function(pou, call.args, frame, g, en)
        else:
            ins = [a.value for a in call.args
                   if not a.output and not (a.name and a.name.upper() == 'EN')]
            vals = self.adapt_literals(ins, [self.ev(x, frame, g) for x in ins])
            result = self.std_function(name, call.args, vals, frame, g)
            if not en.is_const or not en.val:
                result = tm.ite(en, result, tm.default(result.sort))
        if outputs:
            for a in call.args:
                if a.output and a.name and a.name.upper() == 'ENO':
                    self.write_var(frame, a.value, en, g)
                elif a.output and a.name and not (pou is not None and pou.kind == 'FUNCTION'):
                    # an output of a function whose code is not in the file
                    if a.name.upper() == 'OUT':
                        self.write_var(frame, a.value, tm.not_(result) if a.negated
                                       and result.sort.is_bool else result, g)
                    else:
                        self._free(self.resolve(frame, a.value.name)
                                   if isinstance(a.value, A.Var) else None, g)
        return result

    def _free(self, key, g):
        """The variable ``key`` takes any value."""
        if key in self.sorts:
            self.write(key, self.nondet(self.sorts[key]), g)

    def std_function(self, name, args, vals, frame, g):
        tm = self.tm
        if name in _ARITH_FUNCS:
            out = vals[0]
            for v in vals[1:]:
                out = self.arith(_ARITH_FUNCS[name], out, v)
            return out
        if name in _CMP_FUNCS:
            terms = []
            for x, y in zip(vals, vals[1:]):
                terms.append(getattr(tm, _CMP_FUNCS[name])(x, y))
            return tm.and_(*terms)
        if name in _BOOL_FUNCS:
            if all(v.sort.is_bool for v in vals):
                if name == 'NOT':
                    return tm.not_(vals[0])
                f = {'AND': tm.and_, 'OR': tm.or_}.get(name)
                if f:
                    return f(*vals)
                out = vals[0]
                for v in vals[1:]:
                    out = tm.xor(out, v)
                return out
            self.warn('bitwise %s on integers not modelled' % name)
            return self.nondet(vals[0].sort)
        if name == 'MOVE':
            return vals[0]
        if name == 'SEL':
            gv = self._arg_by(args, vals, 'G', 0)
            i0, i1 = self._arg_by(args, vals, 'IN0', 1), self._arg_by(args, vals, 'IN1', 2)
            i0, i1 = tm.unify(i0, i1, arith=True)
            return tm.ite(self.to_bool(gv), i1, i0)
        if name in ('MAX', 'MIN'):
            out = vals[0]
            for v in vals[1:]:
                out = tm.max_(out, v) if name == 'MAX' else tm.min_(out, v)
            return out
        if name == 'LIMIT':
            mn = self._arg_by(args, vals, 'MN', 0)
            x = self._arg_by(args, vals, 'IN', 1)
            mx = self._arg_by(args, vals, 'MX', 2)
            return tm.min_(tm.max_(x, mn), mx)
        if name == 'ABS':
            x = vals[0]
            return tm.ite(tm.lt(x, tm.const(0, x.sort)), tm.neg(x), x)
        if name == 'MUX':
            k = self._arg_by(args, vals, 'K', 0)
            ins = vals[1:]
            out = ins[-1]
            for i in range(len(ins) - 2, -1, -1):
                a, b = tm.unify(ins[i], out, arith=True)
                out = tm.ite(tm.eq(k, tm.const(i, k.sort)), a, b)
            return out
        if name in ('TRUNC',):
            return tm.cast(vals[0], I32)
        if '_TO_' in name:
            src, dst = name.split('_TO_', 1)
            s = iec_sort(dst)
            if s is not None:
                x = vals[0]
                if x.sort.is_float and s.is_int and src != 'TRUNC':
                    # REAL_TO_INT rounds to the nearest integer (halves away
                    # from zero); a REAL is widened first, so that x +- 0.5
                    # is exact (in single precision 8388609.0 + 0.5 rounds up)
                    if x.sort == F32:
                        x = tm.cast(x, F64)
                    half = tm.const(0.5, x.sort)
                    x = tm.ite(tm.lt(x, tm.const(0, x.sort)), tm.sub(x, half), tm.add(x, half))
                return tm.cast(x, s)
        if name.startswith('TRUNC_'):
            s = iec_sort(name[6:])
            if s is not None:
                return tm.cast(vals[0], s)
        if name in _FLOAT_FUNCS:
            self.warn('%s modelled as a free value' % name)
            return self.nondet(F64 if any(v.sort == F64 for v in vals) else F32)
        self.warn('unknown function %s modelled as a free value' % name)
        return self.nondet(vals[0].sort if vals else I32)

    def _arg_by(self, args, vals, name, pos):
        i = 0
        for a in args:
            if a.output or (a.name and a.name.upper() == 'EN'):
                continue
            if a.name is not None and a.name.upper() == name:
                return vals[i]
            i += 1
        return vals[pos] if pos < len(vals) else self.tm.false

    def call_function(self, pou, args, frame, g, en):
        tm = self.tm
        self.call_counter += 1
        if self.call_counter > 100000:
            raise RecursionError('function call limit exceeded')
        prefix = '%s.%s#%d' % (frame.prefix, pou.name.upper(), self.call_counter)
        names = {v.name.upper(): '%s.%s' % (prefix, v.name.upper()) for v in pou.vars}
        rkey = '%s.%s' % (prefix, pou.name.upper())
        names[pou.name.upper()] = rkey
        created = []
        for v in pou.vars:
            key = names[v.name.upper()]
            sort = iec_sort((v.type or '').upper())
            if sort is None:
                self.warn('unsupported local %s in function %s' % (v.name, pou.name))
                sort = I32
            self.sorts[key] = sort
            self.inits[key] = self._init_term(v, sort, names)
            self.env[key] = self.inits[key]
            created.append(key)
        rs = iec_sort((pou.return_type or '').upper()) or I32
        self.sorts[rkey] = rs
        self.inits[rkey] = tm.default(rs)
        self.env[rkey] = self.inits[rkey]
        created.append(rkey)
        for key in self._free_loop_variables(pou, names, prefix):
            self.sorts[key], self.inits[key] = I32, tm.default(I32)
            self.env[key] = self.nondet(I32, 'unk')
            created.append(key)
        inputs = [v for v in pou.vars if v.klass in (A.INPUT, A.INOUT)]
        pos = 0
        for a in args:
            if a.output or (a.name and a.name.upper() == 'EN'):
                continue
            if a.name is None:
                if pos < len(inputs):
                    self.env[names[inputs[pos].name.upper()]] = tm.cast(
                        self.ev(a.value, frame, g), self.sorts[names[inputs[pos].name.upper()]])
                pos += 1
            elif a.name.upper() in names:
                k = names[a.name.upper()]
                self.env[k] = tm.cast(self.ev(a.value, frame, g), self.sorts[k])
        fr = Frame(pou, prefix, names, tm)
        self.exec_block(pou.body, fr, tm.and_(g, en))
        result = self.env[rkey]
        for a in args:
            if a.output and a.name and a.name.upper() != 'ENO' and a.name.upper() in names:
                v = self.env[names[a.name.upper()]]
                self.write_var(frame, a.value, tm.not_(v) if a.negated else v, g)
        self._copy_back(pou, args, frame, lambda m: self.env[names[m]], g)
        for k in created:
            self.env.pop(k, None)
            self.sorts.pop(k, None)
            self.inits.pop(k, None)
        return result

    def call_fb(self, stmt, frame, g):
        """Invocation of a function block instance (user or standard)."""
        tm = self.tm
        key = self.resolve(frame, stmt.name)
        std = getattr(self, 'std_types', {}).get(key) if key else None
        user = None
        if key is not None and std is None:
            for prefix, pou in self.instances:
                if prefix == key:
                    user = pou
                    break
        if key is None or (std is None and user is None):
            # function called as a statement (result discarded)
            self.call_expr(A.Call(stmt.name, stmt.args), frame, g)
            return tm.true
        en_e = self._named(stmt.args, 'EN')
        en = self.to_bool(self.ev(en_e, frame, g)) if en_e is not None else tm.true
        gcall = tm.and_(g, en)
        if std is not None:
            inputs = [m for m in STD_FB_MEMBERS[std] if m not in ('Q', 'ET', 'CV', 'Q1', 'QU',
                                                                  'QD', 'CDT', 'BUSY')]
        else:
            inputs = [v.name.upper() for v in user.vars if v.klass in (A.INPUT, A.INOUT)]
        aliases = FB_INPUT_ALIASES.get(std, {})
        pos = 0
        for a in stmt.args:
            if a.output or (a.name and a.name.upper() == 'EN'):
                continue
            member = a.name.upper() if a.name is not None else (
                inputs[pos] if pos < len(inputs) else None)
            pos += a.name is None
            if member is None:
                continue
            mk = '%s.%s' % (key, aliases.get(member, member))
            if mk in self.sorts:
                self.write(mk, self.ev(a.value, frame, g), g)
            elif self._is_instance(mk):
                self._copy_instance(self._actual_instance(frame, a.value), mk, g, stmt.name)
            else:
                self.warn('unknown input %s of %s' % (member, stmt.name))
        self.flush_exceptions(frame, g, stmt.line)
        if '%s.EN' % key in self.sorts:
            self.write('%s.EN' % key, en, g)
        if '%s.ENO' % key in self.sorts:
            self.write('%s.ENO' % key, en, g)
        if std is not None:
            self.std_fb(std, key, gcall)
        else:
            names = self.frame_names[key]
            self.exec_block(user.body, Frame(user, key, names, tm), gcall)
            self._copy_back(user, stmt.args, frame,
                            lambda m: self.env['%s.%s' % (key, m)], g, key)
        for a in stmt.args:
            if a.output and a.name:
                mk = '%s.%s' % (key, a.name.upper())
                if mk in self.env:
                    v = self.env[mk]
                    self.write_var(frame, a.value, tm.not_(v) if a.negated else v, g)
        return gcall

    def _is_instance(self, key):
        """Whether ``key`` is a function block instance (its members have
        sorts, the instance itself has none)."""
        return key is not None and key not in self.sorts and (
            key in getattr(self, 'std_types', {}) or any(p == key for p, _ in self.instances))

    def _actual_instance(self, frame, e):
        key = self.resolve(frame, e.name) if isinstance(e, A.Var) else None
        return key if self._is_instance(key) else None

    def _copy_instance(self, src, dst, g, where):
        """A function block instance passed to a POU: all its members."""
        if src is None or dst is None:
            self.warn('a function block passed to %s is not declared in the file: its members '
                      'can hold any value' % where)
            for k in [k for k in self.sorts if dst is not None and k.startswith(dst + '.')]:
                self._free(k, g)
            return
        for k in [k for k in self.sorts if k.startswith(src + '.')]:
            other = dst + k[len(src):]
            if other in self.sorts:
                self.write(other, self.env.get(k, self.inits[k]), g)

    def _copy_back(self, pou, args, frame, value_of, g, prefix=None):
        """VAR_IN_OUT parameters are passed by reference: the value the POU
        leaves in them is written back to the actual argument."""
        params = [v for v in pou.vars if v.klass in (A.INPUT, A.INOUT)]
        inouts = {v.name.upper() for v in params if v.klass == A.INOUT}
        if not inouts:
            return
        pos = 0
        for a in args:
            if a.output or (a.name and a.name.upper() == 'EN'):
                continue
            name = a.name.upper() if a.name is not None else (
                params[pos].name.upper() if pos < len(params) else None)
            pos += a.name is None
            if name in inouts:
                formal = self.frame_names.get(prefix, {}).get(name) if prefix else None
                if formal is not None and self._is_instance(formal):
                    self._copy_instance(formal, self._actual_instance(frame, a.value), g, pou.name)
                elif isinstance(a.value, A.Var):
                    self.write_var(frame, a.value, value_of(name), g)
                else:
                    self.warn('VAR_IN_OUT %s of %s bound to an expression' % (name, pou.name))

    def std_fb(self, t, key, g):
        tm = self.tm
        m = lambda n: self.env['%s.%s' % (key, n)]            # noqa: E731

        def setm(n, v):
            self.write('%s.%s' % (key, n), v, g)

        if t in TIMER_FBS:
            if t == 'RTC':
                setm('Q', m('IN'))
                setm('CDT', tm.ite(m('IN'), self.nondet(I32, 'rtc'), m('CDT')))
                return
            IN, PT, ET, Q, prev = m('IN'), m('PT'), m('ET'), m('Q'), m('__PREV')
            pt, et = tm.cast(PT, I32), tm.cast(ET, I32)
            # saturating ET + dt, in 32 bits (TIME): in the reachable states
            # 0 <= ET <= PT, so PT - ET does not overflow
            zero = tm.const(0, I32)
            rem = tm.sub(pt, et)
            dt = m('__PEND')                        # time since the previous call
            acc = tm.ite(tm.or_(tm.lt(rem, zero), tm.ge(dt, rem)), pt, tm.add(et, dt))
            setm('__PEND', zero)
            if t in ('TON', 'TONR'):
                if t == 'TONR':
                    self.warn('TONR is modelled as TON: its elapsed time is not retained '
                              'and its R input is ignored')
                et2 = tm.ite(IN, tm.ite(prev, acc, zero), zero)
                q2 = tm.and_(IN, tm.ge(et2, pt))
            elif t == 'TOF':
                et2 = tm.ite(IN, zero, tm.ite(prev, zero, tm.ite(Q, acc, et)))
                q2 = tm.ite(IN, tm.true, tm.ite(prev, tm.lt(zero, pt),
                                                 tm.and_(Q, tm.lt(et2, pt))))
            else:   # TP
                rising = tm.and_(IN, tm.not_(prev))
                et2 = tm.ite(Q, acc, tm.ite(rising, zero, tm.ite(IN, et, zero)))
                q2 = tm.ite(Q, tm.lt(et2, pt), tm.and_(rising, tm.lt(zero, pt)))
            setm('ET', et2)
            setm('Q', q2)
            setm('__PREV', IN)
            return
        if t in COUNTER_FBS:
            base = t.split('_')[0]
            CV = m('CV')
            one = tm.const(1, CV.sort)
            w, sg = CV.sort.width, CV.sort.signed
            # IEC 61131-3: CV counts up only below PVmax, down only above
            # PVmin (the limits of its type), it does not wrap around
            cv_max = tm.const((1 << (w - 1)) - 1 if sg else (1 << w) - 1, CV.sort)
            cv_min = tm.const(-(1 << (w - 1)) if sg else 0, CV.sort)
            if base in ('CTU', 'CTUD'):
                cu_e = tm.and_(m('CU'), tm.not_(m('__PREV')))       # rising edge of CU
                cu_r = tm.and_(cu_e, tm.lt(CV, cv_max))
            if base in ('CTD', 'CTUD'):
                cd_e = tm.and_(m('CD'), tm.not_(m('__PREV2')))      # rising edge of CD
                cd_r = tm.and_(cd_e, tm.lt(cv_min, CV))
            if base == 'CTU':
                cv2 = tm.ite(m('R'), tm.const(0, CV.sort), tm.ite(cu_r, tm.add(CV, one), CV))
                setm('CV', cv2)
                setm('Q', tm.ge(cv2, m('PV')))
                setm('__PREV', m('CU'))
            elif base == 'CTD':
                cv2 = tm.ite(m('LD'), tm.cast(m('PV'), CV.sort), tm.ite(cd_r, tm.sub(CV, one), CV))
                setm('CV', cv2)
                setm('Q', tm.le(cv2, tm.const(0, CV.sort)))
                setm('__PREV2', m('CD'))
            else:
                cv2 = tm.ite(m('R'), tm.const(0, CV.sort), tm.ite(
                    m('LD'), tm.cast(m('PV'), CV.sort),
                    # two simultaneous edges leave CV unchanged, even at a limit
                    tm.ite(tm.and_(cu_r, tm.not_(cd_e)), tm.add(CV, one),
                           tm.ite(tm.and_(cd_r, tm.not_(cu_e)), tm.sub(CV, one), CV))))
                setm('CV', cv2)
                setm('QU', tm.ge(cv2, m('PV')))
                setm('QD', tm.le(cv2, tm.const(0, CV.sort)))
                setm('__PREV', m('CU'))
                setm('__PREV2', m('CD'))
            return
        if t == 'R_TRIG':
            setm('Q', tm.and_(m('CLK'), tm.not_(m('__PREV'))))
            setm('__PREV', m('CLK'))
            return
        if t == 'F_TRIG':
            # as matiec (OpenPLC): Q := NOT CLK AND M; M := CLK; with M
            # initially FALSE, so there is no pulse on the first scan
            setm('Q', tm.and_(tm.not_(m('CLK')), m('__PREV')))
            setm('__PREV', m('CLK'))
            return
        if t == 'SR':
            setm('Q1', tm.or_(m('S1'), tm.and_(tm.not_(m('R')), m('Q1'))))
            return
        if t == 'RS':
            setm('Q1', tm.and_(tm.not_(m('R1')), tm.or_(m('S'), m('Q1'))))
            return
        if t == 'SEMA':
            # IEC 61131-3: BUSY := X; IF CLAIM THEN X := 1 ELSIF RELEASE THEN X := 0
            x = m('__PREV')
            setm('BUSY', x)
            setm('__PREV', tm.ite(m('CLAIM'), tm.true, tm.ite(m('RELEASE'), tm.false, x)))
            return
        self.warn('standard FB %s not modelled' % t)

    # ------------------------------------------------------------- statements
    def _conditional_rung(self, s, frame):
        """The variable written by ``IF c THEN x := v; END_IF`` (an LD
        set/reset coil), if a requirement hooks it, else None."""
        if not self.assign_hooks or len(s.branches) != 1 or s.else_body:
            return None
        body = s.branches[0][1]
        if len(body) != 1 or not isinstance(body[0], A.Assign) \
                or not isinstance(body[0].target, A.Var):
            return None
        key = self.resolve(frame, body[0].target.name)
        return key if key in self.assign_hooks and key in self.env else None

    def active(self, frame, g):
        tm = self.tm
        flags = [frame.ret.term, self.hang.term]
        if frame.loops:
            flags.extend(f.term for f in frame.loops[-1])
        flags.extend(f.term for f in self.exc_stack)
        return tm.and_(g, tm.not_(tm.or_(*flags)))

    def exec_block(self, stmts, frame, g):
        for s in stmts:
            ga = self.active(frame, g)
            if ga.is_const and not ga.val:
                return
            self.exec_stmt(s, frame, ga)

    def exec_stmt(self, s, frame, g):
        # code location of the statement (function call numbers left out),
        # restored afterwards for the rest of the enclosing statement
        saved = self.site
        self.site = '%s:%d' % (re.sub(r'#\d+', '', frame.prefix), s.line)
        try:
            self._exec_stmt(s, frame, g)
        finally:
            self.site = saved

    def _exec_stmt(self, s, frame, g):
        tm = self.tm
        if isinstance(s, A.Assign):
            v = self.ev(s.value, frame, g)
            abort = self.flush_exceptions(frame, g, s.line)
            ge = tm.and_(g, tm.not_(abort))
            if self.assign_hooks and isinstance(s.target, A.Var):
                key = self.resolve(frame, s.target.name)
                for hook in self.assign_hooks.get(key, ()):
                    hook(ge, self.env[key], tm.cast(v, self.sorts[key]))
            self.write_var(frame, s.target, v, ge)
        elif isinstance(s, A.CallStmt):
            self.call_fb(s, frame, g)
            self.flush_exceptions(frame, g, s.line)
        elif isinstance(s, A.If):
            point = self._conditional_rung(s, frame)
            old = self.env[point] if point else None
            rem = g
            for cond, body in s.branches:
                c = self.to_bool(self.ev(cond, frame, rem))
                self.flush_exceptions(frame, rem, s.line)
                taken = tm.and_(self.active(frame, rem), c)
                self.exec_block(body, frame, taken)
                rem = tm.and_(rem, tm.not_(c))
            if s.else_body:
                self.exec_block(s.else_body, frame, self.active(frame, rem))
            if point:
                # a rung that writes one variable under a condition (an LD
                # set/reset coil) is a point of the requirements on that
                # variable also in the scans in which it writes nothing
                for hook in self.assign_hooks[point]:
                    hook(g, old, self.env[point])
        elif isinstance(s, A.Case):
            sel = self.ev(s.selector, frame, g)
            self.flush_exceptions(frame, g, s.line)
            rem = g
            for labels, body in s.cases:
                conds = []
                for lab in labels:
                    lo = self.ev(lab.low, frame, g)
                    if lab.high is None:
                        conds.append(tm.eq(sel, lo))
                    else:
                        hi = self.ev(lab.high, frame, g)
                        conds.append(tm.and_(tm.ge(sel, lo), tm.le(sel, hi)))
                c = tm.or_(*conds)
                self.exec_block(body, frame, tm.and_(self.active(frame, rem), c))
                rem = tm.and_(rem, tm.not_(c))
            if s.else_body:
                self.exec_block(s.else_body, frame, self.active(frame, rem))
        elif isinstance(s, (A.While, A.For, A.Repeat)):
            self.exec_loop(s, frame, g)
        elif isinstance(s, A.Try):
            flag = Flag(tm.false)
            body_g = g
            if self.faults == 'environment':
                fault = self.nondet(BOOL, 'fault')
                flag.term = tm.and_(g, fault)
                body_g = tm.and_(g, tm.not_(fault))
            self.exc_stack.append(flag)
            self.exec_block(s.body, frame, body_g)
            self.exc_stack.pop()
            exc = flag.term
            if s.catch_var:
                key = self.resolve(frame, s.catch_var)
                if key in self.sorts:
                    self.write(key, tm.const(1, self.sorts[key]), tm.and_(g, exc))
            self.exec_block(s.catch_body, frame, tm.and_(self.active(frame, g), exc))
            if s.finally_body:
                self.exec_block(s.finally_body, frame, self.active(frame, g))
        elif isinstance(s, (A.Exit, A.Continue)):
            if frame.loops:
                f = frame.loops[-1][0 if isinstance(s, A.Exit) else 1]
                f.term = tm.or_(f.term, g)
        elif isinstance(s, A.Return):
            frame.ret.term = tm.or_(frame.ret.term, g)
        elif isinstance(s, A.Empty):
            pass
        else:
            raise TypeError('cannot translate statement %r' % s)

    # ------------------------------------------------------------------ loops
    def loop_key(self, s, frame):
        k = self.loop_keys.get(id(s))
        if k is None:
            kind = type(s).__name__.upper()
            k = '%s:%s@%d' % (frame.pou.name, kind, s.line)
            self.loop_keys[id(s)] = k
            self.ts.loops[k] = {'pou': frame.pou.name, 'kind': kind, 'line': s.line}
        return k

    def exec_loop(self, s, frame, g):
        tm = self.tm
        key = self.loop_key(s, frame)
        brk, cont = Flag(tm.false), Flag(tm.false)
        frame.loops.append((brk, cont))
        saved_log = self.write_log
        self.write_log = set()
        bound = self.max_iter if self.concrete else self.unroll
        seen = {}
        if isinstance(s, A.For):
            start = self.ev(s.start, frame, g)
            end = self.ev(s.end, frame, g)
            step = self.ev(s.step, frame, g) if s.step is not None else None
            vkey = self.resolve(frame, s.var)
            self.write(vkey, start, g)
            vs = self.sorts.get(vkey, I32)
            step = tm.cast(step, vs) if step is not None else tm.const(1, vs)
            end = tm.cast(end, vs)

            def cond():
                v = self.env[vkey]
                return tm.ite(tm.ge(step, tm.const(0, vs)), tm.le(v, end), tm.ge(v, end))
        elif isinstance(s, A.While):
            def cond():
                return self.to_bool(self.ev(s.cond, frame, g))
        running = g
        iterations = 0
        result = 'terminated'
        hang = tm.false
        lasso = tm.false
        snaps = []
        while True:
            if isinstance(s, A.Repeat):
                g_iter = self.active(frame, running)
            else:
                c = cond()
                self.flush_exceptions(frame, running, s.line)
                g_iter = tm.and_(self.active(frame, running), c)
            if g_iter.is_const and not g_iter.val:
                break
            if not self.concrete and iterations <= self.lasso:
                # lasso: the loop is about to iterate again from a state it has
                # already visited -> it can never terminate
                for snap in snaps:
                    same = tm.and_(*[tm.eq(snap[k], self.env[k]) for k in sorted(self.write_log)
                                     if k in snap and k in self.env])
                    lasso = tm.or_(lasso, tm.and_(g_iter, same))
                snaps.append(dict(self.env))
            if iterations >= bound:
                hang = g_iter
                result = 'bound'
                break
            if self.concrete:
                snap = tuple((k, repr(self.env[k].val)) for k in sorted(self.write_log)
                             if k in self.env)
                if snap in seen:
                    hang = g_iter
                    result = 'infinite'
                    break
                seen[snap] = iterations
            self.iter_path.append(iterations)
            self.exec_block(s.body, frame, g_iter)
            self.iter_path.pop()
            cont.term = tm.false
            iterations += 1
            if isinstance(s, A.For):
                vkey = self.resolve(frame, s.var)
                self.write(vkey, tm.add(self.env[vkey], step), self.active(frame, g_iter))
            if isinstance(s, A.Repeat):
                u = self.to_bool(self.ev(s.until, frame, g_iter))
                self.flush_exceptions(frame, g_iter, s.line)
                running = tm.and_(g_iter, tm.not_(u))
            else:
                running = g_iter
        frame.loops.pop()
        self.write_log = saved_log if saved_log is None else saved_log | self.write_log
        if not (hang.is_const and not hang.val):
            self.ts.bounds[key] = tm.or_(self.ts.bounds.get(key, tm.false), hang)
        if not (lasso.is_const and not lasso.val):
            self.ts.lassos[key] = tm.or_(self.ts.lassos.get(key, tm.false), lasso)
            hang = tm.or_(hang, lasso)
        if not (hang.is_const and not hang.val):
            self.ts.hangs[key] = tm.or_(self.ts.hangs.get(key, tm.false), hang)
            self.hang.term = tm.or_(self.hang.term, hang)
        if self.concrete:
            st = self.loop_stats.setdefault(key, {'executions': 0, 'max_iterations': 0,
                                                  'result': 'terminated'})
            st['executions'] += 1
            st['max_iterations'] = max(st['max_iterations'], iterations)
            if result != 'terminated':
                st['result'] = result


def build_transition_system(program, unroll=4, roots=None, faults='environment'):
    ex = Executor(program, unroll=unroll, roots=roots, faults=faults)
    ts = ex.build()
    ts.executor = ex
    return ts


@dataclass
class ScanResult:
    inputs: dict
    state: dict
    values: dict
    hang: bool
    loops: dict
    exceptions: List[str]
    faults: List[str]


def simulate(program, steps, init_state=None, max_iter=100000, roots=None, faults='environment'):
    """Concrete execution of ``len(steps)`` scans; ``steps[k]`` maps input
    names (and nondeterministic choices such as ``__DT``) to values. The
    state at the beginning of the first scan is ``init_state`` (declared
    initial values for missing variables). Stops at the first scan that
    hangs."""
    ex = Executor(program, concrete=True, max_iter=max_iter, roots=roots, faults=faults)
    state = dict(init_state or {})
    results = []
    for inputs in steps:
        ex.ts.exceptions, ex.ts.faults = {}, {}
        ex.start_scan(state_values=state, input_values=inputs)
        start = {k: ex.env[k].val for k in ex.env if ex.kinds.get(k) == 'state'}
        ex.run_scan()
        values = {k: t.val for k, t in ex.env.items() if t.is_const}
        hang = bool(ex.hang.term.is_const and ex.hang.term.val)
        exc = [k for k, t in ex.ts.exceptions.items() if t.is_const and t.val]
        flt = [k for k, t in ex.ts.faults.items() if t.is_const and t.val]
        results.append(ScanResult(inputs=dict(inputs), state=start, values=values, hang=hang,
                                  loops=dict(ex.loop_stats), exceptions=exc, faults=flt))
        if hang:
            break
        state = {k: values[k] for k in values if ex.kinds.get(k) == 'state'}
    return results


__all__ = ['Executor', 'TransitionSystem', 'build_transition_system', 'simulate', 'ScanResult',
           'DT', 'coerce_value']
