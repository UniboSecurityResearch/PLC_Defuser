"""
Recursive-descent parser for IEC 61131-3 Structured Text.

The parser builds the AST defined in :mod:`plc_defuser.st.ast`. It accepts
complete OpenPLC programs (``PROGRAM``, ``FUNCTION_BLOCK``, ``FUNCTION``,
``CONFIGURATION``) and recovers from local syntax errors: the offending
statement is skipped and a warning is recorded in ``Program.warnings``.
"""

from . import ast as A
from .lexer import tokenize, Token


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


class Parser:
    def __init__(self, text, source_name=''):
        self.text = text
        self.warnings = []
        self.tokens = tokenize(text, self.warnings)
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

    def warn(self, msg, token=None):
        line = token.line if token is not None else self.tok.line
        self.warnings.append('%s:%s: %s' % (self.source_name or '<st>', line, msg))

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
                elif t.kind == 'ID' and self._truncated_pou_keyword(t):
                    kw = self._truncated_pou_keyword(t)
                    self.warn('reading %r as %s' % (t.text, kw), t)
                    self.tokens[self.pos] = Token('KW', kw, t.text, t.line)
                    prog.pous.append(self.parse_pou())
                else:
                    self.warn('unexpected token %r at top level' % t.text, t)
                    self.advance()
            except ParseError as err:
                self.warn(err.msg, err.token or t)
                # resynchronise on the next top-level keyword
                self.advance()
                while self.tok.kind != 'EOF' and not self.tok.is_kw(
                        'PROGRAM', 'FUNCTION_BLOCK', 'FUNCTION', 'CONFIGURATION', 'TYPE'):
                    self.advance()
        prog.warnings = self.warnings
        return prog

    def _truncated_pou_keyword(self, t):
        word = t.text.upper()
        if len(word) < 5 or self.peek().kind != 'ID':
            return None
        for kw in ('FUNCTION_BLOCK', 'PROGRAM', 'FUNCTION'):
            if kw.endswith(word) or kw.startswith(word):
                return kw
        return None

    def skip_type_section(self):
        self.expect_kw('TYPE')
        while self.tok.kind != 'EOF' and not self.tok.is_kw('END_TYPE'):
            self.advance()
        self.accept_kw('END_TYPE')

    def parse_pou(self):
        start = self.advance()
        kind = start.value
        name = self.expect_ident()
        ret = None
        if kind == 'FUNCTION' and self.accept_op(':'):
            ret = self.parse_type()
        end_kw = 'END_' + kind
        decls = []
        while self.tok.kind == 'KW' and self.tok.value in VAR_SECTIONS:
            decls.extend(self.parse_var_section())
        body = self.parse_stmt_list({end_kw})
        end = self.tok
        if not self.accept_kw(end_kw):
            # accept any POU end keyword (mismatched ends happen in hand-written code)
            if self.tok.kind == 'KW' and self.tok.value in POU_END:
                self.warn('%s closed by %s' % (kind, self.tok.value))
                self.advance()
            else:
                self.warn('missing %s' % end_kw)
        if self.tok.is_op(';'):
            self.advance()
        return A.Pou(kind=kind, name=name, vars=decls, body=body, return_type=ret,
                     line=start.line, end_line=end.line)

    def parse_var_section(self):
        sec = self.advance()
        klass = VAR_SECTIONS[sec.value]
        constant = False
        while self.tok.is_kw('CONSTANT', 'RETAIN', 'NON_RETAIN', 'PERSISTENT'):
            constant = constant or self.tok.value == 'CONSTANT'
            self.advance()
        decls = []
        while self.tok.kind != 'EOF' and not self.tok.is_kw('END_VAR'):
            if self.tok.kind == 'KW' and (self.tok.value in HARD_STOP or
                                          self.tok.value in VAR_SECTIONS):
                self.warn('missing END_VAR')
                return decls
            start = self.tok
            try:
                decls.extend(self.parse_decl(klass, constant))
            except ParseError as err:
                self.warn(err.msg, err.token or start)
                self.skip_to_semicolon(stop_kws={'END_VAR'})
        self.accept_kw('END_VAR')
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
                lo = self.parse_expr()
                self.expect_op('..')
                hi = self.parse_expr()
                dims.append('%s..%s' % (lo, hi))
                if not self.accept_op(','):
                    break
            self.expect_op(']')
            self.expect_kw('OF')
            return 'ARRAY[%s] OF %s' % (','.join(dims), self.parse_type())
        name = self.expect_ident()
        while self.tok.is_op('.') and self.peek().kind in ('ID', 'KW'):
            self.advance()
            name += '.' + self.expect_ident()
        if name.upper() in ('STRING', 'WSTRING') and self.tok.is_op('[', '('):
            close = ']' if self.advance().value == '[' else ')'
            size = self.advance().text
            self.expect_op(close)
            name = '%s[%s]' % (name, size)
        elif name.upper() in _ELEMENTARY and self.tok.is_op('('):
            # subrange INT (0..100): modelled as its base type, which allows
            # more values than the subrange
            self.advance()
            self.parse_expr()
            self.expect_op('..')
            self.parse_expr()
            self.expect_op(')')
        return name.upper() if name.upper() in _ELEMENTARY else name

    def parse_initializer(self):
        if self.tok.is_op('[', '('):
            # structured / array initialiser: kept as an opaque string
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
            return A.Const(text, 'STRUCT', text)
        return self.parse_expr()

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
            elif t.is_kw('PROGRAM'):
                self.advance()
                iname = self.expect_ident()
                task = None
                if self.accept_kw('WITH'):
                    task = self.expect_ident()
                self.expect_op(':')
                ptype = self.expect_ident()
                conf.instances.append(A.ProgramInstance(iname, task, ptype))
                self.skip_to_semicolon()
            elif t.is_kw('END_RESOURCE'):
                self.advance()
                self.accept_op(';')
            else:
                self.advance()
        self.accept_kw('END_CONFIGURATION')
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
                self.warn('ignoring unexpected %r' % t.text, t)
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
                self.warn('skipping statement: %s' % err.msg, err.token or t)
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
        if self.tok.is_op('('):
            args = self.parse_call_args()
            self.end_stmt()
            return A.CallStmt(str(target), tuple(args), line=t.line)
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
        return A.Var(name)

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


_ELEMENTARY = {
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
