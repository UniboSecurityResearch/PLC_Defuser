"""
What runs in a program and which variables share memory: the instances of
every POU, and the variables with an address (``AT %QX0.0``) that the code
writes.
"""

import functools
import re

from .st import ast as A
from .st.parser import ELEMENTARY_TYPES

_ADDRESS = re.compile(r'%([IQM])([XBWDL]?)(\d+)(?:\.(\d+))?')
_BYTES = {'X': 1, 'B': 1, 'W': 2, 'D': 4, 'L': 8}
_BITS = {'BOOL': 1, 'SINT': 8, 'USINT': 8, 'BYTE': 8, 'INT': 16, 'UINT': 16, 'WORD': 16,
         'DINT': 32, 'UDINT': 32, 'DWORD': 32, 'REAL': 32, 'LINT': 64, 'ULINT': 64, 'LWORD': 64,
         'LREAL': 64}
_ARRAY = re.compile(r'ARRAY\[(-?\d+)\.\.(-?\d+)\] OF (\w+)')
_DIRECT_TYPES = {'X': 'BOOL', 'B': 'BYTE', 'W': 'WORD', 'D': 'DWORD', 'L': 'LWORD'}
OPEN = float('inf')


# ------------------------------------------------------------------ instances
def configured_programs(program):
    """The program of every instance in the configurations (a type can be
    there more than once), or every PROGRAM without a configuration."""
    found = [program.pou(i.pou_type) for c in program.configurations for i in c.instances]
    return [p for p in found if p is not None] or [p for p in program.pous if p.kind == 'PROGRAM']


def reached(program, roots, stop=()):
    """Names (upper case) of the POUs that run when ``roots`` run: themselves
    and the blocks and functions that they call, transitively. ``stop``: names
    of POUs that are left out with what they call."""
    out, todo = set(), list(roots)
    while todo:
        pou = todo.pop()
        if pou.name.upper() in out or pou.name.upper() in stop:
            continue
        out.add(pou.name.upper())
        for name in set(A.called_names(pou)):
            p = A.callee(program, pou, name)
            if p is not None:
                todo.append(p)
    return out


def instance_counts(program, roots):
    """How many instances of every POU run from ``roots``, as a function of
    the name (upper case): those declared in the POUs and as global variables,
    if some code calls them or passes them to a call."""
    names = [p.name.upper() for p in roots]
    used = set()
    for p in program.pous:
        for name in A.called_names(p):
            used.update(A.plain_name(name).upper().split('.'))
        for s in A.walk_stmts(p.body):
            for e in A.stmt_exprs(s) if isinstance(s, A.CallStmt) else ():
                for name in A.expr_vars(e):
                    used.update(A.plain_name(name).upper().split('.'))
    holders = {}                        # block type -> [(where it is declared, how many)]
    places = [(p.name.upper(), p.vars) for p in program.pous] + [(None, program.shared_vars())]
    for where, variables in places:
        for v in variables:
            if v.name.upper() in used and (
                    where is None or v.klass not in (A.EXTERNAL, A.GLOBAL, A.INOUT)):
                array, _, block = (v.type or '').upper().rpartition(' OF ')
                holders.setdefault(block, []).append((where, 2 if array else 1))
    known = {}

    def count(name):
        if name not in known:
            known[name] = 0             # a block that contains itself
            known[name] = names.count(name) + sum(
                n * (1 if where is None else count(where)) for where, n in holders.get(name, ()))
        return known[name]
    return count


def given_twice(program):
    """The POUs that some call gives one variable under two names, as ``{name
    (upper case): (caller, call)}``: to two VAR_IN_OUT parameters, or to one of
    them when the POU also reaches it as a global variable, by its address or
    as its own. A POU modelled on its own, whose parameters are all different,
    does not show what follows from it."""
    shared = {v.name.upper(): v for v in program.shared_vars()}
    own = {p.name.upper(): {v.name.upper(): v for v in p.vars if v.klass not in (A.EXTERNAL, A.GLOBAL)}
           for p in program.pous}

    def declaration(name, pou):
        if name.startswith('%'):
            return direct_variable(name)
        return own[pou.name.upper()].get(name, shared.get(name))

    used = {}                           # POU -> (globals, addresses) that its code uses

    def uses(pou):
        if pou.name.upper() not in used:
            inside, names, addresses = reached(program, [pou]), set(), AddressMap()
            for p in program.pous:
                if p.name.upper() in inside:
                    code = list(A.walk_stmts(p.body))
                    for x in {x for s in code for e in A.stmt_exprs(s) for x in A.expr_vars(e)} | {
                            s.var for s in code if isinstance(s, A.For)} | set(A.called_names(p)):
                        x = _place(A.Var(x))
                        decl = declaration(x[0], p)
                        if x[0] not in own[p.name.upper()]:
                            names.add(x)
                        if decl is not None and decl.location:
                            addresses.add(decl, decl)
            used[pou.name.upper()] = names, addresses
        return used[pou.name.upper()]

    roots = program.root_programs()
    running = reached(program, roots) if roots else {p.name.upper() for p in program.pous}
    found, passed_on = {}, []
    for caller in program.pous:
        if caller.name.upper() not in running:
            continue
        for name, args in A.calls(caller):
            called = A.callee(program, caller, name)
            block = _place(A.Var(name))
            others, places = [block], AddressMap()
            for param, value in A.in_out_arguments(called, args) if called is not None else ():
                x = _place(value)
                if x is None or x == block + (param.name.upper(),):
                    continue                    # a parameter given to itself is one name
                root = x[0]
                decl = declaration(root, caller)
                near = []                       # other variables at the same address
                if decl is not None and decl.location:
                    near = [d for d, _ in places.find(decl) + uses(called)[1].find(decl) if d is not decl]
                    places.add(decl, decl)
                if near or _same_place(x, others) \
                        or root not in own[caller.name.upper()] and _same_place(x, uses(called)[0]):
                    found.setdefault(called.name.upper(), (caller, name))
                elif decl is not None and decl.klass == A.INOUT:
                    passed_on.append((caller, called, name))
                others.append(x)
    size = -1
    while size < len(found):            # what the caller gets twice, it gives twice
        size = len(found)
        for caller, called, name in passed_on:
            if caller.name.upper() in found:
                found.setdefault(called.name.upper(), (caller, name))
    return found


def _place(e):
    """The variable, member or element that ``e`` names, one part at a time:
    ``('G', 'PUMPS', '[2]', 'SPEED')``. An index that is not a number can be
    any element: ``[*]``. None for a value."""
    text = str(e).upper().replace('^', '').replace(' ', '')
    while isinstance(e, A.Index):
        e = e.base
    if not isinstance(e, A.Var):
        return None
    if text.startswith('%'):
        return (text,)
    parts, part, depth = [], '', 0
    for c in text + '.':
        if depth == 0 and c in '.[' or depth == 1 and c in ',]':
            if depth:
                part = '[%s]' % (part if re.fullmatch(r'-?\d+', part) else '*')
            parts += [part] if part else []
            part = ''
        else:
            part += c
        depth += (c in '[(') - (c in '])')
    return tuple(parts)


def _same_place(x, others):
    """Whether ``x`` is, holds or is inside one of the places ``others``."""
    return any(all(a == b or '[*]' in (a, b) for a, b in zip(x, y)) for y in others)


# ------------------------------------------------------------------ addresses
def _parse(decl):
    """``(area, size, bit, first byte, end byte)`` of an address, with the
    numbering of CODESYS (the word n holds the bytes 2n and 2n + 1); None for
    an address of another form. ``bit`` is '*' for the bits of an array."""
    m = _ADDRESS.fullmatch(decl.location.upper())
    if m is None:
        return None
    area, size, number, bit = m.groups()
    size = size or 'X'
    start = int(number) * _BYTES[size]
    end = start + _BYTES[size]
    array = _ARRAY.fullmatch((decl.type or '').upper())
    if array and array.group(3) in _BITS and int(array.group(1)) <= int(array.group(2)):
        # the elements of an array of BOOL are bits, or bytes
        n, bits = int(array.group(2)) - int(array.group(1)) + 1, _BITS[array.group(3)]
        used = int(bit or 0) + n if bits == 1 and size == 'X' else n * max(bits, 8)
        end, bit = max(end, start + (used + 7) // 8), '*'
        if n > 10000:
            end = OPEN
    elif decl.type not in ELEMENTARY_TYPES or 'STRING' in decl.type:
        end = OPEN                      # a structure or a text: its end is not computed
    return area, size, bit, start, end


class AddressMap:
    """Finds the variables that share memory. ``%M`` is one memory: ``%MW1``
    holds ``%MX2.0``. The sizes of ``%I`` and ``%Q`` are separate memories, as
    in OpenPLC; with ``bytes_only`` they are one, as in CODESYS."""

    def __init__(self, bytes_only=False):
        self.bytes_only = bytes_only
        self.cells = {}                 # part of the memory -> [(address, item)]
        self.open = []

    @staticmethod
    def _text(decl):
        # AT %I*: the address is chosen later, a different one for each variable
        text = decl.location.upper()
        return '%s %d' % (text, id(decl)) if '*' in text else text

    def _cells(self, at, text):
        if at is None:
            return [text]
        area, size, _, start, end = at
        size = '' if area == 'M' or self.bytes_only else size
        return [(area, size, b) for b in range(start, start + 1 if end == OPEN else end)]

    def add(self, decl, item):
        at, text = _parse(decl), self._text(decl)
        for c in self._cells(at, text):
            self.cells.setdefault(c, []).append((at, item))
        if at is not None and at[4] == OPEN:
            self.open.append((at, item))

    def find(self, decl):
        """``[(item, same)]`` for the variables that share memory with
        ``decl``, itself included; ``same``: the whole variable is the same."""
        at, text = _parse(decl), self._text(decl)
        found = [x for c in self._cells(at, text) for x in self.cells.get(c, ())]
        if at is not None:
            found += self.open
            if at[4] == OPEN:
                found += [x for cell in self.cells.values() for x in cell]
        out, seen = [], set()
        for other, item in found:
            if id(item) in seen:
                continue
            if at is None or other is None:
                share = same = at is other
            else:
                same = at == other and at[4] != OPEN
                share = same or (at[0] == other[0] and at[3] < other[4] and other[3] < at[4]
                                 and (at[0] == 'M' or self.bytes_only or at[1] == other[1])
                                 and not (at[1] == other[1] == 'X' and OPEN not in (at[4], other[4])
                                          and '*' not in (at[2], other[2]) and at[2] != other[2]))
            if share:
                seen.add(id(item))
                out.append((item, same))
        return out


def direct_variable(name):
    """The declaration that an address used as a variable (``%QW0 := 5``)
    stands for."""
    size = _ADDRESS.fullmatch(name.upper())
    return A.VarDecl(name, _DIRECT_TYPES[size.group(2) or 'X'] if size else '', A.LOCAL,
                     location=name)


class Written:
    """A variable with an address that the POU ``owner`` writes (None: a
    global variable, written by some POU)."""

    def __init__(self, decl, owner):
        self.decl, self.owner = decl, owner


class Locations:
    """The variables with an address that the code writes, leaving out the
    POUs that never run (``roots`` run too)."""

    def __init__(self, program, roots=()):
        self.program = program
        programs = configured_programs(program)
        if programs:
            self.running = reached(program, programs + list(roots))
            self.count = instance_counts(program, programs)
        else:           # a library: any POU can run, and any block can have many instances
            blocks = {p.name.upper() for p in program.pous if p.kind == 'FUNCTION_BLOCK'}
            self.running = {p.name.upper() for p in program.pous}
            self.count = lambda name: 2 if name in blocks else 1
        self.map, self.all_sizes = AddressMap(), AddressMap(bytes_only=True)
        shared = [v for v in program.shared_vars() if v.location]
        names = set()                   # globals that a POU writes
        for pou in program.pous:
            key = pou.name.upper()
            if key not in self.running:
                continue
            own = {v.name.upper(): v for v in pou.vars if v.klass not in (A.EXTERNAL, A.GLOBAL)}
            written = A.written_names(pou, program)
            for name in written:
                decl = direct_variable(name) if name.startswith('%') else own.get(name)
                if decl is None:
                    names.add(name)
                elif decl.location:
                    self._add(decl, key)
        for v in shared:
            if v.name.upper() in names:
                self._add(v, None)

    @functools.cached_property
    def members(self):
        """The last part (upper case) of every ``block.member`` in the code."""
        return {x.rpartition('.')[2].upper() for p in self.program.pous for s in A.walk_stmts(p.body)
                for e in A.stmt_exprs(s) for x in A.expr_vars(e) if '.' in x}

    def _add(self, decl, owner):
        item = Written(decl, owner)
        self.map.add(decl, item)
        self.all_sizes.add(decl, item)

    def writers(self, decl):
        """The written variables that share memory with ``decl``, itself
        included."""
        return [w for w, _ in self.map.find(decl)]

    def only_writer(self, decl):
        """Whether ``decl`` is written, and by no other variable or instance."""
        found = self.writers(decl)
        return bool(found) and all(w.decl is decl and (w.owner is None or self.count(w.owner) < 2)
                                   for w in found)
