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
from ..locations import AddressMap, Locations, configured_programs, direct_variable, reached
from ..stdlib import (STD_FB_MEMBERS, TIMER_FBS, COUNTER_FBS, FB_INPUT_ALIASES,
                      STANDARD_FUNCTIONS, ordered_inputs, std_inputs)
from ..st.parser import ELEMENTARY_TYPES
from .terms import (TermManager, BOOL, I32, I64, F32, F64, iec_sort, default_value,
                    coerce_value)

DT = '__DT'                 # time elapsed since the previous scan (ms)
DEFAULT_SCAN_MS = 20
KEPT = ('state', 'memory')  # kinds of variables that hold their value until the next scan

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


def _written_globals(pou, program):
    """Names (upper case) written by ``pou`` that are not its own locals."""
    return A.written_names(pou, program) - {v.name.upper() for v in pou.vars
                                            if v.klass not in (A.EXTERNAL, A.GLOBAL)}


def _in_order(variables):
    """The declarations, each after those that its initial value mentions."""
    by_name = {v.name.upper(): v for v in variables}
    out, seen = [], set()

    def mentioned(init):
        if isinstance(init, A.Const):
            members = init.value if isinstance(init.value, tuple) else ()
            return [n for _, value in members for n in mentioned(value)]
        return [n.upper() for n in A.expr_vars(init)] if init is not None else []

    def visit(v):
        if id(v) not in seen:
            seen.add(id(v))
            for n in mentioned(v.init):
                if n in by_name:
                    visit(by_name[n])
            out.append(v)
    for v in variables:
        visit(v)
    return out


def _read_names(pou):
    """Names (upper case) of the variables that the code of ``pou`` reads."""
    out = set()
    for s in A.walk_stmts(pou.body):
        exprs = [s.value] if isinstance(s, A.Assign) else A.stmt_exprs(s)
        written = [a.value for e in exprs for c in A.walk_expr(e) if isinstance(c, A.Call)
                   for a in c.args if a.output]
        if isinstance(s, A.CallStmt):
            written += [a.value for a in s.args if a.output]
        for e in exprs:
            out.update(x.name.split('.')[0].upper() for x in A.walk_expr(e)
                       if isinstance(x, A.Var) and not any(x is w for w in written))
    return out


class Flag:
    __slots__ = ('term',)

    def __init__(self, term):
        self.term = term


class Frame:
    def __init__(self, pou, prefix, names, tm, path=''):
        self.pou = pou
        self.prefix = prefix
        self.names = names
        self.path = path         # '@' and the site of the call, for code with many callers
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


def _first_values(program, name):
    """The initial values of every instance of the function block ``name``
    (upper case) in the program, as ``{'.member': value}``."""
    known, configured = program.first_values, configured_programs(program)
    # those that run; without any, those in the POUs that never run
    for roots in (configured, program.pous):
        if name in known or not roots:
            continue
        whole = Executor(program, roots=[p.name for p in roots], survey=True)
        found = {}
        for prefix, pou in whole.instances:
            # in a library, a POU itself stands for an instance in another file
            if prefix != pou.name.upper() or not configured:
                found.setdefault(pou.name.upper(), []).append(
                    {k[len(prefix):]: whole.inits[k].val for k in whole._members(prefix)})
        for block, values in found.items():
            known.setdefault(block, values)
    return known.setdefault(name, [])


class Executor:
    """Symbolic (``concrete=False``) or concrete execution of scan cycles."""

    def __init__(self, program, unroll=4, concrete=False, max_iter=100000, roots=None,
                 tm=None, lasso=2, faults='environment', memory='environment', survey=False):
        self.program = program
        self.survey = survey                      # only the declarations, for _first_values
        self.tm = tm or TermManager()
        self.unroll = max(unroll, lasso)
        self.lasso = lasso
        if faults not in ('environment', 'code'):
            raise ValueError("faults must be 'environment' or 'code'")
        # 'environment': besides the exceptions raised by the code (division
        # by zero, ...), a __TRY body can be aborted at any scan by a runtime
        # fault (I/O, memory, watchdog): a nondeterministic input per __TRY
        self.faults = faults
        if memory not in ('environment', 'program'):
            raise ValueError("memory must be 'environment' or 'program'")
        # 'environment': an external client (Modbus, an HMI) can overwrite at
        # any scan the %M memory that the program writes; 'program': it cannot
        self.memory = memory
        self.concrete = concrete
        self.max_iter = max_iter
        self.ts = TransitionSystem(self.tm, unroll=self.unroll)
        self.sorts = {}
        self.kinds = {}                           # key -> state | input | memory | temp
        self.inits = {}
        self.env = {}
        self.instances = []                       # (prefix, pou)
        self.global_keys = {}
        self.site = ''
        self.site_counts = {}
        self.ordinals = {}                        # see _site
        self.calls_of = {}
        self.calls_here = 0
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
        gvars = prog.shared_vars()
        configured = configured_programs(prog)
        whole = roots is None
        if whole:                       # a program with two instances is modelled once
            roots = prog.root_programs()
        else:
            roots = [prog.pou(r) if isinstance(r, str) else r for r in roots]
            roots = [r for r in roots if r is not None]
        blocks = {p.name.upper() for p in prog.pous if p.kind == 'FUNCTION_BLOCK'}
        inside = reached(prog, roots)
        self.locations = Locations(prog, roots)
        self.located = []               # (declaration, key) of the variables with an address
        # types of the blocks that a call can reach under another name
        self.passed = {(v.type or '').upper() for p in prog.pous for v in p.vars_of(A.INOUT)}
        self.links = {}                 # key -> [(key at the same address, same variable)]
        self.names_of = {}              # key -> the first name of the same input or memory
        self.variants = []              # initial values of the instances of a block
        # what also runs outside of the model: the globals that it writes can
        # hold any value at every scan
        many = [r for r in roots if r.kind != 'FUNCTION' and self.locations.count(r.name.upper()) > 1]
        if not configured:                          # a library
            many = prog.pous
        self.elsewhere = reached(prog, many) | reached(
            prog, configured, stop={r.name.upper() for r in roots})
        for p in roots if whole else ():
            if configured.count(p) > 1:
                self.warn('program %s has %d instances: one is in the model, and the global '
                          'variables that it writes can hold any value at every scan'
                          % (p.name, configured.count(p)))
        self.outside = set()
        for pou in prog.pous:
            if pou.name.upper() in self.elsewhere:
                self.outside |= _written_globals(pou, prog)
        # all the names first, then the variables and the blocks that use them
        for v in gvars:
            self.global_keys[v.name.upper()] = 'G.' + v.name.upper()
        elsewhere = {}                  # declared in another file (the parser says so)
        for pou in prog.pous:
            for v in pou.vars_of(A.EXTERNAL) if pou.name.upper() in inside else ():
                if v.name.upper() not in self.global_keys:
                    self.global_keys[v.name.upper()] = 'G.' + v.name.upper()
                    elsewhere[v.name.upper()] = v
        for v in _in_order([v for v in gvars if (v.type or '').upper() not in blocks]) + _in_order(
                [v for v in gvars if (v.type or '').upper() in blocks]):
            key = 'G.' + v.name.upper()
            kind = self._kind(v, key)
            self._declare(key, v, 'input' if v.name.upper() in self.outside else kind, None)
        for name, v in elsewhere.items():
            # one variable for all the POUs, with any value at every scan
            self._declare('G.' + name, v, 'input', None)
        self.roots = []
        for r in roots:                 # a name declared twice is one program: the first
            if r.name.upper() not in [p.name.upper() for p in self.roots]:
                self.roots.append(r)
        for p in self.roots:
            self.ts.roots.append(p.name)
            self._declare_instance(p, p.name.upper(), program=True)
            if p.kind == 'FUNCTION_BLOCK' and not self.survey:
                self._declared_values(p)
        self._link_addresses(set().union(*(_read_names(p) for p in prog.pous
                                           if p.name.upper() in inside)))

    def _members(self, key):
        """The keys of the variables of the block instance ``key``."""
        return [k for k in self.sorts if k.startswith(key + '.')]

    # ------------------------------------------------------------- addresses
    def _kind(self, decl, key):
        """How the value of a variable reaches the next scan. One without an
        address keeps it. The value of ``%I`` and of a location that the
        program never writes comes from outside; an external client (Modbus,
        an HMI) can also overwrite the ``%M`` memory that the program writes."""
        loc = (decl.location or '').upper()
        if not loc:
            return 'state'
        self.located.append((decl, key))
        if loc.startswith('%I'):
            return 'input'
        writers = self.locations.writers(decl)
        if not writers or any(w.owner in self.elsewhere or w.owner is None
                              and w.decl.name.upper() in self.outside for w in writers):
            return 'input'
        return 'memory' if loc.startswith('%M') and self.memory == 'environment' else 'state'

    def _link_addresses(self, read):
        """Fills ``self.links``, and reports the addresses whose value is not
        exact. ``read``: names of the variables that the model reads."""
        self.addresses = AddressMap()
        for item in self.located:
            self.addresses.add(item[0], item)
        for item in self.located:
            decl, key = item
            found = [(x[1], same and self.sorts.get(x[1]) == self.sorts.get(key))
                     for x, same in self.addresses.find(decl) if x[1] != key and x[1] in self.sorts]
            if key not in self.sorts or not found:
                continue
            self.links[key] = found
            if self.kinds[key] != 'state':
                continue
            for other, same in found:
                if not same:
                    self.warn('%s and %s share memory (%s): after a write to one, the other can '
                              'hold any value' % (*sorted((key, other)), decl.location))
                a, b = self.inits[key], self.inits[other]
                if a.val != b.val if same else a.val or b.val:
                    self.warn('%s has different initial values under its names: it can hold any '
                              'value at every scan' % decl.location)
                    self.kinds[key] = 'input'
        order = {key: i for i, key in enumerate(self.sorts)}
        for key, found in self.links.items():
            first = min([key] + [k for k, same in found if same and self.kinds[k] == self.kinds[key]],
                        key=order.get)
            if first != key and self.kinds[key] in ('input', 'memory'):
                self.names_of[key] = first
        for item in self.located:
            decl, key = item
            if decl.name.upper() in read and decl.location.upper().startswith('%Q'):
                near = {w.decl.location.upper() for w, _ in self.locations.all_sizes.find(decl)} - {
                    w.decl.location.upper() for w in self.locations.writers(decl)}
                if near:
                    self.warn('%s and %s are separate memories, as in OpenPLC: where they overlap '
                              '(CODESYS) the value of %s is not exact'
                              % (decl.location, ', '.join(sorted(near)), key))
        used = sorted({'%s (%s)' % (v.location.upper(), v.name) for v, key in self.located
                       if self.kinds.get(key) == 'memory' and v.name.upper() in read})
        if used:
            self.warn('memory that the program uses and an external client (Modbus, HMI) can '
                      'overwrite: %s. It can hold any value at every scan; with --memory-model '
                      'program it keeps the value that the program writes' % ', '.join(used))

    # -------------------------------------------------------- initial values
    def _declared_values(self, pou):
        """A function block modelled on its own starts with the initial values
        that the declarations of its instances give it. When they differ, the
        input ``__INSTANCE`` chooses the instance in the first scan."""
        declared = [v for p in self.program.pous for v in p.vars] + self.program.shared_vars()
        if not any(isinstance(v.init, A.Const) and isinstance(v.init.value, tuple) for v in declared):
            return                      # all the instances start with the values of the block
        prefix = pou.name.upper()
        members = [k for k in self._members(prefix) if self.kinds[k] == 'state']
        variants = []
        for values in _first_values(self.program, prefix):
            x = {k: self.tm.const(values[k[len(prefix):]], self.sorts[k]) for k in members
                 if k[len(prefix):] in values}
            if x not in variants:
                variants.append(x)
        if variants:
            self.inits.update(variants[0])
        self.variants = [{k: v for k, v in x.items() if any(v is not y.get(k) for y in variants)}
                         for x in variants]
        if len(variants) > 1 and any(self.variants):
            for key, sort, kind, init in (('__FIRST', BOOL, 'state', self.tm.true),
                                          ('__INSTANCE', I32, 'input', self.tm.const(0, I32))):
                self.sorts[key], self.kinds[key], self.inits[key] = sort, kind, init
        else:
            self.variants = []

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
        fb = self.program.pou(t)
        if t in STD_FB_MEMBERS or fb is not None and fb.kind == 'FUNCTION_BLOCK':
            if t in STD_FB_MEMBERS:
                self._declare_std_fb(key, t)
            else:
                self._declare_instance(fb, key)
            self._init_members(key, decl.init, names)
            if kind == 'input':                     # other code calls it, or can write it
                self.kinds.update((k, kind) for k in self._members(key))
            return
        self.warn('unsupported type %s of %s: modelled as a free 32-bit integer' % (t, key))
        self.sorts[key] = I32
        self.kinds[key] = 'input'
        self.inits[key] = self.tm.default(I32)

    def _init_members(self, key, init, names):
        """The initial values that a declaration gives to the variables of a
        function block instance: ``t1 : TON := (PT := T#5s)``."""
        if init is None:
            return
        if not (isinstance(init, A.Const) and isinstance(init.value, tuple)):
            self.warn('initial value %s of the function block %s ignored' % (init, key))
            return
        aliases = FB_INPUT_ALIASES.get(getattr(self, 'std_types', {}).get(key), {})
        for name, value in init.value:
            member = '%s.%s' % (key, aliases.get(name.upper(), name.upper()))
            if member in self.sorts:
                self.inits[member] = self._init_term(
                    A.VarDecl(member, '', A.LOCAL, init=value), self.sorts[member], names)
            elif self._is_instance(member):
                self._init_members(member, value, names)
            else:
                self.warn('initial value of %s ignored: %s has no such variable'
                          % (member, key))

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
            if v.klass in (A.EXTERNAL, A.GLOBAL) and v.name.upper() in self.global_keys:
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
        for v in _in_order(pou.vars):
            if v.klass in (A.EXTERNAL, A.GLOBAL) and v.name.upper() in self.global_keys:
                continue
            key = names[v.name.upper()]
            if v.klass == A.TEMP or (is_function and v.klass not in (A.INPUT, A.INOUT)):
                kind = 'temp'
            elif program and v.klass in (A.INPUT, A.INOUT) and not (
                    v.location and pou.kind == 'PROGRAM'):
                kind = 'input'                  # what the caller gives
                if v.location:
                    self.located.append((v, key))
            else:
                kind = self._kind(v, key)
            self._declare(key, v, kind, names)
            if v.klass == A.TEMP and self._is_instance(key):
                located = {k for _, k in self.located}
                for k in self._members(key):
                    if self.kinds[k] == 'state' and k not in located:
                        self.kinds[k] = 'temp'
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
            if key in self.names_of:
                self.env[key] = self.env[self.names_of[key]]
            elif kind == 'temp':
                self.env[key] = self.inits[key]
            elif self.concrete:
                # a memory location keeps its value unless the inputs of the
                # scan give another one
                self.env[key] = self.inits[key]
                for src, kinds in ((self.concrete_inputs, ('input', 'memory')),
                                   (state_values, ('state', 'memory'))):
                    if kind in kinds and src is not None and key in src:
                        self.env[key] = tm.const(src[key], sort)
                        break
            else:
                sym = tm.sym(key, sort)
                self.env[key] = sym
                if kind == 'state':
                    self.ts.states[key] = (sym, self.inits[key])
                else:
                    self.ts.inputs[key] = sym
        if self.variants:               # see _declared_values
            for i, variant in enumerate(self.variants[1:], 1):
                chosen = tm.and_(self.env['__FIRST'],
                                 tm.eq(self.env['__INSTANCE'], tm.const(i, I32)))
                for key, value in variant.items():
                    self.env[key] = tm.ite(chosen, value, self.env[key])
            self.env['__FIRST'] = tm.false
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
        value = self.tm.cast(value, sort)
        self.env[key] = self.tm.ite(guard, value, old)
        if self.write_log is not None:
            self.write_log.add(key)
        self._write_others(self.links.get(key, ()), value, guard)

    def _write_others(self, links, value, guard):
        """A write to an address changes all the variables at that address."""
        done = {}                       # the names of one address get the same value
        for other, same in links:
            new = value if same else done.get(other)
            if new is None:
                new = self.nondet(self.sorts[other], 'mem')
                done.update((k, new) for k, same in self.links.get(other, ()) if same)
            self.env[other] = self.tm.ite(guard, new, self.env.get(other, self.inits[other]))
            if self.write_log is not None:
                self.write_log.add(other)

    def write_var(self, frame, target, value, guard):
        if isinstance(target, A.Var):
            key = self.resolve(frame, target.name)
            if key is not None:
                self.write(key, value, guard)
                return
            if not target.name.startswith('%'):
                self.warn('assignment to unknown variable %s ignored' % target.name)
                return
            self.warn('%s used as a variable: when it is read it can hold any value' % target.name)
            others = [(k, same) for (_, k), same in self.addresses.find(
                direct_variable(target.name)) if k in self.sorts]
            for k, same in others:
                s, x = self.sorts[k], value.sort
                if same and (s == x or not s.is_float and not x.is_float and s.is_bool == x.is_bool):
                    self.write(k, value, guard)         # and the other names of the address
                    return
            self._write_others([(k, False) for k, _ in others], None, guard)
            return
        self.warn('assignment to %s (arrays/structures) not modelled' % target)
        while isinstance(target, A.Index):
            target = target.base
        if isinstance(target, A.Var):
            self._write_others([(k, False) for k, _ in self.links.get(
                self.resolve(frame, target.name), ())], None, guard)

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
            ins = ordered_inputs(name, call.args)
            given = [x for x in ins if x is not None]
            vals = self.adapt_literals(given, [self.ev(x, frame, g) for x in given])
            if len(given) < len(ins):
                vals = self._missing_inputs(name, ins, vals)
            result = self.std_function(name, vals)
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

    def _missing_inputs(self, name, ins, vals):
        """``vals`` with the initial value of the type for the inputs of a
        standard function that the call leaves out."""
        self.warn('a call of %s leaves out an input: modelled as 0' % name)
        rest = iter(vals)
        vals = [None if x is None else next(rest) for x in ins]
        selector = {'SEL': BOOL, 'MUX': I32}.get(name)      # its type is not that of the others
        sort = next((v.sort for v in vals[1 if selector else 0:] if v is not None), I32)
        return [v if v is not None else self.tm.default(selector if selector and not i else sort)
                for i, v in enumerate(vals)]

    def _free(self, key, g):
        """The variable ``key`` takes any value."""
        if key in self.sorts:
            self.write(key, self.nondet(self.sorts[key]), g)

    def std_function(self, name, vals):
        """The result of the standard function ``name`` for the values of its
        inputs, in the order of its parameters."""
        tm = self.tm
        if not vals or name == 'MUX' and len(vals) < 2:
            self.warn('function %s called without inputs modelled as a free value' % name)
            return self.nondet(I32)

        def arg(pos):
            return vals[pos] if pos < len(vals) else tm.false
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
            i0, i1 = tm.unify(arg(1), arg(2), arith=True)
            return tm.ite(self.to_bool(arg(0)), i1, i0)
        if name in ('MAX', 'MIN'):
            out = vals[0]
            for v in vals[1:]:
                out = tm.max_(out, v) if name == 'MAX' else tm.min_(out, v)
            return out
        if name == 'LIMIT':
            return tm.min_(tm.max_(arg(1), arg(0)), arg(2))
        if name == 'ABS':
            x = vals[0]
            return tm.ite(tm.lt(x, tm.const(0, x.sort)), tm.neg(x), x)
        if name == 'MUX':
            k, ins = vals[0], vals[1:]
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
                    # as matiec (OpenPLC): to the nearest integer, a half to
                    # the even one, and a negative number to 0 in an unsigned type
                    x = tm.rint(x)
                    if not s.signed:
                        zero = tm.const(0, x.sort)
                        x = tm.ite(tm.lt(x, zero), zero, x)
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

    def call_function(self, pou, args, frame, g, en):
        tm = self.tm
        self.call_counter += 1
        if self.call_counter > 100000:
            raise RecursionError('function call limit exceeded')
        prefix = '%s.%s#%d' % (frame.prefix, pou.name.upper(), self.call_counter)
        names = {v.name.upper(): '%s.%s' % (prefix, v.name.upper()) for v in pou.vars}
        shared = {v.name.upper(): self.global_keys[v.name.upper()] for v in pou.vars
                  if v.klass in (A.EXTERNAL, A.GLOBAL) and v.name.upper() in self.global_keys}
        names.update(shared)
        rkey = '%s.%s' % (prefix, pou.name.upper())
        names[pou.name.upper()] = rkey
        created = []
        for v in _in_order(pou.vars):
            if v.name.upper() in shared:
                continue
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
        self._by_reference(pou, args, frame, names)
        self.calls_here += 1
        path = '%s/%d' % (self.site, self.calls_here) if self.calls_here > 1 else self.site
        fr = Frame(pou, prefix, names, tm,
                   '@' + path if frame.path or self._calls(pou.name) > 1 else '')
        pending, self.dz = self.dz, []      # errors of the caller, not of the code called
        self.exec_block(pou.body, fr, tm.and_(g, en))
        self.dz = pending + self.dz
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
            inputs = std_inputs(std)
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
            for v in user.vars:             # the temporaries start anew at every call
                if v.klass == A.TEMP:
                    k = names[v.name.upper()]
                    for m in [k] if k in self.sorts else self._members(k):
                        if self.kinds[m] == 'temp':
                            self.write(m, self.inits[m], gcall)
            names = dict(names)
            shared = self._by_reference(user, stmt.args, frame, names)
            path = '@' + self.site if frame.path or user.name.upper() in self.passed \
                or self._calls(stmt.name) > 1 else ''
            self.exec_block(user.body, Frame(user, key, names, tm, path), gcall)
            for formal, actual in shared:
                if formal in self.sorts:
                    self.write(formal, self.env[actual], gcall)
                else:
                    self._copy_instance(actual, formal, gcall, stmt.name)
            self._copy_back(user, stmt.args, frame,
                            lambda m: self.env['%s.%s' % (key, m)], g, key)
        for a in stmt.args:
            if a.output and a.name:
                mk = '%s.%s' % (key, a.name.upper())
                if mk in self.env:
                    v = self.env[mk]
                    self.write_var(frame, a.value, tm.not_(v) if a.negated else v, g)
        return gcall

    def _by_reference(self, pou, args, frame, names):
        """Changes ``names``, the keys of the variables of ``pou``, for a call:
        a VAR_IN_OUT parameter is another name of the variable that it gets
        (the code can also reach it as a global one, by its address, through
        its block or as another parameter). A value of another type is
        copied, and copied back at the end. An element of an array or a member
        of a structure is not modelled: if two parameters get it, they are one
        variable. With ``a[k]`` (or ``p^``) twice and a function in the
        arguments, which may change ``k``, this is not known: they are two, and
        the program is not BENIGN. Returns ``[(parameter, variable)]``."""
        out, elements = [], {}
        # (in the text: ``a[f(k)].m`` is one name for the parser)
        calls = any(not self._is_standard(f) for a in args for f in re.findall(r'([\w.]+)\(', str(a.value)))
        for param, value in A.in_out_arguments(pou, args):
            name, formal = param.name.upper(), names[param.name.upper()]
            actual = self.resolve(frame, value.name) if isinstance(value, A.Var) else None
            if actual is None and isinstance(value, A.Var) and value.name.startswith('%'):
                actual = next((k for (_, k), same in self.addresses.find(direct_variable(value.name))
                               if same and k in self.sorts and self.sorts[k] == self.sorts.get(formal)), None)
            if isinstance(value, (A.Var, A.Index)) and actual not in self.sorts \
                    and not self._is_instance(actual):
                element = str(value).upper()
                actual = elements.setdefault(element, formal)
                if actual != formal and calls and re.search(r'\[[^]]*[A-Z_]|\^', element):
                    self.warn(A.Omitted('%s gets %s twice, and a function in the arguments may change '
                                        'which variable it is' % (pou.name, value)))
                    actual = None
            if actual is None:
                continue
            types = getattr(self, 'std_types', {})
            blocks = {p: fb.name for p, fb in self.instances}
            if actual in self.sorts and self.sorts[actual] == self.sorts.get(formal) or (
                    self._is_instance(actual) and self._is_instance(formal)
                    and types.get(actual) == types.get(formal)
                    and blocks.get(actual) == blocks.get(formal)):
                names[name] = actual
                out.append((formal, actual))
        return out

    def _is_standard(self, function):
        """Whether ``function`` only computes a value, as ``ABS`` and
        ``INT_TO_REAL``."""
        name = function.upper()
        source, _, target = name.rpartition('TO_')
        return self.program.pou(name) is None and (
            name in STANDARD_FUNCTIONS or target in ELEMENTARY_TYPES
            and (not source or source.endswith('_') and source[:-1] in ELEMENTARY_TYPES))

    def _calls(self, name):
        """How many calls of ``name`` (a function or an instance) the program
        has; a member of another instance counts as many."""
        if not self.calls_of:
            for p in self.program.pous:
                for n in A.called_names(p):
                    n = A.plain_name(n).upper().split('.')[-1]
                    self.calls_of[n] = self.calls_of.get(n, 0) + 1
        return self.calls_of.get(A.plain_name(name).upper().split('.')[-1], 0)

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
            self.warn('the function block given to %s is not declared in the file: its members '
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
        # restored afterwards for the rest of the enclosing statement
        saved = self.site, self.calls_here
        self.site, self.calls_here = self._site(s, frame), 0
        try:
            self._exec_stmt(s, frame, g)
        finally:
            self.site, self.calls_here = saved

    def _site(self, s, frame):
        """The code location of a statement (function call numbers left out):
        a simulation, that skips the branches not taken, must give the same
        one. Statements on the same line are numbered."""
        known = self.ordinals.get(id(frame.pou))
        if known is None:
            known, lines = self.ordinals.setdefault(id(frame.pou), {}), {}
            for x in A.walk_stmts(frame.pou.body):
                known[id(x)] = lines[x.line] = lines.get(x.line, 0) + 1
        n = known.get(id(s), 1)
        return '%s:%d%s%s' % (re.sub(r'#\d+', '', frame.prefix), s.line,
                              ';%d' % n if n > 1 else '', frame.path)

    def _exec_stmt(self, s, frame, g):
        tm = self.tm
        if isinstance(s, A.Assign) and self._actual_instance(frame, s.target) is not None:
            self._copy_instance(self._actual_instance(frame, s.value),
                                self._actual_instance(frame, s.target), g, s.target.name)
        elif isinstance(s, A.Assign):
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


def build_transition_system(program, unroll=4, roots=None, faults='environment',
                            memory='environment'):
    ex = Executor(program, unroll=unroll, roots=roots, faults=faults, memory=memory)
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
        start = {k: ex.env[k].val for k in ex.env if ex.kinds.get(k) in KEPT}
        ex.run_scan()
        values = {k: t.val for k, t in ex.env.items() if t.is_const}
        hang = bool(ex.hang.term.is_const and ex.hang.term.val)
        exc = [k for k, t in ex.ts.exceptions.items() if t.is_const and t.val]
        flt = [k for k, t in ex.ts.faults.items() if t.is_const and t.val]
        results.append(ScanResult(inputs=dict(inputs), state=start, values=values, hang=hang,
                                  loops=dict(ex.loop_stats), exceptions=exc, faults=flt))
        if hang:
            break
        state = {k: values[k] for k in values if ex.kinds.get(k) in KEPT}
    return results


__all__ = ['Executor', 'TransitionSystem', 'build_transition_system', 'simulate', 'ScanResult',
           'DT', 'coerce_value']
