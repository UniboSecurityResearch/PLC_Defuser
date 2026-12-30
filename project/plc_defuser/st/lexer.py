"""
Tokenizer for IEC 61131-3 Structured Text.

It is deliberately tolerant: Codesys exception handling (``__TRY``/
``__CATCH``), ``//`` and ``/* */`` comments are accepted, and malformed
literals and unknown characters are reported as warnings instead of stopping
the analysis.

In the sources of Siemens SCL (TIA Portal, STEP 7) ``"Motor 1"`` and
``#speed`` are names, not a string and an operator: see :func:`is_siemens`.

Pragmas are not in the token list. Those that change what the program does
(C code, conditional compilation) are reported: see :func:`pragma_code`.
"""

import re
from dataclasses import dataclass

from .ast import Omitted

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
_DIRECT = re.compile(r'%[IQM][XBWDL]?(?:\*|[0-9.]+)', re.IGNORECASE)

TIME_PREFIXES = {'T', 'TIME', 'LT', 'LTIME'}
STRING_PREFIXES = {'STRING', 'WSTRING', 'CHAR', 'WCHAR'}
DATE_PREFIXES = {'D', 'DATE', 'TOD', 'TIME_OF_DAY', 'DT', 'DATE_AND_TIME'}


_SIEMENS = re.compile(
    r'^[ \t]*(?:ORGANIZATION_BLOCK|DATA_BLOCK)\b|^[ \t]*(?:FUNCTION_BLOCK|FUNCTION|TYPE)[ \t]+"'
    r'|(?<![\w#])#(?:"|[^\W\d])', re.IGNORECASE | re.MULTILINE)
_NOT_CODE = re.compile(r"\(\*.*?\*\)|/\*.*?\*/|//[^\n]*|'(?:[^'$\n]|\$.)*'", re.DOTALL)
# free text after REGION and TITLE = at the start of a line; ``region := 1;``,
# ``region[1] := 2;`` and ``region(x := 3);`` are code, ``REGION (1) Init`` is not
_FREE_TEXT = re.compile(r'TITLE[ \t]*=|REGION\b(?![ \t]*(?:[:,;.]|(?=[\[(])(?!(?:\([^()\n]*\)|\[[^\[\]\n]*\])'
                        r'[ \t]*(?:[^\s.:;,]|$))))', re.IGNORECASE | re.MULTILINE)
# after one of these words or an operator the line goes on: region is a variable
_UNFINISHED = {'IF', 'ELSIF', 'WHILE', 'UNTIL', 'CASE', 'FOR', 'TO', 'BY', 'AND', 'OR', 'XOR', 'NOT', 'MOD', 'DIV'}
_SIEMENS_NAME = re.compile(r'#?"([^"\n]+)"|#([^\W\d]\w*)')


def is_siemens(text):
    """Whether ``text`` is Siemens SCL: it has blocks that only exist there,
    block names in double quotes, or variables written ``#name``. In every
    other dialect double quotes enclose a string (IEC 61131-3)."""
    return _SIEMENS.search(_NOT_CODE.sub(' ', text)) is not None


# the CODESYS and TwinCAT pragmas without code: ``attribute`` and what it says, or
# one of the other words and a text; ``flag = 1``, ``error();`` or
# ``info: return;`` is C code
_ATTRIBUTE_PRAGMAS = re.compile(
    r'\s*(?:attribute(?!\s*(?:[^\s\w"\u2018-\u201f-]|-[\s>=-]))[^;]*'
    r'|(?:attribute|region|endregion|warning|error|info|text|flag|define|undefine|library|analysis|implicit|'
    r'symbol|enable\s+code\s+generation)\b(?:(?!\+\+|--|:\s*(?-i:(?:return|goto)\b(?:[^;]*;|\s*[*-]?[\w.]*(?:\s*[-+*/%]\s*[\w.]+)*\s*$)|(?:break|continue)'
    r'\s*(?:;|$)))[^=();{}]|:=(?=\s*"))*);?\s*', re.IGNORECASE)
_CONDITIONAL_PRAGMAS = re.compile(r'\s*(?:IF|ELSIF|ELSE|END_IF)\b[^;]*$', re.IGNORECASE)
_C_TEXT = re.compile(r'"(?:[^"\\\n]|\\.)*\\?"?|\'(?:[^\'\\\n]|\\.)*\\?\'?|/\*.*?\*/|//[^\n]*', re.DOTALL)
_SETTING = re.compile(r'\s*(?:[A-Za-z_][\w.]*\s*:=[^;=(]*)?')         # Name := 'value'
_WORDS = re.compile(r'(?!\s*(?:return|break|continue|goto|asm)\b)[\w\s.,"]*', re.IGNORECASE)


def pragma_code(text):
    """What the analysis loses by skipping the pragma ``{text}``, or None.

    matiec (OpenPLC) copies the text of a pragma into the C program that it
    generates, and CODESYS compiles or leaves out the statements between
    ``{IF ...}`` and ``{END_IF}``. The attributes of a declaration
    (``{attribute 'hide'}``, ``{ S7_Optimized_Access := 'TRUE' }``) and the
    regions of the editor do not change what the program does."""
    if text.startswith('{'):
        return 'C code'
    # the texts become "", the comments blanks
    text = _C_TEXT.sub(lambda m: ' ' if m.group(0)[0] == '/' else '""', text.replace('\\\n', ''))
    if _CONDITIONAL_PRAGMAS.match(text):
        return 'conditional compilation (all the branches are read)'
    if re.match(r'\s*disable\s+code\s+generation\b', text, re.IGNORECASE):
        return 'code that is not compiled (it is read)'
    if _ATTRIBUTE_PRAGMAS.fullmatch(text):
        return None
    if _WORDS.fullmatch(text) or all(_SETTING.fullmatch(s) for s in text.split(';')):
        return None
    return 'C code'                 # matiec adds the last semicolon itself


_CLOSED = re.compile(
    r"\(\*.*?\*\)|/\*.*?\*/|//[^\n]*|\{\{.*?\}\}|\{(?!\{).*?\}"
    r"|'(?:[^'$\n]|\$.)*'|\"(?:[^\"$\n]|\$.)*\"|(?P<open>\(\*|/\*|\{\{?|['\"])", re.DOTALL)
_CLOSING = {'(*': ('comment', '*)'), '/*': ('comment', '*/'), '{': ('pragma', '}'),
            '{{': ('pragma', '}}')}


def blank(text):
    """``text`` with its comments and pragmas replaced by spaces and its texts
    by ``x``: every other character keeps its place."""
    return _CLOSED.sub(lambda m: ('x' if m.group(0)[0] in '\'"' else ' ') * len(m.group(0)), text)


def left_open(text):
    """``(what, closing mark)`` of a comment or a pragma of ``text`` that is
    not closed, ``('text', '')`` for a quote without its pair on the line,
    None if everything is closed."""
    for m in _CLOSED.finditer(text):
        if m.group('open'):
            return _CLOSING.get(m.group('open'), ('text', ''))
    return None


def _rename(tokens, special):
    """Siemens names may contain any character: those that are not
    identifiers get one of their own (``Motor 1`` -> ``Motor_1``)."""
    quoted = set(special)
    used = {t.text.upper() for i, t in enumerate(tokens) if t.kind == 'ID' and i not in quoted}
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
    Malformed literals, the pragmas with code and what is not closed (a
    comment, a text) are reported in ``warnings``; a malformed number becomes
    an unknown token, so that the parser skips its statement."""
    if warnings is None:
        warnings = []
    tokens = []
    siemens = is_siemens(text)
    special = []                    # indexes of the Siemens names
    i = 0
    n = len(text)
    line = 1

    def closing(mark, start, what):
        """The position after ``mark``, or the end of the text."""
        j = text.find(mark, start)
        if j < 0:
            warnings.append(Omitted('line %d: %s is not closed: the text after it is not read'
                                    % (line, what)))
            return n
        return j + len(mark)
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
            j = closing('*)', i + 2, 'a comment')
            line += text.count('\n', i, j)
            i = j
            continue
        if text.startswith('/*', i):
            j = closing('*/', i + 2, 'a comment')
            line += text.count('\n', i, j)
            i = j
            continue
        if text.startswith('//', i):
            j = text.find('\n', i)
            i = n if j < 0 else j
            continue
        if c == '{':                       # pragma: { ... } or {{ ... }}
            known = len(warnings)
            j = closing('}}' if text.startswith('{{', i) else '}', i, 'a pragma')
            lost = pragma_code(text[i + 1:j - 1])
            if lost and len(warnings) == known:
                warnings.append(Omitted('line %d: pragma with %s: %s' % (
                    line, lost, ' '.join(text[i:j].split())[:60])))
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
            while j < n and text[j] not in (c, '\n'):
                j += 2 if text[j] == '$' and text[j + 1:j + 2] != '\n' else 1
            j = min(j, n)
            tokens.append(Token('STRING', text[i + 1:j], text[i:j + 1], line))
            if text[j:j + 1] != c:
                warnings.append(Omitted('line %d: a text is not closed on its line' % line))
                i = j
                continue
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
            if siemens and upper in ('REGION', 'TITLE') and not text[text.rfind('\n', 0, i) + 1:i].strip():
                before = tokens[-1].value if tokens and tokens[-1].kind in ('OP', 'KW') else ';'
                if before not in _UNFINISHED and (before in (';', ':', ')', ']') or before[0].isalpha()) \
                        and _FREE_TEXT.match(text, i):
                    tokens.append(Token('ID', word, word, line))
                    if upper == 'TITLE':
                        tokens.append(Token('OP', '=', '=', line))
                    j = text.find('\n', j)
                    i = n if j < 0 else j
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
