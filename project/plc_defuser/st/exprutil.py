"""
Small boolean-expression toolkit used to build and simplify path conditions.
"""

from . import ast as A

_NEG_CMP = {'=': '<>', '<>': '=', '<': '>=', '>=': '<', '>': '<=', '<=': '>'}


def is_true(e):
    return isinstance(e, A.Const) and e.type == 'BOOL' and e.value is True


def is_false(e):
    return isinstance(e, A.Const) and e.type == 'BOOL' and e.value is False


def negate(e):
    """Logical negation, pushing NOT into comparisons (``NOT(a <= b)`` ->
    ``a > b``) as in the edge attributes of Fig. 8."""
    if e is None:
        return None
    if is_true(e):
        return A.FALSE
    if is_false(e):
        return A.TRUE
    if isinstance(e, A.UnOp) and e.op == 'NOT':
        return e.operand
    if isinstance(e, A.BinOp) and e.op in _NEG_CMP:
        # "x = TRUE" -> "NOT x" reads better than "x <> TRUE"
        return A.BinOp(_NEG_CMP[e.op], e.left, e.right)
    return A.UnOp('NOT', e)


def conj(a, b):
    if a is None or is_true(a):
        return b
    if b is None or is_true(b):
        return a
    if is_false(a) or is_false(b):
        return A.FALSE
    if a == b:
        return a
    return A.BinOp('AND', a, b)


def disj(a, b):
    if a is None or b is None:
        return None
    if is_true(a) or is_true(b):
        return A.TRUE
    if is_false(a):
        return b
    if is_false(b):
        return a
    if a == b:
        return a
    return A.BinOp('OR', a, b)


def conj_all(items):
    out = A.TRUE
    for i in items:
        out = conj(out, i)
    return out


def disj_all(items):
    items = list(items)
    if not items:
        return A.FALSE
    out = items[0]
    for i in items[1:]:
        out = disj(out, i)
    return out


def flatten(e, op):
    if isinstance(e, A.BinOp) and e.op == op:
        return flatten(e.left, op) + flatten(e.right, op)
    return [e]


def size(e):
    return sum(1 for _ in A.walk_expr(e))


def simplify(e, budget=4000):
    """Cheap syntactic simplification of a path condition:
    removes duplicates, absorbs ``x OR NOT x`` and ``x AND NOT x``, and factors
    common conjuncts out of disjunctions (``(a AND b) OR (a AND NOT b)`` -> ``a``).
    It is not a complete decision procedure (the model checker is)."""
    if e is None or size(e) > budget:
        return e
    return _simp(e)


def _key(e):
    return str(e)


def _simp(e):
    if isinstance(e, A.UnOp) and e.op == 'NOT':
        inner = _simp(e.operand)
        return negate(inner)
    if isinstance(e, A.BinOp) and e.op in ('AND', 'OR'):
        items = [_simp(x) for x in flatten(e, e.op)]
        sub = []
        for x in items:
            sub.extend(flatten(x, e.op))
        uniq = []
        keys = set()
        for x in sub:
            k = _key(x)
            if k not in keys:
                keys.add(k)
                uniq.append(x)
        for x in uniq:
            if _key(negate(x)) in keys:
                return A.TRUE if e.op == 'OR' else A.FALSE
            # CASE ... ELSE: c1 OR c2 OR NOT(c1 OR c2) -> TRUE
            if isinstance(x, A.UnOp) and x.op == 'NOT':
                inner = flatten(x.operand, e.op)
                if len(inner) > 1 and all(_key(y) in keys for y in inner):
                    return A.TRUE if e.op == 'OR' else A.FALSE
        if e.op == 'AND':
            uniq = [x for x in uniq if not is_true(x)]
            if any(is_false(x) for x in uniq):
                return A.FALSE
            return conj_all(uniq) if uniq else A.TRUE
        uniq = [x for x in uniq if not is_false(x)]
        if any(is_true(x) for x in uniq):
            return A.TRUE
        if not uniq:
            return A.FALSE
        return _factor_or(uniq)
    return e


def _factor_or(disjuncts):
    """(c AND x) OR (c AND y) -> c AND (x OR y), then re-simplify."""
    if len(disjuncts) < 2:
        return disjuncts[0]
    sets = [flatten(d, 'AND') for d in disjuncts]
    common_keys = set(_key(x) for x in sets[0])
    for s in sets[1:]:
        common_keys &= set(_key(x) for x in s)
    if not common_keys:
        return disj_all(disjuncts)
    common = [x for x in sets[0] if _key(x) in common_keys]
    rests = []
    for s in sets:
        rest = [x for x in s if _key(x) not in common_keys]
        rests.append(conj_all(rest))
    if any(is_true(r) for r in rests):
        tail = A.TRUE
    else:
        tail = _simp(disj_all(rests))
    return conj(conj_all(common), tail)


def atoms(e):
    """Atomic conditions (non AND/OR/NOT nodes) of a boolean formula."""
    out = []
    stack = [e]
    while stack:
        x = stack.pop()
        if isinstance(x, A.BinOp) and x.op in ('AND', 'OR', 'XOR'):
            stack.append(x.right)
            stack.append(x.left)
        elif isinstance(x, A.UnOp) and x.op == 'NOT':
            stack.append(x.operand)
        elif x is not None and not is_true(x) and not is_false(x):
            out.append(x)
    return out


def literals(e, positive=True):
    """Atomic conditions of ``e`` paired with their polarity (False when the
    atom occurs under an odd number of negations)."""
    if isinstance(e, A.BinOp) and e.op in ('AND', 'OR', 'XOR'):
        return literals(e.left, positive) + literals(e.right, positive)
    if isinstance(e, A.UnOp) and e.op == 'NOT':
        return literals(e.operand, not positive)
    if e is None or is_true(e) or is_false(e):
        return []
    return [(e, positive)]


def disjuncts(e):
    """Top-level disjuncts of a path condition, each as a list of conjuncts."""
    return [flatten(d, 'AND') for d in flatten(e, 'OR')]
