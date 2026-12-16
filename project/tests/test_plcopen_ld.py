"""PLCopen XML Ladder Diagram front-end on synthetic networks.

The public datasets only use plain and negated contacts, plain coils,
functions and function blocks, so the remaining LD elements of IEC 61131-3
(negated, transition-sensing and set/reset coils, transition-sensing
contacts, connectors and continuations, a coil in the middle of a rung) are
tested here, both on the ST they translate to and on their behaviour over
several scan cycles.
"""

import pytest

from plc_defuser.loader import load_program
from plc_defuser.plcopen import plcopen_to_st
from plc_defuser.formal.symexec import simulate

NS = 'http://www.plcopen.org/xml/tc6_0201'


# ------------------------------------------------------------ XML builders
def _conns(src):
    if src is None:
        return ''
    out = []
    for s in (src if isinstance(src, list) else [src]):
        ref, param = s if isinstance(s, tuple) else (s, None)
        out.append('<connection refLocalId="%d"%s/>' % (
            ref, ' formalParameter="%s"' % param if param else ''))
    return '<connectionPointIn>%s</connectionPointIn>' % ''.join(out)


def rail(lid, y=0):
    return ('<leftPowerRail localId="%d" height="400" width="3"><position x="10" y="%d"/>'
            '<connectionPointOut formalParameter=""/></leftPowerRail>' % (lid, y))


def contact(lid, var, src, x, y, negated=False, edge=None):
    return ('<contact localId="%d" negated="%s"%s height="20" width="21"><position x="%d" y="%d"/>'
            '%s<connectionPointOut/><variable>%s</variable></contact>'
            % (lid, 'true' if negated else 'false', ' edge="%s"' % edge if edge else '',
               x, y, _conns(src), var))


def coil(lid, var, src, x, y, negated=False, storage=None, edge=None):
    return ('<coil localId="%d" negated="%s"%s%s height="20" width="21"><position x="%d" y="%d"/>'
            '%s<connectionPointOut/><variable>%s</variable></coil>'
            % (lid, 'true' if negated else 'false', ' storage="%s"' % storage if storage else '',
               ' edge="%s"' % edge if edge else '', x, y, _conns(src), var))


def invar(lid, expr, x, y):
    return ('<inVariable localId="%d" negated="false"><position x="%d" y="%d"/>'
            '<connectionPointOut/><expression>%s</expression></inVariable>' % (lid, x, y, expr))


def outvar(lid, expr, src, x, y):
    return ('<outVariable localId="%d" negated="false"><position x="%d" y="%d"/>%s'
            '<expression>%s</expression></outVariable>' % (lid, x, y, _conns(src), expr))


def connector(lid, name, src, x, y):
    return ('<connector localId="%d" name="%s"><position x="%d" y="%d"/>%s</connector>'
            % (lid, name, x, y, _conns(src)))


def continuation(lid, name, x, y):
    return ('<continuation localId="%d" name="%s"><position x="%d" y="%d"/>'
            '<connectionPointOut/></continuation>' % (lid, name, x, y))


def block(lid, typ, inputs, outputs, x, y, instance=None):
    ins = ''.join('<variable formalParameter="%s">%s</variable>' % (p, _conns(s) or '<connectionPointIn/>')
                  for p, s in inputs)
    outs = ''.join('<variable formalParameter="%s"><connectionPointOut/></variable>' % p
                   for p in outputs)
    return ('<block localId="%d" typeName="%s"%s height="60" width="60"><position x="%d" y="%d"/>'
            '<inputVariables>%s</inputVariables><inOutVariables/><outputVariables>%s</outputVariables>'
            '</block>' % (lid, typ, ' instanceName="%s"' % instance if instance else '', x, y, ins, outs))


def project(tmp_path, inputs, locals_, elements, name='plc.xml'):
    decl = lambda vs: ''.join('<variable name="%s"><type><%s/></type></variable>' % v for v in vs)
    xml = ('<?xml version="1.0" encoding="utf-8"?>'
           '<project xmlns="%s" xmlns:xhtml="http://www.w3.org/1999/xhtml">'
           '<fileHeader companyName="t" productName="t" productVersion="1" creationDateTime="2024-01-01T00:00:00"/>'
           '<contentHeader name="t"><coordinateInfo><fbd><scaling x="10" y="10"/></fbd>'
           '<ld><scaling x="10" y="10"/></ld><sfc><scaling x="10" y="10"/></sfc></coordinateInfo></contentHeader>'
           '<types><dataTypes/><pous><pou name="main" pouType="program"><interface>'
           '<inputVars>%s</inputVars><localVars>%s</localVars></interface>'
           '<body><LD>%s</LD></body></pou></pous></types>'
           '<instances><configurations><configuration name="Config0"><resource name="Res0">'
           '<task name="task0" priority="0" interval="T#20ms"><pouInstance name="instance0" typeName="main"/></task>'
           '</resource></configuration></configurations></instances></project>'
           % (NS, decl(inputs), decl(locals_), ''.join(elements)))
    path = tmp_path / name
    path.write_text(xml)
    return str(path)


def body_lines(path, order='rung'):
    text = plcopen_to_st(path, order)[0]
    body = text[text.index('PROGRAM main'):text.index('END_PROGRAM')]
    body = body[body.rindex('END_VAR') + len('END_VAR'):]
    return [l.strip() for l in body.splitlines() if l.strip() and not l.strip().startswith('(*')]


def run(path, steps, order='rung'):
    prog = load_program(path, ld_order=order)
    return simulate(prog, [{'MAIN.' + k.upper(): v for k, v in s.items()} for s in steps])


# ------------------------------------------------------------------ tests
@pytest.fixture
def modifiers(tmp_path):
    """Rung 1: a -(S)- q_set; rung 2: b -(R)- q_set; rung 3: -|P|- c -( )- pulse;
    rung 4: -|N|- c -( )- fall; rung 5: a -(/)- na."""
    return project(tmp_path, [('a', 'BOOL'), ('b', 'BOOL'), ('c', 'BOOL')],
                   [('q_set', 'BOOL'), ('pulse', 'BOOL'), ('fall', 'BOOL'), ('na', 'BOOL')], [
        rail(1),
        contact(2, 'a', 1, 50, 20), coil(3, 'q_set', 2, 200, 20, storage='set'),
        contact(4, 'b', 1, 50, 80), coil(5, 'q_set', 4, 200, 80, storage='reset'),
        contact(6, 'c', 1, 50, 140, edge='rising'), coil(7, 'pulse', 6, 200, 140),
        contact(8, 'c', 1, 50, 200, edge='falling'), coil(9, 'fall', 8, 200, 200),
        contact(10, 'a', 1, 50, 260), coil(11, 'na', 10, 200, 260, negated=True),
    ])


def test_set_reset_and_edge_translation(modifiers):
    assert body_lines(modifiers) == [
        'IF a THEN q_set := TRUE; END_IF;',
        'IF b THEN q_set := FALSE; END_IF;',
        '_LD_R_TRIG6(CLK := c);',
        'pulse := _LD_R_TRIG6.Q;',
        '_LD_F_TRIG8(CLK := c);',
        'fall := _LD_F_TRIG8.Q;',
        'na := NOT(a);',
    ]
    text = plcopen_to_st(modifiers)[0]
    assert '_LD_R_TRIG6 : R_TRIG;' in text and '_LD_F_TRIG8 : F_TRIG;' in text


def test_set_reset_and_edge_behaviour(modifiers):
    steps = [dict(a=False, b=False, c=False), dict(a=True, b=False, c=True),
             dict(a=False, b=False, c=True), dict(a=False, b=True, c=False),
             dict(a=True, b=True, c=False)]
    res = run(modifiers, steps)
    v = lambda k: [r.values['MAIN.' + k] for r in res]
    assert v('Q_SET') == [False, True, True, False, False]     # latched until reset; reset wins
    assert v('PULSE') == [False, True, False, False, False]    # one scan on the rising edge
    assert v('FALL') == [False, False, False, True, False]     # one scan on the falling edge
    assert v('NA') == [True, False, True, True, False]


def test_edge_coil(tmp_path):
    path = project(tmp_path, [('a', 'BOOL')], [('p', 'BOOL')], [
        rail(1), contact(2, 'a', 1, 50, 20), coil(3, 'p', 2, 200, 20, edge='rising')])
    assert body_lines(path) == ['_LD_R_TRIG3(CLK := a);', 'p := _LD_R_TRIG3.Q;']
    res = run(path, [dict(a=True), dict(a=True), dict(a=False), dict(a=True)])
    assert [r.values['MAIN.P'] for r in res] == [True, False, False, True]


def test_modifier_precedence(tmp_path):
    """XML that carries several modifiers: as OpenPLC Editor, negation wins
    over edge, storage over edge."""
    path = project(tmp_path, [('a', 'BOOL')], [('x', 'BOOL'), ('y', 'BOOL')], [
        rail(1),
        contact(2, 'a', 1, 50, 20, negated=True, edge='rising'), coil(3, 'x', 2, 200, 20),
        contact(4, 'a', 1, 50, 80), coil(5, 'y', 4, 200, 80, storage='set', edge='rising'),
    ])
    assert body_lines(path) == ['x := NOT(a);', 'IF a THEN y := TRUE; END_IF;']


def test_connector_and_continuation(tmp_path):
    """A rung split by a connector: (a AND b) feeds both q1 and, through the
    continuation, the series with c."""
    path = project(tmp_path, [('a', 'BOOL'), ('b', 'BOOL'), ('c', 'BOOL')],
                   [('q1', 'BOOL'), ('q2', 'BOOL')], [
        rail(1), contact(2, 'a', 1, 50, 20), contact(3, 'b', 2, 100, 20),
        connector(4, 'ab', 3, 150, 20), coil(5, 'q1', 3, 200, 20),
        continuation(6, 'ab', 20, 100), contact(7, 'c', 6, 100, 100), coil(8, 'q2', 7, 200, 100),
    ])
    assert body_lines(path) == ['q1 := b AND a;', 'q2 := c AND b AND a;']
    res = run(path, [dict(a=True, b=True, c=False), dict(a=True, b=True, c=True), dict(a=False, b=True, c=True)])
    assert [(r.values['MAIN.Q1'], r.values['MAIN.Q2']) for r in res] == [(True, False), (True, True), (False, False)]


def test_eno_guard_only_when_en_is_wired(tmp_path):
    """OpenPLC Editor (GetUsedEno) writes an output variable fed by a block
    only when ENO is TRUE, if the block's EN is connected; coils are never
    guarded."""
    path = project(tmp_path, [('en', 'BOOL'), ('x', 'INT')], [('y', 'INT'), ('z', 'INT')], [
        rail(1), contact(2, 'en', 1, 50, 20), invar(3, 'x', 50, 60), invar(4, '1', 50, 80),
        block(5, 'ADD', [('EN', 2), ('IN1', 3), ('IN2', 4)], ['ENO', 'OUT'], 120, 20),
        outvar(6, 'y', (5, 'OUT'), 250, 40),
        block(7, 'ADD', [('EN', None), ('IN1', 3), ('IN2', 4)], ['ENO', 'OUT'], 120, 150),
        outvar(8, 'z', (7, 'OUT'), 250, 170),
    ])
    lines = body_lines(path)
    assert lines[:4] == ['_TMP_ADD5_OUT := ADD(EN := en, IN1 := x, IN2 := 1, ENO => _TMP_ADD5_ENO);',
                         'IF _TMP_ADD5_ENO THEN', 'y := _TMP_ADD5_OUT;', 'END_IF;']
    assert lines[5] == 'z := _TMP_ADD7_OUT;'
    res = run(path, [dict(en=True, x=4), dict(en=False, x=9)])
    assert [(r.values['MAIN.Y'], r.values['MAIN.Z']) for r in res] == [(5, 5), (5, 10)]


@pytest.fixture
def coil_in_rung(tmp_path):
    """A coil in the middle of a rung, with a parallel seal-in branch on q:
    ((NOT a AND b) OR q) -(/)- m -( )- q."""
    return project(tmp_path, [('a', 'BOOL'), ('b', 'BOOL')], [('m', 'BOOL'), ('q', 'BOOL')], [
        rail(1), contact(2, 'a', 1, 50, 20, negated=True), contact(3, 'b', 2, 100, 20),
        contact(4, 'q', 1, 100, 60), coil(5, 'm', [3, 4], 200, 20, negated=True),
        coil(6, 'q', 5, 300, 20),
    ])


def test_coil_inside_a_rung(coil_in_rung):
    # IEC 61131-3: the power flows through the coil unchanged
    assert body_lines(coil_in_rung, 'rung') == [
        'm := NOT(q OR (b AND NOT(a)));', 'q := q OR (b AND NOT(a));']
    # OpenPLC Editor joins the branches before the inner coil with AND
    assert body_lines(coil_in_rung, 'openplc') == [
        'm := NOT(q OR (b AND NOT(a)));', 'q := b AND NOT(a) AND q;']
    steps = [dict(a=False, b=True), dict(a=True, b=False)]
    assert [r.values['MAIN.Q'] for r in run(coil_in_rung, steps, 'rung')] == [True, True]
    assert [r.values['MAIN.Q'] for r in run(coil_in_rung, steps, 'openplc')] == [False, False]


def test_rung_order(tmp_path):
    """Rungs run from the top (Sec. 5.4) whatever their order in the
    file; OpenPLC Editor keeps the document order."""
    path = project(tmp_path, [('a', 'BOOL')], [('x', 'BOOL'), ('y', 'BOOL')], [
        rail(1),
        contact(2, 'x', 1, 50, 200), coil(3, 'y', 2, 200, 200),   # written in the file first, drawn below
        contact(4, 'a', 1, 50, 20), coil(5, 'x', 4, 200, 20),
    ])
    assert body_lines(path, 'rung') == ['x := a;', 'y := x;']
    assert body_lines(path, 'openplc') == ['y := x;', 'x := a;']
    assert [r.values['MAIN.Y'] for r in run(path, [dict(a=True)], 'rung')] == [True]
    assert [r.values['MAIN.Y'] for r in run(path, [dict(a=True)], 'openplc')] == [False]


def test_selector_does_not_type_the_result(tmp_path):
    # SEL(g, x, 300) is an INT, like its IN0/IN1 (G is BOOL)
    path = project(tmp_path, [('g', 'BOOL'), ('x', 'INT')], [('y', 'INT')], [
        invar(2, 'g', 50, 20), invar(3, 'x', 50, 40), invar(4, '300', 50, 60),
        block(5, 'SEL', [('G', 2), ('IN0', 3), ('IN1', 4)], ['OUT'], 120, 20),
        outvar(6, 'y', (5, 'OUT'), 250, 20)])
    assert '_TMP_SEL5_OUT : INT;' in plcopen_to_st(path)[0]
    res = run(path, [dict(g=True, x=5), dict(g=False, x=5)])
    assert [r.values['MAIN.Y'] for r in res] == [300, 5]


def test_not_block_with_en_and_eno(tmp_path):
    path = project(tmp_path, [('en', 'BOOL'), ('x', 'BOOL')], [('y', 'BOOL')], [
        rail(1), contact(2, 'en', 1, 50, 20), invar(3, 'x', 50, 60),
        block(5, 'NOT', [('EN', 2), ('IN', 3)], ['ENO', 'OUT'], 120, 20),
        outvar(6, 'y', (5, 'OUT'), 250, 40)])
    assert not load_program(path).warnings
    assert [r.values['MAIN.Y'] for r in run(path, [dict(en=True, x=False)])] == [True]
