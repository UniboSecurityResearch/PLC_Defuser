"""
Variable provenance analysis used by the Trigger Detector.

Every variable of a POU receives a set of *tags* describing where its value
can come from:

``INPUT``  value controlled from outside the POU (VAR_INPUT / VAR_IN_OUT,
           physical inputs ``%I``, Modbus-writable memory ``%M``, and the
           Modbus-writable ``%Q`` locations that no POU writes);
``TIME``   time values and timer/RTC outputs (TON, TOF, TP, TONR, RTC);
``STATE``  values that persist across scan cycles and are updated by the
           POU itself (upward-exposed locals, counters, latches);
``ERROR``  exception codes (``__SYSTEM.ExceptionCode``, ``__CATCH`` variable);
``ENO``    the enable-output flag that OpenPLC/Beremiz propagate between
           LD/FBD elements.

Tags are propagated flow-insensitively through assignments and calls until a
fixed point is reached, within each POU and between POUs: the outputs of a
user function block instance carry the tags its body gives them, and a
global variable carries the tags of every POU that writes it.
"""

from .st import ast as A
from .cfg.model import DECISION

INPUT, TIME, STATE, ERROR, ENO = 'input', 'time', 'state', 'error', 'eno'

TIME_TYPES = {'TIME', 'DATE', 'TOD', 'TIME_OF_DAY', 'DT', 'DATE_AND_TIME', 'LTIME'}
REAL_TYPES = {'REAL', 'LREAL'}
BOOL_TYPES = {'BOOL'}

from .stdlib import (TIMER_FBS, COUNTER_FBS, LATCH_FBS, EDGE_FBS, STANDARD_FBS,
                     STD_FB_MEMBERS)


def _assigns(pou, name):
    return any(isinstance(s, A.Assign) and isinstance(s.target, A.Var)
               and s.target.name.upper() == name for s in A.walk_stmts(pou.body))


def _is_exception_type(t):
    return 'EXCEPTION' in (t or '').upper()


class PouInfo:
    """Provenance tags and types of the variables of one POU."""

    def __init__(self, pou, program, cfg=None):
        self.pou = pou
        self.program = program
        self.cfg = cfg
        self.decls = {v.name.upper(): v for v in pou.vars}
        self.globals = {v.name.upper(): v for v in program.global_vars}
        for conf in program.configurations:
            for v in conf.global_vars:
                self.globals.setdefault(v.name.upper(), v)
        self.tags = {}
        self.state_vars = set()
        self._init_tags()
        if cfg is not None:
            self._state_from_liveness()
        self._propagate()

    # ---------------------------------------------------------------- types
    def decl(self, name):
        key = name.upper()
        return self.decls.get(key) or self.globals.get(key)

    def instance_type(self, root):
        d = self.decl(root)
        return d.type.upper() if d is not None and d.type else None

    def is_instance(self, name):
        t = self.instance_type(name)
        return t is not None and (t in STD_FB_MEMBERS or self._user_fb(t) is not None)

    def _user_fb(self, type_name):
        p = self.program.pou(type_name)
        return p if p is not None and p.kind == 'FUNCTION_BLOCK' else None

    def var_type(self, name):
        parts = name.split('.')
        if len(parts) == 1:
            d = self.decl(name)
            return d.type.upper() if d is not None and d.type else None
        t = self.instance_type(parts[0])
        if t is None:
            return None
        member = parts[1].upper()
        if t in STD_FB_MEMBERS:
            return STD_FB_MEMBERS[t].get(member)
        fb = self._user_fb(t)
        if fb is not None:
            if member in ('EN', 'ENO'):
                return 'BOOL'
            d = fb.var(member)
            return d.type.upper() if d is not None and d.type else None
        return None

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

    def is_bool(self, e):
        return self.expr_type(e) in BOOL_TYPES

    # ----------------------------------------------------------------- tags
    def _add(self, name, tags):
        key = name.upper()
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
            loc = (v.location or '').upper()
            if v.klass == A.EXTERNAL:
                g = self.globals.get(v.name.upper())
                loc = (g.location or '').upper() if g is not None else ''
            if loc.startswith('%I') or loc.startswith('%M') or (
                    loc.startswith('%Q') and not self._written(v.name)):
                # %Q coils and holding registers are Modbus-writable too: an
                # output location the program never writes is an input
                self._add(v.name, {INPUT})
            if t in TIME_TYPES:
                self._add(v.name, {TIME})
            if _is_exception_type(t):
                self._add(v.name, {ERROR})
        for s in A.walk_stmts(pou.body):
            if isinstance(s, A.Try) and s.catch_var:
                self._add(s.catch_var, {ERROR})

    def _written(self, name):
        """Whether any POU of the program writes the variable ``name``."""
        key = name.upper()
        for pou in self.program.pous:
            for s in A.walk_stmts(pou.body):
                if isinstance(s, A.Assign):
                    t = s.target
                    while isinstance(t, A.Index):
                        t = t.base
                    if isinstance(t, A.Var) and t.name.upper() == key:
                        return True
                elif isinstance(s, (A.CallStmt,)):
                    if any(a.output and isinstance(a.value, A.Var)
                           and a.value.name.upper() == key for a in s.args):
                        return True
                if isinstance(s, A.Assign) and isinstance(s.value, A.Call):
                    if any(a.output and isinstance(a.value, A.Var)
                           and a.value.name.upper() == key for a in s.value.args):
                        return True
        return False

    def tags_of(self, e):
        out = set()
        for x in A.walk_expr(e):
            if isinstance(x, A.Var):
                out |= self.var_tags(x.name)
            elif isinstance(x, A.Const) and x.type in TIME_TYPES:
                out.add(TIME)
            elif isinstance(x, A.ExceptionRaised):
                out.add(ERROR)
        return out

    def var_tags(self, name):
        key = name.upper()
        if key in self.tags:
            return self.tags[key]
        if key.endswith('.ENO'):
            return {ENO}
        parts = key.split('.')
        if len(parts) > 1:
            t = self.instance_type(parts[0])
            if t in TIMER_FBS:
                return {TIME}
            if t in COUNTER_FBS or t in LATCH_FBS:
                return {STATE}
        return set()

    def _call_effects(self, name, args, result_target=None):
        """Tags flowing out of a call: into ``inst.member`` for FB instances,
        into output bindings and into the variable receiving the result."""
        changed = False
        in_tags = set()
        for a in args:
            if not a.output and not (a.name and a.name.upper() == 'EN'):
                in_tags |= self.tags_of(a.value)
        root = name.split('.')[0]
        itype = self.instance_type(root) if self.is_instance(root) else None
        out_tags = set(in_tags)
        if itype in TIMER_FBS:
            out_tags.add(TIME)
        elif itype in COUNTER_FBS or itype in LATCH_FBS:
            out_tags.add(STATE)
        if itype is not None:
            members = STD_FB_MEMBERS.get(itype)
            fb = None
            if members is None:
                fb = self._user_fb(itype)
                members = {v.name.upper(): v.type for v in fb.outputs} if fb else {}
            for m in members:
                changed |= self._add('%s.%s' % (root, m), out_tags)
            changed |= self._add('%s.ENO' % root, {ENO})
            if fb is not None and _assigns(fb, 'ENO'):
                # a user FB that computes its own ENO: not an OpenPLC guard
                changed |= self._add('%s.ENO' % root, out_tags)
        for a in args:
            if a.output and isinstance(a.value, A.Var):
                if a.name and a.name.upper() == 'ENO':
                    changed |= self._add(a.value.name, {ENO})
                else:
                    changed |= self._add(a.value.name, out_tags)
        if result_target is not None:
            changed |= self._add(result_target, out_tags)
        return changed

    def _propagate(self):
        stmts = list(A.walk_stmts(self.pou.body))
        for s in stmts:
            if isinstance(s, A.For):
                stmts.append(A.Assign(A.Var(s.var), A.BinOp('+', s.start, s.end), s.line))
        for _ in range(50):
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
                    for c in A.walk_expr(s.value):
                        if isinstance(c, A.Call) and c is not s.value:
                            changed |= self._call_effects(c.name, c.args)
                elif isinstance(s, A.CallStmt):
                    changed |= self._call_effects(s.name, s.args)
            if not changed:
                break

    # ------------------------------------------------------------- liveness
    def _block_use_def(self, block):
        uses, defs = set(), set()

        def read(e, defs):
            for x in A.walk_expr(e):
                if isinstance(x, A.Var):
                    k = x.name.upper()
                    if '.' not in k and k not in defs:
                        uses.add(k)

        def visit(s, defs):
            if isinstance(s, A.Assign):
                read(s.value, defs)
                t = s.target
                if isinstance(t, A.Var):
                    if '.' not in t.name:
                        defs.add(t.name.upper())
                else:
                    read(t, defs)
            elif isinstance(s, A.CallStmt):
                for a in s.args:
                    if not a.output:
                        read(a.value, defs)
                for a in s.args:
                    if a.output and isinstance(a.value, A.Var) and '.' not in a.value.name:
                        defs.add(a.value.name.upper())
            # a loop kept whole in an execution block: the body of WHILE and
            # FOR may run zero times, so its assignments do not kill
            elif isinstance(s, A.While):
                read(s.cond, defs)
                inner = set(defs)
                for b in s.body:
                    visit(b, inner)
            elif isinstance(s, A.For):
                for e in (s.start, s.end, s.step):
                    if e is not None:
                        read(e, defs)
                defs.add(s.var.upper())
                inner = set(defs)
                for b in s.body:
                    visit(b, inner)
            elif isinstance(s, A.Repeat):
                for b in s.body:
                    visit(b, defs)
                read(s.until, defs)

        if block.kind == DECISION:
            if block.construct not in ('TRY',) and block.condition is not None:
                read(block.condition, defs)
            return uses, defs
        for s in block.statements:
            visit(s, defs)
        return uses, defs

    def _state_from_liveness(self):
        """A local (or FB output) is state when its value at the beginning
        of the scan can be observed, i.e. it is live at the entry block and
        the POU itself writes it (otherwise it is a constant parameter)."""
        if self.pou.kind == 'FUNCTION':
            return
        cfg = self.cfg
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
                uses, defs = ud[b]
                new = uses | (out - defs)
                if new != live_in[b]:
                    live_in[b] = new
                    changed = True
        written = set()
        for uses, defs in ud.values():
            written |= defs
        candidates = set()
        for v in self.pou.vars:
            k = v.name.upper()
            if v.klass in (A.LOCAL, A.OUTPUT, A.EXTERNAL, A.GLOBAL) and not v.constant \
                    and not k.startswith('_TMP_') and not self.is_instance(k) \
                    and not _is_exception_type(v.type):
                candidates.add(k)
        self.state_vars = live_in[cfg.entry] & written & candidates
        for k in self.state_vars:
            self._add(k, {STATE})


def _global_refs(info):
    """Names (upper case) by which a POU refers to global variables."""
    out = set()
    for g in info.globals:
        d = info.decls.get(g)
        if d is None or d.klass == A.EXTERNAL:
            out.add(g)
    return out


def analyse_program(program, pcfg):
    """Returns ``{pou name: PouInfo}`` for every POU of the program."""
    infos = {cfg.name: PouInfo(cfg.pou, program, cfg) for cfg in pcfg}
    by_type = {name.upper(): info for name, info in infos.items()}
    refs = {name: _global_refs(info) for name, info in infos.items()}
    for _ in range(20):
        changed = False
        # globals: the tags given by every POU that refers to them
        shared = {}
        for name, info in infos.items():
            for g in refs[name]:
                shared.setdefault(g, set()).update(info.tags.get(g, ()))
        for name, info in infos.items():
            for g in refs[name]:
                changed |= info._add(g, shared[g])
        # user FB instances: the tags that the body of the FB gives its
        # outputs (the tags of the actual inputs already flow into them)
        for info in infos.values():
            for v in info.pou.vars:
                callee = by_type.get((v.type or '').upper())
                if callee is None or callee.pou.kind != 'FUNCTION_BLOCK':
                    continue
                for m in [x.name for x in callee.pou.outputs] + ['ENO']:
                    tags = callee.tags.get(m.upper(), set()) - {INPUT}
                    if m.upper() == 'ENO' and tags:
                        tags = tags | {ENO}
                    if tags:
                        changed |= info._add('%s.%s' % (v.name, m), tags)
        if not changed:
            break
        for info in infos.values():
            info._propagate()
    return infos
