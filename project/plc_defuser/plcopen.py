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
  OpenPLC-generated ST, see ``LD_ORDERS``).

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
                 members=None):
        if order not in LD_ORDERS:
            raise ValueError('LD order must be one of %s' % ', '.join(LD_ORDERS))
        self.order_mode = order
        self.pou_name = pou_name
        self.ns = ns
        self.var_types = var_types          # name(upper) -> type
        self.pou_kinds = pou_kinds          # user POU name(upper) -> (kind, return type)
        self.members = members or {}        # user POU name(upper) -> {member(upper): type}
        self.warnings = warnings
        self.elements = {}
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
            self.warnings.append('%s: cannot parse LD expression %r' % (self.pou_name, text))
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
        el = self.elements.get(ref)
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
            out = A.Var(self.block_output_name(el, param or 'OUT'))
            mods = self.block_output_modifiers(el, param or 'OUT')
            if mods.get('negated') == 'true':
                return A.UnOp('NOT', out)
            if mods.get('edge') in ('rising', 'falling'):
                return self.edge_detector('%s_%s' % (el.get('localId'), param or 'OUT'),
                                          mods['edge'], out)
            return out
        if tag in ('connector', 'continuation'):
            name = el.get('name')
            for other in self.order:
                if self.tag(other) == 'connector' and other.get('name') == name:
                    return self.input_expr(other.find(self.ns('connectionPointIn')))
            return None
        self.warnings.append('%s: unsupported LD element %s' % (self.pou_name, tag))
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
    def block_output_name(self, el, param):
        inst = el.get('instanceName')
        if inst:
            return '%s.%s' % (inst, param)
        return '_TMP_%s%s_%s' % (el.get('typeName'), el.get('localId'), param)

    def block_output_modifiers(self, el, param):
        ov = el.find(self.ns('outputVariables'))
        for v in (ov if ov is not None else []):
            if v.get('formalParameter') == param:
                return {'negated': v.get('negated'), 'edge': v.get('edge')}
        return {}

    def block_inputs(self, el):
        args = []
        iv = el.find(self.ns('inputVariables'))
        for v in (iv if iv is not None else []):
            e = self.input_expr(v.find(self.ns('connectionPointIn')))
            if e is None:
                continue
            if v.get('negated') == 'true':
                e = A.UnOp('NOT', e)
            elif v.get('edge') in ('rising', 'falling'):
                # R_EDGE / F_EDGE input (e.g. CU of a counter)
                e = self.edge_detector('%s_%s' % (el.get('localId'), v.get('formalParameter')),
                                       v.get('edge'), e)
            args.append((v.get('formalParameter'), e))
        iov = el.find(self.ns('inOutVariables'))
        for v in (iov if iov is not None else []):
            e = self.input_expr(v.find(self.ns('connectionPointIn')))
            if e is not None:
                args.append((v.get('formalParameter'), e))
        return args

    def block_outputs(self, el):
        ov = el.find(self.ns('outputVariables'))
        return [v.get('formalParameter') for v in (ov if ov is not None else [])]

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
                if c.get('refLocalId') == lid and (c.get('formalParameter') or 'OUT') == param:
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
        iv = el.find(self.ns('inputVariables'))
        declared = [v.get('formalParameter') for v in (iv if iv is not None else [])]
        if 'EN' not in [n for n, _ in args] and 'ENO' not in outs \
                and [n for n, _ in args] == declared:
            # FBD style call without EN/ENO: positional arguments (formal ones
            # when an input is unconnected, so that the others keep their place)
            arg_txt = ', '.join(str(e) for _, e in args)
        out_bindings = []
        for o in outs:
            if o == 'OUT':
                continue
            tmp = self.block_output_name(el, o)
            out_bindings.append('%s => %s' % (o, tmp))
            self._temp(tmp, self.infer_output_type(tname, o, args, el))
        if 'OUT' in outs or not outs:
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
                self.warnings.append('%s: LD/FBD %s elements are not translated: the '
                                     'networks after them run unconditionally'
                                     % (self.pou_name, tag))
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
    for pou in pous:
        rt = pou.find(ns('interface') + '/' + ns('returnType'))
        pou_kinds[pou.get('name').upper()] = (pou.get('pouType'),
                                             _type_to_st(rt, ns) if rt is not None else None)
        iface = pou.find(ns('interface'))
        members[pou.get('name').upper()] = {
            v.get('name').upper(): _type_to_st(v.find(ns('type')), ns)
            for v in (iface.iter(ns('variable')) if iface is not None else [])}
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
        elif lang in ('LD', 'FBD'):
            conv = LDConverter(name, lang_elem, ns, var_types, pou_kinds, warnings, ld_order,
                               members)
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
            warnings.append('%s: %s bodies are not supported' % (name, lang))
        for sec_kw, lines in sections.items():
            out.append('  ' + sec_kw)
            out.extend(lines)
            out.append('  END_VAR')
        out.append('  (* language: %s *)' % lang)
        out.extend(body_lines)
        out.append('END_' + kw)
        out.append('')
        chunks.append('\n'.join(out))
    chunks.append(_configuration_text(root, ns))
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


def _configuration_text(root, ns):
    lines = []
    for conf in root.findall('.//' + ns('configuration')):
        lines.append('CONFIGURATION %s' % conf.get('name'))
        lines += _global_vars_text(conf, ns, '  ')
        for res in conf.findall(ns('resource')):
            lines.append('  RESOURCE %s ON PLC' % res.get('name'))
            lines += _global_vars_text(res, ns, '    ')
            for task in res.findall(ns('task')):
                lines.append('    TASK %s(INTERVAL := %s,PRIORITY := %s);' % (
                    task.get('name'), task.get('interval', 'T#20ms'), task.get('priority', '0')))
                for inst in task.findall(ns('pouInstance')):
                    lines.append('    PROGRAM %s WITH %s : %s;' % (
                        inst.get('name'), task.get('name'), inst.get('typeName')))
            for inst in res.findall(ns('pouInstance')):
                lines.append('    PROGRAM %s : %s;' % (inst.get('name'), inst.get('typeName')))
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
