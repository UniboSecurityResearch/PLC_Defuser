"""
PLCopen XML (IEC 61131-10, tc6_0201) front-end.

The CFG builder takes as input a PLC program in the PLCopen XML
exchange format produced by OpenPLC Editor. This module converts such a
project into an equivalent Structured Text compilation unit:

* ST bodies are copied verbatim;
* LD (and FBD) bodies are translated into ST following the same strategy as
  the Beremiz/OpenPLC code generator: contacts in series become ``AND``,
  parallel branches become ``OR``, functions are evaluated into ``_TMP_``
  temporaries, an output variable fed by a block whose EN is wired is
  written only when the block's ENO is TRUE (``IF inst.ENO THEN`` /
  ``IF _TMP_<type><id>_ENO THEN``); the rungs are evaluated from top to
  bottom as described in Section 5.4 (or in the order of the
  OpenPLC-generated ST, see ``LD_ORDERS``);
* SFC bodies are written as the textual form of the chart (``STEP``,
  ``TRANSITION``, ``ACTION``), as OpenPLC Editor does; the ST parser replaces
  it with the statements that execute one scan of it.

Working on a single ST representation lets the static analysis and the formal
model share the same front-end, whatever the original language of each POU.
"""

import re
import xml.etree.ElementTree as ET
from functools import cmp_to_key

from .st import ast as A
from .st.parser import parse_expression, ParseError

NAMESPACES = ['http://www.plcopen.org/xml/tc6_0201',
              'http://www.plcopen.org/xml/tc6_0200',
              'http://www.plcopen.org/xml/tc6.0201']

VAR_SECTIONS = [('inputVars', 'VAR_INPUT'), ('outputVars', 'VAR_OUTPUT'),
                ('inOutVars', 'VAR_IN_OUT'), ('externalVars', 'VAR_EXTERNAL'),
                ('localVars', 'VAR'), ('tempVars', 'VAR_TEMP'),
                ('globalVars', 'VAR_GLOBAL')]

COMPARISON_FUNCTIONS = {'GT', 'GE', 'EQ', 'LE', 'LT', 'NE'}

# Evaluation order of LD networks (in both, the elements with an
# executionOrderId come first, in that order):
#  * 'rung' (Section 5.4 and IEC 61131-3): the network is split into
#    rungs (connected components); rungs are evaluated from the highest to the
#    lowest, the outputs of a rung from top to bottom and left to right;
#  * 'openplc': the ST that the current OpenPLC Editor generates and the PLC
#    runs: outputs, then blocks, in the order of its SortInstances, which
#    compares positions with operator.eq and so keeps the document order,
#    with the editor's quirks (a coil inside a path turns the parallel
#    branches before it into a series). Older versions of the editor sorted
#    by position, like 'rung': the .st files of the public datasets come
#    from both.
LD_ORDERS = ('rung', 'openplc')
BOOL_FUNCTIONS = {'AND', 'OR', 'XOR', 'NOT'}       # BOOL, or bitwise on ANY_BIT inputs
SELECTORS = {'SEL': 'G', 'MUX': 'K'}               # the selector does not give the type
# formal names of the inputs of the standard functions that are not IN / IN1, IN2, ...
INPUT_NAMES = {'SEL': ('G', 'IN0', 'IN1'), 'LIMIT': ('MN', 'IN', 'MX')}


class PLCopenError(ValueError):
    pass


class _NS:
    def __init__(self, uri):
        self.uri = uri

    def __call__(self, tag):
        return '{%s}%s' % (self.uri, tag)


def _detect_ns(root):
    m = re.match(r'\{(.*)\}', root.tag)
    if m:
        return _NS(m.group(1))
    return _NS(NAMESPACES[0])


def _type_to_st(type_elem, ns):
    """Converts a PLCopen ``<type>`` element into an ST type name."""
    if type_elem is None or len(type_elem) == 0:
        return 'BOOL'
    t = type_elem[0]
    tag = t.tag.split('}')[-1]
    if tag == 'derived':
        return t.get('name')
    if tag in ('string', 'wstring'):
        return tag.upper()
    if tag == 'array':
        dims = ['%s..%s' % (d.get('lower'), d.get('upper')) for d in t.findall(ns('dimension'))]
        base = _type_to_st(t.find(ns('baseType')), ns)
        return 'ARRAY [%s] OF %s' % (', '.join(dims), base)
    if tag == 'pointer':
        return 'POINTER TO ' + _type_to_st(t.find(ns('baseType')), ns)
    return tag.upper()


def _initial_value(var_elem, ns):
    init = var_elem.find(ns('initialValue'))
    if init is None:
        return None
    simple = init.find(ns('simpleValue'))
    if simple is not None:
        return simple.get('value')
    return None


def time_to_st(text):
    """A duration of the XML as a TIME literal: ISO 8601 (``PT1M0.5S``, as
    CODESYS writes it), or with the ``T#`` left out (``10s``)."""
    text = (text or '').strip()
    m = re.fullmatch(r'P(?:([\d.]+)D)?(?:T(?:([\d.]+)H)?(?:([\d.]+)M)?(?:([\d.]+)S)?)?', text, re.I)
    if m and any(m.groups()):
        return 'T#' + ''.join(v + u for v, u in zip(m.groups(), 'dhms') if v)
    if re.fullmatch(r'(?:[\d_.]+(?:ms|us|ns|d|h|m|s))+', text, re.I):
        return 'T#' + text
    return text


def _text_of(elem):
    """Text content of an ``<ST>``/``<expression>`` element (xhtml or plain)."""
    if elem is None:
        return ''
    parts = []
    for node in elem.iter():
        if node.text:
            parts.append(node.text)
        if node is not elem and node.tail and node.tail.strip():
            parts.append(node.tail)
    return '\n'.join(parts)


class LDConverter:
    """Translates the body of an LD/FBD POU into ST statements."""

    def __init__(self, pou_name, body, ns, var_types, pou_kinds, warnings, order='rung',
                 members=None, params=None):
        if order not in LD_ORDERS:
            raise ValueError('LD order must be one of %s' % ', '.join(LD_ORDERS))
        self.order_mode = order
        self.pou_name = pou_name
        self.ns = ns
        self.var_types = var_types          # name(upper) -> type
        self.pou_kinds = pou_kinds          # user POU name(upper) -> (kind, return type)
        self.members = members or {}        # user POU name(upper) -> {member(upper): type}
        self.params = params or {}          # user POU name(upper) -> (inputs, outputs), in order
        self.warnings = warnings
        self.elements = {}
        self.path = []                      # elements whose power is being computed
        self.order = []
        for el in body:
            lid = el.get('localId')
            if lid is not None:
                self.elements[lid] = el
                self.order.append(el)
        self.generated = set()
        self.lines = []
        self.temps = []                     # (name, type)
        self.temp_types = {}                # name(upper) -> type of the temporaries

    # ------------------------------------------------------------------ utils
    def tag(self, el):
        return el.tag.split('}')[-1]

    def pos(self, el):
        p = el.find(self.ns('position'))
        if p is None:
            return (0.0, 0.0)
        return (float(p.get('y', 0)), float(p.get('x', 0)))

    def parse(self, text):
        try:
            return parse_expression(text.strip())
        except ParseError:
            self.warnings.append(A.Omitted('%s: cannot parse LD expression %r'
                                           % (self.pou_name, text)))
            return A.Var(text.strip())

    def connections(self, cpi):
        if cpi is None:
            return []
        return cpi.findall(self.ns('connection'))

    # ------------------------------------------------------------ expressions
    def input_terms(self, cpi):
        """Expressions of the wires entering a connectionPointIn (one per
        parallel branch; TRUE for the left power rail)."""
        terms = []
        conns = self.connections(cpi)
        # parallel branches are emitted top to bottom (as Beremiz does)
        conns = sorted(conns, key=lambda c: self.pos(self.elements[c.get('refLocalId')])
                       if c.get('refLocalId') in self.elements else (0.0, 0.0))
        for conn in conns:
            if conn.get('refLocalId') not in self.elements:
                self.warnings.append('%s: dangling connection to localId %s ignored'
                                     % (self.pou_name, conn.get('refLocalId')))
                continue
            e = self.source_expr(conn.get('refLocalId'), conn.get('formalParameter'))
            if e is not None and e not in terms:
                terms.append(e)
        return terms

    def input_expr(self, cpi):
        """Expression flowing into a connectionPointIn (OR of all wires)."""
        terms = self.input_terms(cpi)
        if not terms:
            return None
        if any(isinstance(t, A.Const) and t.value is True for t in terms):
            return A.TRUE
        # parallel paths: single contacts (alphabetically) first, then series
        # branches, as OpenPLC Editor usually orders them; the order of the
        # OR operands does not change the value
        terms.sort(key=lambda t: (0 if isinstance(t, (A.Var, A.UnOp)) else 1, str(t)))
        expr = terms[0]
        for t in terms[1:]:
            expr = A.BinOp('OR', expr, t)
        return expr

    def source_expr(self, ref, param):
        if ref in self.path:
            # contacts wired in a ring: it carries no power of its own
            self.warnings.append('%s: the wires that leave element %s come back to it: no power '
                                 'flow around the loop' % (self.pou_name, ref))
            return A.FALSE
        el = self.elements.get(ref)
        if el is None or self.tag(el) == 'block':       # a block is evaluated once
            return self.element_expr(ref, el, param)
        self.path.append(ref)
        try:
            return self.element_expr(ref, el, param)
        finally:
            self.path.pop()

    def element_expr(self, ref, el, param):
        if el is None:
            # OpenPLC silently drops wires to missing elements
            self.warnings.append('%s: dangling connection to localId %s ignored' % (self.pou_name, ref))
            return None
        tag = self.tag(el)
        if tag == 'leftPowerRail':
            return A.TRUE
        if tag == 'contact':
            var = self.parse(_text_of(el.find(self.ns('variable'))))
            # normally open, normally closed (negated) or transition-sensing
            # (edge) contact; as in OpenPLC Editor (ExtractModifier), a
            # negated contact ignores the edge modifier
            if el.get('negated') == 'true':
                term = A.UnOp('NOT', var)
            elif el.get('edge') in ('rising', 'falling'):
                term = self.edge_detector(el.get('localId'), el.get('edge'), var)
            else:
                term = var
            power = self.input_expr(el.find(self.ns('connectionPointIn')))
            if power is None:
                self.warnings.append('%s: contact %s has no connection on its left: '
                                     'no power flow' % (self.pou_name, ref))
                return A.FALSE
            if isinstance(power, A.Const) and power.value is True:
                return term
            # Beremiz puts the element closest to the coil first
            return A.BinOp('AND', term, power)
        if tag == 'coil':
            # IEC 61131-3: the power flows through a coil unchanged
            if self.order_mode != 'openplc':
                return self.input_expr(el.find(self.ns('connectionPointIn')))
            # OpenPLC Editor (PLCGenerator.GeneratePaths) inserts the list of
            # the coil's input branches, which is then joined with AND: the
            # parallel branches before a coil become a series after it
            terms = [t for t in self.input_terms(el.find(self.ns('connectionPointIn')))
                     if not (isinstance(t, A.Const) and t.value is True)]
            if not terms:
                return A.TRUE
            expr = terms[0]
            for t in terms[1:]:
                expr = A.BinOp('AND', expr, t)
            return expr
        if tag in ('inVariable', 'inOutVariable'):
            e = self.parse(_text_of(el.find(self.ns('expression'))))
            negated = el.get('negatedOut' if tag == 'inOutVariable' else 'negated',
                             el.get('negated'))
            edge = el.get('edgeOut' if tag == 'inOutVariable' else 'edge', el.get('edge'))
            if negated == 'true':
                return A.UnOp('NOT', e)
            if edge in ('rising', 'falling'):
                return self.edge_detector(el.get('localId'), edge, e)
            return e
        if tag == 'block':
            self.gen_block(el)
            pin = self.output_pin(el, param)
            out = A.Var(self.block_output_name(el, pin))
            mods = self.block_output_modifiers(el, pin)
            if mods.get('negated') == 'true':
                return A.UnOp('NOT', out)
            if mods.get('edge') in ('rising', 'falling'):
                return self.edge_detector('%s_%s' % (el.get('localId'), pin),
                                          mods['edge'], out)
            return out
        if tag in ('connector', 'continuation'):
            name = el.get('name')
            for other in self.order:
                if self.tag(other) == 'connector' and other.get('name') == name:
                    return self.input_expr(other.find(self.ns('connectionPointIn')))
            return None
        self.warnings.append(A.Omitted('%s: unsupported LD element %s' % (self.pou_name, tag)))
        return A.Var('__UNSUPPORTED_%s' % ref)

    def edge_detector(self, key, edge, clk):
        """Positive/negative transition-sensing contact, coil, variable or
        block pin: a hidden R_TRIG/F_TRIG instance (it keeps the previous
        value across scans)."""
        fb = 'R_TRIG' if edge == 'rising' else 'F_TRIG'
        inst = '_LD_%s%s' % (fb, key)
        if inst not in self.generated:
            self.generated.add(inst)
            self.temps.append((inst, fb))
            self.lines.append('  %s(CLK := %s);' % (inst, clk))
        return A.Var('%s.Q' % inst)

    # ----------------------------------------------------------------- blocks
    def result_pin(self, el):
        """The output pin that carries the result of a function. OpenPLC
        Editor calls it ``OUT``; other editors leave it without a name or call
        it ``Out1``, ``Out2`` (CODESYS) or as the function itself. None for a
        function block instance, or when no pin carries the result."""
        if el.get('instanceName'):
            return None
        outs = self.block_outputs(el)
        if 'OUT' in outs:
            return 'OUT'
        declared = self.params.get((el.get('typeName') or '').upper(), ((), ()))[1]
        for o in outs:
            if o.upper() != 'ENO' and o.upper() not in declared:
                return o
        return None

    def output_pin(self, el, param):
        """The name used in the ST for the output pin that a wire leaves from:
        ``OUT`` for the result of a function, whatever the pin is called. A
        wire without a pin name leaves from the result, or from the only
        output of a function block."""
        param = param or ''
        if not el.get('instanceName'):
            return 'OUT' if param in ('', self.result_pin(el)) else param
        outs = [o for o in self.block_outputs(el) if o.upper() != 'ENO']
        return param or (outs[0] if len(outs) == 1 else '') or 'OUT'

    def block_output_name(self, el, param):
        inst = el.get('instanceName')
        if inst:
            return '%s.%s' % (inst, param)
        return '_TMP_%s%s_%s' % (el.get('typeName'), el.get('localId'), param)

    def block_output_modifiers(self, el, param):
        ov = el.find(self.ns('outputVariables'))
        for v in (ov if ov is not None else []):
            if self.output_pin(el, v.get('formalParameter')) == param:
                return {'negated': v.get('negated'), 'edge': v.get('edge')}
        return {}

    def input_names(self, el):
        """Formal names of the input pins; those left without a name in the
        XML get the name of the parameter in their position."""
        iv = el.find(self.ns('inputVariables'))
        names = [v.get('formalParameter') or '' for v in (iv if iv is not None else [])]
        if all(names):
            return names
        tn = (el.get('typeName') or '').upper()
        declared = self.params.get(tn, ((), ()))[0] or INPUT_NAMES.get(tn, ())
        data = [i for i, n in enumerate(names) if n.upper() != 'EN']
        for k, i in enumerate(data):
            if not names[i]:
                names[i] = (declared[k] if k < len(declared)
                            else 'IN' if len(data) == 1 else 'IN%d' % (k + 1))
        return names

    def block_inputs(self, el):
        args = []
        iv = el.find(self.ns('inputVariables'))
        for v, name in zip(iv if iv is not None else [], self.input_names(el)):
            e = self.input_expr(v.find(self.ns('connectionPointIn')))
            if e is None:
                continue
            if v.get('negated') == 'true':
                e = A.UnOp('NOT', e)
            elif v.get('edge') in ('rising', 'falling'):
                # R_EDGE / F_EDGE input (e.g. CU of a counter)
                e = self.edge_detector('%s_%s' % (el.get('localId'), name), v.get('edge'), e)
            args.append((name, e))
        iov = el.find(self.ns('inOutVariables'))
        for v in (iov if iov is not None else []):
            e = self.input_expr(v.find(self.ns('connectionPointIn')))
            if e is not None:
                args.append((v.get('formalParameter'), e))
        return args

    def block_outputs(self, el):
        ov = el.find(self.ns('outputVariables'))
        return [v.get('formalParameter') or '' for v in (ov if ov is not None else [])]

    def member_type(self, name):
        """Type of ``instance.member`` (a user or standard function block)."""
        from .stdlib import STD_FB_MEMBERS
        inst, member = name.upper().split('.', 1)
        fb = (self.var_types.get(inst) or '').upper()
        table = self.members.get(fb) or STD_FB_MEMBERS.get(fb) or {}
        return table.get(member)

    def destination_type(self, el, param):
        """Type of the variable that an output of a block is written to."""
        lid = el.get('localId')
        for other in self.order:
            if self.tag(other) not in ('outVariable', 'inOutVariable', 'coil'):
                continue
            for c in self.connections(other.find(self.ns('connectionPointIn'))):
                if c.get('refLocalId') == lid \
                        and self.output_pin(el, c.get('formalParameter')) == param:
                    node = other.find(self.ns('variable' if self.tag(other) == 'coil'
                                              else 'expression'))
                    t = self.var_types.get(_text_of(node).strip().upper())
                    if t:
                        return t
        return None

    def infer_output_type(self, type_name, param, args, el=None):
        tn = type_name.upper()
        if param == 'ENO':
            return 'BOOL'
        if tn in COMPARISON_FUNCTIONS:
            return 'BOOL'
        m = re.match(r'.*_TO_(\w+)$', tn)
        if m:
            return m.group(1)
        if tn in self.pou_kinds:
            _, ret = self.pou_kinds[tn]
            if ret:
                return ret
        for name, e in args:
            if name == 'EN' or name == SELECTORS.get(tn):
                continue
            if isinstance(e, A.Var) and e.name.upper() in self.var_types:
                return self.var_types[e.name.upper()]
            if isinstance(e, A.Var) and e.name.upper() in self.temp_types:
                return self.temp_types[e.name.upper()]
            if isinstance(e, A.Var) and '.' in e.name:
                t = self.member_type(e.name)
                if t:
                    return t
            if isinstance(e, A.Const) and e.type == 'ANY_REAL':
                return 'REAL'
        if tn in BOOL_FUNCTIONS:                # inputs are contacts or literals
            return 'BOOL'
        # e.g. MOVE of a literal: the type of the destination, as OpenPLC infers it
        return (el is not None and self.destination_type(el, param)) or 'DINT'

    def gen_block(self, el):
        lid = el.get('localId')
        if lid in self.generated:
            return
        self.generated.add(lid)
        args = self.block_inputs(el)
        tname = el.get('typeName')
        inst = el.get('instanceName')
        arg_txt = ', '.join('%s := %s' % (n, e) for n, e in args)
        if inst:
            self.lines.append('  %s(%s);' % (inst, arg_txt))
            return
        outs = self.block_outputs(el)
        result = self.block_output_name(el, 'OUT')
        declared = self.input_names(el)
        if 'EN' not in [n for n, _ in args] and 'ENO' not in outs \
                and [n for n, _ in args] == declared:
            # FBD style call without EN/ENO: positional arguments (formal ones
            # when an input is unconnected, so that the others keep their place)
            arg_txt = ', '.join(str(e) for _, e in args)
        out_bindings = []
        for o in outs:
            if o == self.result_pin(el):
                continue
            tmp = self.block_output_name(el, o)
            out_bindings.append('%s => %s' % (o, tmp))
            self._temp(tmp, self.infer_output_type(tname, o, args, el))
        self._temp(result, self.infer_output_type(tname, 'OUT', args, el))
        all_args = ', '.join([a for a in [arg_txt] if a] + out_bindings)
        self.lines.append('  %s := %s(%s);' % (result, tname, all_args))

    def _temp(self, name, vtype):
        self.temps.append((name, vtype))
        self.temp_types[name.upper()] = vtype

    # ---------------------------------------------------------------- outputs
    def eno_guard(self, conn):
        """As OpenPLC Editor (PLCGenerator.GetUsedEno) does, an output
        *variable* fed by a single block whose EN input is wired is only
        written when the block's ENO is TRUE (``IF _TMP_SUB39_ENO THEN
        real_value := _TMP_SUB39_OUT; END_IF;``). Coils are not guarded."""
        el = self.elements.get(conn.get('refLocalId'))
        if el is None or self.tag(el) != 'block' or not self.en_connected(el):
            return None
        if not el.get('instanceName') and 'ENO' not in self.block_outputs(el):
            return None                         # a function without an ENO pin
        return self.block_output_name(el, 'ENO')

    def en_connected(self, el):
        iv = el.find(self.ns('inputVariables'))
        for v in (iv if iv is not None else []):
            if v.get('formalParameter') == 'EN':
                return bool(self.connections(v.find(self.ns('connectionPointIn'))))
        return False

    def gen_output(self, el):
        tag = self.tag(el)
        cpi = el.find(self.ns('connectionPointIn'))
        value = self.input_expr(cpi)
        if value is None:
            return
        conns = self.connections(cpi)
        guard = self.eno_guard(conns[0]) if len(conns) == 1 and tag != 'coil' else None
        if tag == 'coil':
            target = _text_of(el.find(self.ns('variable'))).strip()
        else:
            target = _text_of(el.find(self.ns('expression'))).strip()
        # normal, negated, set, reset or transition-sensing coil or output
        # variable (inOutVariable: negatedIn, storageIn, edgeIn); the
        # modifiers are exclusive (IEC 61131-3), and when an XML file
        # carries several, OpenPLC Editor applies the first of negated,
        # storage, edge
        sfx = 'In' if tag == 'inOutVariable' else ''
        negated = el.get('negated' + sfx, el.get('negated'))
        storage = el.get('storage' + sfx, el.get('storage'))
        edge = el.get('edge' + sfx, el.get('edge'))
        if negated == 'true':
            storage = None
            value = A.UnOp('NOT', value)
        elif storage not in ('set', 'reset') and edge in ('rising', 'falling'):
            value = self.edge_detector(el.get('localId'), edge, value)
        if storage == 'set':
            stmt = 'IF %s THEN %s := TRUE; END_IF;' % (value, target)
        elif storage == 'reset':
            stmt = 'IF %s THEN %s := FALSE; END_IF;' % (value, target)
        else:
            stmt = '%s := %s;' % (target, value)
        if guard:
            self.lines.append('  IF %s THEN' % guard)
            self.lines.append('      ' + stmt)
            self.lines.append('  END_IF;')
        else:
            self.lines.append('  ' + stmt)

    def convert(self):
        ordered, outputs, blocks = [], [], []
        for el in self.order:
            tag = self.tag(el)
            if tag in ('jump', 'label', 'return'):
                self.warnings.append(A.Omitted(
                    '%s: LD/FBD %s elements are not translated: the networks after them run '
                    'unconditionally' % (self.pou_name, tag)))
            exec_id = int(el.get('executionOrderId', '0') or 0)
            if tag in ('outVariable', 'inOutVariable', 'block') and exec_id > 0:
                ordered.append((exec_id, el))       # explicit execution order (FBD)
            elif tag in ('outVariable', 'inOutVariable', 'coil'):
                outputs.append(el)
            elif tag == 'block':
                blocks.append(el)
        ordered.sort(key=lambda t: t[0])
        sequence = [e for _, e in ordered]
        if self.order_mode == 'openplc':
            outputs = sorted(outputs, key=cmp_to_key(self._openplc_cmp))
            blocks = sorted(blocks, key=cmp_to_key(self._openplc_cmp))
            sequence += outputs + blocks
        else:
            for rung in self.rungs():
                members = set(id(e) for e in rung)
                sequence += sorted([e for e in outputs if id(e) in members], key=self.pos)
                sequence += sorted([e for e in blocks if id(e) in members], key=self.pos)
        for el in sequence:
            tag = self.tag(el)
            if tag == 'block':
                self.gen_block(el)
            elif tag == 'inOutVariable' and el.find(self.ns('connectionPointIn')) is None:
                continue
            else:
                self.gen_output(el)
        return self.lines, self.temps

    def _openplc_cmp(self, a, b):
        """SortInstances of OpenPLC Editor (editor/PLCGenerator.py), bug for
        bug: it compares positions with ``operator.eq``, so it returns 1 when
        the coordinates are equal and 0 otherwise. Python's sort is
        deterministic, so this reproduces the order of the generated ST,
        which is mostly the document order."""
        (ay, ax), (by, bx) = self.pos(a), self.pos(b)
        ax, ay, bx, by = int(ax), int(ay), int(bx), int(by)
        if abs(ay - by) < 10:
            return int(ax == bx)
        return int(ay == by)

    def rungs(self):
        """Connected components of the network (power rails, which may be
        shared by several rungs, and comments do not connect elements),
        sorted by their highest point, then by their leftmost point."""
        parent = {}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb

        skip = ('leftPowerRail', 'rightPowerRail', 'comment')
        nodes = [el for el in self.order if self.tag(el) not in skip]
        for el in nodes:
            parent[el.get('localId')] = el.get('localId')
        connectors = {}
        for el in nodes:
            if self.tag(el) in ('connector', 'continuation'):
                connectors.setdefault(el.get('name'), []).append(el.get('localId'))
        for ids in connectors.values():
            for other in ids[1:]:
                union(ids[0], other)
        for el in nodes:
            for cpi in el.iter(self.ns('connectionPointIn')):
                for c in self.connections(cpi):
                    ref = c.get('refLocalId')
                    if ref in parent:
                        union(el.get('localId'), ref)
        groups = {}
        for el in nodes:
            groups.setdefault(find(el.get('localId')), []).append(el)

        def key(group):
            ys = [self.pos(e) for e in group]
            return (min(y for y, _ in ys), min(x for _, x in ys))
        return sorted(groups.values(), key=key)


class SFCConverter:
    """Translates the body of an SFC POU into the textual form of the chart.
    Transitions and actions written in LD or FBD go through
    :class:`LDConverter`."""

    def __init__(self, pou, body, ns, network, warnings):
        self.name = pou.get('name')
        self.pou = pou
        self.ns = ns
        self.network = network              # (elements of a network) -> LDConverter
        self.warnings = warnings
        self.elements = {el.get('localId'): el for el in body if el.get('localId') is not None}
        self.order = list(self.elements.values())
        self.temps = []
        self.lines = []
        self.steps = {}                     # name in the XML -> name in the ST
        for el in self.order:
            if self.tag(el) == 'step':
                self.steps[el.get('name')] = self.step_name(el.get('name'))

    def tag(self, el):
        return el.tag.split('}')[-1]

    def warn(self, msg, kind=A.Omitted):
        self.warnings.append(kind('%s: %s' % (self.name, msg)))

    @staticmethod
    def step_name(name):
        name = re.sub(r'\W', '_', name or '', flags=re.ASCII)
        return name if name and not name[0].isdigit() else '_' + name

    # -------------------------------------------------------------- topology
    def refs(self, el):
        """The elements wired to the inputs of ``el`` in the chart."""
        out = []
        for cpi in el.findall(self.ns('connectionPointIn')):
            for c in cpi.findall(self.ns('connection')):
                src = self.elements.get(c.get('refLocalId'))
                if src is not None:
                    out.append(src)
        return out

    def _product(self, groups):
        out = [[]]
        for alternatives in groups:
            out = [a + [n for n in b if n not in a] for a in out for b in alternatives]
        return out

    def before(self, el, seen=()):
        """The steps that must be active for the transition ``el``: a list of
        alternatives, each a list of steps."""
        out = []
        if id(el) in seen:
            return out
        for src in self.refs(el):
            tag = self.tag(src)
            if tag == 'step':
                out.append([[self.steps[src.get('name')]]])
            elif tag in ('selectionDivergence', 'selectionConvergence', 'simultaneousConvergence'):
                out.append(self.before(src, seen + (id(el),)))
            else:
                self.warn('a transition follows %s: not in the model' % tag)
        if self.tag(el) == 'simultaneousConvergence':
            return self._product(out) if out else []
        return [a for alternatives in out for a in alternatives]

    def after(self, el, seen=()):
        """The steps that the transition ``el`` activates, as above."""
        if id(el) in seen:
            return []
        out = []
        for dst in self.order:
            if not any(src is el for src in self.refs(dst)):
                continue
            tag = self.tag(dst)
            if tag == 'step':
                out.append([[self.steps[dst.get('name')]]])
            elif tag == 'jumpStep':
                target = dst.get('targetName')
                if target in self.steps:
                    out.append([[self.steps[target]]])
                else:
                    self.warn('jump to step %s, which does not exist' % target)
            elif tag in ('simultaneousDivergence', 'selectionConvergence'):
                out.append(self.after(dst, seen + (id(el),)))
            elif tag != 'actionBlock':
                self.warn('a transition is followed by %s: not in the model' % tag)
        return self._product(out) if out else []

    # ------------------------------------------------------------ conditions
    def wired(self, conv, holder):
        """Statements and expression of a condition drawn as a network."""
        e = conv.input_expr(holder)
        self.temps += conv.temps
        return list(conv.lines), None if e is None else str(e)

    def condition(self, el):
        cond = el.find(self.ns('condition'))
        content = cond[0] if cond is not None and len(cond) else None
        tag = self.tag(content) if content is not None else None
        if tag == 'inline':
            return self.st_condition(content, el.get('localId'))
        if tag == 'reference':
            name = content.get('name') or ''
            for t in self.pou.findall('%s/%s' % (self.ns('transitions'), self.ns('transition'))):
                if t.get('name') != name:
                    continue
                body = t.find(self.ns('body'))
                lang = body[0] if body is not None and len(body) else None
                if lang is not None and self.tag(lang) == 'ST':
                    return self.st_condition(body, name)
                if lang is not None and self.tag(lang) in ('LD', 'FBD'):
                    conv = self.network(lang)
                    for out in conv.order:
                        node = out.find(self.ns('variable' if conv.tag(out) == 'coil'
                                                else 'expression'))
                        if conv.tag(out) in ('coil', 'outVariable') \
                                and _text_of(node).strip().upper() == name.upper():
                            pre, e = self.wired(conv, out.find(self.ns('connectionPointIn')))
                            if e is not None:
                                return pre, ('NOT(%s)' % e if out.get('negated') == 'true' else e)
                self.warn('condition of transition %s not translated' % name, str)
                return [], None
            return [], name or None                 # a Boolean variable
        holder = cond.find(self.ns('connectionPointIn')) if cond is not None else None
        if holder is None and tag == 'connection':
            holder = cond
        if holder is not None:
            return self.wired(self.network(self.order), holder)
        return [], None

    def st_condition(self, node, name):
        """The condition of a transition in ST: an expression, or statements
        that end with ``:= expression;`` (or ``<transition> := ...``)."""
        text = _text_of(node).strip().rstrip(';').rstrip()
        pre, _, last = text.rpartition(';')
        m = re.match(r'\s*(?:%s\s*)?:=\s*(.*)' % re.escape(name or ''), last, re.S | re.I)
        if m:
            last = m.group(1)
        elif pre:
            self.warn('condition of transition %s not translated' % name, str)
            return [], None
        return ([pre + ';'] if pre else []), last.strip() or None

    # --------------------------------------------------------------- actions
    @staticmethod
    def text_lines(node):
        return [l for l in _text_of(node).splitlines() if l.strip()]

    def action_body(self, name):
        """Lines of the action ``name`` of the POU (None: it has none)."""
        for a in self.pou.findall('%s/%s' % (self.ns('actions'), self.ns('action'))):
            if (a.get('name') or '').upper() != name.upper():
                continue
            body = a.find(self.ns('body'))
            lang = body[0] if body is not None and len(body) else None
            tag = self.tag(lang) if lang is not None else 'ST'
            if tag == 'ST':
                return self.text_lines(lang)
            if tag in ('LD', 'FBD'):
                conv = self.network(lang)
                lines, temps = conv.convert()
                self.temps += temps
                return lines
            self.warn('%s bodies are not supported (action %s)' % (tag, name))
            return []
        return None

    def convert(self):
        actions = {}                        # name(upper) -> (name, lines)
        for el in self.order:
            if self.tag(el) == 'macroStep':
                self.warn('macro steps are not supported')
        blocks = {}
        for el in self.order:
            if self.tag(el) == 'actionBlock':
                for src in self.refs(el):
                    blocks.setdefault(id(src), []).append(el)
        for el in self.order:
            if self.tag(el) != 'step':
                continue
            step = self.steps[el.get('name')]
            initial = el.get('initialStep') == 'true'
            self.lines.append('  %sSTEP %s:' % ('INITIAL_' if initial else '', step))
            found = [a for b in blocks.get(id(el), []) for a in b.findall(self.ns('action'))]
            for a in found:
                ref, inline = a.find(self.ns('reference')), a.find(self.ns('inline'))
                if ref is not None and ref.get('name'):
                    name = ref.get('name')
                    if name.upper() not in actions:
                        body = self.action_body(name)
                        if body is not None:
                            actions[name.upper()] = (name, body)
                elif inline is not None:
                    name = '%s_INLINE%d' % (step.upper(), len(actions) + 1)
                    actions[name] = (name, self.text_lines(inline))
                else:
                    continue
                duration = time_to_st(a.get('duration'))
                self.lines.append('    %s(%s%s);' % (name, a.get('qualifier') or 'N',
                                                     ', ' + duration if duration else ''))
            self.lines.append('  END_STEP')
        for el in self.order:
            if self.tag(el) == 'transition':
                self.transition(el)
        for name, body in actions.values():
            self.lines.append('  ACTION %s:' % name)
            self.lines += body
            self.lines.append('  END_ACTION')
        return self.lines, self.temps

    def transition(self, el):
        def names(steps):
            return steps[0] if len(steps) == 1 else '(%s)' % ', '.join(steps)
        sources, targets = self.before(el), self.after(el)
        if not sources or not targets:
            self.warn('transition %s has no step %s it: not in the model'
                      % (el.get('localId'), 'after' if sources else 'before'))
            return
        pre, cond = self.condition(el)
        if cond is None:
            self.warn('transition %s has no condition: it can hold or not at every scan'
                      % el.get('localId'), str)
            cond = '__CONDITION_%s' % el.get('localId')
        priority = el.get('priority')
        for src in sources:
            for dst in targets:
                self.lines.append('  TRANSITION%s FROM %s TO %s' % (
                    ' (PRIORITY := %s)' % priority if priority else '', names(src), names(dst)))
                self.lines += pre
                self.lines.append('    := %s;' % cond)
                self.lines.append('  END_TRANSITION')


def _var_decl_lines(var_elem, ns):
    name = var_elem.get('name')
    vtype = _type_to_st(var_elem.find(ns('type')), ns)
    addr = var_elem.get('address')
    line = '    %s' % name
    if addr:
        line += ' AT %s' % addr
    line += ' : %s' % vtype
    init = _initial_value(var_elem, ns)
    if init is not None:
        line += ' := %s' % init
    return line + ';', name, vtype


def plcopen_to_st(path, ld_order='rung'):
    """Converts a PLCopen XML project into ST text. Returns ``(text, warnings)``.
    ``ld_order`` is the evaluation order of LD networks (see ``LD_ORDERS``)."""
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as err:
        raise PLCopenError('%s: malformed XML (%s)' % (path, err))
    ns = _detect_ns(root)
    warnings = []
    pous = root.findall('.//' + ns('pou'))
    pou_kinds = {}
    members = {}                    # user POU name(upper) -> {variable(upper): type}
    params = {}                     # user POU name(upper) -> (inputs, outputs), in order
    for pou in pous:
        rt = pou.find(ns('interface') + '/' + ns('returnType'))
        pou_kinds[pou.get('name').upper()] = (pou.get('pouType'),
                                             _type_to_st(rt, ns) if rt is not None else None)
        iface = pou.find(ns('interface'))
        members[pou.get('name').upper()] = {
            v.get('name').upper(): _type_to_st(v.find(ns('type')), ns)
            for v in (iface.iter(ns('variable')) if iface is not None else [])}
        params[pou.get('name').upper()] = tuple(
            [v.get('name').upper() for tag in tags
             for sec in (iface.findall(ns(tag)) if iface is not None else [])
             for v in sec.findall(ns('variable'))]
            for tags in (('inputVars', 'inOutVars'), ('outputVars',)))
    chunks = []
    for pou in pous:
        name = pou.get('name')
        ptype = pou.get('pouType')
        kw = {'program': 'PROGRAM', 'functionBlock': 'FUNCTION_BLOCK',
              'function': 'FUNCTION'}.get(ptype, 'PROGRAM')
        iface = pou.find(ns('interface'))
        header = '%s %s' % (kw, name)
        if kw == 'FUNCTION':
            rt = iface.find(ns('returnType')) if iface is not None else None
            header += ' : %s' % _type_to_st(rt, ns)
        out = [header]
        var_types = {}
        sections = {}
        if iface is not None:
            for tag, st_kw in VAR_SECTIONS:
                for sec in iface.findall(ns(tag)):
                    qual = ''
                    if sec.get('constant') == 'true':
                        qual = ' CONSTANT'
                    elif sec.get('retain') == 'true':
                        qual = ' RETAIN'
                    lines = []
                    for v in sec.findall(ns('variable')):
                        line, vname, vtype = _var_decl_lines(v, ns)
                        lines.append(line)
                        var_types[vname.upper()] = vtype
                    sections.setdefault(st_kw + qual, []).extend(lines)
        body = pou.find(ns('body'))
        lang_elem = body[0] if body is not None and len(body) else None
        lang = lang_elem.tag.split('}')[-1] if lang_elem is not None else 'ST'
        body_lines = []
        if lang == 'ST':
            body_lines = _text_of(lang_elem).splitlines()
        elif lang in ('LD', 'FBD', 'SFC'):
            def network(elements):
                return LDConverter(name, elements, ns, var_types, pou_kinds, warnings, ld_order,
                                   members, params)
            conv = network(lang_elem) if lang != 'SFC' else SFCConverter(
                pou, lang_elem, ns, network, warnings)
            body_lines, temps = conv.convert()
            if temps:
                seen = set()
                tmp_lines = []
                for tname, ttype in temps:
                    if tname not in seen:
                        seen.add(tname)
                        tmp_lines.append('    %s : %s;' % (tname, ttype))
                sections.setdefault('VAR', []).extend(tmp_lines)
        else:
            warnings.append(A.Omitted('%s: %s bodies are not supported' % (name, lang)))
        for sec_kw, lines in sections.items():
            out.append('  ' + sec_kw)
            out.extend(lines)
            out.append('  END_VAR')
        out.append('  (* language: %s *)' % lang)
        out.extend(body_lines)
        out.append('END_' + kw)
        out.append('')
        chunks.append('\n'.join(out))
    chunks.append(_configuration_text(root, ns, warnings))
    return '\n'.join(chunks), warnings


def _global_vars_text(parent, ns, indent):
    """VAR_GLOBAL sections of a configuration or of a resource."""
    lines = []
    for gv in parent.findall(ns('globalVars')):
        qual = ' CONSTANT' if gv.get('constant') == 'true' else (
            ' RETAIN' if gv.get('retain') == 'true' else '')
        lines.append(indent + 'VAR_GLOBAL' + qual)
        for v in gv.findall(ns('variable')):
            lines.append(indent + _var_decl_lines(v, ns)[0])
        lines.append(indent + 'END_VAR')
    return lines


def _configuration_text(root, ns, warnings):
    lines = []
    pous = {p.get('name').upper() for p in root.findall('.//' + ns('pou'))}

    def program(inst, task=None):
        # CODESYS leaves the type out: the instance is the program itself
        ptype = inst.get('typeName') or inst.get('name')
        if ptype.upper() not in pous and '.' in ptype:
            warnings.append(A.Omitted('program %s belongs to a library: it is not in the model'
                                      % ptype))
            return
        lines.append('    PROGRAM %s%s : %s;' % (inst.get('name'), ' WITH ' + task if task else '',
                                                ptype))
    for conf in root.findall('.//' + ns('configuration')):
        lines.append('CONFIGURATION %s' % conf.get('name'))
        lines += _global_vars_text(conf, ns, '  ')
        for res in conf.findall(ns('resource')):
            lines.append('  RESOURCE %s ON PLC' % res.get('name'))
            lines += _global_vars_text(res, ns, '    ')
            for task in res.findall(ns('task')):
                lines.append('    TASK %s(INTERVAL := %s,PRIORITY := %s);' % (
                    task.get('name'), time_to_st(task.get('interval')) or 'T#20ms',
                    task.get('priority', '0')))
                for inst in task.findall(ns('pouInstance')):
                    program(inst, task.get('name'))
            for inst in res.findall(ns('pouInstance')):
                program(inst)
            lines.append('  END_RESOURCE')
        lines.append('END_CONFIGURATION')
    return '\n'.join(lines) + '\n'


def pou_languages(path):
    """Maps every POU name to the language of its body in the XML project."""
    root = ET.parse(path).getroot()
    ns = _detect_ns(root)
    out = {}
    for pou in root.findall('.//' + ns('pou')):
        body = pou.find(ns('body'))
        out[pou.get('name')] = body[0].tag.split('}')[-1] if body is not None and len(body) else '?'
    return out
