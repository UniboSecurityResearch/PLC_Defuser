"""
Variable provenance analysis used by the Trigger Detector.

Every variable of a POU receives a set of *tags* describing where its value
can come from:

``INPUT``  value controlled from outside the POU (VAR_INPUT / VAR_IN_OUT,
           physical inputs ``%I``, Modbus-writable memory ``%M``, the
           Modbus-writable ``%Q`` locations that no POU writes or that are
           written under another name, and the globals that the file does not
           declare); what does not come from the caller has the tag
           ``OUTSIDE`` too, and keeps ``INPUT`` in the outputs of a block;
``TIME``   time values and timer/RTC outputs (TON, TOF, TP, TONR, RTC);
``STATE``  values that persist across scan cycles and are updated by the
           POU itself, also through a call or another name of their address
           (upward-exposed locals, counters, latches);
``ERROR``  exception codes (``__SYSTEM.ExceptionCode``, ``__CATCH`` variable);
``ENO``    the enable-output flag that OpenPLC/Beremiz propagate between
           LD/FBD elements.

Tags are propagated flow-insensitively through assignments and calls until a
fixed point is reached, within each POU and between POUs: the outputs of a
user function block instance and the result of a user function carry the tags
their body gives them, and a global variable carries the tags of every POU that
writes it.
"""

from collections import Counter, defaultdict

from .st import ast as A
from .cfg.model import DECISION

INPUT, TIME, STATE, ERROR, ENO = 'input', 'time', 'state', 'error', 'eno'
OUTSIDE = 'outside'         # with INPUT: it comes from outside the program, not from a caller

TIME_TYPES = {'TIME', 'DATE', 'TOD', 'TIME_OF_DAY', 'DT', 'DATE_AND_TIME', 'LTIME'}
REAL_TYPES = {'REAL', 'LREAL'}

from .locations import AddressMap, direct_variable, Locations
from .stdlib import TIMER_FBS, COUNTER_FBS, LATCH_FBS, STD_FB_MEMBERS, std_inputs


def _assigns(pou, name):
    return any(isinstance(s, A.Assign) and isinstance(s.target, A.Var)
               and s.target.name.upper() == name for s in A.walk_stmts(pou.body))


def _is_exception_type(t):
    return 'EXCEPTION' in (t or '').upper()


class PouInfo:
    """Provenance tags and types of the variables of one POU."""

    def __init__(self, pou, program, cfg=None, locations=None):
        self.pou = pou
        self.locations = locations or Locations(program)
        self.function_tags = {}         # user function -> tags of its result (analyse_program)
        self.program = program
        self.cfg = cfg
        self.decls = {v.name.upper(): v for v in pou.vars}
        self.globals = {}
        for v in program.shared_vars():
            self.globals.setdefault(v.name.upper(), v)
        self.tags = {}
        self.by_root = defaultdict(list)        # variable -> its name and those of its members in ``tags``
        self.state_vars = set()
        self.set_in_loops = set()       # state variables that only loops write: the loop may not run
        self.in_out_vars = set()        # those that a called block or function writes
        self._init_tags()
        if cfg is not None:
            self._state_from_liveness()
        self._propagate()

    # ---------------------------------------------------------------- types
    def decl(self, name):
        key = name.upper()
        return self.decls.get(key) or self.globals.get(key)

    def instance_type(self, name):
        """The type of a variable, also inside a block (``fb1.inner``)."""
        root, *members = name.split('.')
        d = self.decl(root)
        for m in members:
            fb = self._user_fb(d.type) if d is not None and d.type else None
            d = fb.var(m) if fb is not None else None
        return d.type.upper() if d is not None and d.type else None

    def is_instance(self, name):
        t = self.instance_type(name)
        return t is not None and (t in STD_FB_MEMBERS or self._user_fb(t) is not None)

    def _user_fb(self, type_name):
        p = self.program.pou(type_name)
        return p if p is not None and p.kind == 'FUNCTION_BLOCK' else None

    def var_type(self, name):
        block, _, member = name.upper().rpartition('.')
        t = self.instance_type(block) if block else None
        if t in STD_FB_MEMBERS:
            return STD_FB_MEMBERS[t].get(member)
        if member in ('EN', 'ENO') and t is not None and self._user_fb(t) is not None:
            return 'BOOL'
        return self.instance_type(name)

    def expr_type(self, e):
        """Best-effort IEC type of an expression (None if unknown)."""
        if isinstance(e, A.Const):
            if e.type == 'ANY_REAL':
                return 'REAL'
            return e.type
        if isinstance(e, A.Var):
            return self.var_type(e.name)
        if isinstance(e, A.Index):
            t = self.expr_type(e.base) or ''
            if ' OF ' in t:
                return t.split(' OF ')[-1].strip()
            return None
        if isinstance(e, A.UnOp):
            return self.expr_type(e.operand)
        if isinstance(e, A.BinOp):
            if e.op in ('AND', 'OR', 'XOR', '=', '<>', '<', '<=', '>', '>='):
                return 'BOOL'
            lt, rt = self.expr_type(e.left), self.expr_type(e.right)
            if lt in REAL_TYPES or rt in REAL_TYPES:
                return 'REAL'
            return lt or rt
        if isinstance(e, A.Call):
            name = e.name.upper()
            if '_TO_' in name:
                return name.split('_TO_')[-1]
            p = self.program.pou(e.name)
            if p is not None and p.return_type:
                return p.return_type.upper()
            for a in e.args:
                if not a.output and (a.name is None or a.name.upper() not in ('EN',)):
                    t = self.expr_type(a.value)
                    if t:
                        return t if name not in ('GT', 'GE', 'EQ', 'LE', 'LT', 'NE') else 'BOOL'
        return None

    def is_real(self, e):
        return self.expr_type(e) in REAL_TYPES

    # ----------------------------------------------------------------- tags
    def _add(self, name, tags):
        key = name.upper()
        if key not in self.tags:
            self.by_root[key.split('.')[0]].append(key)
        cur = self.tags.setdefault(key, set())
        before = len(cur)
        cur |= tags
        return len(cur) != before

    def _init_tags(self):
        pou = self.pou
        for v in pou.vars:
            t = (v.type or '').upper()
            if v.klass in (A.INPUT, A.INOUT):
                self._add(v.name, {INPUT})
            located = v
            if v.klass == A.EXTERNAL:
                located = self.globals.get(v.name.upper())
                if located is None:                 # declared in another file
                    self._add(v.name, {INPUT, OUTSIDE})
            if located is not None and located.location and (
                    located.location.upper().startswith(('%I', '%M'))
                    or not self.locations.only_writer(located)):
                # %Q coils and holding registers are Modbus-writable too: an
                # output location the program never writes is an input; so is
                # one that another variable or instance writes
                self._add(v.name, {INPUT, OUTSIDE})
            if t in TIME_TYPES:
                self._add(v.name, {TIME})
            if _is_exception_type(t):
                self._add(v.name, {ERROR})
        for s in A.walk_stmts(pou.body):
            if isinstance(s, A.Try) and s.catch_var:
                self._add(s.catch_var, {ERROR})

    def tags_of(self, e):
        out = set()
        for x in A.walk_expr(e):
            if isinstance(x, A.Var):
                out |= self.var_tags(x.name)
            elif isinstance(x, A.Const) and x.type in TIME_TYPES:
                out.add(TIME)
            elif isinstance(x, A.ExceptionRaised):
                out.add(ERROR)
            elif isinstance(x, A.Call):
                out |= self.function_tags.get(x.name.upper(), set())
        return out

    def var_tags(self, name):
        key = name.upper()
        if key.startswith('%'):                 # an address used as a variable
            return self.tags.get(key, set()) | {INPUT, OUTSIDE}
        tags = set(self.tags.get(key, ()))
        if key.endswith('.ENO'):
            return tags | {ENO}
        block = key.rpartition('.')[0]
        while block:
            # a parameter, a block declared in another file, inside another one
            # or that a callee writes: its members have the same tags
            tags |= self.tags.get(block, set())
            t = self.instance_type(block)
            block = block.rpartition('.')[0]
            if t in TIMER_FBS:
                tags.add(TIME)
            elif t in COUNTER_FBS or t in LATCH_FBS:
                tags.add(STATE)
        return tags

    def _members_of(self, e):
        """The tags of the members of the block ``e``: ``{'.Q': tags}``."""
        if not isinstance(e, A.Var) or not self.is_instance(e.name):
            return {}
        name = e.name.upper()
        return {k[len(name):]: self.tags[k] for k in self.by_root[name.split('.')[0]] if k.startswith(name + '.')}

    def _copy_members(self, target, e):
        """The block ``target`` becomes a copy of ``e``. Blocks that hold each
        other have names without end (``n1.next.next...``): what is deeper than
        four levels gives its tags to the whole fifth part."""
        return any([self._add('.'.join((target + member).split('.')[:5]), tags)
                    for member, tags in self._members_of(e).items()])

    def _call_effects(self, name, args, result_target=None):
        """Tags flowing out of a call: into ``inst.member`` for FB instances,
        into output bindings and into the variable receiving the result."""
        changed = False
        in_tags = set()
        for a in args:
            if not a.output and not (a.name and a.name.upper() == 'EN'):
                in_tags |= self.tags_of(a.value)
                in_tags = in_tags.union(*self._members_of(a.value).values())
        if not self.is_instance(name) and self.is_instance(name.rpartition('.')[0]):
            name = name.rpartition('.')[0]              # a method can change its block
        itype = self.instance_type(name) if self.is_instance(name) else None
        called = A.callee(self.program, self.pou, name)
        if itype is not None:                   # also the inputs set before: c.x := v; c();
            inputs = [v.name for v in called.vars if v.klass in (A.INPUT, A.INOUT)] \
                if called is not None else std_inputs(itype)
            pos = 0
            for a in args:
                if not a.output and (a.name or pos < len(inputs)):
                    param = '%s.%s' % (name, a.name or inputs[pos])
                    changed |= self._add(param, self.tags_of(a.value))
                    changed |= self._copy_members(param, a.value)
                    pos += a.name is None
            for m in inputs:
                m = '%s.%s' % (name.upper(), m.upper())
                in_tags |= self.tags.get(m, set())
                in_tags = in_tags.union(*self._members_of(A.Var(m)).values())
        out_tags = in_tags | self.function_tags.get(name.upper(), set())
        if itype in TIMER_FBS:
            out_tags.add(TIME)
        elif itype in COUNTER_FBS or itype in LATCH_FBS:
            out_tags.add(STATE)
        if itype is not None:
            members = STD_FB_MEMBERS.get(itype)
            fb = None
            if members is None:
                fb = self._user_fb(itype)
                members = [v.name for v in fb.vars if v.klass in (A.OUTPUT, A.LOCAL)] if fb else ()
            for m in members:
                changed |= self._add('%s.%s' % (name, m), out_tags)
            changed |= self._add('%s.ENO' % name, {ENO})
            if fb is not None and _assigns(fb, 'ENO'):
                # a user FB that computes its own ENO: not an OpenPLC guard
                changed |= self._add('%s.ENO' % name, out_tags)
        for a in args:
            if a.output and isinstance(a.value, A.Var):
                if a.name and a.name.upper() == 'ENO':
                    changed |= self._add(a.value.name, {ENO})
                else:
                    changed |= self._add(a.value.name, out_tags | self.tags.get(
                        '%s.%s' % (name.upper(), (a.name or '').upper()), set()))
        for param, value in A.in_out_arguments(called, args) if called is not None else ():
            while isinstance(value, A.Index):
                value = value.base
            if isinstance(value, A.Var) \
                    and param.name.upper() in A.written_names(called, self.program):
                self.in_out_vars.add(value.name.upper())    # like an output
                changed |= self._add(value.name, out_tags)
        if result_target is not None:
            changed |= self._add(result_target, out_tags)
        return changed

    def _propagate(self):
        stmts = list(A.walk_stmts(self.pou.body))
        for s in stmts:
            if isinstance(s, A.For):
                stmts.append(A.Assign(A.Var(s.var), A.BinOp('+', s.start, s.end), s.line))
        changed = True
        while changed:
            changed = False
            for s in stmts:
                if isinstance(s, A.Assign):
                    target = s.target
                    while isinstance(target, A.Index):
                        target = target.base
                    if not isinstance(target, A.Var):
                        continue
                    if isinstance(s.value, A.Call):
                        changed |= self._call_effects(s.value.name, s.value.args, target.name)
                    else:
                        changed |= self._add(target.name, self.tags_of(s.value))
                        changed |= self._copy_members(target.name, s.value)
                    for c in A.walk_expr(s.value):
                        if isinstance(c, A.Call) and c is not s.value:
                            changed |= self._call_effects(c.name, c.args)
                elif isinstance(s, A.CallStmt):
                    changed |= self._call_effects(s.name, s.args)

    # ------------------------------------------------------------- liveness
    def _cell(self, name):
        """The variables with the same address have the same cell."""
        d = None if name.startswith('%') else self.decl(name)
        if d is not None and d.klass == A.EXTERNAL:
            d = self.globals.get(name.upper(), d)
        address = name if name.startswith('%') else (d.location or '') if d is not None else ''
        return name.upper() if not address or '*' in address else address.upper()

    def _is_private(self, name):
        """Whether no other POU names the variable ``name`` (``c.name`` also
        reads a VAR of the block ``c``)."""
        v = self.decls.get(name.upper())
        return v is not None and v.klass == A.LOCAL and name.upper() not in self.locations.members

    def _block_use_def(self, block):
        """What ``block`` reads before writing it, what it certainly writes and
        what it can write."""
        uses, defs, written = set(), set(), set()

        def read(e, defs):
            for x in A.walk_expr(e):
                if isinstance(x, A.Var):
                    k = self._cell(x.name)
                    if not _written_in(k, defs):
                        uses.add(k)
            for x in A.walk_expr(e):
                if isinstance(x, A.Call):
                    given(x, defs)

        def target(e, defs):
            if isinstance(e, A.Var):
                defs.add(self._cell(e.name))
                written.add(self._cell(e.name))
            else:
                read(e, defs)

        def members(call, defs):
            """A call writes its block, but not the inputs that it leaves out."""
            name = call.name.upper()
            called = A.callee(self.program, self.pou, name)
            kind = self.instance_type(name) if self.is_instance(name) else None
            inputs = std_inputs(kind) if kind in STD_FB_MEMBERS else [
                v.name.upper() for v in called.vars if v.klass in (A.INPUT, A.INOUT)] if called is not None else []
            given = {(a.name or '').upper() for a in call.args if not a.output}
            given.update(inputs[:sum(1 for a in call.args if not a.output and not a.name)])
            changed = A.written_names(called, self.program) if called is not None else ()
            mine = {k: k[len(name) + 1:].split('.')[0] for k in self.members if k.startswith(name + '.')}
            kept = {k for k, m in mine.items() if m in inputs and m not in given}
            uses.update(k for k in kept if not _written_in(k, defs))    # the block has their last value
            defs.update(mine.keys() - kept if kept else [name])
            written.update(k for k, m in mine.items() if k not in kept or m in changed)

        def given(call, defs):
            called = A.callee(self.program, self.pou, call.name)
            for param, value in A.in_out_arguments(called, call.args) if called is not None else ():
                if isinstance(value, A.Var) \
                        and param.name.upper() in A.written_names(called, self.program):
                    target(value, defs)

        def visit(s, defs):
            if isinstance(s, A.Assign):
                read(s.value, defs)
                target(s.target, defs)
            elif isinstance(s, A.CallStmt):
                for a in s.args:
                    if not a.output:
                        read(a.value, defs)
                members(s, defs)
                given(s, defs)
                for a in s.args:
                    if a.output and isinstance(a.value, A.Var):
                        target(a.value, defs)
            # a loop kept whole in an execution block: the body of WHILE and
            # FOR may run zero times, so its assignments do not kill
            elif isinstance(s, A.While):
                read(s.cond, defs)
                inner, before = set(defs), set(written)
                for b in s.body:
                    visit(b, inner)
                # the counter of the loop itself, if nothing else can read it,
                # is not a counter of the scans (one with an address is
                # ``written`` by its address, and stays)
                here = _names([s])
                written.difference_update({x.upper() for x in A.expr_vars(s.cond)
                                           if here[x.upper()] == self.names[x.upper()]
                                           and self._is_private(x)} - before)
            elif isinstance(s, A.For):
                for e in (s.start, s.end, s.step):
                    if e is not None:
                        read(e, defs)
                target(A.Var(s.var), defs)
                inner = defs if _runs(s) else set(defs)
                for b in s.body:
                    visit(b, inner)
            elif isinstance(s, A.Repeat):
                for b in s.body:
                    visit(b, defs)
                read(s.until, defs)

        if block.kind == DECISION:
            if block.construct not in ('TRY',) and block.condition is not None:
                read(block.condition, defs)
            return uses, defs, written
        for s in block.statements:
            visit(s, defs)
        return uses, defs, written

    def _state_from_liveness(self):
        """A local, output, in-out, external or global variable is state when its
        value at the beginning of the scan can be observed, i.e. it is live
        at the entry block and the POU itself writes it (otherwise it is a
        constant parameter). So is a member of a block instance. The variables
        of a function start anew at every call."""
        klasses = (A.INOUT, A.EXTERNAL, A.GLOBAL)
        if self.pou.kind != 'FUNCTION':
            klasses += (A.LOCAL, A.OUTPUT)
        cfg = self.cfg
        self.names = _names(self.pou.body)
        self.members = {x for x in self.names if '.' in x and not x.startswith('%')}
        ud = {b: self._block_use_def(blk) for b, blk in cfg.blocks.items()}
        live_in = {b: set() for b in cfg.blocks}
        changed = True
        order = list(reversed(cfg.topological_order()))
        while changed:
            changed = False
            for b in order:
                out = set()
                for e in cfg.succ(b):
                    out |= live_in[e.dst]
                uses, defs, _ = ud[b]
                new = uses | {k for k in out if not _written_in(k, defs)}
                if new != live_in[b]:
                    live_in[b] = new
                    changed = True
        live = live_in[cfg.entry]
        written = set().union(*(w for _, _, w in ud.values()))
        candidates = set()
        # (a POU can use a global variable without a VAR_EXTERNAL)
        for v in self.pou.vars + [v for k, v in self.globals.items()
                                  if k in self.names and k not in self.decls]:
            k = v.name.upper()
            if v.klass in klasses and not v.constant \
                    and not self.is_instance(k) \
                    and not _is_exception_type(v.type):
                candidates.add(k)
        # (every call writes ENO, also one that is not enabled)
        candidates |= {k for k in self.names if k.startswith('%')}
        candidates |= {k for k in self.members
                       if not k.endswith('.ENO') and self.is_instance(k.rpartition('.')[0])}
        self.state_vars = {k for k in candidates if _written_in(self._cell(k), live)
                           and _written_in(self._cell(k), written)}
        for k in self.state_vars:
            self._add(k, {STATE})
        certain = set().union(*(defs for _, defs, _ in ud.values()))
        self.set_in_loops = {k for k in self.state_vars if not _written_in(self._cell(k), certain)}


def _names(stmts):
    """How many times ``stmts`` name every variable (upper case)."""
    return Counter(x.upper() for s in A.walk_stmts(stmts) for e in A.stmt_exprs(s) for x in A.expr_vars(e))


def _runs(loop):
    """Whether the body of the FOR ``loop`` certainly runs: ``FOR k := 1 TO 3``."""
    first, last, step = (e.value if isinstance(e, A.Const) else None for e in (loop.start, loop.end, loop.step))
    return isinstance(first, int) and isinstance(last, int) and loop.step is None and first <= last


def _written_in(name, written):
    """Whether ``name`` or a block that holds it is in ``written``."""
    while name and name not in written:
        name = '' if name.startswith('%') else name.rpartition('.')[0]
    return bool(name)


def _member_names(info):
    """``(root, member)`` (upper case) for every ``root.member`` that the POU
    mentions: in an expression, or as an output or parameter of a call."""
    names = set()
    for s in A.walk_stmts(info.pou.body):
        for e in A.stmt_exprs(s):
            names.update(x.upper() for x in A.expr_vars(e))
        calls = [s] if isinstance(s, A.CallStmt) else []
        calls += [c for e in A.stmt_exprs(s) for c in A.walk_expr(e) if isinstance(c, A.Call)]
        for c in calls:
            names.update('%s.%s' % (c.name.upper(), a.name.upper()) for a in c.args if a.name)
            called = A.callee(info.program, info.pou, c.name)
            for param, _ in A.in_out_arguments(called, c.args) if called is not None else ():
                names.add('%s.%s' % (c.name.upper(), param.name.upper()))
    return sorted(tuple(n.split('.', 1)) for n in names if '.' in n and not n.startswith('%'))


def _member_tags(info, root, member, by_type):
    """The tags that the code of the block instance ``root`` gives to its
    member (``y``, or ``inner.y``). The tags of the actual inputs already flow
    into it: INPUT stays only for what comes from outside the program."""
    block = (info.instance_type(A.plain_name(root)) or '').rpartition(' OF ')[2]
    callee = by_type.get(block)
    if callee is None or callee.pou.kind != 'FUNCTION_BLOCK':
        return set()
    tags = set(callee.var_tags(member))
    if '.' in member:
        tags |= _member_tags(callee, *member.split('.', 1), by_type)
    return tags if OUTSIDE in tags else tags - {INPUT}


def _address_groups(infos, refs):
    """``[((info, name), [(info, name)...])]`` for every name of a variable that
    shares memory with others: the names of an address, the whole and its bits."""
    items = []
    for name, info in infos.items():
        used = {x.upper() for s in A.walk_stmts(info.pou.body) for e in A.stmt_exprs(s)
                for x in A.expr_vars(e) if x.startswith('%')}
        items += [(direct_variable(x), info, x) for x in sorted(used)]
        items += [(v, info, v.name.upper()) for v in info.pou.vars
                  if v.location and v.name.upper() not in refs[name]]
        items += [(info.globals[g], info, g) for g in sorted(refs[name]) if info.globals[g].location]
    places = AddressMap()
    for item in items:
        places.add(item[0], item)
    out = []
    for item in items:
        others = [(i, x) for (_, i, x), _ in places.find(item[0]) if (i, x) != item[1:]]
        if others:
            out.append((item[1:], others))
    return out


def _global_refs(info):
    """Names (upper case) by which a POU refers to global variables."""
    out = set()
    for g in info.globals:
        d = info.decls.get(g)
        if d is None or d.klass in (A.EXTERNAL, A.GLOBAL):
            out.add(g)
    return out


def analyse_program(program, pcfg):
    """Returns ``{pou name: PouInfo}`` for every POU of the program."""
    locations = Locations(program)
    infos = {cfg.name: PouInfo(cfg.pou, program, cfg, locations) for cfg in pcfg}
    by_type = {name.upper(): info for name, info in infos.items()}
    refs = {name: _global_refs(info) for name, info in infos.items()}
    functions = {}
    for info in infos.values():
        info.function_tags = functions
    members = {name: _member_names(info) for name, info in infos.items()}
    same_address = _address_groups(infos, refs)
    changed = True
    while changed:
        changed = False
        # globals, and the members of the global blocks: the tags given by
        # every POU that refers to them
        shared = {}
        for name, info in infos.items():
            for key, tags in info.tags.items():
                if key.split('.')[0] in refs[name]:
                    shared.setdefault(key, set()).update(tags)
        for name, info in infos.items():
            for key, tags in shared.items():
                if key.split('.')[0] in refs[name]:
                    changed |= info._add(key, tags)
        # the variables that share memory
        for (info, key), others in same_address:
            changed |= info._add(key, set().union(*(i.tags.get(k, ()) for i, k in others)))
        # functions: the tags that the body gives the result and the outputs
        # (INPUT: see _member_tags)
        for callee in infos.values():
            if callee.pou.kind == 'FUNCTION':
                key = callee.pou.name.upper()
                tags = set(functions.get(key, ()))
                for m in [key] + [x.name for x in callee.pou.vars if x.klass in (A.OUTPUT, A.INOUT)]:
                    given = callee.var_tags(m)
                    tags |= given if OUTSIDE in given else given - {INPUT}
                changed |= tags != functions.get(key, set())
                functions[key] = tags
        for name, info in infos.items():
            for root, m in members[name]:
                tags = _member_tags(info, root, m, by_type)
                if m == 'ENO' and tags:
                    tags = tags | {ENO}
                changed |= info._add('%s.%s' % (root, m), tags)
        if changed:
            for info in infos.values():
                info._propagate()
    return infos
