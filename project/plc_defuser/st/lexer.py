"""
Tokenizer for IEC 61131-3 Structured Text.

It is deliberately tolerant: the PLC programs produced by OpenPLC Editor (and
the hand-written function blocks in the dataset) contain non-standard
spellings such as ``End_WHILE``, ``: =`` or Codesys exception handling
(``__TRY``/``__CATCH``); none of them must stop the analysis.
"""

import re
from dataclasses import dataclass

KEYWORDS = {
    'PROGRAM', 'END_PROGRAM', 'FUNCTION_BLOCK', 'END_FUNCTION_BLOCK',
    'FUNCTION', 'END_FUNCTION', 'CONFIGURATION', 'END_CONFIGURATION',
    'RESOURCE', 'END_RESOURCE', 'ON', 'TASK', 'WITH', 'TYPE', 'END_TYPE',
    'STRUCT', 'END_STRUCT',
    'VAR', 'VAR_INPUT', 'VAR_OUTPUT', 'VAR_IN_OUT', 'VAR_TEMP', 'VAR_EXTERNAL',
    'VAR_GLOBAL', 'VAR_ACCESS', 'VAR_CONFIG', 'END_VAR', 'CONSTANT', 'RETAIN',
    'NON_RETAIN', 'PERSISTENT', 'AT',
    'IF', 'THEN', 'ELSIF', 'ELSE', 'END_IF', 'CASE', 'OF', 'END_CASE',
    'WHILE', 'DO', 'END_WHILE', 'FOR', 'TO', 'BY', 'END_FOR', 'REPEAT',
    'UNTIL', 'END_REPEAT', 'EXIT', 'RETURN', 'CONTINUE',
    '__TRY', '__CATCH', '__FINALLY', '__ENDTRY',
    'NOT', 'AND', 'OR', 'XOR', 'MOD', 'TRUE', 'FALSE', 'ARRAY',
}

# Accepted alternative spellings
ALIASES = {'ELSEIF': 'ELSIF', 'END_TRY': '__ENDTRY'}


@dataclass
class Token:
    kind: str       # KW, ID, INT, REAL, TIME, TYPED, STRING, OP, EOF
    value: object
    text: str
    line: int

    def is_kw(self, *names):
        return self.kind == 'KW' and self.value in names

    def is_op(self, *ops):
        return self.kind == 'OP' and self.value in ops

    def __repr__(self):
        return 'Token(%s,%r,l%d)' % (self.kind, self.text, self.line)


class LexError(Exception):
    pass


_TIME_UNITS = [('d', 86400000.0), ('h', 3600000.0), ('ms', 1.0),
               ('m', 60000.0), ('s', 1000.0), ('us', 0.001), ('ns', 1e-6)]
_TIME_RE = re.compile(r'(-?\d+(?:\.\d+)?)(ms|us|ns|d|h|m|s)', re.IGNORECASE)


def parse_time_literal(text):
    """Converts the body of a TIME literal (``10s``, ``1h2m3s4ms``) to ms."""
    body = text.replace('_', '')
    total = 0.0
    pos = 0
    sign = 1
    if body.startswith('-'):
        sign = -1
        body = body[1:]
    elif body.startswith('+'):
        body = body[1:]
    for m in _TIME_RE.finditer(body):
        if m.start() != pos:
            raise LexError('bad time literal %r' % text)
        value, unit = float(m.group(1)), m.group(2).lower()
        total += value * dict(_TIME_UNITS)[unit]
        pos = m.end()
    if pos != len(body) or pos == 0:
        raise LexError('bad time literal %r' % text)
    return sign * total


_OPS = [':=', '=>', '<=', '>=', '<>', '**', '..', '(', ')', '[', ']', ',', ';',
        ':', '.', '+', '-', '*', '/', '=', '<', '>', '&', '^', '#']

_IDENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_NUMBER = re.compile(
    r'(?:(?P<base>2|8|16)#(?P<bdigits>[0-9A-Fa-f_]+))'
    r'|(?P<real>\d[\d_]*\.\d[\d_]*(?:[eE][+-]?\d+)?|\d[\d_]*[eE][+-]?\d+)'
    r'|(?P<int>\d[\d_]*)')
_TIME_BODY = re.compile(r'[-+]?[0-9_.]+[A-Za-z_0-9.]*')
_DIRECT = re.compile(r'%[IQM][XBWDL]?[0-9.]+', re.IGNORECASE)

TIME_PREFIXES = {'T', 'TIME', 'LT', 'LTIME'}
DATE_PREFIXES = {'D', 'DATE', 'TOD', 'TIME_OF_DAY', 'DT', 'DATE_AND_TIME'}


def tokenize(text, warnings=None):
    """Returns the list of tokens of ``text`` (comments and pragmas removed).
    Malformed literals are reported in ``warnings``; a malformed number
    becomes an unknown token, so that the parser skips its statement."""
    if warnings is None:
        warnings = []
    tokens = []
    i = 0
    n = len(text)
    line = 1
    while i < n:
        c = text[i]
        if c == '\n':
            line += 1
            i += 1
            continue
        if c in ' \t\r\f\v':
            i += 1
            continue
        # comments: (* ... *) (possibly nested), /* ... */, // ...
        if text.startswith('(*', i):
            depth = 0
            j = i
            while j < n:
                if text.startswith('(*', j):
                    depth += 1
                    j += 2
                elif text.startswith('*)', j):
                    depth -= 1
                    j += 2
                    if depth == 0:
                        break
                else:
                    j += 1
            line += text.count('\n', i, j)
            i = j
            continue
        if text.startswith('/*', i):
            j = text.find('*/', i + 2)
            j = n if j < 0 else j + 2
            line += text.count('\n', i, j)
            i = j
            continue
        if text.startswith('//', i):
            j = text.find('\n', i)
            i = n if j < 0 else j
            continue
        if c == '{':                       # pragma
            j = text.find('}', i)
            j = n if j < 0 else j + 1
            line += text.count('\n', i, j)
            i = j
            continue
        if c in '\'"':
            j = i + 1
            while j < n and text[j] != c:
                if text[j] == '$':
                    j += 1
                j += 1
            tokens.append(Token('STRING', text[i + 1:j], text[i:j + 1], line))
            i = j + 1
            continue
        if c == '%':
            m = _DIRECT.match(text, i)
            if m:
                tokens.append(Token('DIRECT', m.group(0).upper(), m.group(0), line))
                i = m.end()
                continue
        if c.isdigit():
            m = _NUMBER.match(text, i)
            txt = m.group(0)
            if m.group('base'):
                try:
                    value = int(m.group('bdigits').replace('_', ''), int(m.group('base')))
                except ValueError:
                    warnings.append('line %d: malformed literal %r' % (line, txt))
                    tokens.append(Token('OP', txt, txt, line))
                    i = m.end()
                    continue
                tokens.append(Token('INT', value, txt, line))
            elif m.group('real'):
                tokens.append(Token('REAL', float(m.group('real').replace('_', '')), txt, line))
            else:
                tokens.append(Token('INT', int(txt.replace('_', '')), txt, line))
            i = m.end()
            continue
        if c.isalpha() or c == '_':
            m = _IDENT.match(text, i)
            word = m.group(0)
            upper = word.upper()
            j = m.end()
            # typed / time literals: T#10s, DINT#5, REAL#1.5, BOOL#TRUE
            if j < n and text[j] == '#':
                if upper in TIME_PREFIXES:
                    mt = _TIME_BODY.match(text, j + 1)
                    body = mt.group(0) if mt else ''
                    try:
                        ms = parse_time_literal(body)
                    except LexError:
                        warnings.append('line %d: malformed time literal %r'
                                        % (line, text[i:j + 1 + len(body)]))
                        tokens.append(Token('OP', text[i:j + 1 + len(body)],
                                            text[i:j + 1 + len(body)], line))
                        i = j + 1 + len(body)
                        continue
                    tokens.append(Token('TIME', ms, text[i:j + 1 + len(body)], line))
                    i = j + 1 + len(body)
                    continue
                if upper in DATE_PREFIXES:
                    k = j + 1
                    while k < n and (text[k].isalnum() or text[k] in '-:._'):
                        k += 1
                    tokens.append(Token('STRING', text[j + 1:k], text[i:k], line))
                    i = k
                    continue
                k = j + 1
                mn = _NUMBER.match(text, k)
                sign = ''
                if not mn and k < n and text[k] in '+-':
                    sign = text[k]
                    mn = _NUMBER.match(text, k + 1)
                if mn:
                    raw = mn.group(0)
                    if mn.group('base'):
                        try:
                            val = int(mn.group('bdigits').replace('_', ''),
                                      int(mn.group('base')))
                        except ValueError:
                            warnings.append('line %d: malformed literal %r'
                                            % (line, text[i:mn.end()]))
                            tokens.append(Token('OP', text[i:mn.end()], text[i:mn.end()], line))
                            i = mn.end()
                            continue
                    elif mn.group('real'):
                        val = float(mn.group('real').replace('_', ''))
                    else:
                        val = int(raw.replace('_', ''))
                    if sign == '-':
                        val = -val
                    end = mn.end()
                    tokens.append(Token('TYPED', (upper, val), text[i:end], line))
                    i = end
                    continue
                mi = _IDENT.match(text, k)
                if mi:   # BOOL#TRUE or enum Type#Value
                    tokens.append(Token('TYPED', (upper, mi.group(0)), text[i:mi.end()], line))
                    i = mi.end()
                    continue
            upper = ALIASES.get(upper, upper)
            if upper in KEYWORDS:
                tokens.append(Token('KW', upper, word, line))
            else:
                tokens.append(Token('ID', word, word, line))
            i = j
            continue
        for op in _OPS:
            if text.startswith(op, i):
                tokens.append(Token('OP', op, op, line))
                i += len(op)
                break
        else:
            # Unknown character: keep it as an operator token so that the
            # parser can recover at the statement level.
            tokens.append(Token('OP', c, c, line))
            i += 1
    tokens.append(Token('EOF', None, '', line))
    return tokens
