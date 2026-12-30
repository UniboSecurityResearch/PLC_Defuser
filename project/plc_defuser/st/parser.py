"""
Recursive-descent parser for IEC 61131-3 Structured Text.

The parser builds the AST defined in :mod:`plc_defuser.st.ast`. It accepts
complete OpenPLC programs (``PROGRAM``, ``FUNCTION_BLOCK``, ``FUNCTION``,
``CONFIGURATION``) and the blocks of Siemens SCL (an ``ORGANIZATION_BLOCK``
is read as a ``PROGRAM``), replaces sequential function charts with the
statements they execute (:mod:`plc_defuser.st.sfc`) and the calls of the
actions of a POU with their code, and recovers from local
syntax errors: the offending statement is skipped and a warning is recorded
in ``Program.warnings``.
"""

import copy
import re

from . import ast as A
from . import sfc
from .lexer import tokenize, Token, is_siemens
from ..stdlib import SIEMENS_FBS, STANDARD_FUNCTIONS, STD_FB_MEMBERS


class ParseError(Exception):
    def __init__(self, msg, token=None):
        line = token.line if token is not None else '?'
        super().__init__('line %s: %s' % (line, msg))
        self.msg = msg
        self.token = token


POU_END = {'END_PROGRAM', 'END_FUNCTION_BLOCK', 'END_FUNCTION'}
HARD_STOP = POU_END | {'END_CONFIGURATION', 'PROGRAM', 'FUNCTION_BLOCK',
                       'FUNCTION', 'CONFIGURATION'}
VAR_SECTIONS = {
    'VAR': A.LOCAL, 'VAR_INPUT': A.INPUT, 'VAR_OUTPUT': A.OUTPUT,
    'VAR_IN_OUT': A.INOUT, 'VAR_TEMP': A.TEMP, 'VAR_EXTERNAL': A.EXTERNAL,
    'VAR_GLOBAL': A.GLOBAL,
}
STRAY_ENDS = {'END_IF', 'END_CASE', 'END_WHILE', 'END_FOR', 'END_REPEAT',
              '__ENDTRY', 'END_VAR', 'ELSIF', 'ELSE', 'THEN', 'DO', 'OF',
              '__CATCH', '__FINALLY', 'UNTIL'}
# Siemens SCL: lines between the name of a block and its variables
BLOCK_ATTRIBUTES = {'TITLE', 'VERSION', 'AUTHOR', 'FAMILY', 'NAME', 'KNOW_HOW_PROTECT'}
MAX_ACTION_STATEMENTS = 5000        # copied from the actions of a POU, which can call each other
MAX_ACTION_DEPTH = 200              # actions that call each other in a chain
SIEMENS_CALLS = {'TON', 'TOF', 'TP', 'TONR', 'CTU', 'CTD', 'CTUD'}      # #timer.TON(...)


class Parser:
    def __init__(self, text, source_name=''):
        self.text = text
        self.warnings = []
        self.tokens = tokenize(text, self.warnings)
        self.siemens = is_siemens(text)
        self.fb_calls = {}          # Siemens: instance(upper) -> (name, type, line)
        self.actions = {}           # POU (upper) -> the names of its actions (upper)
        self.steps = {}             # SFC steps of the POU being read: upper -> name
        self.timed_steps = set()    # those whose elapsed time is read
        self.stop_words = {'END_ORGANIZATION_BLOCK'}
        self.pos = 0
        self.source_name = source_name
        self.term_stack = []

    # ------------------------------------------------------------------ utils
    @property
    def tok(self):
        return self.tokens[self.pos]

    def peek(self, k=1):
        idx = min(self.pos + k, len(self.tokens) - 1)
        return self.tokens[idx]

    def advance(self):
        t = self.tokens[self.pos]
        if t.kind != 'EOF':
            self.pos += 1
        return t

    def accept_kw(self, *names):
        if self.tok.is_kw(*names):
            return self.advance()
        return None

    def accept_op(self, *ops):
        if self.tok.is_op(*ops):
            return self.advance()
        return None

    def expect_kw(self, *names):
        if not self.tok.is_kw(*names):
            raise ParseError('expected %s, found %r' % ('/'.join(names), self.tok.text), self.tok)
        return self.advance()

    def expect_op(self, op):
        if op == ':=' and self._loose_assign():
            return
        if not self.tok.is_op(op):
            raise ParseError('expected %r, found %r' % (op, self.tok.text), self.tok)
        return self.advance()

    def _loose_assign(self):
        """Accepts ``: =`` (with a blank) as an assignment operator."""
        if self.tok.is_op(':') and self.peek().is_op('='):
            self.warn('non-standard assignment operator ": ="', self.tok)
            self.advance()
            self.advance()
            return True
        return False

    def at_assign(self):
        return self.tok.is_op(':=') or (self.tok.is_op(':') and self.peek().is_op('='))

    def expect_ident(self):
        if self.tok.kind == 'ID':
            return self.advance().value
        # keywords are sometimes used as identifiers (e.g. a variable "ON")
        if self.tok.kind == 'KW' and self.tok.value not in HARD_STOP:
            return self.advance().text
        raise ParseError('expected identifier, found %r' % self.tok.text, self.tok)

    def warn(self, msg, token=None, kind=str):
        line = token.line if token is not None else self.tok.line
        self.warnings.append(kind('%s:%s: %s' % (self.source_name or '<st>', line, msg)))

    def skip_to_semicolon(self, stop_kws=()):
        while self.tok.kind != 'EOF':
            if self.tok.kind == 'KW' and (self.tok.value in HARD_STOP or self.tok.value in stop_kws):
                return
            if self.advance().is_op(';'):
                return

    # -------------------------------------------------------------- top level
    def parse(self):
        prog = A.Program(source=self.text, source_name=self.source_name)
        while self.tok.kind != 'EOF':
            t = self.tok
            try:
                if t.is_kw('PROGRAM', 'FUNCTION_BLOCK', 'FUNCTION'):
                    prog.pous.append(self.parse_pou())
                elif t.is_kw('CONFIGURATION'):
                    prog.configurations.append(self.parse_configuration(prog))
                elif t.is_kw('TYPE'):
                    self.skip_type_section()
                elif t.is_kw('VAR_GLOBAL'):
                    prog.global_vars.extend(self.parse_var_section())
                elif self.at_word('ORGANIZATION_BLOCK') and self.peek().kind == 'ID':
                    prog.pous.append(self.parse_pou())
                elif self.at_word('DATA_BLOCK') and self.peek().kind == 'ID':
                    self.warn('data block %s is not modelled: its variables can hold any value'
                              % self.peek().text, t)
                    while self.tok.kind != 'EOF' and not self.at_word('END_DATA_BLOCK') \
                            and not self.at_stop():
                        self.advance()
                    if not self.at_word('END_DATA_BLOCK'):
                        self.warn('missing END_DATA_BLOCK', kind=A.Omitted)
                        continue
                    self.advance()
                elif t.kind == 'ID' and self._truncated_pou_keyword(t):
                    kw = self._truncated_pou_keyword(t)
                    self.warn('reading %r as %s' % (t.text, kw), t)
                    self.tokens[self.pos] = Token('KW', kw, t.text, t.line)
                    prog.pous.append(self.parse_pou())
                else:
                    self.warn('unexpected token %r at top level' % t.text, t, A.Omitted)
                    self.advance()
            except ParseError as err:
                self.warn(err.msg, err.token or t,
                          str if t.is_kw('TYPE', 'CONFIGURATION', 'VAR_GLOBAL') else A.Omitted)
                # resynchronise on the next top-level keyword
                self.advance()
                while self.tok.kind != 'EOF' and not self.tok.is_kw(
                        'PROGRAM', 'FUNCTION_BLOCK', 'FUNCTION', 'CONFIGURATION', 'TYPE'):
                    self.advance()
        self.repeated_names(prog)
        self.link_globals(prog)
        self.other_calls(prog)
        prog.warnings = self.warnings
        return prog

    def repeated_names(self, prog):
        """Only the first of the POUs with the same name is in the model (some
        projects hold the same POU twice)."""
        def code(pou):
            return re.sub(r'\w*lines?=(?:\d+|None|\[[^\]]*\])', '', repr(pou)).upper()
        for pou in prog.pous:
            first = prog.pou(pou.name)
            if first is not pou and code(first) != code(pou):
                self.warnings.append(A.Omitted(
                    '%s:%s: %s %s has the name of another POU: its code is not in the model'
                    % (self.source_name or '<st>', pou.line, pou.kind, pou.name)))

    def other_calls(self, prog):
        """Reports the calls that the analysis does not follow: of a block in
        an array, of the block that a block extends (``SUPER^()``), and of the
        actions that are still in the program, from another POU (``fb1.Step()``),
        with arguments or in an expression."""
        names = set().union(*self.actions.values())
        for pou in prog.pous:
            for s in A.walk_stmts(pou.body):
                calls = [(s.name, False)] if isinstance(s, A.CallStmt) else []
                calls += [(c.name, c.name.upper() in STANDARD_FUNCTIONS and any(
                    not a.output and (a.name or '').upper() != 'EN' for a in c.args))
                          for e in A.stmt_exprs(s) for c in A.walk_expr(e) if isinstance(c, A.Call)]
                for name, function in calls:        # MOVE(x) is the function, not an action Move
                    before, _, last = name.upper().rpartition('.')
                    if '[' in name:
                        what = 'a block in an array'
                    elif name.upper().startswith('SUPER^'):
                        what = 'the block that this one extends'
                    elif last not in names or function and not before \
                            or A.callee(prog, pou, name) is not None:
                        continue
                    else:
                        holder = A.callee(prog, pou, before) if before else pou
                        if holder is not None and holder.var(last) is not None:
                            continue                    # a standard block with that name
                        what = 'an action'
                    msg = '%s:%s: the call %s() of %s is not in the model' % (
                        self.source_name or '<st>', s.line, name, what)
                    if msg not in self.warnings:
                        self.warnings.append(A.Omitted(msg))

    def link_globals(self, prog):
        """The VAR_GLOBAL of a program are global variables like the others;
        a VAR_EXTERNAL that is none of them is reported, and so are another
        view of a variable (``b AT w``) and an address of a VAR_TEMP or of a
        variable of a function, which the standard does not allow."""
        for pou in prog.pous:
            for v in pou.vars:
                if v.location and not v.location.startswith('%'):
                    self.warnings.append(A.Omitted(
                        '%s:%s: %s of %s is another view of the memory of %s: what they share is not in '
                        'the model' % (self.source_name or '<st>', v.line, v.name, pou.name, v.location)))
                elif v.location and (v.klass == A.TEMP or pou.kind == 'FUNCTION'
                                   and v.klass not in (A.EXTERNAL, A.GLOBAL)):
                    self.warnings.append(A.Omitted(
                        '%s:%s: %s of the %s %s has an address but starts anew at every call: the '
                        'value at the address is not in the model'
                        % (self.source_name or '<st>', v.line, v.name,
                           pou.kind.lower().replace('_', ' '), pou.name)))
            for v in pou.vars_of(A.GLOBAL):
                if v.name.upper() in {x.name.upper() for x in prog.shared_vars()}:
                    self.warnings.append(A.Omitted(
                        '%s:%s: the global variable %s of %s has the name of another one: they '
                        'are one variable in the model'
                        % (self.source_name or '<st>', v.line, v.name, pou.name)))
                prog.global_vars.append(v)
        known = {v.name.upper() for v in prog.shared_vars()}
        for pou in prog.pous:
            for v in pou.vars_of(A.EXTERNAL):
                if v.name.upper() not in known:
                    known.add(v.name.upper())
                    self.warnings.append(
                        '%s:%s: the global variable %s is not declared in the file: it can hold '
                        'any value at every scan' % (self.source_name or '<st>', v.line, v.name))

    def _truncated_pou_keyword(self, t):
        word = t.text.upper()
        if len(word) < 5 or self.peek().kind != 'ID':
            return None
        for kw in ('FUNCTION_BLOCK', 'PROGRAM', 'FUNCTION'):
            if kw.endswith(word) or kw.startswith(word):
                return kw
        return None

    def at_word(self, *words):
        """Whether the next token is one of the words that are reserved in
        some contexts or dialects only, and are identifiers elsewhere."""
        return self.tok.kind == 'ID' and not self.tok.quoted and self.tok.text.upper() in words

    def at_stop(self, *words):
        """Whether another element of the file starts or ends here (``Program :
        INT`` is a member of a structure)."""
        return self.tok.is_kw(*words, *HARD_STOP) and not self.peek().is_op(':')

    def skip_line(self):
        line = self.tok.line
        while self.tok.kind != 'EOF' and self.tok.line == line:
            self.advance()

    def skip_type_section(self):
        self.expect_kw('TYPE')
        while self.tok.kind != 'EOF' and not self.tok.is_kw('END_TYPE') \
                and not self.at_stop('VAR_GLOBAL'):
            self.advance()
        if not self.accept_kw('END_TYPE'):
            self.warn('missing END_TYPE', kind=A.Omitted)

    def parse_pou(self):
        start = self.advance()
        kind = start.value
        end_word = None
        if start.kind == 'ID':                  # Siemens: cyclic, start-up, alarm ... program
            kind, end_word = 'PROGRAM', 'END_ORGANIZATION_BLOCK'
        name = self.expect_ident()
        ret = None
        if kind == 'FUNCTION' and self.accept_op(':'):
            ret = self.parse_type()
        end_kw = 'END_' + kind
        decls = []
        while True:
            if self.tok.kind == 'KW' and self.tok.value in VAR_SECTIONS:
                decls.extend(self.parse_var_section())
            elif not decls and self.at_word(*BLOCK_ATTRIBUTES) \
                    and (self.peek().is_op(':', '=') or self.at_word('KNOW_HOW_PROTECT')):
                self.skip_line()
            elif self.at_word('CONST') and self.peek().kind == 'ID':
                decls.extend(self.parse_const_section())
            else:
                break
        if self.at_word('BEGIN') and not self.peek().is_op(':=', '(', '.', '['):
            self.advance()
        if self.siemens:
            self.rename_globals(name, decls)
        self.fb_calls = {}
        chart = self.at_chart(decls)
        body = self.parse_chart(end_kw, name, decls) if chart else self.parse_stmt_list({end_kw})
        if self.at_action():
            body = self.parse_actions(end_kw, name, body)
        self.declare_fb_calls(decls)
        end = self.tok
        if end_word and self.at_word(end_word):
            self.advance()
        elif not self.accept_kw(end_kw):
            # accept any POU end keyword (mismatched ends happen in hand-written code)
            if self.tok.kind == 'KW' and self.tok.value in POU_END:
                self.warn('%s closed by %s' % (kind, self.tok.value))
                self.advance()
            else:
                self.warn('missing %s' % end_kw)
        if self.tok.is_op(';'):
            self.advance()
        return A.Pou(kind=kind, name=name, vars=decls, body=body, return_type=ret,
                     language='SFC' if chart else 'ST', line=start.line, end_line=end.line)

    # ---------------------------------------------------------------- actions
    def at_action(self):
        """Whether an ``ACTION name:`` starts here (the word is not
        reserved: it can be the name of a variable)."""
        return self.at_word('ACTION') and self.peek().kind in ('ID', 'KW') \
            and self.peek(2).is_op(':')

    def parse_action(self, end_kw):
        """``ACTION name: statements END_ACTION`` as ``(name, body, line)``."""
        line = self.advance().line
        name = self.expect_ident()
        self.expect_op(':')
        words, self.stop_words = self.stop_words, self.stop_words | {'END_ACTION'}
        body = self.parse_stmt_list({end_kw})
        self.stop_words = words
        self.end_element('END_ACTION')
        return name, body, line

    def parse_actions(self, end_kw, pou, body):
        """The actions after the statements of a POU that is not a chart: a
        call ``name();`` runs the code of the action, which uses the
        variables of the POU. Returns ``body`` with that code in place of the
        calls."""
        actions = []
        while self.at_action():
            actions.append(self.parse_action(end_kw))
        return self.inline_actions(actions, pou, [(body, None)])[0]

    def inline_actions(self, actions, pou, roots, used=()):
        """Copies the code of the ``actions``, a list of ``(name, body,
        line)``, in place of their calls in the ``roots``: pairs of a body and
        the name of the action that it belongs to, or None. The actions that
        are neither called nor ``used`` (upper case names) are reported."""
        known = {}
        self.actions.setdefault(pou.upper(), set()).update(a[0].upper() for a in actions)
        size = 0                        # statements added: the first copy of an action adds none
        called = set(used)

        def lost(action, why):
            msg = '%s:%s: the action %s of %s %s: its code is not in the model' % (
                self.source_name or '<st>', action[2], action[0], pou, why)
            if msg not in self.warnings:
                self.warnings.append(A.Omitted(msg))
        for a in actions:
            if known.setdefault(a[0].upper(), a) is not a:
                lost(a, 'has the name of another one')
        code = {key: (copy.deepcopy(a[1]), sum(1 for _ in A.walk_stmts(a[1])))
                for key, a in known.items()}

        def expand(stmts, active):
            nonlocal size
            out = []
            for s in stmts:
                key = s.name.upper() if isinstance(s, A.CallStmt) and not s.args else ''
                for own in ('THIS^.', pou.upper() + '.'):       # THIS^.Step()
                    key = key[len(own):] if key.startswith(own) else key
                if key not in known:
                    for block in A.nested_blocks(s):
                        block[:] = expand(block, active)
                    out.append(s)
                    continue
                body, length = code[key]
                length = length + 1 if key in called else 0
                called.add(key)
                if key in active:
                    lost(known[key], 'calls itself')
                elif any(isinstance(x, A.Return) for x in A.walk_stmts(body)):
                    lost(known[key], 'has a RETURN, which ends the action only')
                elif size + length > MAX_ACTION_STATEMENTS or len(active) == MAX_ACTION_DEPTH:
                    lost(known[key], 'is called in too many places, or through too many actions')
                else:
                    size += length
                    out += expand(copy.deepcopy(body), active + (key,))
            return out
        out = [expand(body, (name.upper(),) if name else ()) for body, name in roots]
        for key, action in known.items():
            if key not in called:
                lost(action, 'is not called by a statement %s(); of its body' % action[0])
        return out

    # ------------------------------------------- sequential function charts
    def at_chart(self, decls):
        """Whether the body that starts here is a chart (``STEP`` and the
        other words are not reserved: they are often names of variables)."""
        if not (self.at_word('INITIAL_STEP', 'STEP', 'TRANSITION', 'ACTION')
                and self.peek().kind in ('ID', 'KW')
                or self.at_word('TRANSITION') and self.peek().is_op('(')):
            return False
        known = {v.name.upper() for v in decls}
        self.steps, self.timed_steps = {}, set()
        toks = self.tokens
        for i in range(self.pos, len(toks) - 2):
            if toks[i].is_kw(*HARD_STOP):
                break
            if toks[i].kind == 'ID' and toks[i].text.upper() in ('INITIAL_STEP', 'STEP') \
                    and toks[i + 1].kind in ('ID', 'KW') and toks[i + 2].is_op(':'):
                name = toks[i + 1].text
                if name.upper() in known:
                    self.warn('step %s has the name of a variable' % name, toks[i + 1])
                self.steps[name.upper()] = name
        return bool(self.steps)

    def parse_chart(self, end_kw, pou, decls):
        chart = sfc.Chart()
        words, self.stop_words = self.stop_words, self.stop_words | {'END_ACTION', 'END_TRANSITION'}
        while self.tok.kind != 'EOF' and not self.tok.is_kw(end_kw, *HARD_STOP):
            t = self.tok
            try:
                if self.at_word('INITIAL_STEP', 'STEP'):
                    chart.steps.append(self.parse_step())
                elif self.at_word('TRANSITION'):
                    chart.transitions.append(self.parse_transition())
                elif self.at_word('ACTION'):
                    chart.actions.append(self.parse_action(end_kw))
                else:
                    raise ParseError('unexpected %r in a chart' % t.text, t)
            except ParseError as err:
                self.warn('skipping chart element: %s' % err.msg, err.token or t, A.Omitted)
                if self.tok is t:
                    self.advance()
                while self.tok.kind != 'EOF' and not self.tok.is_kw(end_kw, *HARD_STOP) \
                        and not self.at_word('INITIAL_STEP', 'STEP', 'TRANSITION', 'ACTION'):
                    self.advance()
        self.stop_words = words
        if not any(s.initial for s in chart.steps):
            self.warnings.append('%s: the chart has no initial step: no step is ever active'
                                 % (self.source_name or '<st>'))
        used = {a.action.upper() for s in chart.steps for a in s.actions}
        roots = [(body, name) for name, body, _ in chart.actions] + [
            (t.before, None) for t in chart.transitions]
        bodies = self.inline_actions(chart.actions, pou, roots, used)
        for t, body in zip(chart.transitions, bodies[len(chart.actions):]):
            t.before = body
        first = {}                              # of the actions with the same name
        for a, body in zip(chart.actions, bodies):
            first.setdefault(a[0].upper(), (a[0], body, a[2]))
        chart.actions = list(first.values())
        body, hidden = sfc.lower(chart, decls, self.timed_steps, lambda msg, line, kind=A.Omitted:
                                 self.warnings.append(kind('%s:%s: %s' % (
                                     self.source_name or '<st>', line, msg))))
        decls.extend(hidden)
        self.steps = {}
        return body

    def end_element(self, word):
        if self.at_word(word):
            self.advance()
            self.accept_op(';')
        else:
            self.warn('missing %s' % word)

    def parse_step(self):
        line = self.tok.line
        initial = self.advance().text.upper() == 'INITIAL_STEP'
        step = sfc.Step(self.expect_ident(), initial, line=line)
        self.expect_op(':')
        while self.tok.kind != 'EOF' and not self.at_word('END_STEP'):
            t = self.tok
            assoc = sfc.Association(str(self.parse_designator()), line=t.line)
            if self.accept_op('('):
                if not self.tok.is_op(')', ','):
                    assoc.qualifier = self.expect_ident().upper()
                    if assoc.qualifier not in sfc.QUALIFIERS:
                        raise ParseError('unknown action qualifier %s' % assoc.qualifier, t)
                if self.accept_op(',') and assoc.qualifier in sfc.TIMED:
                    assoc.duration = self.parse_expr()
                while not self.tok.is_op(')', ';') and self.tok.kind != 'EOF':
                    self.advance()                      # indicator variables
                self.expect_op(')')
            self.accept_op(';')
            step.actions.append(assoc)
        self.end_element('END_STEP')
        return step

    def parse_transition(self):
        line = self.advance().line
        priority = None
        if self.tok.kind == 'ID' and not self.at_word('FROM'):
            self.advance()                              # its name
        if self.accept_op('('):
            self.expect_ident()                         # PRIORITY
            self.expect_op(':=')
            priority = self.advance().value
            self.expect_op(')')
        if not self.at_word('FROM'):
            raise ParseError('expected FROM, found %r' % self.tok.text, self.tok)
        self.advance()
        sources = self.parse_step_names()
        self.expect_kw('TO')
        targets = self.parse_step_names()
        # statements that compute the condition (LD and FBD transitions of
        # PLCopen projects): not in the standard, which has the condition only
        before = []
        while not self.at_assign() and not self.tok.is_op(':') and self.tok.kind != 'EOF' \
                and not self.at_word('END_TRANSITION'):
            stmt = self.parse_stmt(set())
            before += [stmt] if stmt is not None else []
        if self.at_assign():
            self.expect_op(':=')
            cond = self.parse_expr()
            self.accept_op(';')
        else:
            self.warn('transition condition not in ST: it can hold or not at every scan')
            cond = A.Var('__CONDITION_%d' % line)
            while self.tok.kind != 'EOF' and not self.at_word('END_TRANSITION') \
                    and not self.tok.is_kw(*HARD_STOP):
                self.advance()
        self.end_element('END_TRANSITION')
        return sfc.Transition(sources, targets, cond, before, priority, line)

    def parse_step_names(self):
        if not self.accept_op('('):
            return [self.expect_ident()]
        names = []
        while not self.tok.is_op(')'):
            names.append(self.expect_ident())
            if not self.accept_op(','):
                break
        self.expect_op(')')
        return names

    def step_variable(self, name):
        """``<step>.X`` and ``<step>.T`` in the block of the chart."""
        root, _, member = name.partition('.')
        step = self.steps.get(root.upper())
        if step is None or member.upper() not in ('X', 'T'):
            return name
        if member.upper() == 'X':
            return sfc.step_flag(step)
        self.timed_steps.add(step.upper())
        return sfc.step_timer(step) + '.ET'

    def rename_globals(self, name, decls):
        """Siemens: ``"Motor"`` is a global tag and ``#Motor`` a variable of
        the block; when both exist, the global one gets a name of its own."""
        local = {v.name.upper() for v in decls} - {name.upper()}
        for t in self.tokens[self.pos:]:
            if t.is_kw(*HARD_STOP):
                break
            if t.quoted and t.text.upper() in local:
                t.text = t.value = t.text + '_global'

    def declare_fb_calls(self, decls):
        """Siemens: the instruction used with an ``IEC_TIMER`` or
        ``IEC_COUNTER`` (``#t.TON(...)``) gives its type; an instance that is
        a data block of its own (``"T1".TON(...)``) is declared here."""
        known = {v.name.upper(): v for v in decls}
        for key, (name, fb, line) in self.fb_calls.items():
            if key in known:
                if known[key].type.upper() not in STD_FB_MEMBERS:
                    known[key].type = fb
            else:
                self.warnings.append('%s:%s: %s is a data block of another file: modelled as a '
                                     '%s used only here' % (self.source_name or '<st>', line,
                                                            name, fb))
                decls.append(A.VarDecl(name=name, type=fb, klass=A.LOCAL, line=line))

    def parse_const_section(self):
        """``CONST name := value; ... END_CONST`` (STEP 7)."""
        self.advance()
        decls = []
        while self.tok.kind != 'EOF' and not self.at_word('END_CONST'):
            start = self.tok
            if start.kind == 'KW' and start.value in HARD_STOP:
                self.warn('missing END_CONST', kind=A.Omitted)
                return decls
            try:
                name = self.expect_ident()
                self.expect_op(':=')
                value = self.parse_expr()
                self.expect_op(';')
                vtype = getattr(value, 'type', 'ANY_INT')
                vtype = {'ANY_INT': 'DINT', 'ANY_REAL': 'REAL'}.get(vtype, vtype)
                decls.append(A.VarDecl(name=name, type=vtype, klass=A.LOCAL, init=value,
                                       constant=True, line=start.line))
            except ParseError as err:
                self.warn(err.msg, err.token or start, A.Omitted)
                self.skip_to_semicolon()
        self.advance()
        return decls

    def parse_var_section(self):
        sec = self.advance()
        klass = VAR_SECTIONS[sec.value]
        constant = False
        while self.tok.is_kw('CONSTANT', 'RETAIN', 'NON_RETAIN', 'PERSISTENT') \
                or (self.at_word('DB_SPECIFIC') and not self.peek().is_op(':', ',')):
            constant = constant or self.tok.value == 'CONSTANT'
            self.advance()
        decls = []
        while self.tok.kind != 'EOF' and not self.tok.is_kw('END_VAR'):
            if self.tok.kind == 'KW' and (self.tok.value in HARD_STOP or
                                          self.tok.value in VAR_SECTIONS):
                break
            start = self.tok
            try:
                decls.extend(self.parse_decl(klass, constant))
            except ParseError as err:
                self.warn(err.msg, err.token or start, A.Omitted)
                self.skip_to_semicolon(stop_kws={'END_VAR'})
        if not self.accept_kw('END_VAR'):       # the code after it is read as declarations
            self.warn('missing END_VAR', kind=A.Omitted)
        return decls

    def parse_decl(self, klass, constant):
        line = self.tok.line
        names = [self.expect_ident()]
        while self.accept_op(','):
            names.append(self.expect_ident())
        location = None
        if self.accept_kw('AT'):
            location = self.advance().text.upper()
        self.expect_op(':')
        vtype = self.parse_type()
        if location is None and self.accept_kw('AT'):   # x : BOOL AT %QX0.0 (OpenPLC Editor)
            location = self.advance().text.upper()
        init = None
        if self.at_assign():
            self.expect_op(':=')
            init = self.parse_initializer()
        self.expect_op(';')
        return [A.VarDecl(name=n, type=vtype, klass=klass, init=init, location=location,
                          constant=constant, line=line) for n in names]

    def parse_type(self):
        if self.accept_kw('ARRAY'):
            self.expect_op('[')
            dims = []
            while True:
                if self.accept_op('*'):                 # any length
                    dims.append('*')
                else:
                    lo = self.parse_expr()
                    self.expect_op('..')
                    hi = self.parse_expr()
                    dims.append('%s..%s' % (lo, hi))
                if not self.accept_op(','):
                    break
            self.expect_op(']')
            self.expect_kw('OF')
            return 'ARRAY[%s] OF %s' % (','.join(dims), self.parse_type())
        # the types without a name are not modelled: any value
        if self.tok.is_op('('):                         # (off, on := 4)
            depth = 0
            while self.tok.kind != 'EOF':
                t = self.advance()
                depth += t.is_op('(') - t.is_op(')')
                if not depth:
                    return 'ENUM'
        if self.accept_kw('STRUCT'):
            depth = 1
            while depth:
                if self.tok.kind == 'EOF' or self.at_stop('END_VAR'):
                    raise ParseError('missing END_STRUCT', self.tok)
                word = self.advance()
                depth += word.is_kw('STRUCT') - word.is_kw('END_STRUCT')
            return 'STRUCT'
        name = self.expect_ident()
        if name.upper() in ('POINTER', 'REFERENCE', 'REF_TO') and self.tok.kind in ('ID', 'KW'):
            if name.upper() != 'REF_TO':
                self.expect_ident()                     # TO
            return 'POINTER TO ' + self.parse_type()
        while self.tok.is_op('.') and self.peek().kind in ('ID', 'KW'):
            self.advance()
            name += '.' + self.expect_ident()
        if name.upper() in ('STRING', 'WSTRING') and self.tok.is_op('[', '('):
            close = ']' if self.advance().value == '[' else ')'
            size = self.advance().text
            self.expect_op(close)
            name = '%s[%s]' % (name, size)
        elif name.upper() in ELEMENTARY_TYPES and self.tok.is_op('('):
            # subrange INT (0..100): modelled as its base type, which allows
            # more values than the subrange
            self.advance()
            self.parse_expr()
            self.expect_op('..')
            self.parse_expr()
            self.expect_op(')')
        if self.siemens:
            name = SIEMENS_FBS.get(name.upper(), name)
        return name.upper() if name.upper() in ELEMENTARY_TYPES else name

    def parse_initializer(self):
        if self.tok.is_op('[', '('):
            # structured / array initialiser: its text, and for a structure
            # the initial values of the members (_struct_members)
            if self.tok.is_op('(') and not self._looks_like_struct_init():
                return self.parse_expr()
            depth = 0
            start = self.pos
            while self.tok.kind != 'EOF':
                if self.tok.is_op('[', '('):
                    depth += 1
                elif self.tok.is_op(']', ')'):
                    depth -= 1
                    if depth == 0:
                        self.advance()
                        break
                self.advance()
            text = ' '.join(t.text for t in self.tokens[start:self.pos])
            return A.Const(self._struct_members(start) or text, 'STRUCT', text)
        return self.parse_expr()

    def _struct_members(self, start):
        """The members of the structured initialiser that begins at the token
        ``start``, as ``((name, expression), ...)``; None for an array or
        what cannot be read."""
        end, self.pos = self.pos, start
        members = []
        try:
            self.expect_op('(')
            while not self.tok.is_op(')'):
                name = self.expect_ident()
                self.expect_op(':=')
                members.append((name, self.parse_initializer()))
                if not self.accept_op(','):
                    break
            self.expect_op(')')
            return tuple(members) if self.pos == end else None
        except ParseError:
            return None
        finally:
            self.pos = end

    def _looks_like_struct_init(self):
        return self.peek().kind == 'ID' and self.peek(2).is_op(':=')

    def parse_configuration(self, prog):
        self.expect_kw('CONFIGURATION')
        conf = A.Configuration(name=self.expect_ident())
        while self.tok.kind != 'EOF' and not self.tok.is_kw('END_CONFIGURATION'):
            t = self.tok
            if t.is_kw('VAR_GLOBAL'):
                gv = self.parse_var_section()
                conf.global_vars.extend(gv)
                prog.global_vars.extend(gv)
            elif t.is_kw('RESOURCE'):
                self.advance()
                self.expect_ident()
                if self.accept_kw('ON'):
                    self.expect_ident()
            elif t.is_kw('TASK'):
                self.skip_to_semicolon()
            elif t.is_kw('FUNCTION_BLOCK', 'FUNCTION', 'CONFIGURATION', 'TYPE') or \
                    t.is_kw('PROGRAM') and not (self.peek(2).is_op(':') or self.peek(2).is_kw('WITH')):
                break
            elif t.is_kw('PROGRAM'):
                self.advance()
                iname = self.expect_ident()
                task = None
                if self.accept_kw('WITH'):
                    task = self.expect_ident()
                self.expect_op(':')
                ptype = self.expect_ident()
                conf.instances.append(A.ProgramInstance(iname, task, ptype))
                if self.tok.is_op('(') and not self.peek().is_op(')'):
                    self.warn('the connections of the program %s are not in the model' % iname,
                              kind=A.Omitted)
                self.skip_to_semicolon()
            elif t.is_kw('END_RESOURCE'):
                self.advance()
                self.accept_op(';')
            else:
                self.advance()
        if not self.accept_kw('END_CONFIGURATION'):
            self.warn('missing END_CONFIGURATION', kind=A.Omitted)
        return conf

    # ------------------------------------------------------------- statements
    def parse_stmt_list(self, terminators):
        self.term_stack.append(set(terminators))
        try:
            return self._parse_stmt_list(terminators)
        finally:
            self.term_stack.pop()

    def _enclosing_terminator(self, tok):
        if tok.kind != 'KW':
            return False
        return any(tok.value in ts for ts in self.term_stack[:-1])

    def _parse_stmt_list(self, terminators):
        stmts = []
        while True:
            t = self.tok
            if t.kind == 'EOF':
                return stmts
            if t.kind == 'KW' and (t.value in terminators or t.value in HARD_STOP):
                return stmts
            if t.kind == 'KW' and t.value in STRAY_ENDS and self._enclosing_terminator(t) \
                    and t.value not in ('ELSE', 'END_VAR'):
                # e.g. "WHILE ... __CATCH": the inner construct is implicitly closed
                return stmts
            if t.kind == 'KW' and t.value in STRAY_ENDS:
                self.warn('ignoring unexpected %r' % t.text, t, A.Omitted)
                self.advance()
                self.accept_op(';')
                continue
            if self.at_word(*self.stop_words) or self.at_action():
                return stmts
            if self.at_word('REGION') and not self.peek().is_op(':=', '(', '.', '['):
                self.skip_line()                # its name is free text
                continue
            if self.at_word('END_REGION'):
                self.advance()
                self.accept_op(';')
                continue
            if '__CASE_LABEL__' in terminators and self.at_case_label():
                return stmts
            try:
                stmt = self.parse_stmt(terminators)
                if stmt is not None:
                    stmts.append(stmt)
            except ParseError as err:
                self.warn('skipping statement: %s' % err.msg, err.token or t, A.Omitted)
                self.skip_to_semicolon(stop_kws=terminators)
                if self.tok is t:
                    self.advance()

    def parse_stmt(self, terminators):
        t = self.tok
        if t.is_op(';'):
            self.advance()
            return None
        if t.is_kw('IF'):
            return self.parse_if()
        if t.is_kw('CASE'):
            return self.parse_case()
        if t.is_kw('WHILE'):
            return self.parse_while()
        if t.is_kw('FOR'):
            return self.parse_for()
        if t.is_kw('REPEAT'):
            return self.parse_repeat()
        if t.is_kw('__TRY'):
            return self.parse_try()
        if t.is_kw('EXIT', 'CONTINUE'):
            self.advance()
            self.accept_op(';')
            return (A.Exit if t.is_kw('EXIT') else A.Continue)(line=t.line)
        if t.is_kw('RETURN'):
            self.advance()
            self.accept_op(';')
            return A.Return(line=t.line)
        target = self.parse_designator()
        if self.at_assign():
            self.expect_op(':=')
            value = self.parse_expr()
            self.end_stmt()
            return A.Assign(target, value, line=t.line)
        if self.siemens and self.tok.is_op('+', '-', '*', '/') and self.peek().is_op('='):
            op = self.advance().value                           # #count += 1;
            self.advance()
            value = A.BinOp(op, target, self.parse_expr())
            self.end_stmt()
            return A.Assign(target, value, line=t.line)
        if self.tok.is_op('('):
            args = self.parse_call_args()
            self.end_stmt()
            name = str(target)
            inst, _, method = name.rpartition('.')
            if self.siemens and method.upper() in SIEMENS_CALLS and inst and '.' not in inst:
                name = inst
                self.fb_calls.setdefault(inst.upper(), (inst, method.upper(), t.line))
            return A.CallStmt(name, tuple(args), line=t.line)
        raise ParseError('unexpected %r after %s' % (self.tok.text, target), self.tok)

    def end_stmt(self):
        if not self.accept_op(';'):
            # missing semicolons are frequent in hand-written code
            if not (self.tok.kind == 'KW'):
                raise ParseError('expected ";", found %r' % self.tok.text, self.tok)
            self.warn('missing ";"')

    def parse_if(self):
        start = self.expect_kw('IF')
        branches = []
        lines = [start.line]
        cond = self.parse_expr()
        self.expect_kw('THEN')
        body = self.parse_stmt_list({'ELSIF', 'ELSE', 'END_IF'})
        branches.append((cond, body))
        else_body = None
        while True:
            elsif = self.accept_kw('ELSIF')
            if elsif:
                lines.append(elsif.line)
                cond = self.parse_expr()
                self.expect_kw('THEN')
                body = self.parse_stmt_list({'ELSIF', 'ELSE', 'END_IF'})
                branches.append((cond, body))
            elif self.accept_kw('ELSE'):
                else_body = self.parse_stmt_list({'END_IF'})
            else:
                break
        end = self.tok
        if not self.accept_kw('END_IF'):
            self.warn('missing END_IF', start)
        self.accept_op(';')
        return A.If(branches, else_body, line=start.line, end_line=end.line, branch_lines=lines)

    def at_case_label(self):
        save = self.pos
        try:
            if self.tok.is_kw('ELSE'):
                return False
            while True:
                self.parse_case_label()
                if self.accept_op(','):
                    continue
                break
            return self.tok.is_op(':') and not self.peek().is_op('=')
        except ParseError:
            return False
        finally:
            self.pos = save

    def parse_case_label(self):
        low = self.parse_case_value()
        high = None
        if self.accept_op('..'):
            high = self.parse_case_value()
        return A.CaseLabel(low, high)

    def parse_case_value(self):
        t = self.tok
        if t.is_op('-') and self.peek().kind in ('INT', 'REAL'):
            self.advance()
            v = self.advance()
            return A.Const(-v.value, 'ANY_INT' if v.kind == 'INT' else 'ANY_REAL', '-' + v.text)
        if t.kind in ('INT', 'REAL', 'TYPED', 'TIME', 'STRING') or t.is_kw('TRUE', 'FALSE'):
            return self.parse_primary()
        if t.kind == 'ID':
            name = self.advance().value
            while self.tok.is_op('.') or self.tok.is_op('#'):
                self.advance()
                name += '.' + self.expect_ident()
            return A.Var(name)
        raise ParseError('bad case label %r' % t.text, t)

    def parse_case(self):
        start = self.expect_kw('CASE')
        selector = self.parse_expr()
        self.expect_kw('OF')
        cases = []
        else_body = None
        while self.tok.kind != 'EOF' and not self.tok.is_kw('END_CASE'):
            if self.accept_kw('ELSE'):
                else_body = self.parse_stmt_list({'END_CASE'})
                break
            if self.tok.kind == 'KW' and self.tok.value in HARD_STOP:
                break
            labels = [self.parse_case_label()]
            while self.accept_op(','):
                labels.append(self.parse_case_label())
            self.expect_op(':')
            body = self.parse_stmt_list({'END_CASE', 'ELSE', '__CASE_LABEL__'})
            cases.append((labels, body))
        end = self.tok
        if not self.accept_kw('END_CASE'):
            self.warn('missing END_CASE', start)
        self.accept_op(';')
        return A.Case(selector, cases, else_body, line=start.line, end_line=end.line)

    def parse_while(self):
        start = self.expect_kw('WHILE')
        cond = self.parse_expr()
        self.expect_kw('DO')
        body = self.parse_stmt_list({'END_WHILE'})
        end = self.tok
        if not self.accept_kw('END_WHILE'):
            self.warn('missing END_WHILE', start)
        self.accept_op(';')
        return A.While(cond, body, line=start.line, end_line=end.line)

    def parse_for(self):
        start = self.expect_kw('FOR')
        var = self.expect_ident()
        while self.accept_op('.'):
            var += '.' + self.expect_ident()
        self.expect_op(':=')
        first = self.parse_expr()
        self.expect_kw('TO')
        last = self.parse_expr()
        step = None
        if self.accept_kw('BY'):
            step = self.parse_expr()
        self.expect_kw('DO')
        body = self.parse_stmt_list({'END_FOR'})
        end = self.tok
        if not self.accept_kw('END_FOR'):
            self.warn('missing END_FOR', start)
        self.accept_op(';')
        return A.For(var, first, last, step, body, line=start.line, end_line=end.line)

    def parse_repeat(self):
        start = self.expect_kw('REPEAT')
        body = self.parse_stmt_list({'UNTIL'})
        self.expect_kw('UNTIL')
        cond = self.parse_expr()
        end = self.tok
        if not self.accept_kw('END_REPEAT'):
            self.warn('missing END_REPEAT', start)
        self.accept_op(';')
        return A.Repeat(body, cond, line=start.line, end_line=end.line)

    def parse_try(self):
        start = self.expect_kw('__TRY')
        body = self.parse_stmt_list({'__CATCH', '__FINALLY', '__ENDTRY'})
        catch_var = None
        catch_body = []
        finally_body = []
        if self.accept_kw('__CATCH'):
            if self.accept_op('('):
                catch_var = self.expect_ident()
                self.expect_op(')')
            catch_body = self.parse_stmt_list({'__FINALLY', '__ENDTRY'})
        if self.accept_kw('__FINALLY'):
            finally_body = self.parse_stmt_list({'__ENDTRY'})
        end = self.tok
        if not self.accept_kw('__ENDTRY'):
            self.warn('missing __ENDTRY', start)
        self.accept_op(';')
        return A.Try(body, catch_var, catch_body, finally_body, line=start.line, end_line=end.line)

    # ------------------------------------------------------------ expressions
    def parse_expr(self):
        left = self.parse_xor()
        while self.tok.is_kw('OR'):
            self.advance()
            left = A.BinOp('OR', left, self.parse_xor())
        return left

    def parse_xor(self):
        left = self.parse_and()
        while self.tok.is_kw('XOR'):
            self.advance()
            left = A.BinOp('XOR', left, self.parse_and())
        return left

    def parse_and(self):
        left = self.parse_eq()
        while self.tok.is_kw('AND') or self.tok.is_op('&'):
            self.advance()
            left = A.BinOp('AND', left, self.parse_eq())
        return left

    def parse_eq(self):
        left = self.parse_rel()
        while self.tok.is_op('=', '<>'):
            op = self.advance().value
            left = A.BinOp(op, left, self.parse_rel())
        return left

    def parse_rel(self):
        left = self.parse_add()
        while self.tok.is_op('<', '<=', '>', '>='):
            op = self.advance().value
            left = A.BinOp(op, left, self.parse_add())
        return left

    def parse_add(self):
        left = self.parse_mul()
        while self.tok.is_op('+', '-'):
            op = self.advance().value
            left = A.BinOp(op, left, self.parse_mul())
        return left

    def parse_mul(self):
        left = self.parse_pow()
        while self.tok.is_op('*', '/') or self.tok.is_kw('MOD'):
            op = self.advance()
            left = A.BinOp('MOD' if op.kind == 'KW' else op.value, left, self.parse_pow())
        return left

    def parse_pow(self):
        left = self.parse_unary()
        while self.tok.is_op('**'):
            self.advance()
            left = A.BinOp('**', left, self.parse_unary())
        return left

    def parse_unary(self):
        if self.tok.is_op('-'):
            self.advance()
            operand = self.parse_unary()
            if isinstance(operand, A.Const) and isinstance(operand.value, (int, float)) \
                    and not isinstance(operand.value, bool):
                return A.Const(-operand.value, operand.type, '-' + str(operand))
            return A.UnOp('-', operand)
        if self.tok.is_op('+'):
            self.advance()
            return self.parse_unary()
        if self.tok.is_kw('NOT'):
            if self.peek().is_op('(') and self.peek(2).kind in ('ID', 'KW') \
                    and self.peek(3).is_op(':=', '=>'):
                return self.parse_primary()     # NOT(EN := en, IN := x, ENO => e): a call
            self.advance()
            return A.UnOp('NOT', self.parse_unary())
        return self.parse_primary()

    def parse_primary(self):
        t = self.tok
        if t.kind == 'INT':
            self.advance()
            return A.Const(t.value, 'ANY_INT', t.text)
        if t.kind == 'REAL':
            self.advance()
            return A.Const(t.value, 'ANY_REAL', t.text)
        if t.kind == 'TIME':
            self.advance()
            return A.Const(t.value, 'TIME', t.text)
        if t.kind == 'STRING':
            self.advance()
            return A.Const(t.value, 'STRING', t.text)
        if t.kind == 'TYPED':
            self.advance()
            tname, val = t.value
            if tname == 'BOOL':
                val = (str(val).upper() == 'TRUE') if isinstance(val, str) else bool(val)
            elif isinstance(val, str):
                return A.Var('%s#%s' % (tname, val))
            return A.Const(val, tname, t.text)
        if t.is_kw('TRUE', 'FALSE'):
            self.advance()
            return A.Const(t.value == 'TRUE', 'BOOL', t.value)
        if t.kind == 'DIRECT':
            self.advance()
            return A.Var(t.value)
        if t.is_op('('):
            self.advance()
            e = self.parse_expr()
            self.expect_op(')')
            return e
        if t.kind in ('ID',) or (t.kind == 'KW' and t.value in ('AND', 'OR', 'XOR', 'MOD', 'NOT')
                                 and self.peek().is_op('(')):
            target = self.parse_designator()
            if self.tok.is_op('('):
                args = self.parse_call_args()
                return A.Call(str(target), tuple(args))
            return target
        raise ParseError('unexpected %r in expression' % t.text, t)

    def parse_designator(self):
        t = self.tok
        if t.kind == 'DIRECT':
            self.advance()
            return A.Var(t.value)
        if t.kind == 'ID' or t.kind == 'KW':
            name = self.advance().text
        else:
            raise ParseError('expected variable, found %r' % t.text, t)
        expr = None
        while True:
            if self.tok.is_op('.') and self.peek().kind in ('ID', 'KW', 'INT'):
                self.advance()
                name += '.' + self.advance().text
            elif self.tok.is_op('['):
                self.advance()
                idx = [self.parse_expr()]
                while self.accept_op(','):
                    idx.append(self.parse_expr())
                self.expect_op(']')
                expr = A.Index(expr or A.Var(name), tuple(idx))
                name = str(expr)
            elif self.tok.is_op('^'):
                self.advance()
                name += '^'
            else:
                break
        if expr is not None and str(expr) == name:
            return expr
        return A.Var(self.step_variable(name) if self.steps else name)

    def parse_call_args(self):
        self.expect_op('(')
        args = []
        if self.accept_op(')'):
            return args
        while True:
            if self.tok.kind in ('ID', 'KW') and (self.peek().is_op(':=', '=>') or
                                                  (self.peek().is_op(':') and self.peek(2).is_op('='))):
                name = self.advance().text
                if self.accept_op('=>'):
                    args.append(A.Arg(name, self.parse_designator(), output=True))
                else:
                    self.expect_op(':=')
                    args.append(A.Arg(name, self.parse_expr()))
            elif self.tok.is_kw('NOT') and self.peek().kind == 'ID' and self.peek(2).is_op('=>'):
                # "NOT Q => x": negated output binding
                self.advance()
                name = self.advance().text
                self.advance()
                args.append(A.Arg(name, self.parse_designator(), output=True, negated=True))
            else:
                args.append(A.Arg(None, self.parse_expr()))
            if not self.accept_op(','):
                break
        self.expect_op(')')
        return args


ELEMENTARY_TYPES = {
    'BOOL', 'SINT', 'INT', 'DINT', 'LINT', 'USINT', 'UINT', 'UDINT', 'ULINT',
    'REAL', 'LREAL', 'TIME', 'LTIME', 'DATE', 'TIME_OF_DAY', 'TOD',
    'DATE_AND_TIME', 'DT', 'STRING', 'WSTRING', 'BYTE', 'WORD', 'DWORD', 'LWORD',
}


def parse_program(text, source_name=''):
    """Parses a complete ST compilation unit and returns a :class:`Program`."""
    return Parser(text, source_name).parse()


def parse_expression(text):
    """Parses a single ST expression (requirement formulas, LD contact and
    variable expressions)."""
    p = Parser(text)
    e = p.parse_expr()
    if p.tok.kind != 'EOF':
        raise ParseError('trailing input %r' % p.tok.text, p.tok)
    return e
