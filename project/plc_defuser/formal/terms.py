"""
Hash-consed term language for the formal model.

Terms are built by :class:`TermManager`, which folds constants with the exact
machine semantics of the PLC runtime (two's complement integers of the
declared width, IEEE single/double precision for REAL/LREAL, truncating
integer division, division by zero yielding 0) and performs light
simplifications. The same terms are evaluated concretely by the simulator
and translated to Z3 or Intrepid by the back ends, so all three agree on the
semantics.
"""

import math
import struct


class Sort:
    __slots__ = ('kind', 'width', 'signed')

    def __init__(self, kind, width=1, signed=True):
        self.kind, self.width, self.signed = kind, width, signed

    def __eq__(self, other):
        return isinstance(other, Sort) and (self.kind, self.width, self.signed) == \
            (other.kind, other.width, other.signed)

    def __hash__(self):
        return hash((self.kind, self.width, self.signed))

    def __repr__(self):
        if self.kind == 'B':
            return 'BOOL'
        if self.kind == 'F':
            return 'F%d' % self.width
        return '%s%d' % ('I' if self.signed else 'U', self.width)

    @property
    def is_bool(self):
        return self.kind == 'B'

    @property
    def is_int(self):
        return self.kind == 'I'

    @property
    def is_float(self):
        return self.kind == 'F'


BOOL = Sort('B')
F32, F64 = Sort('F', 32), Sort('F', 64)
I8, I16, I32, I64 = (Sort('I', w, True) for w in (8, 16, 32, 64))
U8, U16, U32, U64 = (Sort('I', w, False) for w in (8, 16, 32, 64))

IEC_SORTS = {
    'BOOL': BOOL, 'SINT': I8, 'INT': I16, 'DINT': I32, 'LINT': I64,
    'USINT': U8, 'UINT': U16, 'UDINT': U32, 'ULINT': U64,
    'BYTE': U8, 'WORD': U16, 'DWORD': U32, 'LWORD': U64,
    'REAL': F32, 'LREAL': F64,
    # time values are represented in milliseconds
    'TIME': I32, 'LTIME': I64, 'DATE': I32, 'TOD': I32, 'TIME_OF_DAY': I32,
    'DT': I32, 'DATE_AND_TIME': I32,
}


def iec_sort(type_name):
    if type_name is None:
        return None
    return IEC_SORTS.get(type_name.upper())


def wrap(v, sort):
    w = sort.width
    v &= (1 << w) - 1
    if sort.signed and v >= 1 << (w - 1):
        v -= 1 << w
    return v


def f32(x):
    try:
        return struct.unpack('f', struct.pack('f', x))[0]
    except OverflowError:
        return math.copysign(math.inf, x)


def round_float(x, sort):
    return f32(x) if sort.width == 32 else float(x)


def default_value(sort):
    if sort.is_bool:
        return False
    if sort.is_float:
        return 0.0
    return 0


def coerce_value(v, sort):
    """Converts a Python value to the canonical representation of ``sort``."""
    if sort.is_bool:
        return bool(v)
    if sort.is_float:
        return round_float(float(v), sort)
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return 0
        v = int(v)                     # truncation toward zero
    return wrap(int(v), sort)


class Term:
    __slots__ = ('op', 'args', 'sort', 'val', 'tid', '__weakref__')

    def __init__(self, op, args, sort, val, tid):
        self.op, self.args, self.sort, self.val, self.tid = op, args, sort, val, tid

    @property
    def is_const(self):
        return self.op == 'const'

    def __repr__(self):
        return to_str(self)

    def __hash__(self):
        return self.tid

    def __eq__(self, other):
        return self is other


class TermManager:
    """Creates terms; structurally equal terms are the same object."""

    def __init__(self):
        self.table = {}
        self.syms = {}
        self.true = self._mk('const', (), BOOL, True)
        self.false = self._mk('const', (), BOOL, False)

    def _mk(self, op, args, sort, val=None):
        # -0.0 == 0.0 in Python: the sign keeps the two float constants apart
        sign = math.copysign(1.0, val) if isinstance(val, float) else None
        key = (op, tuple(a.tid for a in args), sort, val, sign)
        t = self.table.get(key)
        if t is None:
            t = Term(op, tuple(args), sort, val, len(self.table))
            self.table[key] = t
        return t

    # ---------------------------------------------------------------- leaves
    def const(self, value, sort):
        return self._mk('const', (), sort, coerce_value(value, sort))

    def bool(self, b):
        return self.true if b else self.false

    def sym(self, name, sort):
        t = self.syms.get(name)
        if t is not None:
            if t.sort != sort:
                raise TypeError('symbol %s redeclared with sort %r (was %r)' % (name, sort, t.sort))
            return t
        t = self._mk('sym', (), sort, name)
        self.syms[name] = t
        return t

    def default(self, sort):
        return self.const(default_value(sort), sort)

    # --------------------------------------------------------------- boolean
    def not_(self, a):
        if a.is_const:
            return self.bool(not a.val)
        if a.op == 'not':
            return a.args[0]
        return self._mk('not', (a,), BOOL)

    def and_(self, *xs):
        out = self.true
        for x in xs:
            out = self._and2(out, x)
        return out

    def _and2(self, a, b):
        if a.is_const:
            return b if a.val else self.false
        if b.is_const:
            return a if b.val else self.false
        if a is b:
            return a
        if (a.op == 'not' and a.args[0] is b) or (b.op == 'not' and b.args[0] is a):
            return self.false
        if a.tid > b.tid:
            a, b = b, a
        return self._mk('and', (a, b), BOOL)

    def or_(self, *xs):
        out = self.false
        for x in xs:
            out = self._or2(out, x)
        return out

    def _or2(self, a, b):
        if a.is_const:
            return self.true if a.val else b
        if b.is_const:
            return self.true if b.val else a
        if a is b:
            return a
        if (a.op == 'not' and a.args[0] is b) or (b.op == 'not' and b.args[0] is a):
            return self.true
        if a.tid > b.tid:
            a, b = b, a
        return self._mk('or', (a, b), BOOL)

    def xor(self, a, b):
        if a.is_const and b.is_const:
            return self.bool(a.val != b.val)
        if a.is_const:
            return self.not_(b) if a.val else b
        if b.is_const:
            return self.not_(a) if b.val else a
        if a is b:
            return self.false
        return self._mk('xor', (a, b), BOOL)

    def ite(self, c, t, e):
        if c.is_const:
            return t if c.val else e
        if t is e:
            return t
        if t.sort != e.sort:
            raise TypeError('ite branches with different sorts %r %r' % (t.sort, e.sort))
        if t.sort.is_bool:
            if t.is_const and e.is_const:
                return c if t.val else self.not_(c)
            if t.is_const:
                return self.or_(c, e) if t.val else self.and_(self.not_(c), e)
            if e.is_const:
                return self.or_(self.not_(c), t) if e.val else self.and_(c, t)
        if c.op == 'not':
            return self.ite(c.args[0], e, t)
        # ite(c, ite(c, a, b), e) -> ite(c, a, e)
        if t.op == 'ite' and t.args[0] is c:
            t = t.args[1]
        if e.op == 'ite' and e.args[0] is c:
            e = e.args[2]
        if t is e:
            return t
        return self._mk('ite', (c, t, e), t.sort)

    # ------------------------------------------------------------ comparison
    def eq(self, a, b):
        a, b = self.unify(a, b)
        if a.is_const and b.is_const:
            return self.bool(a.val == b.val)
        if a is b and not a.sort.is_float:
            return self.true
        if a.sort.is_bool:
            if a.is_const:
                return b if a.val else self.not_(b)
            if b.is_const:
                return a if b.val else self.not_(a)
        if a.tid > b.tid:
            a, b = b, a
        return self._mk('eq', (a, b), BOOL)

    def ne(self, a, b):
        return self.not_(self.eq(a, b))

    def lt(self, a, b):
        a, b = self.unify(a, b)
        if a.is_const and b.is_const:
            return self.bool(a.val < b.val)
        if a is b and not a.sort.is_float:
            return self.false
        return self._mk('lt', (a, b), BOOL)

    def le(self, a, b):
        a, b = self.unify(a, b)
        if a.is_const and b.is_const:
            return self.bool(a.val <= b.val)
        if a is b and not a.sort.is_float:
            return self.true
        return self._mk('le', (a, b), BOOL)

    def gt(self, a, b):
        return self.lt(b, a)

    def ge(self, a, b):
        return self.le(b, a)

    # ------------------------------------------------------------ arithmetic
    def unify(self, a, b, arith=False):
        """Brings two operands to a common sort (IEC implicit widening).

        The untyped literals of the source take the type of the other
        operand before they get here (``Executor.adapt_literals``); a term
        that is merely constant (a propagated value) is narrowed to the sort
        of the other operand only in a comparison, and only if its value is
        representable there, which leaves the result unchanged. Arithmetic
        always widens."""
        if a.sort == b.sort:
            return a, b
        c1 = not arith and a.is_const and _fits(a.val, a.sort, b.sort)
        c2 = not arith and b.is_const and _fits(b.val, b.sort, a.sort)
        s = common_sort(a.sort, b.sort, c1, c2)
        return self.cast(a, s), self.cast(b, s)

    def _arith(self, op, a, b):
        a, b = self.unify(a, b, arith=True)
        s = a.sort
        if s.is_bool:
            a, b = self.cast(a, U8), self.cast(b, U8)
            s = U8
        if a.is_const and b.is_const:
            return self.const(eval_arith(op, a.val, b.val, s), s)
        if op == 'add':
            # for floats only -0.0 is neutral: (-0.0) + (+0.0) is +0.0
            neutral = _is_zero if s.is_int else _is_negative_zero
            if neutral(a):
                return b
            if neutral(b):
                return a
        if op == 'sub' and _is_zero(b):
            return a
        if op == 'mul':
            if _is_one(a):
                return b
            if _is_one(b):
                return a
            if s.is_int and (_is_zero(a) or _is_zero(b)):
                return self.const(0, s)
        if op == 'div' and _is_one(b):
            return a
        if op in ('add', 'mul') and a.tid > b.tid:
            a, b = b, a
        return self._mk(op, (a, b), s)

    def add(self, a, b):
        return self._arith('add', a, b)

    def sub(self, a, b):
        return self._arith('sub', a, b)

    def mul(self, a, b):
        return self._arith('mul', a, b)

    def div(self, a, b):
        return self._arith('div', a, b)

    def mod(self, a, b):
        return self._arith('mod', a, b)

    def neg(self, a):
        if a.is_const:
            return self.const(-a.val, a.sort)
        if a.op == 'neg':
            return a.args[0]
        return self._mk('neg', (a,), a.sort)

    def cast(self, a, sort):
        if a.sort == sort:
            return a
        if a.is_const:
            return self.const(cast_value(a.val, a.sort, sort), sort)
        if sort.is_bool:
            return self.ne(a, self.const(0, a.sort))
        if a.sort.is_bool:
            return self.ite(a, self.const(1, sort), self.const(0, sort))
        if a.op == 'cast' and a.args[0].sort == sort and a.sort.kind == sort.kind \
                and a.sort.width >= sort.width:
            return a.args[0]
        if a.op == 'ite' and a.args[1].is_const and a.args[2].is_const:
            # a choice between constants (SEL(g, 0, 1)): cast the constants
            return self.ite(a.args[0], self.cast(a.args[1], sort), self.cast(a.args[2], sort))
        return self._mk('cast', (a,), sort)

    def rint(self, a):
        """The float ``a`` rounded to an integral value of the same type, a
        half to the even one."""
        if a.is_const:
            return self.const(round_half_even(a.val), a.sort)
        return self._mk('rint', (a,), a.sort)

    def min_(self, a, b):
        a, b = self.unify(a, b, arith=True)
        return self.ite(self.le(a, b), a, b)

    def max_(self, a, b):
        a, b = self.unify(a, b, arith=True)
        return self.ite(self.ge(a, b), a, b)

    def is_zero(self, a):
        return self.eq(a, self.const(0, a.sort))


def _fits(v, src, dst):
    """Whether the value ``v`` of sort ``src`` is represented exactly in ``dst``."""
    if dst.is_bool or src.is_bool:
        return False
    try:
        return cast_value(v, src, dst) == v and not (src.is_float and dst.is_int)
    except (OverflowError, ValueError):
        return False


def _is_zero(t):
    return t.is_const and t.val == 0 and not (isinstance(t.val, float) and math.copysign(1, t.val) < 0)


def _is_negative_zero(t):
    return t.is_const and isinstance(t.val, float) and t.val == 0 \
        and math.copysign(1, t.val) < 0


def _is_one(t):
    return t.is_const and t.val == 1


def common_sort(s1, s2, c1=False, c2=False):
    """Sort used to combine two operands: a literal adapts to the other
    operand, floats win over integers, otherwise the wider integer; a signed
    and an unsigned integer are combined in a signed integer that holds
    every value of both (INT and UINT in DINT)."""
    if c1 and not c2 and not (s1.is_float and s2.is_int):
        return s2
    if c2 and not c1 and not (s2.is_float and s1.is_int):
        return s1
    if s1.is_float or s2.is_float:
        w = max(s.width for s in (s1, s2) if s.is_float)
        return F64 if w == 64 else F32
    if s1.is_bool:
        return s2
    if s2.is_bool:
        return s1
    if s1.signed != s2.signed:
        u, s = (s2, s1) if s1.signed else (s1, s2)
        return s if s.width > u.width else Sort('I', min(2 * u.width, 64), True)
    if s1.width != s2.width:
        return s1 if s1.width > s2.width else s2
    return s1 if s1.signed else s2


def cast_value(v, src, dst):
    if dst.is_bool:
        return v != 0
    if src.is_bool:
        v = 1 if v else 0
    return coerce_value(v, dst)


def round_half_even(v):
    return v if math.isnan(v) or math.isinf(v) else math.copysign(float(round(v)), v)


def eval_arith(op, a, b, sort):
    if sort.is_float:
        try:
            if op == 'add':
                r = a + b
            elif op == 'sub':
                r = a - b
            elif op == 'mul':
                r = a * b
            elif op == 'div':
                if b == 0:
                    if a == 0 or math.isnan(a):
                        return math.nan
                    return math.copysign(math.inf, a) * math.copysign(1, b)
                r = a / b
            elif op == 'mod':
                r = math.fmod(a, b) if b != 0 else math.nan
            else:
                raise ValueError(op)
        except OverflowError:
            r = math.inf
        return round_float(r, sort)
    if op == 'add':
        r = a + b
    elif op == 'sub':
        r = a - b
    elif op == 'mul':
        r = a * b
    elif op == 'div':
        if b == 0:
            return 0
        q = abs(a) // abs(b)
        r = q if (a >= 0) == (b >= 0) else -q
    elif op == 'mod':
        if b == 0:
            return 0
        q = abs(a) // abs(b)
        q = q if (a >= 0) == (b >= 0) else -q
        r = a - b * q
    else:
        raise ValueError(op)
    return wrap(r, sort)


# ---------------------------------------------------------------- evaluation

def evaluate(term, env, tm=None, cache=None):
    """Concrete value of ``term`` given ``env`` (symbol name -> value)."""
    if cache is None:
        cache = {}
    stack = [term]
    while stack:
        t = stack[-1]
        if t.tid in cache:
            stack.pop()
            continue
        pending = [a for a in t.args if a.tid not in cache]
        if pending:
            stack.extend(pending)
            continue
        stack.pop()
        cache[t.tid] = _eval_node(t, [cache[a.tid] for a in t.args], env)
    return cache[term.tid]


def _eval_node(t, vals, env):
    op = t.op
    if op == 'const':
        return t.val
    if op == 'sym':
        if t.val in env:
            return coerce_value(env[t.val], t.sort)
        return default_value(t.sort)
    if op == 'not':
        return not vals[0]
    if op == 'and':
        return vals[0] and vals[1]
    if op == 'or':
        return vals[0] or vals[1]
    if op == 'xor':
        return vals[0] != vals[1]
    if op == 'ite':
        return vals[1] if vals[0] else vals[2]
    if op == 'eq':
        return vals[0] == vals[1]
    if op == 'lt':
        return vals[0] < vals[1]
    if op == 'le':
        return vals[0] <= vals[1]
    if op in ('add', 'sub', 'mul', 'div', 'mod'):
        return eval_arith(op, vals[0], vals[1], t.sort)
    if op == 'neg':
        return coerce_value(-vals[0], t.sort)
    if op == 'rint':
        return round_half_even(vals[0])
    if op == 'cast':
        return cast_value(vals[0], t.args[0].sort, t.sort)
    raise ValueError('cannot evaluate %s' % op)


_INFIX = {'and': 'AND', 'or': 'OR', 'xor': 'XOR', 'eq': '=', 'lt': '<', 'le': '<=',
          'add': '+', 'sub': '-', 'mul': '*', 'div': '/', 'mod': 'MOD'}


def to_str(t, limit=400):
    out = []

    def rec(x):
        if sum(len(s) for s in out) > limit:
            return
        if x.op == 'const':
            out.append(('TRUE' if x.val else 'FALSE') if x.sort.is_bool else repr(x.val))
        elif x.op == 'sym':
            out.append(x.val)
        elif x.op == 'not':
            out.append('NOT(')
            rec(x.args[0])
            out.append(')')
        elif x.op in _INFIX:
            out.append('(')
            rec(x.args[0])
            out.append(' %s ' % _INFIX[x.op])
            rec(x.args[1])
            out.append(')')
        elif x.op == 'ite':
            out.append('ite(')
            for i, a in enumerate(x.args):
                if i:
                    out.append(', ')
                rec(a)
            out.append(')')
        elif x.op == 'neg':
            out.append('-')
            rec(x.args[0])
        elif x.op in ('cast', 'rint'):
            out.append('round(' if x.op == 'rint' else '%r(' % x.sort)
            rec(x.args[0])
            out.append(')')
    rec(t)
    s = ''.join(out)
    return s if len(s) <= limit else s[:limit] + '...'



def dag_size(terms):
    seen = set()
    stack = list(terms)
    while stack:
        t = stack.pop()
        if t.tid in seen:
            continue
        seen.add(t.tid)
        stack.extend(t.args)
    return len(seen)
