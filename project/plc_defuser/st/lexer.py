"""
Tokenizer for IEC 61131-3 Structured Text.

It is deliberately tolerant: Codesys exception handling (``__TRY``/
``__CATCH``), ``//`` and ``/* */`` comments are accepted, and malformed
literals and unknown characters are reported as warnings instead of stopping
the analysis.

In the sources of Siemens SCL (TIA Portal, STEP 7) ``"Motor 1"`` and
``#speed`` are names, not a string and an operator: see :func:`is_siemens`.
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
    kind: str       # KW, ID, INT, REAL, TIME, TYPED, STRING, DIRECT, OP, EOF
    value: object
    text: str
    line: int
    quoted: bool = False    # Siemens "name": a global tag, block or data block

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
_ANY_IDENT = re.compile(r'[^\W\d]\w*')            # Siemens: letters of any alphabet
_NUMBER = re.compile(
    r'(?:(?P<base>2|8|16)#(?P<bdigits>[0-9A-Fa-f_]+))'
    r'|(?P<real>\d[\d_]*\.\d[\d_]*(?:[eE][+-]?\d+)?|\d[\d_]*[eE][+-]?\d+)'
    r'|(?P<int>\d[\d_]*)')
_TIME_BODY = re.compile(r'[-+]?[0-9_.]+[A-Za-z_0-9.]*')
_DIRECT = re.compile(r'%[IQM][XBWDL]?[0-9.]+', re.IGNORECASE)

TIME_PREFIXES = {'T', 'TIME', 'LT', 'LTIME'}
STRING_PREFIXES = {'STRING', 'WSTRING', 'CHAR', 'WCHAR'}
DATE_PREFIXES = {'D', 'DATE', 'TOD', 'TIME_OF_DAY', 'DT', 'DATE_AND_TIME'}


_SIEMENS = re.compile(
    r'^[ \t]*(?:ORGANIZATION_BLOCK|DATA_BLOCK)\b|^[ \t]*(?:FUNCTION_BLOCK|FUNCTION|TYPE)[ \t]+"'
    r'|(?<![\w#])#(?:"|[^\W\d])', re.IGNORECASE | re.MULTILINE)
_NOT_CODE = re.compile(r"\(\*.*?\*\)|/\*.*?\*/|//[^\n]*|'(?:[^'$\n]|\$.)*'", re.DOTALL)
_SIEMENS_NAME = re.compile(r'#?"([^"\n]+)"|#([^\W\d]\w*)')


def is_siemens(text):
    """Whether ``text`` is Siemens SCL: it has blocks that only exist there,
    block names in double quotes, or variables written ``#name``. In every
    other dialect double quotes enclose a string (IEC 61131-3)."""
    return _SIEMENS.search(_NOT_CODE.sub(' ', text)) is not None


def _rename(tokens, special):
    """Siemens names may contain any character: those that are not
    identifiers get one of their own (``Motor 1`` -> ``Motor_1``)."""
    used = {t.text.upper() for i, t in enumerate(tokens) if t.kind == 'ID' and i not in special}
    names = {}
    for i in special:
        t = tokens[i]
        key = t.text.upper()
        if key not in names:
            name = re.sub(r'\W', '_', t.text, flags=re.ASCII)
            name = '_' + name if name[0].isdigit() else name
            if name != t.text:
                base, n = name, 2
                while name.upper() in used:
                    name, n = '%s_%d' % (base, n), n + 1
            used.add(name.upper())
            names[key] = name
        t.text = t.value = names[key]


def tokenize(text, warnings=None):
    """Returns the list of tokens of ``text`` (comments and pragmas removed).
    Malformed literals are reported in ``warnings``; a malformed number
    becomes an unknown token, so that the parser skips its statement."""
    if warnings is None:
        warnings = []
    tokens = []
    siemens = is_siemens(text)
    special = []                    # indexes of the Siemens names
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
        # comments: (* ... *), not nested (as matiec compiles them for
        # OpenPLC), /* ... */, // ...
        if text.startswith('(*', i):
            j = text.find('*)', i + 2)
            j = n if j < 0 else j + 2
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
        if siemens and c in '#"':
            m = _SIEMENS_NAME.match(text, i)
            if m:
                name = m.group(1) or m.group(2)
                special.append(len(tokens))
                tokens.append(Token('ID', name, name, line, quoted=c == '"'))
                i = m.end()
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
        if '0' <= c <= '9':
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
        if c == '_' or 'A' <= c <= 'Z' or 'a' <= c <= 'z' or (siemens and c.isalpha()):
            m = (_ANY_IDENT if siemens else _IDENT).match(text, i)
            word = m.group(0)
            if not word.isascii():
                special.append(len(tokens))
            upper = word.upper()
            j = m.end()
            # typed / time literals: T#10s, DINT#5, REAL#1.5, BOOL#TRUE
            if j < n and text[j] == '#':
                if upper in STRING_PREFIXES and text[j + 1:j + 2] in ("'", '"'):
                    i = j + 1                       # STRING#'abc'
                    continue
                if upper in TIME_PREFIXES or (siemens and upper in ('S5T', 'S5TIME')):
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
    if special:
        _rename(tokens, special)
    tokens.append(Token('EOF', None, '', line))
    return tokens
