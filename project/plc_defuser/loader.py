"""
Loading of PLC programs from Structured Text files, PLCopen XML projects or
dataset sample directories (which contain both ``plc.xml`` and ``<name>.st``).
"""

import glob
import os
import re
import xml.etree.ElementTree as ET

from .st import parse_program
from .plcopen import plcopen_to_st, pou_languages, PLCopenError

_DBG_LINE = re.compile(r'(?m)^\(\*DBG:.*\*\)$')


def read_st(path):
    with open(path, 'r', encoding='utf-8-sig', errors='replace') as f:
        text = f.read()
    # OpenPLC appends C debugger code inside "(*DBG: ... *)" comments, which
    # may contain "*)" sequences. Its runtime takes the lines that start and
    # end in this way out of the program before compiling it; any other line is
    # part of the program.
    return _DBG_LINE.sub('', text)


def resolve_input(path, prefer='xml'):
    """Returns ``(file, format)`` for a file or a dataset sample directory.

    In a sample directory the PLCopen ``plc.xml`` is analysed by default
    (Algorithms 1 and 2 take the PLCopen XML project as input);
    ``prefer='st'`` selects the OpenPLC-generated ``.st`` instead. If the two
    differ, :func:`load_program` names the differing POUs in a warning."""
    if os.path.isdir(path):
        xmls = _plcopen_files(path)
        sts = _st_files(path)
        if prefer == 'xml' and xmls:
            return xmls[0], 'xml'
        if sts:
            return sts[0], 'st'
        if xmls:
            return xmls[0], 'xml'
        raise FileNotFoundError('no .st or .xml program in %s' % path)
    ext = os.path.splitext(path)[1].lower()
    return path, ('xml' if ext == '.xml' else 'st')


def _is_plcopen(path):
    """Whether ``path`` is a PLCopen project (OpenPLC Editor's folders also
    hold ``beremiz.xml``, a settings file)."""
    try:
        for _, elem in ET.iterparse(path, events=('start',)):
            return elem.tag.split('}')[-1] == 'project'
    except (ET.ParseError, LookupError):        # LookupError: unknown encoding
        return True                   # reported as malformed when it is loaded
    return False


def _plcopen_files(folder):
    """The PLCopen projects of a folder, ``plc.xml`` first."""
    xmls = sorted(glob.glob(os.path.join(folder, '*.xml')),
                  key=lambda f: (os.path.basename(f).lower() != 'plc.xml', f))
    return [f for f in xmls if _is_plcopen(f)]


def _st_files(folder):
    return sorted(f for f in glob.glob(os.path.join(folder, '*.st'))
                  if 'generated' not in os.path.basename(f))


def load_program(path, prefer='xml', check_consistency=True, ld_order='rung'):
    """Parses ``path`` and returns a :class:`plc_defuser.st.ast.Program`.

    For XML inputs the ST translation is kept in ``program.source`` (the CFG
    line numbers refer to it). If the XML is malformed and a sibling ``.st``
    file exists, the latter is used and a warning is recorded.

    For a sample directory containing both formats, the POUs of the two files
    are compared (declarations, and the bodies of those written in ST) and a
    warning names those that differ."""
    program = _load(path, prefer, ld_order)
    if check_consistency and os.path.isdir(path):
        other = 'xml' if program.input_format == 'st' else 'st'
        try:
            alt = _load(path, other, ld_order)
        except Exception:                       # noqa: BLE001 - only a consistency hint
            alt = None
        if alt is not None and alt.input_format == other:
            diff = differing_pous(program, alt)
            if diff:
                program.warnings.append(
                    'plc.xml and the .st file differ in %s: analysing the %s file '
                    '(use prefer=%r / --prefer %s for the other one)'
                    % (', '.join(diff), program.input_format, other, other))
    return program


def _normalized_body(pou):
    return [re.sub(r'\s+', '', s).upper() for s in _shape(pou.body)]


def _shape(stmts):
    """The statements with their nesting, one string per item (empty
    statements are ignored)."""
    from .st import ast as A
    out = []
    for s in stmts:
        if isinstance(s, A.If):
            for cond, body in s.branches:
                out.append('IF %s THEN' % cond)
                out.extend(_shape(body))
            if s.else_body is not None:
                out.append('ELSE')
                out.extend(_shape(s.else_body))
            out.append('END_IF')
        elif isinstance(s, A.Case):
            out.append('CASE %s OF' % s.selector)
            for labels, body in s.cases:
                out.append('%s:' % ','.join(str(l) for l in labels))
                out.extend(_shape(body))
            if s.else_body is not None:
                out.append('ELSE')
                out.extend(_shape(s.else_body))
            out.append('END_CASE')
        elif isinstance(s, A.While):
            out.append('WHILE %s DO' % s.cond)
            out.extend(_shape(s.body))
            out.append('END_WHILE')
        elif isinstance(s, A.For):
            out.append('FOR %s := %s TO %s BY %s DO' % (s.var, s.start, s.end, s.step))
            out.extend(_shape(s.body))
            out.append('END_FOR')
        elif isinstance(s, A.Repeat):
            out.append('REPEAT')
            out.extend(_shape(s.body))
            out.append('UNTIL %s' % s.until)
        elif isinstance(s, A.Try):
            out.append('__TRY')
            out.extend(_shape(s.body))
            out.append('__CATCH')
            out.extend(_shape(s.catch_body))
            out.append('__FINALLY')
            out.extend(_shape(s.finally_body))
            out.append('__ENDTRY')
        elif not isinstance(s, A.Empty):
            out.append(A.stmt_to_str(s))
    return out


def _declarations(pou):
    # the temporaries of a Ladder translation (_TMP_*) are left out: they are
    # generated, not declared by the user, like the variables of a chart
    return sorted((v.klass, v.name.upper(), re.sub(r'\s+', '', str(v.type)).upper(),
                   str(v.init)) for v in pou.vars
                  if not v.name.upper().startswith(('_TMP_', '_SFC_')))


def differing_pous(a, b):
    """Names of the POUs of ``a`` that differ in ``b``: missing, declared
    differently, or (when written in ST in both) with a different body."""
    out = []
    for pa in a.pous:
        pb = b.pou(pa.name)
        if pb is None or _declarations(pa) != _declarations(pb):
            out.append(pa.name)
        elif ((pa.language or 'ST') == 'ST' and (pb.language or 'ST') == 'ST'
              and _normalized_body(pa) != _normalized_body(pb)):
            out.append(pa.name)
    return out


def _load(path, prefer, ld_order='rung'):
    file, fmt = resolve_input(path, prefer)
    warnings = []
    if fmt == 'xml':
        try:
            text, warnings = plcopen_to_st(file, ld_order)
            program = parse_program(text, file)
            if not program.pous:
                raise ValueError('no POU in %s' % file)
            langs = pou_languages(file)
            for pou in program.pous:
                pou.language = langs.get(pou.name, 'ST')
            program.warnings = warnings + program.warnings
            program.input_format = 'xml'
            return program
        except PLCopenError as err:
            sts = _st_files(os.path.dirname(file))
            if not sts:
                raise
            warnings.append('%s; falling back to %s' % (err, os.path.basename(sts[0])))
            file = sts[0]
    program = parse_program(read_st(file), file)
    if not program.pous:
        raise ValueError('no POU in %s' % file)
    program.warnings = warnings + program.warnings
    program.input_format = 'st'
    _set_languages(program, _plcopen_files(os.path.dirname(os.path.abspath(file))))
    return program


def _set_languages(program, xmls):
    """The language of each POU of an ST file: that of the PLCopen project
    it was generated from, if it sits next to it, as in the dataset samples.
    Otherwise OpenPLC-generated ST keeps LD programs recognisable through
    the ``_TMP_<FN><id>_OUT`` temporaries (an LD program that calls no
    function, only contacts, coils and function block instances, has none,
    and stays ST)."""
    langs = {}
    for xml in xmls:
        try:
            langs = {k.upper(): v for k, v in pou_languages(xml).items() if k}
            break
        except (ET.ParseError, LookupError):
            continue
    for pou in program.pous:
        if pou.name.upper() in langs:
            pou.language = langs[pou.name.upper()]
        elif pou.language == 'ST' and any(v.name.startswith('_TMP_') for v in pou.vars):
            pou.language = 'LD'
