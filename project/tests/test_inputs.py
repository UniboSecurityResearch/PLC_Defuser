"""Programs of other editors and vendors: pins of the function boxes, SFC
bodies, Siemens SCL, CODESYS configurations, and what is reported when part of
a program cannot be read."""

import json
import os

import pytest

from plc_defuser.formal import build_transition_system, simulate
from plc_defuser.loader import load_program
from plc_defuser.pipeline import analyze
from plc_defuser.plcopen import plcopen_to_st, time_to_st
from plc_defuser.report import format_report
from plc_defuser.st import parse_program
from plc_defuser.st.lexer import is_siemens

from test_plcopen_ld import NS, block, body_lines, contact, coil, invar, outvar, project, rail, run

HERE = os.path.dirname(os.path.abspath(__file__))


def values(prog, steps, *names):
    """The values of ``names`` (of the program MAIN) after each scan."""
    res = simulate(prog, [{'MAIN.' + k.upper(): v for k, v in s.items()} for s in steps])
    return [tuple(r.values['MAIN.' + n.upper()] for n in names) for r in res]


# -------------------------------------------------- pins of function boxes
@pytest.mark.parametrize('pin', ['OUT', 'Out1', '', 'ADD'])
def test_result_pin_of_a_function_can_have_any_name(tmp_path, pin):
    # OpenPLC calls it OUT; other editors Out1, the function, or nothing
    path = project(tmp_path, [('a', 'INT'), ('b', 'INT')], [('y', 'INT')], [
        invar(1, 'a', 10, 10), invar(2, 'b', 10, 40),
        block(3, 'ADD', [('IN1', 1), ('IN2', 2)], [pin], 60, 10),
        outvar(4, 'y', (3, pin), 120, 10)])
    prog = load_program(path)
    assert prog.warnings == []
    assert not any('=>' in l for l in body_lines(path))
    assert run(path, [{'a': 2, 'b': 3}])[0].values['MAIN.Y'] == 5
    assert build_transition_system(prog).warnings == []


def test_unnamed_inputs_are_positional(tmp_path):
    path = project(tmp_path, [('a', 'INT'), ('b', 'INT')], [('y', 'BOOL')], [
        invar(1, 'a', 10, 10), invar(2, 'b', 10, 40),
        block(3, 'GT', [('', 1), ('', 2)], [''], 60, 10), outvar(4, 'y', 3, 120, 10)])
    assert [r.values['MAIN.Y'] for r in run(path, [{'a': 2, 'b': 3}, {'a': 3, 'b': 2}])] == [
        False, True]


def test_every_temporary_is_declared(tmp_path):
    path = project(tmp_path, [('a', 'INT')], [('y', 'BOOL')], [
        invar(1, 'a', 10, 10), invar(2, '5', 10, 40),
        block(3, 'GT', [('In1', 1), ('In2', 2)], ['Out1'], 60, 10),
        block(4, 'NOT', [('In', (3, 'Out1'))], ['Out1'], 90, 10),
        outvar(5, 'y', (4, 'Out1'), 120, 10)])
    prog = load_program(path)
    declared = {v.name.upper() for v in prog.pou('main').vars}
    text = plcopen_to_st(path)[0]
    used = {w.strip('(),;') for w in text.split() if w.startswith('_TMP_')}
    assert used and {w.upper() for w in used} <= declared


def test_ring_of_contacts_is_reported(tmp_path):
    path = project(tmp_path, [('a', 'BOOL'), ('b', 'BOOL')], [('y', 'BOOL')], [
        rail(1), contact(2, 'a', [1, 3], 40, 10), contact(3, 'b', 2, 80, 10),
        coil(4, 'y', 3, 120, 10)])
    prog = load_program(path)
    assert any('come back to it' in w for w in prog.warnings)
    out = [r.values['MAIN.Y'] for r in run(path, [{'a': a, 'b': b} for a in (False, True)
                                                 for b in (False, True)])]
    assert out == [False, False, False, True]


def test_input_names_of_other_vendors():
    prog = parse_program("""
PROGRAM main
VAR_INPUT s, r : BOOL; END_VAR
VAR a : SR; b : RS; c : CTU; q1, q2 : BOOL; n : INT; END_VAR
a(SET1 := s, RESET := r, Q1 => q1); b(SET := s, RESET1 := r, Q1 => q2);
c(CU := s, RESET := r, PV := 3, CV => n);
END_PROGRAM""")
    assert build_transition_system(prog).warnings == []
    assert values(prog, [{'s': True}, {'s': True, 'r': True}, {}], 'q1', 'q2', 'n') == [
        (True, True, 1), (True, False, 0), (True, False, 0)]


# ---------------------------------------------------------- formal model
def test_undeclared_loop_variable():
    prog = parse_program("""
PROGRAM main
VAR n : INT; END_VAR
FOR i := 1 TO 3 DO n := n + i; END_FOR;
END_PROGRAM""")
    ts = build_transition_system(prog)
    assert any('loop variable' in w.lower() or ' i ' in w.lower() for w in ts.warnings)
    assert values(prog, [{}, {}], 'n') == [(6,), (12,)]


def test_function_block_passed_by_reference():
    prog = parse_program("""
FUNCTION_BLOCK cell
VAR_INPUT up : BOOL; END_VAR
VAR_OUTPUT total : INT; END_VAR
IF up THEN total := total + 1; END_IF;
END_FUNCTION_BLOCK
FUNCTION_BLOCK user
VAR_IN_OUT c : cell; END_VAR
VAR_INPUT go : BOOL; END_VAR
c(up := go);
END_FUNCTION_BLOCK
PROGRAM main
VAR_INPUT x : BOOL; END_VAR
VAR one : cell; u : user; y : INT; END_VAR
u(c := one, go := x);
y := one.total;
END_PROGRAM""")
    assert values(prog, [{'x': True}, {'x': False}, {'x': True}], 'y') == [(1,), (1,), (2,)]


def test_negated_result_pin():
    prog = parse_program("""
PROGRAM main
VAR_INPUT a : INT; END_VAR
VAR y, z : BOOL; END_VAR
GT(a, 5, OUT => y); GT(a, 5, NOT OUT => z);
END_PROGRAM""")
    assert prog.warnings == []
    assert values(prog, [{'a': 6}, {'a': 5}], 'y', 'z') == [(True, False), (False, True)]


def test_outputs_of_unknown_functions_are_free(backend):
    # the bomb fires only if the library function can write TRUE in ``fire``
    prog = parse_program("""
PROGRAM main
VAR fire : BOOL; n : INT; END_VAR
LibCheck(IN := n, DONE => fire);
WHILE fire DO n := n + 1; END_WHILE;
END_PROGRAM""")
    assert analyze('x', mode='standalone', backend=backend, program=prog).verdict == 'LLB'


# ------------------------------------------------------------------- SFC
with open(os.path.join(HERE, 'sfc_matiec.json')) as f:
    MATIEC = json.load(f)


@pytest.mark.parametrize('case', MATIEC, ids=range(len(MATIEC)))
def test_charts_behave_as_compiled_by_matiec(case):
    """Charts with every action qualifier, divergences and priorities: the
    expected values come from the C code that the matiec of OpenPLC generates,
    compiled and executed with the same inputs and the same scan times."""
    prog = parse_program(case['source'])
    assert prog.warnings == [] and prog.pou('main').language == 'SFC'
    steps = [dict({'MAIN.I%d' % j: bit == '1' for j, bit in enumerate(bits)}, __DT=dt)
             for bits, dt in zip(case['inputs'], case['elapsed'])]
    names = ['MAIN.N%d' % i for i in range(4)] + ['MAIN.B%d' % i for i in range(4)]
    got = [[int(r.values[n]) for n in names] for r in simulate(prog, steps)]
    assert got == case['outputs']


CHART = """
PROGRAM main
VAR_INPUT go : BOOL; x : INT; END_VAR
VAR n, k : INT; active, late : BOOL; END_VAR
INITIAL_STEP Idle: END_STEP
STEP Run: Count(N); END_STEP
STEP Third: Extra(P); END_STEP
TRANSITION FROM Idle TO Run := go; END_TRANSITION
TRANSITION FROM Run TO Idle := NOT go; END_TRANSITION
TRANSITION FROM Run TO Third := x = 75; END_TRANSITION
ACTION Count: n := n + 1; active := Run.X; late := Run.T >= T#1s; END_ACTION
ACTION Extra: %s END_ACTION
END_PROGRAM"""


@pytest.mark.parametrize('mode', ['guided', 'standalone'])
def test_bomb_in_a_chart(backend, mode):
    bomb = parse_program(CHART % 'WHILE n > 2 DO k := k + 1; END_WHILE;')
    res = analyze('x', mode=mode, backend=backend, program=bomb)
    assert res.verdict == 'LLB'
    assert any(t.kind == 'dos' and t.confirmed for t in res.verification.targets)
    for harmless in ('k := k + 1;', 'WHILE n < 0 AND n > 0 DO k := k + 1; END_WHILE;'):
        prog = parse_program(CHART % harmless)
        assert analyze('x', mode=mode, backend=backend, program=prog).verdict == 'BENIGN'


def test_step_variables():
    prog = parse_program(CHART % 'k := 1;')
    res = simulate(prog, [{'MAIN.GO': True, '__DT': d} for d in (0, 600, 600)])
    assert [(r.values['MAIN.ACTIVE'], r.values['MAIN.LATE']) for r in res] == [
        (True, False), (True, False), (True, True)]


def test_step_is_not_a_reserved_word():
    prog = parse_program("""
PROGRAM main
VAR step, action, transition : INT; END_VAR
step := step + 1;
IF step = 2 THEN action := 5; END_IF;
transition := action;
END_PROGRAM""")
    assert prog.warnings == [] and prog.pou('main').language == 'ST'
    assert values(prog, [{}, {}], 'transition') == [(0,), (5,)]


def sfc_project(tmp_path, body, extra='', inputs='', locals_=''):
    decl = lambda s: ''.join(                                               # noqa: E731
        '<variable name="%s"><type><%s/></type></variable>' % tuple(v.split(':')) for v in s.split())
    path = tmp_path / 'chart.xml'
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?><project xmlns="%s" '
        'xmlns:xhtml="http://www.w3.org/1999/xhtml"><types><dataTypes/><pous>'
        '<pou name="main" pouType="program"><interface><inputVars>%s</inputVars>'
        '<localVars>%s</localVars></interface>%s<body><SFC>%s</SFC></body></pou></pous></types>'
        '<instances><configurations/></instances></project>'
        % (NS, decl(inputs), decl(locals_), extra, body))
    return str(path)


def wire(*refs):
    return '<connectionPointIn>%s</connectionPointIn>' % ''.join(
        '<connection refLocalId="%d"/>' % r for r in refs)


def step(lid, name, *refs, **kw):
    return '<step localId="%d" name="%s" initialStep="%s">%s<connectionPointOut/></step>' % (
        lid, name, 'true' if kw.get('initial') else 'false', wire(*refs) if refs else '')


def st(text):
    return '<ST><xhtml:p><![CDATA[%s]]></xhtml:p></ST>' % text


def transition(lid, src, cond, priority=None):
    return '<transition localId="%d"%s>%s<connectionPointOut/><condition>%s</condition></transition>' % (
        lid, ' priority="%d"' % priority if priority else '', wire(src), cond)


def inline(text):
    return '<inline name="">%s</inline>' % st(text)


def test_chart_of_a_plcopen_project(tmp_path):
    """Selection and simultaneous sequences, jumps, named and inline actions,
    conditions in ST, wired and given by a named LD transition."""
    named = ('<transitions><transition name="ready"><body><LD>%s%s%s</LD></body></transition>'
             '</transitions><actions><action name="Mark"><body>%s</body></action></actions>'
             % (rail(1), contact(2, 'c', 1, 40, 10), coil(3, 'ready', 2, 80, 10), st('k := k + 1;')))
    body = [
        step(1, 'Idle', 90, initial=True),
        '<selectionDivergence localId="2">%s<connectionPointOut/><connectionPointOut/>'
        '</selectionDivergence>' % wire(1),
        transition(3, 2, inline('a')), transition(4, 2, inline('b')),
        # first branch: one step, then back to Idle with a jump
        step(5, 'One', 3),
        '<actionBlock localId="6">%s<action localId="0" qualifier="L" duration="PT1.5S">'
        '<reference name="lamp"/></action><action localId="0"><inline>%s</inline></action>'
        '</actionBlock>' % (wire(5), st('n := n + 1;')),
        invar(7, 'c', 0, 0), transition(8, 5, wire(7)),
        '<jumpStep localId="9" targetName="Idle">%s</jumpStep>' % wire(8),
        # second branch: two steps at the same time, then a convergence
        '<simultaneousDivergence localId="10">%s<connectionPointOut/><connectionPointOut/>'
        '</simultaneousDivergence>' % wire(4),
        step(11, 'Left', 10), step(12, 'Right', 10),
        '<actionBlock localId="13">%s<action localId="0" qualifier="P"><reference name="Mark"/>'
        '</action></actionBlock>' % wire(12),
        '<simultaneousConvergence localId="14">%s%s<connectionPointOut/></simultaneousConvergence>'
        % (wire(11), wire(12)),
        transition(90, 14, '<reference name="ready"/>', 1)]
    path = sfc_project(tmp_path, ''.join(body), named, 'a:BOOL b:BOOL c:BOOL',
                       'n:INT k:INT lamp:BOOL')
    text, warnings = plcopen_to_st(path)
    assert warnings == []
    assert 'TRANSITION FROM Idle TO (Left, Right)' in text
    assert 'TRANSITION (PRIORITY := 1) FROM (Left, Right) TO Idle' in text
    assert 'lamp(L, T#1.5s);' in text
    prog = load_program(path)
    assert prog.warnings == [] and prog.pou('main').language == 'SFC'
    assert values(prog, [{}, {'a': True}, {}, {'c': True}, {'b': True}, {}, {'c': True}, {}],
                  'n', 'k', 'lamp') == [
        (0, 0, False), (1, 0, True), (2, 0, True), (2, 0, False),
        (2, 1, False), (2, 1, False), (2, 1, False), (2, 1, False)]


def test_dangling_transition_is_not_silently_lost(tmp_path):
    path = sfc_project(tmp_path, step(1, 'Idle', initial=True) + transition(2, 1, inline('a')),
                       inputs='a:BOOL')
    prog = load_program(path)
    assert prog.omitted
    assert analyze(path, backend='z3').verdict == 'UNKNOWN'


# --------------------------------------------------------------- Siemens
SCL = """
FUNCTION_BLOCK "Tank Control"
{ S7_Optimized_Access := 'TRUE' }
VERSION : 0.1
   VAR_INPUT
      "Level %" : Int;
      go : Bool;
   END_VAR
   VAR_OUTPUT
      valve : Bool;
   END_VAR
   VAR
      n : Int;
      t {InstructionName := 'TON_TIME'; LibVersion := '1.0'} : TON_TIME;
   END_VAR
   VAR CONSTANT
      MAX : Int := 10;
   END_VAR
BEGIN
   REGION Count
      IF #go AND #"Level %" > #MAX THEN
         #n += 1;
      END_IF;
   END_REGION
   #t(IN := #n > 2, PT := T#0ms);
   #valve := #t.Q;
END_FUNCTION_BLOCK
DATA_BLOCK "Tank_DB"
"Tank Control"
BEGIN
END_DATA_BLOCK
ORGANIZATION_BLOCK "Main"
BEGIN
   "Tank_DB"("Level %" := "Sensor", go := TRUE);
END_ORGANIZATION_BLOCK
"""


def test_siemens_scl():
    assert is_siemens(SCL)
    prog = parse_program(SCL)
    assert prog.omitted == []
    assert [(p.kind, p.name) for p in prog.pous] == [
        ('FUNCTION_BLOCK', 'Tank_Control'), ('PROGRAM', 'Main')]
    fb = prog.pous[0].name
    names = {v.name.upper(): v.name for v in prog.pous[0].vars}
    level = next(n for n in names if n.startswith('LEVEL'))
    step_ = {'%s.%s' % (fb.upper(), level): 11, '%s.GO' % fb.upper(): True}
    res = simulate(prog, [step_] * 4, roots=[fb])
    assert [r.values[fb.upper() + '.N'] for r in res] == [1, 2, 3, 4]
    assert res[-1].values[fb.upper() + '.VALVE'] is True


def test_quoted_strings_stay_strings_outside_siemens():
    text = """
PROGRAM main
VAR s : WSTRING; n : INT; END_VAR
s := "not a name"; n := 1;
END_PROGRAM"""
    assert not is_siemens(text)
    prog = parse_program(text)
    assert prog.warnings == [] and 'not a name' not in {v.name for v in prog.pous[0].vars}


# --------------------------------------------------------- configurations
def test_iso_durations():
    assert time_to_st('PT0.2S') == 'T#0.2s'
    assert time_to_st('P1DT2H3M4S') == 'T#1d2h3m4s'
    assert time_to_st('10s') == 'T#10s'
    assert time_to_st('T#5ms') == 'T#5ms'
    assert time_to_st('') == ''


def test_codesys_task_configuration(tmp_path):
    # CODESYS leaves out the type of the program instances, writes ISO 8601
    # intervals and lists the programs of its libraries
    path = project(tmp_path, [('a', 'INT')], [('y', 'INT')], [
        invar(1, 'a', 10, 10), outvar(2, 'y', 1, 60, 10)])
    with open(path) as f:
        xml = f.read()
    task = xml[xml.index('<task '):xml.index('</resource>')]
    xml = xml.replace(task, '<task name="T1" priority="1" interval="PT0.2S">'
                            '<pouInstance name="main" typeName=""/></task>'
                            '<task name="T2" priority="2" interval="PT1M">'
                            '<pouInstance name="VisuElems.Visu_Prg" typeName=""/></task>')
    with open(path, 'w') as f:
        f.write(xml)
    prog = load_program(path)
    assert [p.name for p in prog.pous] == ['main']
    assert [i.pou_type for c in prog.configurations for i in c.instances] == ['main']
    assert [str(w) for w in prog.omitted] == [
        'program VisuElems.Visu_Prg belongs to a library: it is not in the model']
    assert run(path, [{'a': 7}])[0].values['MAIN.Y'] == 7


# ------------------------------------------------- what was not analysed
@pytest.mark.parametrize('mode', ['guided', 'standalone'])
def test_a_program_read_in_part_is_not_benign(backend, mode):
    text = 'PROGRAM main\nVAR a : INT; END_VAR\na := 1;\n%s\nEND_PROGRAM'
    whole = analyze('x', mode=mode, backend=backend, program=parse_program(text % 'a := 2;'))
    assert whole.verdict == 'BENIGN'
    part = analyze('x', mode=mode, backend=backend, program=parse_program(text % 'a ::= ) 2;'))
    assert part.program.omitted and part.verdict == 'UNKNOWN'
    assert 'not in the analysis' in format_report(part)


def test_unsupported_language_is_not_benign(tmp_path):
    path = project(tmp_path, [], [('y', 'INT')], [outvar(1, 'y', None, 10, 10)])
    with open(path) as f:
        xml = f.read()
    body = xml[xml.index('<LD>'):xml.index('</LD>') + len('</LD>')]
    with open(path, 'w') as f:
        f.write(xml.replace(body, '<IL><xhtml:p><![CDATA[LD 1\nST y]]></xhtml:p></IL>'))
    res = analyze(path, backend='z3')
    assert res.verdict == 'UNKNOWN' and 'IL bodies' in res.program.omitted[0]


def test_report_says_when_no_model_was_built():
    prog = parse_program('PROGRAM main\nVAR a : INT; END_VAR\na := 1;\nEND_PROGRAM')
    assert 'no formal model was built' in format_report(analyze('x', backend='z3', program=prog))
