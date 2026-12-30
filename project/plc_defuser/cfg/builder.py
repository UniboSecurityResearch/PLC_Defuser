"""
CFG Builder (Algorithm 1).

For every POU an entry block is created and annotated with the variables of
the POU interface; the body is then split into execution blocks (straight-line
code) and decision blocks (instructions that can generate several branches:
IF/ELSIF, CASE, ``__TRY``/``__CATCH`` and calls whose execution is enabled by
an ``EN`` condition, e.g. a function block driven by a timer output).
Conditional edges carry the branch condition; a termination block closes the
graph. A loop whose body is straight-line code is an instruction of an
execution block, as the ``WHILE`` of block b5 in Fig. 8; a loop
whose body branches gets a decision block and a back edge, so that the
conditions inside it have their own path conditions.
"""

from dataclasses import dataclass
from typing import Optional

from ..st import ast as A
from ..st.exprutil import negate, disj_all
from .model import (Block, Edge, PouCFG, ProgramCFG, ENTRY, DECISION, EXECUTION,
                    TERMINATION, SEQUENTIAL, CONDITIONAL)

from ..stdlib import STANDARD_FBS


@dataclass
class Pending:
    """A dangling edge waiting for its destination block."""
    src: str
    label: str = ''
    condition: Optional[A.Expr] = None

    @property
    def kind(self):
        return CONDITIONAL if self.condition is not None else SEQUENTIAL


def enable_condition(stmt):
    """Returns the EN expression of a call statement (or of a function call
    assigned to a variable) when it is not the constant TRUE."""
    call = None
    if isinstance(stmt, A.CallStmt):
        call = stmt
    elif isinstance(stmt, A.Assign) and isinstance(stmt.value, A.Call):
        call = stmt.value
    if call is None:
        return None
    en = call.arg('EN')
    if en is None or (isinstance(en, A.Const) and en.value is True):
        return None
    return en


class CFGBuilder:
    def __init__(self, program):
        self.program = program
        self.counter = 0
        self.result = ProgramCFG(program)

    # ----------------------------------------------------------------- blocks
    def new_block(self, kind, line=0, **kw):
        bid = 'B%d' % self.counter
        self.counter += 1
        b = Block(id=bid, pou=self.cfg.pou.name, kind=kind, first_line=line, last_line=line, **kw)
        return self.cfg.add_block(b)

    def connect(self, preds, dst, back=False):
        for p in preds:
            self.cfg.add_edge(Edge(p.src, dst.id, p.kind, p.condition, p.label, back))

    # ------------------------------------------------------------------- POUs
    def build(self):
        for pou in self.program.pous:
            self.result.pous[pou.name] = self.build_pou(pou)
        return self.result

    def build_pou(self, pou):
        self.cfg = PouCFG(pou)
        self.loop_exits = []
        self.loop_continues = []
        self.returns = []
        self.instances = {v.name.upper(): v.type for v in pou.vars}
        entry = self.new_block(ENTRY, line=pou.line, variables=list(pou.vars))
        self.cfg.entry = entry.id
        preds = self.seq(pou.body, [Pending(entry.id)])
        term = self.new_block(TERMINATION, line=pou.end_line)
        self.connect(preds + self.returns, term)
        self.cfg.exit = term.id
        return self.cfg

    # ------------------------------------------------------------- statements
    def is_simple(self, s):
        if isinstance(s, (A.While, A.For, A.Repeat)):
            return all(self.is_simple(b) for b in s.body)
        return isinstance(s, (A.Assign, A.CallStmt, A.Empty)) and enable_condition(s) is None

    def seq(self, stmts, preds):
        cur = None
        for s in stmts:
            # statements after EXIT/RETURN get blocks without predecessors
            # (dead code stays visible in the graph but is unreachable)
            if self.is_simple(s):
                if cur is None:
                    cur = self.new_block(EXECUTION, line=s.line)
                    self.connect(preds, cur)
                    preds = [Pending(cur.id)]
                cur.statements.append(s)
                cur.last_line = max(cur.last_line, s.line)
                self.record_calls(s, cur)
            else:
                cur = None
                preds = self.compound(s, preds)
        return preds

    def record_calls(self, stmt, block):
        self._record(A.stmt_calls(stmt), block)

    def record_condition_calls(self, exprs, block):
        """Functions called in the condition of a decision block."""
        names = []
        for e in exprs:
            if e is not None:
                names.extend(c.name for c in A.walk_expr(e) if isinstance(c, A.Call))
        self._record(names, block)

    def _record(self, names, block):
        for name in names:
            pou = A.callee(self.program, self.cfg.pou, name)
            callee = pou.name if pou is not None else self.instances.get(name.split('.')[0].upper())
            instance = name
            if callee is None or pou is not None and pou.kind == 'FUNCTION':
                callee = name            # function call
                instance = None
            if self.program.pou(callee) is not None or callee.upper() in STANDARD_FBS:
                self.result.calls.append((self.cfg.pou.name, block.id, callee, instance))

    def compound(self, s, preds):
        if isinstance(s, A.If):
            return self.build_if(s, preds)
        if isinstance(s, A.Case):
            return self.build_case(s, preds)
        if isinstance(s, A.While):
            return self.build_while(s, preds)
        if isinstance(s, A.For):
            return self.build_for(s, preds)
        if isinstance(s, A.Repeat):
            return self.build_repeat(s, preds)
        if isinstance(s, A.Try):
            return self.build_try(s, preds)
        if isinstance(s, A.Exit):
            if self.loop_exits:
                self.loop_exits[-1].extend(preds)
            return []
        if isinstance(s, A.Continue):
            if self.loop_continues:
                self.loop_continues[-1].extend(preds)
            return []
        if isinstance(s, A.Return):
            self.returns.extend(preds)
            return []
        if isinstance(s, (A.CallStmt, A.Assign)):
            return self.build_enabled_call(s, preds)
        raise TypeError('unexpected statement %r' % s)

    def build_if(self, s, preds):
        outs = []
        for i, (cond, body) in enumerate(s.branches):
            line = s.branch_lines[i] if s.branch_lines and i < len(s.branch_lines) else s.line
            d = self.new_block(DECISION, line=line, construct='IF' if i == 0 else 'ELSIF',
                               condition=cond, node=s)
            self.record_condition_calls([cond], d)
            self.connect(preds, d)
            outs += self.seq(body, [Pending(d.id, 'true', cond)])
            preds = [Pending(d.id, 'false', negate(cond))]
        if s.else_body is not None:
            outs += self.seq(s.else_body, preds)
        else:
            outs += preds
        return outs

    def case_condition(self, selector, labels):
        terms = []
        for lab in labels:
            if lab.high is None or str(lab.high) == str(lab.low):
                terms.append(A.BinOp('=', selector, lab.low))
            else:
                terms.append(A.BinOp('AND', A.BinOp('>=', selector, lab.low),
                                     A.BinOp('<=', selector, lab.high)))
        return disj_all(terms)

    def build_case(self, s, preds):
        d = self.new_block(DECISION, line=s.line, construct='CASE', condition=s.selector, node=s)
        self.record_condition_calls([s.selector], d)
        self.connect(preds, d)
        outs = []
        conds = []
        for labels, body in s.cases:
            c = self.case_condition(s.selector, labels)
            conds.append(c)
            # one label per branch: each branch is a distinct guarded region
            label = 'case %s' % ','.join(str(l) for l in labels)
            outs += self.seq(body, [Pending(d.id, label, c)])
        else_cond = negate(disj_all(conds)) if conds else A.TRUE
        outs += self.seq(s.else_body or [], [Pending(d.id, 'else', else_cond)])
        return outs

    def build_while(self, s, preds):
        h = self.new_block(DECISION, line=s.line, construct='WHILE', condition=s.cond, node=s)
        self.record_condition_calls([s.cond], h)
        self.connect(preds, h)
        self.loop_exits.append([])
        self.loop_continues.append([])
        body_out = self.seq(s.body, [Pending(h.id, 'loop_body', s.cond)])
        self.connect(body_out + self.loop_continues.pop(), h, back=True)
        exits = self.loop_exits.pop()
        return [Pending(h.id, 'loop_exit', negate(s.cond))] + exits

    def build_for(self, s, preds):
        # the initialisation and the increment are synthetic statements: the
        # block keeps the FOR as its node (the statement symexec executes)
        init = self.new_block(EXECUTION, line=s.line, node=s)
        init.statements.append(A.Assign(A.Var(s.var), s.start, line=s.line))
        self.connect(preds, init)
        step = s.step if s.step is not None else A.Const(1, 'ANY_INT', '1')
        descending = isinstance(step, A.Const) and isinstance(step.value, (int, float)) and step.value < 0
        cond = A.BinOp('>=' if descending else '<=', A.Var(s.var), s.end)
        h = self.new_block(DECISION, line=s.line, construct='FOR', condition=cond, node=s)
        self.record_condition_calls([s.start, s.end, s.step], h)
        self.connect([Pending(init.id)], h)
        self.loop_exits.append([])
        self.loop_continues.append([])
        body_out = self.seq(s.body, [Pending(h.id, 'loop_body', cond)])
        inc = self.new_block(EXECUTION, line=s.end_line or s.line)
        inc.statements.append(A.Assign(A.Var(s.var), A.BinOp('+', A.Var(s.var), step), line=s.line))
        self.connect(body_out + self.loop_continues.pop(), inc)
        self.connect([Pending(inc.id)], h, back=True)
        exits = self.loop_exits.pop()
        return [Pending(h.id, 'loop_exit', negate(cond))] + exits

    def build_repeat(self, s, preds):
        first_index = self.counter
        self.loop_exits.append([])
        self.loop_continues.append([])
        body_out = self.seq(s.body, preds)
        d = self.new_block(DECISION, line=s.end_line or s.line, construct='REPEAT',
                           condition=s.until, node=s)
        self.record_condition_calls([s.until], d)
        self.connect(body_out + self.loop_continues.pop(), d)
        body_entry = 'B%d' % first_index if first_index < self.counter - 1 else d.id
        self.cfg.add_edge(Edge(d.id, body_entry, CONDITIONAL, negate(s.until), 'loop_body', True))
        exits = self.loop_exits.pop()
        return [Pending(d.id, 'loop_exit', s.until)] + exits

    def build_try(self, s, preds):
        d = self.new_block(DECISION, line=s.line, construct='TRY',
                           condition=A.ExceptionRaised(s.catch_var or 'exc'), node=s)
        self.connect(preds, d)
        exc = A.ExceptionRaised(s.catch_var or 'exc')
        outs = self.seq(s.body, [Pending(d.id, 'try', negate(exc))])
        outs += self.seq(s.catch_body, [Pending(d.id, 'catch', exc)])
        if s.finally_body:
            outs = self.seq(s.finally_body, outs)
        return outs

    def build_enabled_call(self, s, preds):
        en = enable_condition(s)
        d = self.new_block(DECISION, line=s.line, construct='ENABLE', condition=en, node=s)
        self.connect(preds, d)
        ex = self.new_block(EXECUTION, line=s.line)
        ex.statements.append(s)
        self.record_calls(s, ex)
        self.connect([Pending(d.id, 'enable', en)], ex)
        return [Pending(ex.id), Pending(d.id, 'skip', negate(en))]


def build_cfg(program):
    """Builds the CFG of every POU of ``program``."""
    return CFGBuilder(program).build()
