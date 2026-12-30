"""
Abstract syntax tree for the IEC 61131-3 Structured Text subset handled by
PLC-Defuser.

The same AST is shared by the CFG builder (static analysis) and by the
translator that produces the formal model (model checking), so both stages
always reason about exactly the same program.
"""

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from ..stdlib import STD_FB_MEMBERS


# --------------------------------------------------------------------------
# Expressions
# --------------------------------------------------------------------------

class Expr:
    """Base class for expressions."""


@dataclass(frozen=True)
class Const(Expr):
    """A literal. ``type`` is an IEC type name (BOOL, INT, DINT, REAL, TIME,
    STRING, ...) or one of the generic names ANY_INT / ANY_REAL when the
    literal is untyped."""
    value: object
    type: str = 'ANY_INT'
    text: str = ''

    def __str__(self):
        if self.text:
            return self.text
        if self.type == 'BOOL':
            return 'TRUE' if self.value else 'FALSE'
        return str(self.value)


@dataclass(frozen=True)
class Var(Expr):
    """A (possibly qualified) variable reference, e.g. ``level``, ``TON0.Q``
    or ``LE_00.OUT``. Array accesses are represented by :class:`Index`."""
    name: str

    def __str__(self):
        return self.name


@dataclass(frozen=True)
class Index(Expr):
    base: Expr
    indexes: Tuple[Expr, ...]

    def __str__(self):
        return '%s[%s]' % (self.base, ', '.join(str(i) for i in self.indexes))


@dataclass(frozen=True)
class UnOp(Expr):
    op: str           # 'NOT' or '-'
    operand: Expr

    def __str__(self):
        if self.op == 'NOT':
            return 'NOT(%s)' % self.operand
        return '-%s' % _paren(self.operand)


@dataclass(frozen=True)
class BinOp(Expr):
    op: str           # AND OR XOR = <> < <= > >= + - * / MOD **
    left: Expr
    right: Expr

    def __str__(self):
        return '%s %s %s' % (_paren(self.left, self.op),
                             self.op, _paren(self.right, self.op, right=True))


@dataclass(frozen=True)
class Arg:
    """Actual argument of a call. ``name`` is None for positional arguments,
    ``output`` is True for ``name => var`` output bindings."""
    name: Optional[str]
    value: Expr
    output: bool = False
    negated: bool = False            # ``NOT Q => x``: x receives NOT Q

    def __str__(self):
        if self.name is None:
            return str(self.value)
        return '%s%s %s %s' % ('NOT ' if self.negated else '', self.name,
                               '=>' if self.output else ':=', self.value)


@dataclass(frozen=True)
class Call(Expr):
    """Function call inside an expression (``GE(EN := TRUE, IN1 := a, ...)``)."""
    name: str
    args: Tuple[Arg, ...]

    def arg(self, name):
        for a in self.args:
            if a.name is not None and a.name.upper() == name.upper() and not a.output:
                return a.value
        return None

    def __str__(self):
        return '%s(%s)' % (self.name, ', '.join(str(a) for a in self.args))


# Special atom used by the CFG for the edge that leads to a __CATCH block.
@dataclass(frozen=True)
class ExceptionRaised(Expr):
    var: str

    def __str__(self):
        return 'EXCEPTION(%s)' % self.var


_PREC = {'OR': 1, 'XOR': 2, 'AND': 3, '=': 4, '<>': 4, '<': 5, '<=': 5,
         '>': 5, '>=': 5, '+': 6, '-': 6, '*': 7, '/': 7, 'MOD': 7, '**': 8}


def _paren(expr, parent_op=None, right=False):
    """Operand text, parenthesised so that parsing it again gives the same
    tree: binary operators are left-associative, so a right operand of the
    same precedence needs parentheses (``a - (b + c)``), except under the
    same associative Boolean operator."""
    if isinstance(expr, BinOp):
        p, q = _PREC.get(expr.op, 0), _PREC.get(parent_op, 0)
        if parent_op is None or p < q \
                or (parent_op in ('AND', 'OR') and expr.op != parent_op) \
                or (right and p == q and not (expr.op == parent_op
                                              and parent_op in ('AND', 'OR', 'XOR'))):
            return '(%s)' % expr
    return str(expr)


TRUE = Const(True, 'BOOL')
FALSE = Const(False, 'BOOL')


# --------------------------------------------------------------------------
# Statements
# --------------------------------------------------------------------------

class Stmt:
    line = 0


@dataclass
class Assign(Stmt):
    target: Expr
    value: Expr
    line: int = 0

    def __str__(self):
        return '%s := %s;' % (self.target, self.value)


@dataclass
class CallStmt(Stmt):
    """Invocation of a function block instance or of a function whose result
    is discarded (``TON0(IN := TRUE, PT := T#10s);``)."""
    name: str
    args: Tuple[Arg, ...]
    line: int = 0

    def arg(self, name):
        for a in self.args:
            if a.name is not None and a.name.upper() == name.upper() and not a.output:
                return a.value
        return None

    def __str__(self):
        return '%s(%s);' % (self.name, ', '.join(str(a) for a in self.args))


@dataclass
class If(Stmt):
    branches: List[Tuple[Expr, List[Stmt]]]
    else_body: Optional[List[Stmt]] = None
    line: int = 0
    end_line: int = 0
    branch_lines: Optional[List[int]] = None     # line of the IF and of each ELSIF


@dataclass
class CaseLabel:
    low: Expr
    high: Optional[Expr] = None     # set for ranges ``low..high``

    def __str__(self):
        return str(self.low) if self.high is None else '%s..%s' % (self.low, self.high)


@dataclass
class Case(Stmt):
    selector: Expr
    cases: List[Tuple[List[CaseLabel], List[Stmt]]]
    else_body: Optional[List[Stmt]] = None
    line: int = 0
    end_line: int = 0


@dataclass
class While(Stmt):
    cond: Expr
    body: List[Stmt]
    line: int = 0
    end_line: int = 0


@dataclass
class For(Stmt):
    var: str
    start: Expr
    end: Expr
    step: Optional[Expr]
    body: List[Stmt]
    line: int = 0
    end_line: int = 0


@dataclass
class Repeat(Stmt):
    body: List[Stmt]
    until: Expr
    line: int = 0
    end_line: int = 0


@dataclass
class Try(Stmt):
    """Codesys structured exception handling
    (``__TRY ... __CATCH(exc) ... __FINALLY ... __ENDTRY``)."""
    body: List[Stmt]
    catch_var: Optional[str]
    catch_body: List[Stmt]
    finally_body: List[Stmt] = field(default_factory=list)
    line: int = 0
    end_line: int = 0


@dataclass
class Exit(Stmt):
    line: int = 0


@dataclass
class Continue(Stmt):
    line: int = 0


@dataclass
class Return(Stmt):
    line: int = 0


@dataclass
class Empty(Stmt):
    line: int = 0


# --------------------------------------------------------------------------
# Declarations and program organisation units
# --------------------------------------------------------------------------

# Variable classes as defined by IEC 61131-3 (and used in the CFG
# entry block attributes).
INPUT, OUTPUT, INOUT, LOCAL, TEMP, EXTERNAL, GLOBAL = (
    'Input', 'Output', 'InOut', 'Local', 'Temp', 'External', 'Global')


@dataclass
class VarDecl:
    name: str
    type: str
    klass: str
    init: Optional[Expr] = None
    location: Optional[str] = None      # e.g. %IX0.0
    constant: bool = False
    line: int = 0

    def to_dict(self):
        return {'name': self.name, 'type': self.type, 'class': self.klass,
                'init': None if self.init is None else str(self.init),
                'location': self.location}


def _named(index, count, decls, name):
    """The first of the declarations that ``decls()`` gives called ``name``, or
    None. ``index`` keeps them by name until their ``count`` changes."""
    if index.get('') != count:
        index.clear()
        for v in decls():
            index.setdefault(v.name.upper(), v)
        index[''] = count
    return index.get(name.upper()) if name else None


@dataclass
class Pou:
    kind: str                           # PROGRAM | FUNCTION_BLOCK | FUNCTION
    name: str
    vars: List[VarDecl]
    body: List[Stmt]
    return_type: Optional[str] = None
    language: str = 'ST'                # language of the original body (ST, LD, FBD, ...)
    line: int = 0
    end_line: int = 0
    _by_name: dict = field(default_factory=dict, init=False, repr=False, compare=False)

    def var(self, name):
        return _named(self._by_name, len(self.vars), lambda: self.vars, name)

    def vars_of(self, *klasses):
        return [v for v in self.vars if v.klass in klasses]

    @property
    def inputs(self):
        return self.vars_of(INPUT, INOUT)

    @property
    def outputs(self):
        return self.vars_of(OUTPUT, INOUT)


@dataclass
class ProgramInstance:
    name: str
    task: Optional[str]
    pou_type: str


@dataclass
class Configuration:
    name: str
    instances: List[ProgramInstance] = field(default_factory=list)
    global_vars: List[VarDecl] = field(default_factory=list)


class Omitted(str):
    """A warning about a part of the program that the analysis does not
    contain (a body in an unsupported language, a statement that cannot be
    read ...): what is not there cannot be reported, so the program cannot
    be called benign."""


@dataclass
class Program:
    """A compilation unit: every POU found in a .st file or PLCopen project."""
    pous: List[Pou] = field(default_factory=list)
    configurations: List[Configuration] = field(default_factory=list)
    global_vars: List[VarDecl] = field(default_factory=list)
    source: str = ''
    source_name: str = ''
    warnings: List[str] = field(default_factory=list)
    # block -> the initial values of its instances (see formal/symexec.py)
    first_values: dict = field(default_factory=dict, repr=False, compare=False)
    _shared: dict = field(default_factory=dict, init=False, repr=False, compare=False)

    @property
    def omitted(self):
        """The warnings about code that is not in the analysis."""
        return [w for w in self.warnings if isinstance(w, Omitted)]

    def shared_var(self, name):
        """The global variable ``name``, or None."""
        count = len(self.global_vars) + sum(len(c.global_vars) for c in self.configurations)
        return _named(self._shared, count, self.shared_vars, name)

    def pou(self, name):
        key = name.upper()
        for p in self.pous:
            if p.name.upper() == key:
                return p
        return None

    def shared_vars(self):
        """The global variables, each once."""
        found = {id(v): v for v in self.global_vars}
        for conf in self.configurations:
            found.update((id(v), v) for v in conf.global_vars)
        return list(found.values())

    def root_programs(self):
        """Programs actually instantiated by a configuration (or every
        PROGRAM when no configuration is present)."""
        names = []
        for conf in self.configurations:
            for inst in conf.instances:
                if inst.pou_type.upper() not in [n.upper() for n in names]:
                    names.append(inst.pou_type)
        roots = [self.pou(n) for n in names if self.pou(n) is not None]
        if not roots:
            roots = [p for p in self.pous if p.kind == 'PROGRAM']
        return roots


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def stmt_exprs(stmt):
    """The expressions of a statement itself (not those of the statements
    nested in it)."""
    if isinstance(stmt, Assign):
        return [stmt.target, stmt.value]
    if isinstance(stmt, CallStmt):
        return [a.value for a in stmt.args]
    if isinstance(stmt, If):
        return [c for c, _ in stmt.branches]
    if isinstance(stmt, Case):
        return [stmt.selector] + [x for labels, _ in stmt.cases for lab in labels
                                  for x in (lab.low, lab.high) if x is not None]
    if isinstance(stmt, While):
        return [stmt.cond]
    if isinstance(stmt, Repeat):
        return [stmt.until]
    if isinstance(stmt, For):
        return [e for e in (stmt.start, stmt.end, stmt.step) if e is not None]
    return []


def walk_expr(expr):
    """Yields every sub-expression of ``expr`` (pre-order)."""
    stack = [expr]
    while stack:
        e = stack.pop()
        if e is None:
            continue
        yield e
        if isinstance(e, UnOp):
            stack.append(e.operand)
        elif isinstance(e, BinOp):
            stack.append(e.right)
            stack.append(e.left)
        elif isinstance(e, Call):
            stack.extend(a.value for a in reversed(e.args))
        elif isinstance(e, Index):
            stack.extend(reversed(e.indexes))
            stack.append(e.base)


def expr_vars(expr):
    """Names of the variables read by ``expr`` (qualified names kept)."""
    out = []
    for e in walk_expr(expr):
        if isinstance(e, Var) and e.name not in out:
            out.append(e.name)
    return out


def nested_blocks(stmt):
    """The statement lists directly inside a statement."""
    if isinstance(stmt, (If, Case)):
        bodies = [body for _, body in (stmt.branches if isinstance(stmt, If) else stmt.cases)]
        return bodies + ([stmt.else_body] if stmt.else_body else [])
    if isinstance(stmt, (While, For, Repeat)):
        return [stmt.body]
    if isinstance(stmt, Try):
        return [stmt.body, stmt.catch_body, stmt.finally_body]
    return []


def walk_stmts(stmts):
    """Yields every statement (recursively, pre-order)."""
    for s in stmts:
        yield s
        for block in nested_blocks(s):
            yield from walk_stmts(block)


def plain_name(name):
    """``name`` without indices and pointer marks: ``fbs[2].run^`` is
    ``fbs.run``."""
    while '[' in name:
        name, before = re.sub(r'\[[^\[\]]*\]', '', name), name
        if name == before:
            break
    return name.replace('^', '')


def calls(pou):
    """``[(name, arguments)]`` of the calls in ``pou``: functions and block
    instances."""
    out = []
    for s in walk_stmts(pou.body):
        if isinstance(s, CallStmt):
            out.append((s.name, s.args))
        out += [(c.name, c.args) for e in stmt_exprs(s) for c in walk_expr(e) if isinstance(c, Call)]
    return out


def called_names(pou):
    """The names that ``pou`` calls."""
    return [name for name, _ in calls(pou)]


def _variable(program, pou, name):
    """The declaration of the variable ``name`` for the code of ``pou``."""
    v = pou.var(name)
    if v is None or v.klass == EXTERNAL:
        v = program.shared_var(name) or v
    return v


def callee(program, pou, name):
    """The user POU that the call ``name(...)`` in ``pou`` runs: the type of an
    instance (``fb1``, ``fb1.inner``, ``fbs[2]``), which can have the name of
    another POU, or a function; None if it is not in the program."""
    parts = plain_name(name).split('.')
    if len(parts) == 1:
        v = _variable(program, pou, parts[0])
        kind = (v.type or '').upper().rpartition(' OF ')[2] if v is not None else ''
        if kind not in STD_FB_MEMBERS and program.pou(kind) is None:
            return program.pou(name)
    holder = pou
    for i, part in enumerate(parts[1:] if parts[0].upper() == 'THIS' else parts):
        v = _variable(program, pou, part) if i == 0 else holder.var(part)
        holder = program.pou((v.type or '').rpartition(' OF ')[2]) if v is not None else None
        if holder is None:
            return None
    return holder if holder is not pou else None


def in_out_arguments(called, args):
    """``[(parameter, value)]``: what a call of the POU ``called`` gives to its
    VAR_IN_OUT parameters."""
    params = [v for v in called.vars if v.klass in (INPUT, INOUT)]
    out, pos = [], 0
    for a in args:
        if a.output:
            continue
        param = called.var(a.name) if a.name else params[pos] if pos < len(params) else None
        pos += a.name is None
        if param is not None and param.klass == INOUT:
            out.append((param, a.value))
    return out


def written_names(pou, program, _known=None):
    """Names (upper case) of the variables that the code of ``pou`` writes:
    assignments, output bindings of the calls, loop and exception variables,
    the block instances that it calls, and the arguments of the VAR_IN_OUT
    parameters that the callee writes."""
    # POU -> its names; a POU that calls itself finds those known so far
    known = {} if _known is None else _known
    out = known[pou.name.upper()] = set()

    def target(e):
        while isinstance(e, Index):
            e = e.base
        if isinstance(e, Var):          # %QX0.0 is one name
            out.add((e.name if e.name.startswith('%') else e.name.split('.')[0]).upper())

    def call(name, args):
        for a in args:
            if a.output:
                target(a.value)
        called = callee(program, pou, name)
        if called is None or called.kind != 'FUNCTION':
            out.add(plain_name(name).split('.')[0].upper())
        given = in_out_arguments(called, args) if called is not None else []
        if not given:
            return
        inside = known.get(called.name.upper())
        if inside is None:
            inside = written_names(called, program, known)
        for param, value in given:
            if param.name.upper() in inside:
                target(value)

    for s in walk_stmts(pou.body):
        if isinstance(s, Assign):
            target(s.target)
        elif isinstance(s, CallStmt):
            call(s.name, s.args)
        elif isinstance(s, For):
            out.add(s.var.split('.')[0].upper())
        elif isinstance(s, Try) and s.catch_var:
            out.add(s.catch_var.split('.')[0].upper())
        for e in stmt_exprs(s):
            for c in walk_expr(e):
                if isinstance(c, Call):
                    call(c.name, c.args)
    return out


def stmt_calls(stmt):
    """Function / FB names invoked by a simple statement, or by a loop whose
    body is straight-line code (conditions and body)."""
    names = []
    if isinstance(stmt, CallStmt):
        names.append(stmt.name)
        for a in stmt.args:
            names.extend(c.name for c in walk_expr(a.value) if isinstance(c, Call))
    elif isinstance(stmt, Assign):
        names.extend(c.name for c in walk_expr(stmt.value) if isinstance(c, Call))
    elif isinstance(stmt, (While, For, Repeat)):
        exprs = {While: lambda x: [x.cond], Repeat: lambda x: [x.until],
                 For: lambda x: [x.start, x.end] + ([x.step] if x.step is not None else [])}
        for e in exprs[type(stmt)](stmt):
            names.extend(c.name for c in walk_expr(e) if isinstance(c, Call))
        for b in stmt.body:
            names.extend(stmt_calls(b))
    return names


def instruction_str(stmt):
    """Text of an instruction of a CFG execution block: a loop kept whole in
    the block (b5 in Fig. 8) is written out with its body."""
    if isinstance(stmt, While):
        return 'WHILE %s DO %s END_WHILE;' % (stmt.cond, ' '.join(instruction_str(b) for b in stmt.body))
    if isinstance(stmt, For):
        return 'FOR %s := %s TO %s%s DO %s END_FOR;' % (
            stmt.var, stmt.start, stmt.end, '' if stmt.step is None else ' BY %s' % stmt.step,
            ' '.join(instruction_str(b) for b in stmt.body))
    if isinstance(stmt, Repeat):
        return 'REPEAT %s UNTIL %s END_REPEAT;' % (' '.join(instruction_str(b) for b in stmt.body),
                                                  stmt.until)
    if isinstance(stmt, Empty):
        return ';'
    return stmt_to_str(stmt)


def stmt_to_str(stmt):
    if isinstance(stmt, (Assign, CallStmt)):
        return str(stmt)
    if isinstance(stmt, If):
        return 'IF %s THEN ...' % stmt.branches[0][0]
    if isinstance(stmt, Case):
        return 'CASE %s OF ...' % stmt.selector
    if isinstance(stmt, While):
        return 'WHILE %s DO ...' % stmt.cond
    if isinstance(stmt, For):
        return 'FOR %s := %s TO %s ...' % (stmt.var, stmt.start, stmt.end)
    if isinstance(stmt, Repeat):
        return 'REPEAT ... UNTIL %s' % stmt.until
    if isinstance(stmt, Try):
        return '__TRY ...'
    if isinstance(stmt, Exit):
        return 'EXIT;'
    if isinstance(stmt, Continue):
        return 'CONTINUE;'
    if isinstance(stmt, Return):
        return 'RETURN;'
    return ';'
