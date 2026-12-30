"""Parts of a program that must not get lost on the way to the model: C code
and conditional pragmas, actions, and what a PLCopen project writes on the
pins of a block, in the initial values and in the data types."""

import pytest

from plc_defuser.formal import build_transition_system, simulate
from plc_defuser.loader import load_program
from plc_defuser.pipeline import analyze
from plc_defuser.plcopen import PLCopenError, plcopen_to_st
from plc_defuser.st import parse_program
from plc_defuser.st.ast import VarDecl, walk_stmts
from plc_defuser.st.parser import MAX_ACTION_STATEMENTS

from test_inputs import sfc_project, values, wire
from test_plcopen_ld import NS, block, body_lines, coil, contact, invar, outvar, project, rail, run


def program(body, decls='VAR y : INT; END_VAR', after=''):
    return parse_program('PROGRAM main\n%s\n%s\nEND_PROGRAM\n%s' % (decls, body, after))


# ---------------------------------------------------------------- pragmas
@pytest.mark.parametrize('pragma', [
    '{ y = 5; }', '{{ if (y) { y = 5; } }}', '{printf("a; b := 1");}', '{#include <math.h>}',
    '{ while(1) usleep(1); }', '{IF defined (SIM)}', '{ELSE}', '{END_IF}', '{elsif defined(A)}',
    '{disable code generation}', '{ y = 1;', '{ flag = 1; }', '{ error(); }', '{text[0] = 1;}',
    '{ while(1) }', '{ y = 5 }', '{exit(0)}', '{y++}', '{ return }', '{ info: while(1); }',
    '{ info: goto info; }', '{ error: return }', '{ error: return x; }', '{ error: return x + 1; }', '{ error: return x + 1 }', '{ error: return -1 }',
    '{ error: goto *p; }', '{ error: goto *p }', '{ attribute: while(1); }', '{ attribute: break; }',
    '{ attribute = 1; }', '{ attribute++; }', '{ attribute(); }', "{attribute 'a'; y = 5;}", '{ flag++; }',
    '{ error -= 1; }'])
def test_code_in_a_pragma_is_reported(pragma):
    p = program('y := 1;\n%s\ny := 2;' % pragma)
    assert len(p.omitted) == 1 and 'line 4' in p.omitted[0]
    assert analyze('x', backend='z3', program=p).verdict == 'UNKNOWN'


@pytest.mark.parametrize('pragma', [
    "{ S7_Optimized_Access := 'TRUE' }", "{InstructionName := 'TON_TIME'; LibVersion := '1.0'}",
    "{EXTERNALACCESSIBLE := 'false'; EXTERNALVISIBLE := 'false'}", "{attribute 'qualified_only'}",
    "{attribute 'pin_presentation_order_inputs' := 'a; b'}", '{warning disable C0195}', '{}',
    '{region "Init; run"}', '{endregion}', "{text 'a := 1; b := 2;'}", "{info 'TODO: x();'}",
    '{enable code generation}', '{nowarn}', '{p 10, 2.5}', "{'a = 1'}", '{flag nowatch on x}', "{define SIM '1;2'}", '{analysis -33}',
    '{analysis +175}', '{attribute clr [RenderIgnore()]}', '{attribute wpf [Container(Layout.Stack)]}',
    "{attribute 'actor' := OperatorName}", "{attribute -'to_string'}", "{attribute:'hide'}",
    '{attribute \u2018hide\u2019}', '{warning: homing is slow}',
    '{region Axis: do homing}', '{info Note: for future use}', '{region Step 3: Break the seal}',
    '{region Step 4: Return}',
    '{warning: return the part to the start}',
    "{info <'see the note'>}"])
def test_an_attribute_is_not_code(pragma):
    p = program('y := 1;\n%s\ny := 2;' % pragma)
    assert not p.warnings and len(p.pous[0].body) == 2
    assert values(p, [{}], 'y') == [(2,)]


def test_c_code_in_double_braces_ends_at_the_double_brace():
    p = program('{{ if (y) { y = 5; } }}\ny := 2;')
    assert len(p.warnings) == 1 and values(p, [{}], 'y') == [(2,)]


def test_the_address_can_follow_the_type():
    p = program('q := i = 5;', 'VAR i : INT AT %IW3; q : BOOL AT %QX0.0 := TRUE; END_VAR')
    assert not p.warnings and [p.pous[0].var(x).location for x in 'iq'] == ['%IW3', '%QX0.0']
    assert values(p, [{'i': 5}, {'i': 6}], 'q') == [(True,), (False,)]


def test_another_view_of_a_variable_is_reported():
    p = program('w := 5;', 'VAR w : WORD; b AT w : ARRAY[0..1] OF BYTE; END_VAR')
    assert len(p.omitted) == 1 and 'b of main is another view of the memory of W' in p.omitted[0]


def test_declarations_that_can_be_read():
    p = program('y := 1;', 'VAR s : STRUCT Function : INT; Program : STRUCT Action : INT; END_STRUCT; END_STRUCT; '
                'a : ARRAY[*] OF INT; b : ARRAY[*, 0..2] OF INT; y : INT; END_VAR')
    assert not p.omitted and [v.name for v in p.pous[0].vars] == ['s', 'a', 'b', 'y']
    p = program('y := 1;', 'VAR y : INT; s : STRUCT a : INT; END_VAR')
    assert [w for w in p.omitted if 'END_STRUCT' in w] and values(p, [{}], 'y') == [(1,)]


def test_a_pou_written_twice():
    block = 'FUNCTION_BLOCK f\nVAR n : INT; END_VAR\nn := %d;\nEND_FUNCTION_BLOCK\n'
    assert not parse_program(block % 1 + '\n\n' + block % 1).omitted
    assert [w for w in parse_program(block % 1 + block % 2).omitted if 'f' in w]


def test_an_unclosed_comment_is_reported():
    p = program('y := 1;\n(* to do\ny := 2;')
    assert [w for w in p.omitted if 'line 4' in w and 'comment' in w]


def test_a_text_that_is_not_closed_ends_with_its_line(tmp_path):
    for value in ("'it's'", "'abc", '"abc', "'abc$'"):
        p = program('y := 7;', "VAR y : INT; s : STRING := %s;\nEND_VAR" % value)
        assert p.omitted and values(p, [{}], 'y') == [(7,)], value
    p = program('y := 7;', "VAR s : STRING := 'it$'s'; w : WSTRING := \"it's\"; y : INT; END_VAR")
    assert not p.warnings


@pytest.mark.parametrize('end', ['', 'VAR z : INT; END_VAR'])
def test_a_section_that_is_not_closed_is_reported(end):
    p = program('IF y = 75 THEN y := 1; END_IF;', 'VAR y : INT;' + end)
    assert [w for w in p.omitted if 'END_VAR' in w]


@pytest.mark.parametrize('line,value', [
    ('(*DBG:  void *p = (void *)&x; y := 5; *)', 1), ('(*DBG: *) y := 5;', 5),
    ('  (*DBG: *) y := 5; (* *)', 5)])
def test_debugger_lines_of_openplc(tmp_path, line, value):
    path = tmp_path / 'p.st'
    path.write_text('PROGRAM main\nVAR y : INT; END_VAR\ny := 1;\n%s\nEND_PROGRAM\n' % line)
    p = load_program(str(path))
    assert not p.warnings and values(p, [{}], 'y') == [(value,)]


# ---------------------------------------------------------------- actions
MAIN_PROGRAM = 'PROGRAM main\nVAR y : INT; END_VAR\ny := 5;\nEND_PROGRAM\n'
ACTIONS = """
IF go THEN Step(); END_IF;
Step();
%s

ACTION Step:
  n := n + 1;
  IF n > 3 THEN Reset(); END_IF;
END_ACTION
ACTION Reset:
  n := %s;
END_ACTION
"""
ACTION_VARS = 'VAR_INPUT go : BOOL; END_VAR VAR n : INT; i : INT; END_VAR'


def test_an_action_runs_where_it_is_called():
    p = program(ACTIONS % ('', '0'), ACTION_VARS)
    assert not p.warnings
    assert values(p, [{}, {'go': True}, {}, {'go': True}], 'n') == [(1,), (3,), (0,), (2,)]


def test_a_bomb_in_an_action(backend):
    p = program('IF code = 75 THEN Hang(); END_IF;\nACTION Hang:\n  WHILE i < 4 DO i := i * 1; '
                'END_WHILE;\nEND_ACTION', 'VAR_INPUT code : INT; END_VAR VAR i : INT; END_VAR')
    for mode in ('guided', 'standalone'):
        assert analyze('x', mode=mode, backend=backend, program=p).verdict == 'LLB'


@pytest.mark.parametrize('body,why', [
    ('ACTION Step:\nn := 1;\nEND_ACTION', 'not called'),
    ('Step();\nACTION Step:\nIF go THEN RETURN; END_IF;\nn := 1;\nEND_ACTION', 'RETURN'),
    ('Step();\nACTION Step:\nStep();\nEND_ACTION', 'itself')])
def test_an_action_that_is_not_in_the_model_is_reported(body, why):
    p = program(body, ACTION_VARS)
    assert len(p.omitted) == 1 and 'Step' in p.omitted[0] and why in p.omitted[0]


def test_each_call_of_an_action_has_its_own_free_values():
    """A runtime fault can abort the __TRY in one call and not in the other."""
    p = program('n := 0; i := 0;\nIF go THEN Try(); i := n; END_IF;\nn := 0;\nTry();\nACTION Try:\n'
                '__TRY i := i; __CATCH n := 1; __ENDTRY;\nEND_ACTION', ACTION_VARS)
    ts = build_transition_system(p)
    faults = sorted(k for k in ts.inputs if k.startswith('__FAULT'))
    assert len(faults) == 2 and len({k.split('#')[0] for k in faults}) == 2
    got = [r.values['MAIN.N'] for r in simulate(p, [{'MAIN.GO': g, faults[1]: True}
                                                    for g in (True, False)])]
    assert got == [1, 1]


def test_actions_with_the_same_name():
    p = program('Step();\nACTION Step:\n  n := 1;\nEND_ACTION\nACTION step:\n  n := 2;\nEND_ACTION',
                ACTION_VARS)
    assert len(p.omitted) == 1 and 'name of another' in p.omitted[0]
    assert values(p, [{}], 'n') == [(1,)]


def test_the_statements_copied_from_the_actions_are_limited():
    long = '\n'.join('n := n + 1;' for _ in range(100))
    p = program('%s\nACTION A:\n%s\nEND_ACTION' % ('A();\n' * 300, long), ACTION_VARS)
    assert len(p.omitted) == 1 and 'too many places' in p.omitted[0]
    assert MAX_ACTION_STATEMENTS - 200 < sum(1 for _ in walk_stmts(p.pous[0].body)) \
        <= MAX_ACTION_STATEMENTS + 300


CHART = """
INITIAL_STEP S0:
  Run(N);
END_STEP
TRANSITION FROM S0 TO S0
  := go;
END_TRANSITION
ACTION Run:
  n := n + 1;
  %s
END_ACTION
%s
"""


def test_an_action_of_a_chart_calls_another_one():
    add = 'ACTION Add:\n  n := n + 10;\nEND_ACTION'
    p = program(CHART % ('Add();\nIF go THEN Add(); END_IF;', add), ACTION_VARS)
    assert not p.warnings
    assert values(p, [{}, {'go': True}], 'n') == [(11,), (32,)]
    for calls, more, why in (('', add, 'Add of main is not called'),
                             ('Run();', '', 'Run of main calls itself'),
                             ('', 'ACTION run:\nn := 0;\nEND_ACTION', 'name of another')):
        p = program(CHART % (calls, more), ACTION_VARS)
        assert len(p.omitted) == 1 and why in p.omitted[0]
        assert values(p, [{}] * 2, 'n') == [(1,), (2,)]


def test_actions_that_call_each_other_many_times():
    body = 'A0();\n' + '\n'.join('ACTION A%d: A%d(); A%d(); END_ACTION' % (i, i + 1, i + 1)
                                 for i in range(40)) + '\nACTION A40: n := n + 1; END_ACTION'
    assert [w for w in program(body, ACTION_VARS).omitted if 'too many' in w]


def test_action_is_not_a_reserved_word():
    p = program('action := 3;\ny := action;', 'VAR action : INT; y : INT; END_VAR')
    assert not p.warnings and values(p, [{}], 'y') == [(3,)]


# ------------------------------------------------------- PLCopen projects
def edit(path, old, new, count=1):
    with open(path) as f:
        xml = f.read()
    assert xml.count(old) >= 1, old
    with open(path, 'w') as f:
        f.write(xml.replace(old, new, count))
    return path


def st_body(path, text, extra=''):
    """The project ``path`` with an ST body in place of the network."""
    with open(path) as f:
        xml = f.read()
    a, b = xml.index('<body><LD>'), xml.index('</LD></body>') + len('</LD></body>')
    with open(path, 'w') as f:
        f.write(xml[:a] + extra + '<body>' + text + '</body>' + xml[b:])
    return path


def st(text):
    return '<ST><xhtml:p><![CDATA[%s]]></xhtml:p></ST>' % text


def on_pin(xml, pin, variable, attributes=''):
    """The block ``xml`` with ``variable`` written on its output ``pin``."""
    old = '<variable formalParameter="%s"><connectionPointOut/></variable>' % pin
    assert old in xml
    return xml.replace(old, '<variable formalParameter="%s"%s><connectionPointOut><expression>%s'
                       '</expression></connectionPointOut></variable>'
                       % (pin, attributes and ' ' + attributes, variable))


@pytest.fixture
def timer():
    return block(4, 'TON', [('IN', 1), ('PT', 2)], ['Q', 'ET'], 60, 10, instance='t')


def timer_project(tmp_path, element, *more):
    return project(tmp_path, [('a', 'BOOL')], [('q', 'BOOL'), ('e', 'TIME'), ('t', 'TON')], [
        invar(1, 'a', 10, 10), invar(2, 'T#20ms', 10, 40), element, *more])


def test_a_variable_on_an_output_pin(tmp_path, timer):
    path = timer_project(tmp_path, on_pin(on_pin(timer, 'Q', 'q'), 'ET', 'e'))
    assert body_lines(path) == ['t(IN := a, PT := T#20ms);', 'q := t.Q;', 'e := t.ET;']
    got = [(r.values['MAIN.Q'], r.values['MAIN.E']) for r in run(path, [{'a': True}] * 3)]
    assert got == [(False, 0), (True, 20), (True, 20)]


@pytest.mark.parametrize('attributes,expected', [
    ('negated="true"', ['q := NOT(t.Q);']),
    ('storage="set"', ['IF t.Q THEN q := TRUE; END_IF;']),
    ('storage="reset"', ['IF t.Q THEN q := FALSE; END_IF;']),
    ('edge="rising"', ['_LD_R_TRIG4_Q(CLK := t.Q);', 'q := _LD_R_TRIG4_Q.Q;'])])
def test_modifiers_of_an_output_pin_with_a_variable(tmp_path, timer, attributes, expected):
    path = timer_project(tmp_path, on_pin(timer, 'Q', 'q', attributes))
    assert body_lines(path)[1:] == expected
    assert not load_program(path).warnings


def test_a_variable_on_the_result_pin_of_a_function(tmp_path):
    add = block(4, 'ADD', [('EN', 1), ('IN1', 2), ('IN2', 3)], ['ENO', 'OUT'], 60, 10)
    path = project(tmp_path, [('go', 'BOOL'), ('a', 'INT')], [('y', 'INT'), ('ok', 'BOOL')], [
        invar(1, 'go', 10, 10), invar(2, 'a', 10, 40), invar(3, '1', 10, 70),
        on_pin(on_pin(add, 'OUT', 'y'), 'ENO', 'ok')])
    got = run(path, [{'go': True, 'a': 4}, {'go': False, 'a': 9}])
    # like an output variable wired to the pin: written only when ENO is TRUE
    assert [(r.values['MAIN.Y'], r.values['MAIN.OK']) for r in got] == [(5, True), (5, False)]


def test_an_expression_on_an_input_pin(tmp_path, timer):
    xml = timer.replace('<connection refLocalId="2"/>', '<expression>T#20ms</expression>')
    assert xml != timer
    path = timer_project(tmp_path, on_pin(xml, 'Q', 'q'))
    assert body_lines(path)[0] == 't(IN := a, PT := T#20ms);'


def test_storage_without_a_meaning_is_reported(tmp_path, timer):
    """PLCopen allows set and reset on every pin and contact, but does not
    say what they do where nothing is written."""
    c = contact(1, 'a', 9, 50, 20).replace('negated="false"', 'negated="false" storage="set"')
    path = project(tmp_path, [('a', 'BOOL')], [('y', 'BOOL')],
                   [rail(9), c, coil(3, 'y', 1, 200, 20)])
    p = load_program(path)
    assert len(p.omitted) == 1 and 'contact' in p.omitted[0] and 'set' in p.omitted[0]
    pin = timer.replace('formalParameter="IN"', 'formalParameter="IN" storage="reset"')
    p = load_program(timer_project(tmp_path, pin, outvar(5, 'q', (4, 'Q'), 120, 10)))
    assert len(p.omitted) == 1 and 'IN' in p.omitted[0] and 'reset' in p.omitted[0]
    a = invar(1, 'a', 10, 10).replace('negated="false"', 'negated="false" storage="set"')
    p = load_program(project(tmp_path, [('a', 'BOOL')], [('q', 'BOOL')], [a, outvar(5, 'q', 1, 120, 10)]))
    assert len(p.omitted) == 1 and 'variable a' in p.omitted[0]
    plain = timer.replace('formalParameter="IN"', 'formalParameter="IN" storage="none"')
    assert not load_program(timer_project(tmp_path, plain)).warnings


def test_a_pin_of_a_wired_output_with_storage(tmp_path, timer):
    """Set on the pin and a wire to the variable: the variable is set."""
    pin = timer.replace('formalParameter="Q"', 'formalParameter="Q" storage="set"')
    path = timer_project(tmp_path, pin, outvar(5, 'q', (4, 'Q'), 120, 10))
    p = load_program(path)
    assert len(p.omitted) == 1 and 'Q' in p.omitted[0]


ACTION_XML = '<actions><action name="%s"><body>%s</body></action></actions>'


def test_actions_of_an_st_program(tmp_path):
    path = st_body(project(tmp_path, [], [('n', 'INT')], []), st('Inc();\nInc();'),
                   ACTION_XML % ('Inc', st('n := n + 1;')))
    p = load_program(path)
    assert not p.warnings and values(p, [{}] * 2, 'n') == [(2,), (4,)]


def test_an_action_drawn_as_a_network(tmp_path):
    net = '<LD>%s</LD>' % ''.join([rail(1), contact(2, 'a', 1, 50, 20), coil(3, 'y', 2, 200, 20)])
    path = st_body(project(tmp_path, [('a', 'BOOL')], [('y', 'BOOL')], []), st('Copy();'),
                   ACTION_XML % ('Copy', net))
    p = load_program(path)
    assert not p.warnings and values(p, [{'a': True}, {'a': False}], 'y') == [(True,), (False,)]


def test_two_networks_with_the_same_numbers(tmp_path):
    """The numbers of the elements start again in every network."""
    def net(variable, output):
        return '<LD>%s</LD>' % ''.join([rail(1), contact(2, variable, 1, 50, 20, edge='rising'),
                                        coil(3, output, 2, 200, 20)])
    path = st_body(project(tmp_path, [('a', 'BOOL'), ('b', 'BOOL')], [('y', 'BOOL'), ('z', 'BOOL')],
                           []), st('One();\nTwo();'),
                   '<actions><action name="One"><body>%s</body></action><action name="Two"><body>%s'
                   '</body></action></actions>' % (net('a', 'y'), net('b', 'z')))
    p = load_program(path)
    got = values(p, [{'a': True}, {'a': True}, {'a': True, 'b': True}], 'y', 'z')
    assert not p.warnings and got == [(True, False), (False, False), (False, True)]


def test_an_action_in_an_instruction_list_is_reported(tmp_path):
    path = st_body(project(tmp_path, [], [('n', 'INT')], []), st('Inc();'),
                   ACTION_XML % ('Inc', '<IL><xhtml:p>LD n</xhtml:p></IL>'))
    p = load_program(path)
    assert [w for w in p.omitted if 'IL' in w and 'Inc' in w]


@pytest.mark.parametrize('body', ['<addData><data name="v" handleUnknown="discard"/></addData>' + st('n := 4;'),
                                  st('n := 4;') + '<documentation>d</documentation>'])
def test_the_body_is_not_always_the_first_element(tmp_path, body):
    p = load_program(st_body(project(tmp_path, [], [('n', 'INT')], []), body))
    assert not p.warnings and values(p, [{}], 'n') == [(4,)]


def test_a_second_body_is_reported(tmp_path):
    path = st_body(project(tmp_path, [], [('n', 'INT')], []), st('n := 4;') + '</body><body>'
                   + st('n := 5;'))
    assert [w for w in load_program(path).omitted if 'main' in w]


def test_initial_values_of_a_project(tmp_path):
    path = project(tmp_path, [('a', 'BOOL')], [('t', 'TON'), ('v', 'INT'), ('q', 'BOOL')], [
        invar(1, 'a', 10, 10), block(4, 'TON', [('IN', 1)], ['Q'], 60, 10, instance='t'),
        outvar(5, 'q', (4, 'Q'), 120, 10)])
    edit(path, '<variable name="t"><type><TON/></type>', '<variable name="t"><type><derived '
         'name="TON"/></type><initialValue><structValue><value member="PT"><simpleValue '
         'value="T#20ms"/></value></structValue></initialValue>')
    edit(path, '<variable name="v"><type><INT/></type>', '<variable name="v"><type><array>'
         '<dimension lower="1" upper="4"/><baseType><INT/></baseType></array></type><initialValue>'
         '<arrayValue><value><simpleValue value="7"/></value><value repetitionValue="3">'
         '<simpleValue value="0"/></value></arrayValue></initialValue>')
    text = plcopen_to_st(path)[0]
    assert 't : TON := (PT := T#20ms);' in text and ':= [7, 3(0)];' in text
    p = load_program(path)
    assert not p.warnings
    assert values(p, [{'a': True}] * 3, 'q') == [(False,), (True,), (True,)]


DATA_TYPES = """<dataTypes>
<dataType name="Mode"><baseType><enum><values><value name="off"/><value name="on" value="4"/></values></enum></baseType></dataType>
<dataType name="Percent"><baseType><subrangeSigned><range lower="0" upper="100"/><baseType><INT/></baseType></subrangeSigned></baseType></dataType>
<dataType name="Point"><baseType><struct><variable name="x"><type><REAL/></type><initialValue><simpleValue value="1.5"/></initialValue></variable><variable name="name"><type><string length="8"/></type></variable></struct></baseType></dataType>
<dataType name="Row"><baseType><array><dimension lower="0" upper="3"/><baseType><derived name="Point"/></baseType></array></baseType></dataType>
<dataType name="Speed"><baseType><DINT/></baseType><initialValue><simpleValue value="9"/></initialValue></dataType>
</dataTypes>"""


def test_the_data_types_of_a_project_are_written(tmp_path):
    path = project(tmp_path, [], [('n', 'INT')], [])
    edit(st_body(path, st('n := 1;')), '<dataTypes/>', DATA_TYPES)
    text = plcopen_to_st(path)[0]
    section = ' '.join(text[text.index('TYPE'):text.index('END_TYPE')].split())
    assert section == ('TYPE Mode : (off, on := 4); Percent : INT (0..100); Point : STRUCT x : REAL := 1.5; '
                       'name : STRING[8]; END_STRUCT; Row : ARRAY [0..3] OF Point; Speed : DINT := 9;')
    p = load_program(path)
    assert not p.warnings and [q.name for q in p.pous] == ['main']
    assert 'dataTypes' not in text and NS not in text


def test_a_project_with_holes(tmp_path):
    """Blocks without inputs or type, empty positions: no exception."""
    path = project(tmp_path, [], [('y', 'INT'), ('z', 'INT')], [
        block(3, 'ADD', [('IN1', None), ('IN2', None)], ['OUT'], 60, 10), outvar(4, 'y', (3, 'OUT'), 120, 10),
        block(5, 'X', [], ['OUT'], 60, 90).replace(' typeName="X"', ''), outvar(6, 'z', (5, 'OUT'), 120, 90)])
    edit(path, '<position x="60" y="10"/>', '<position x="" y=""/>')
    ts = build_transition_system(load_program(path))
    assert len(ts.warnings) == 2
    # without a name: a POU gets one, a variable is left out
    p = load_program(edit(path, '<variable name="z">', '<variable>'))
    assert [w for w in p.warnings if 'without a name' in w] and p.pou('main').var('y')
    p = load_program(edit(path, 'pou name="main"', 'pou'))
    assert [q.name for q in p.pous] == ['__UNNAMED_POU1'] and p.pous[0].body


def test_a_project_that_cannot_be_read(tmp_path):
    path = project(tmp_path, [], [], [])
    with pytest.raises(PLCopenError):
        load_program(edit(path, 'encoding="utf-8"', 'encoding="no-such"'))


def test_types_without_a_name(tmp_path):
    path = project(tmp_path, [], [('y', 'INT'), ('p', 'INT')], [])
    st_body(path, st('y := 5;'))
    edit(path, '<variable name="p"><type><INT/></type>', '<variable name="p"><type><derived/></type>')
    edit(path, '<dataTypes/>', '<dataTypes><dataType name="M"><baseType><enum><values><value/></values>'
         '</enum></baseType></dataType><dataType/></dataTypes>')
    edit(path, '<pouInstance name="instance0" typeName="main"/>', '<pouInstance/>')
    p = load_program(path)
    assert p.pou('main').var('p').type == '__UNNAMED_TYPE' and values(p, [{}], 'y') == [(5,)]
    assert len(p.omitted) == 1 and 'configuration' in p.omitted[0]


@pytest.mark.parametrize('kind,value,text', [
    ('<string/>', "it's", "'it$'s'"), ('<string/>', "'abc'", "'abc'"), ('<string/>', '', "''"),
    ('<string length="8"/>', "'it's'", "'it$'s'"), ('<string/>', 'a$', "'a$$'"),
    ('<string/>', 'a&#10;b', "'a$Nb'"), ('<wstring/>', "it's", '"it\'s"'), ('<derived name="Text"/>', "it's", "'it$'s'"),
    ('<derived name="Text"/>', 'http://host/x', "'http://host/x'"), ('<INT/>', '5', '5')])
def test_the_text_in_an_initial_value(tmp_path, kind, value, text):
    path = st_body(project(tmp_path, [], [('y', 'INT'), ('s', 'INT')], []), st('y := 5;'))
    edit(path, '<variable name="s"><type><INT/></type>', '<variable name="s"><type>%s</type>'
         '<initialValue><simpleValue value="%s"/></initialValue>' % (kind, value))
    assert ':= %s;' % text in plcopen_to_st(path)[0]
    p = load_program(path)
    assert not p.warnings and values(p, [{}], 'y') == [(5,)]


@pytest.mark.parametrize('attribute', ['true', '1'])
def test_a_boolean_attribute_can_be_a_number(tmp_path, attribute):
    c = contact(2, 'a', 1, 50, 20).replace('negated="false"', 'negated="%s"' % attribute)
    path = project(tmp_path, [('a', 'BOOL')], [('y', 'BOOL')], [rail(1), c, coil(3, 'y', 2, 200, 20)])
    assert body_lines(path) == ['y := NOT(a);']


def test_text_in_nested_elements_keeps_its_order(tmp_path):
    path = st_body(project(tmp_path, [('a', 'BOOL')], [('y', 'INT')], []), '<ST><xhtml:p>IF a THEN'
                   '<xhtml:br/>y := <xhtml:b>1</xhtml:b>;</xhtml:p>END_IF;</ST>')
    assert ' '.join(body_lines(path)) == 'IF a THEN y := 1 ; END_IF;'


# ----------------------------------- what is not in the model of a project
def test_an_unclosed_comment_stays_in_its_body(tmp_path):
    first = '<pou name="first" pouType="program"><interface/><body>%s</body></pou>'
    for text, what in (('(* note', 'comment'), ('{ note', 'pragma'), ("'", 'text')):
        path = st_body(project(tmp_path, [], [('y', 'INT')], []), st('y := 5;'))
        edit(path, '<pous>', '<pous>' + first % st(text))
        edit(path, '<pouInstance name="instance0" typeName="main"/>', '<pouInstance name="i" '
             'typeName="first"/><pouInstance name="j" typeName="main"/>')
        p = load_program(path)
        assert [w for w in p.omitted if what in w]
        assert values(p, [{}], 'y') == [(5,)]


@pytest.mark.parametrize('body,extra,lost', [
    ('<body><addData><data name="v"><CFC/></data></addData></body>', '', True),
    (st('y := 1;'), '<addData><data name="v/method"><Method name="Hang"><body>%s</body></Method></data>'
     '</addData>' % st('y := 2;'), True),
    (st('y := 1;'), '<addData><data name="v/method"><Method name="Hang"><body><ST/></body></Method>'
     '</data><data name="v/interface"><Text>VAR y : INT; END_VAR</Text></data></addData>', False),
    (st('y := 1;'), '<addData><data name="v/pou"><pou name="other" pouType="program"><interface/><body>'
     '%s</body></pou></data></addData>' % st('y := 2;'), False)])
def test_code_of_the_editor_is_reported(tmp_path, body, extra, lost):
    path = project(tmp_path, [], [('y', 'INT')], [])
    if body.startswith('<body>'):
        body = body[6:-7]
    p = load_program(st_body(path, body, extra))
    assert [w for w in p.omitted if 'addData' in w] if lost else not p.omitted


def test_structured_text_in_a_block_is_reported(tmp_path):
    execute = block(4, 'EXECUTE', [('EN', 1)], ['ENO'], 60, 10).replace(
        '</block>', '<addData><data name="v/stcode"><STCode>y := 2;</STCode></data></addData></block>')
    p = load_program(project(tmp_path, [], [('y', 'INT')], [rail(1), execute]))
    assert [w for w in p.omitted if 'EXECUTE' in w and 'addData' in w]


VENDOR = '<vendorElement localId="7"><position x="1" y="1"/><alternativeText/>%s</vendorElement>'


@pytest.mark.parametrize('element,lost', [
    (VENDOR % '', True), (VENDOR % '<addData><data name="http://v/box"/></addData>', True),
    (VENDOR % '<addData><data name="http://v/fbd/implementationattributes"/></addData>', False),
    (VENDOR % '<addData><data name="http://v/ldparallelbranch"/></addData>', False),
    (VENDOR % '<addData><data name="http://v/fbdelementtype"><ElementType>networktitle</ElementType>'
     '</data></addData>', False),
    (VENDOR % '<addData><data name="http://v/fbdelementtype"><ElementType>code</ElementType>'
     '</data></addData>', True),
    ('<actionBlock localId="7"><position x="1" y="1"/></actionBlock>', True),
    (coil(7, 'y', 2, 200, 60).replace(' localId="7"', ''), True),
    (contact(7, 'a', 1, 50, 60).replace('<connectionPointOut/>', '<connectionPointOut><expression>y'
                                        '</expression></connectionPointOut>'), True),
    ('<comment localId="7" height="1" width="1"><position x="1" y="1"/></comment>', False)])
def test_an_element_that_is_not_translated_is_reported(tmp_path, element, lost):
    path = project(tmp_path, [('a', 'BOOL')], [('y', 'BOOL')], [
        rail(1), contact(2, 'a', 1, 50, 20), coil(3, 'y', 2, 200, 20), element])
    p = load_program(path)
    assert len(p.omitted) == int(lost) and body_lines(path) == ['y := a;']


def chart(tmp_path, condition, more='', actions=''):
    """S0 goes to S1 when ``condition`` holds; S1 executes ``more``."""
    def step(lid, name, src, attributes=''):
        return '<step localId="%d" name="%s"%s><position x="1" y="1"/>%s</step>' % (
            lid, name, attributes, wire(src) if src else '')
    body = ''.join([step(1, 'S0', 0, ' initialStep="1"'), '<transition localId="2"><position x="1" y="1"/>'
                    '%s%s</transition>' % (wire(1), condition), step(3, 'S1', 2),
                    '<transition localId="4"><position x="1" y="1"/>%s<condition><inline name="">%s'
                    '</inline></condition></transition>' % (wire(3), st('FALSE')),
                    '<jumpStep localId="5" targetName="S0"><position x="1" y="1"/>%s</jumpStep>' % wire(4),
                    more])
    return sfc_project(tmp_path, body, actions, 'a:BOOL', 'n:INT')


INLINE = '<condition%s><inline name="">%s</inline></condition>'
RUN = ('<actionBlock localId="6">%s<action localId="0" qualifier="N">%s</action></actionBlock>')


def test_the_condition_of_a_transition_can_be_negated(tmp_path):
    for attributes, expected in (('', [(0,), (1,)]), (' negated="true"', [(1,), (2,)])):
        path = chart(tmp_path, INLINE % (attributes, st('a')),
                     RUN % (wire(3), '<inline name="">%s</inline>' % st('n := n + 1;')))
        p = load_program(path)
        assert not p.warnings and values(p, [{}, {'a': True}], 'n') == expected


def test_a_named_condition_drawn_with_a_negated_coil(tmp_path):
    net = '<transitions><transition name="Go"><body><LD>%s%s%s</LD></body></transition></transitions>'
    for negated, expected in ((False, [(0,), (1,)]), (True, [(1,), (2,)])):
        path = chart(tmp_path, '<condition><reference name="Go"/></condition>',
                     RUN % (wire(3), '<inline name="">%s</inline>' % st('n := n + 1;')),
                     net % (rail(1), contact(2, 'a', 1, 50, 20), coil(3, 'Go', 2, 200, 20, negated=negated)))
        p = load_program(path)
        assert not p.warnings and values(p, [{}, {'a': True}], 'n') == expected


def test_an_action_block_with_a_network(tmp_path):
    net = '<LD>%s</LD>' % ''.join([rail(1), contact(2, 'a', 1, 50, 20, negated=True),
                                   coil(3, 'a', 2, 200, 20)])
    path = chart(tmp_path, INLINE % ('', st('TRUE')), RUN % (wire(3), '<inline name="">%s</inline>' % net))
    p = load_program(path)
    assert not p.warnings and 'a := NOT(a);' in ' '.join(plcopen_to_st(path)[0].split())


@pytest.mark.parametrize('condition,more,actions,lost', [
    (INLINE % ('', '<LD>%s%s</LD>' % (rail(1), contact(2, 'a', 1, 50, 20, negated=True))), '', '', 'in LD'),
    (INLINE % ('', st('n := 1; n := 2')), '', '', 'transition 2'),
    (INLINE % ('', st('a')), RUN % (wire(3), ''), '', 'neither a name nor code'),
    (INLINE % ('', st('a')), RUN % ('', '<reference name="Add"/>'), '', 'has no step'),
    (INLINE % ('', st('a')), '', ACTION_XML % ('Add', st('n := 1;')), 'Add of main is not called'),
    (INLINE % ('', st('a')), coil(8, 'n', 1, 5, 5), '', 'coil 8'),
    (INLINE % ('', st('a')), block(8, 'ADD', [('IN1', 1)], ['OUT'], 5, 5), '', 'block 8')])
def test_what_a_chart_loses_is_reported(tmp_path, condition, more, actions, lost):
    p = load_program(chart(tmp_path, condition, more, actions))
    assert [w for w in p.omitted if lost in w]


def test_an_empty_action_block_loses_nothing(tmp_path):
    p = load_program(chart(tmp_path, INLINE % ('', st('a')), RUN % (wire(3), '<reference name=""/>')))
    assert not p.warnings


def test_en_written_on_the_pin(tmp_path):
    """As with a wire: the variable keeps its value when EN is FALSE."""
    add = block(4, 'ADD', [('EN', 1), ('IN1', 2), ('IN2', 3)], ['ENO', 'OUT'], 60, 10)
    add = add.replace('<connection refLocalId="1"/>', '<expression>go</expression>')
    path = project(tmp_path, [('go', 'BOOL'), ('a', 'INT')], [('y', 'INT')], [
        invar(2, 'a', 10, 40), invar(3, '1', 10, 70), on_pin(add, 'OUT', 'y')])
    got = run(path, [{'go': True, 'a': 4}, {'go': False, 'a': 9}])
    assert [x.values['MAIN.Y'] for x in got] == [5, 5]


# ------------------------------------------- pins of the blocks of the project
SWAP = '''<pou name="%s" pouType="%s"><interface>%s<inputVars><variable name="p"><type><INT/></type>
</variable><variable name="q"><type><INT/></type></variable></inputVars>%s</interface><body>%s</body></pou>'''
IN_OUT = '<inOutVars><variable name="v"><type><INT/></type></variable></inOutVars>'


def test_pins_of_a_user_function_in_another_order(tmp_path):
    path = project(tmp_path, [('a', 'INT'), ('b', 'INT')], [('y', 'INT')], [
        invar(1, 'a', 10, 10), invar(2, 'b', 10, 40),
        block(3, 'Less', [('q', 2), ('p', 1)], ['OUT'], 60, 10), outvar(4, 'y', (3, 'OUT'), 120, 10)])
    edit(path, '<pous>', '<pous>' + SWAP % ('Less', 'function', '<returnType><INT/></returnType>', '',
                                           st('Less := p - q;')))
    assert run(path, [{'a': 10, 'b': 3}])[0].values['MAIN.Y'] == 7


@pytest.mark.parametrize('name', [' formalParameter="v"', ''])
def test_a_variable_on_an_in_out_pin(tmp_path, name):
    b = block(3, 'Add', [('p', 1), ('q', 2)], [], 60, 10, instance='f').replace(
        '<inOutVariables/>', '<inOutVariables><variable%s>%s<connectionPointOut><expression>z</expression>'
        '</connectionPointOut></variable></inOutVariables>' % (name, wire(5)))
    path = project(tmp_path, [('a', 'INT')], [('y', 'INT'), ('z', 'INT'), ('f', 'Add')], [
        invar(1, 'a', 10, 10), invar(2, '3', 10, 40), invar(5, 'y', 10, 70), b])
    edit(path, '<type><Add/></type>', '<type><derived name="Add"/></type>')
    edit(path, '<pous>', '<pous>' + SWAP % ('Add', 'functionBlock', '', IN_OUT, st('v := v + p - q;')))
    p = load_program(path)
    assert values(p, [{'a': 10}], 'y') == [(7,)]
    if name:
        assert not p.warnings and values(p, [{'a': 10}], 'z') == [(7,)]
    else:
        assert [w for w in p.omitted if 'variable z' in w]


def test_a_variable_on_an_in_out_pin_of_a_function(tmp_path):
    b = block(3, 'Add', [('p', 1), ('q', 1)], ['OUT'], 60, 10).replace(
        '<inOutVariables/>', '<inOutVariables><variable formalParameter="v">%s<connectionPointOut>'
        '<expression>y</expression></connectionPointOut></variable></inOutVariables>'
        % wire(1))
    path = project(tmp_path, [('a', 'INT')], [('y', 'INT')], [invar(1, 'a', 10, 10), b])
    edit(path, '<pous>', '<pous>' + SWAP % ('Add', 'function', '<returnType><INT/></returnType>', IN_OUT,
                                           st('Add := p;')))
    assert [w for w in load_program(path).omitted if 'in-out pin' in w]


def test_an_action_of_a_ladder_program(tmp_path):
    path = project(tmp_path, [], [('y', 'BOOL')], [rail(1), coil(3, 'y', 1, 200, 20)])
    edit(path, '<body><LD>', ACTION_XML % ('Hang', st('y := FALSE;')) + '<body><LD>')
    p = load_program(path)
    assert len(p.omitted) == 1 and 'Hang' in p.omitted[0]


def test_the_type_of_a_subrange_and_of_a_text(tmp_path):
    """The result of a function has the type of the variable without limits."""
    limits = ('<subrangeSigned><range lower="0" upper="9"/><baseType><INT/></baseType></subrangeSigned>')
    path = project(tmp_path, [], [('y', 'INT'), ('z', 'REAL')], [
        invar(1, 'y', 10, 10), block(3, 'MOVE', [('IN', 1)], ['OUT'], 60, 10),
        outvar(4, 'y', (3, 'OUT'), 120, 10), invar(5, '2', 10, 90),
        on_pin(block(6, 'MOVE', [('IN', 5)], ['OUT'], 60, 90), 'OUT', 'z')])
    edit(path, '<type><INT/></type>', '<type>%s</type>' % limits)
    p = load_program(path)
    assert {v.name: v.type for v in p.pou('main').vars if v.name.startswith('_TMP')} == {
        '_TMP_MOVE3_OUT': 'INT', '_TMP_MOVE6_OUT': 'REAL'}


def test_a_function_with_a_subrange_as_result(tmp_path):
    path = project(tmp_path, [], [('y', 'REAL')], [
        block(3, 'Level', [], ['OUT'], 60, 10), outvar(4, 'y', (3, 'OUT'), 120, 10)])
    edit(path, '</pous>', '<pou name="Level" pouType="function"><interface><returnType><subrangeSigned>'
         '<range lower="0" upper="9"/><baseType><INT/></baseType></subrangeSigned></returnType></interface>'
         '<body>%s</body></pou></pous>' % st('Level := 4;'))
    p = load_program(path)
    assert p.pou('main').var('_TMP_Level3_OUT').type == p.pou('Level').return_type == 'INT'


def test_an_action_and_a_condition_with_the_same_numbers(tmp_path):
    net = '<LD>%s</LD>' % ''.join([rail(1), contact(2, 'a', 1, 50, 20, edge='rising'),
                                   coil(3, 'Go', 2, 200, 20)])
    path = chart(tmp_path, '<condition><reference name="Go"/></condition>',
                 RUN % (wire(3), '<reference name="Edge"/>'),
                 '<transitions><transition name="Go"><body>%s</body></transition></transitions>' % net
                 + ACTION_XML % ('Edge', net.replace('Go', 'a')))
    text = plcopen_to_st(path)[0]
    assert '_LD_R_TRIG_Go_2 : R_TRIG' in text and '_LD_R_TRIG_Edge_2 : R_TRIG' in text


def test_pins_in_another_order(tmp_path):
    """The names of the pins count, not their order in the file."""
    path = project(tmp_path, [('a', 'INT'), ('b', 'INT')], [('y', 'INT')], [
        invar(1, 'a', 10, 10), invar(2, 'b', 10, 40),
        block(3, 'SUB', [('IN2', 2), ('IN1', 1)], ['OUT'], 60, 10), outvar(4, 'y', (3, 'OUT'), 120, 10)])
    assert run(path, [{'a': 10, 'b': 3}])[0].values['MAIN.Y'] == 7


# ------------------------------------------ calls that the analysis does not follow
@pytest.mark.parametrize('call', ['THIS^.Step();', 'main.Step();', 'Main.STEP();'])
def test_an_action_called_through_its_program(call):
    p = program('Step();\n%s\nACTION Step:\nn := n + 1;\nEND_ACTION' % call, ACTION_VARS)
    assert not p.warnings and values(p, [{}], 'n') == [(2,)]


def test_a_block_with_the_name_of_an_action_of_another_program():
    p = program('ACTION Step:\nn := 1;\nEND_ACTION', ACTION_VARS,
                'PROGRAM two\nVAR step : TON; END_VAR\nstep();\nEND_PROGRAM')
    assert len(p.omitted) == 1 and 'not called' in p.omitted[0]


def test_a_long_action_called_once():
    long = 'n := n + 1;\n' * (MAX_ACTION_STATEMENTS + 1)
    assert not program('Step();\nACTION Step:\n%sEND_ACTION' % long, ACTION_VARS).omitted


def test_an_action_with_the_name_of_a_function():
    p = program('Move();\ny := MOVE(4) + n;\nACTION Move:\nn := n + 1;\nEND_ACTION', ACTION_VARS
                + ' VAR y : INT; END_VAR', 'PROGRAM two\nVAR a : INT; move : TON; END_VAR\na := move(a);\nmove();\n'
                'END_PROGRAM')
    assert not p.omitted and values(p, [{}], 'y') == [(5,)]


@pytest.mark.parametrize('call', ['Step(EN := TRUE);', 'n := Step();', 'IF Step() THEN n := 2; END_IF;',
                                  'n := 1 + Step(go);'])
def test_another_call_of_an_action_is_reported(call):
    p = program('Step();\n%s\nACTION Step:\nn := n + 1;\nEND_ACTION' % call, ACTION_VARS)
    assert len(p.omitted) == 1 and 'Step() of an action' in p.omitted[0]


BLOCK_WITH_ACTION = """
FUNCTION_BLOCK motor
VAR n : INT; %s END_VAR
Hang();
ACTION Hang:
n := 1;
END_ACTION
END_FUNCTION_BLOCK
FUNCTION_BLOCK plant
VAR_OUTPUT m : motor; END_VAR
m();
END_FUNCTION_BLOCK
"""


def test_an_action_called_from_another_program():
    decls = 'VAR f : motor; p : plant; fs : ARRAY[0..1] OF motor; hang : TON; END_VAR'
    for call in ('f.Hang();', 'p.m.Hang();', 'fs[1].Hang();'):
        p = program(call, decls, BLOCK_WITH_ACTION % '')
        assert len(p.omitted) == 1 and call[:-1] in p.omitted[0], call
    # a standard block with the name of an action
    assert not program('hang(IN := TRUE);', decls, BLOCK_WITH_ACTION % '').omitted
    src = BLOCK_WITH_ACTION.replace('Hang();\nA', 'A').replace('ACTION Hang:\nn := 1;\nEND_ACTION\n', '')
    other = '\nPROGRAM p2\nHang();\nACTION Hang:\n;\nEND_ACTION\nEND_PROGRAM'
    assert not program('f.hang(IN := TRUE);', decls, src % 'hang : TON;' + other).omitted


def test_actions_that_call_each_other_in_a_chain():
    def chain(n):
        return program('A0();\n' + '\n'.join('ACTION A%d: A%d(); END_ACTION' % (i, i + 1) for i in range(n))
                       + '\nACTION A%d: n := 1; END_ACTION' % n, ACTION_VARS)
    p = chain(20)
    assert not p.omitted and values(p, [{}], 'n') == [(1,)]
    assert [w for w in chain(1500).omitted if 'too many' in w]
    two = program('A();\nACTION A: B(); END_ACTION\nACTION B: IF go THEN A(); END_IF; END_ACTION', ACTION_VARS)
    assert len(two.omitted) == 1 and 'itself' in two.omitted[0]


def test_a_bomb_behind_a_condition_in_an_action_called_twice(backend):
    """The two copies of the action define the result in the same way."""
    p = program('Read();\nRead();\nIF hit THEN WHILE i < 4 DO i := i * 1; END_WHILE; END_IF;\nACTION Read:\n'
                '_TMP_EQ1_OUT := EQ(EN := TRUE, IN1 := code, IN2 := 75, ENO => _TMP_EQ1_ENO);\n'
                'hit := _TMP_EQ1_OUT;\nEND_ACTION', 'VAR_INPUT code : INT; END_VAR VAR i : INT; hit, '
                '_TMP_EQ1_OUT, _TMP_EQ1_ENO : BOOL; END_VAR')
    assert analyze('x', mode='guided', backend=backend, program=p).verdict == 'LLB'


def test_an_action_called_in_every_kind_of_statement():
    p = program('CASE n OF 1: ; ELSE Step(); END_CASE;\n__TRY i := 1; __CATCH(e) ; __FINALLY Step(); __ENDTRY;'
                '\nREPEAT Step(); UNTIL TRUE END_REPEAT;\nACTION Step:\nn := n + 2;\nEND_ACTION', ACTION_VARS)
    assert not p.omitted and values(p, [{}], 'n') == [(6,)]


def test_an_action_in_a_transition_is_reported():
    p = program(CHART.replace(':= go', ':= Run()') % ('', ''), ACTION_VARS)
    assert [w for w in p.omitted if 'Run() of an action' in w]


# ------------------------------------------------------- pragmas and texts
@pytest.mark.parametrize('pragma', [
    '{ info /**/: while(1); }', '{ error /* */ (); }', "{warning 'x' ; y = 1;}", '{ info \\\n (); }',
    '{ break }', '{ goto out }', '{ asm nop }', '{ info->x = 1; }', '{ info ++; }', '{ info --; }',
    '{ info += 1; }', "{attribute 'a'; y = 1;}", '{flag && printf("x");}', '{flag, y = 5;}',
    '{error ? f() : 0;}', '{text * x = 5}', '{info, f()}'])
def test_code_hidden_in_a_pragma_is_reported(pragma):
    assert len(program('y := 1;\n%s\ny := 2;' % pragma).omitted) == 1


def test_a_pragma_with_a_text_that_does_not_end():
    assert not program('y := 1;\n{info "%s}\ny := 2;' % ('a\\' * 20000)).omitted


@pytest.mark.parametrize('line', [
    "REGION Stato dell'impianto", 'REGION Livello (* alto', 'TITLE = Pompa d\'acqua', 'REGION [1] Init',
    'REGION (1) Init', "REGION - Motor's reset", 'REGION'])
def test_free_text_in_a_siemens_source(tmp_path, line):
    src = 'FUNCTION_BLOCK "Pump"\n%s\nVAR y : Int; END_VAR\nBEGIN\n%s\ny := 5;\nEND_REGION\nEND_FUNCTION_BLOCK\n'
    path = tmp_path / 'pump.scl'
    path.write_text(src % (('', line) if line[0] == 'R' else (line, 'REGION x')))
    p = load_program(str(path))
    assert not p.omitted and [str(s) for s in p.pous[0].body if s.line] and len(p.pous[0].body) == 1


@pytest.mark.parametrize('line', ['region := 0; n := 7;', 'n := region; n := 7;', 'IF region = 0 THEN n := 7; END_IF;',
                                  'IF TRUE AND\nregion + 1 = 1 THEN n := 7; END_IF;', '"Data".region := 3; n := 7;',
                                  'IF title = 0 THEN n := 7; END_IF;', 'REPEAT n := 7; UNTIL go OR\nregion END_REPEAT;',
                                  'IF go OR\ntitle = 0 THEN n := 7; END_IF;', 'n := 1; region := 2; n := 7;'])
@pytest.mark.parametrize('end', ['', 'REGION last\nEND_REGION\n'])
def test_names_of_a_siemens_source_that_can_be_words(line, end):
    p = parse_program('ORGANIZATION_BLOCK "main"\nVAR go : Bool; region, title : Int; n : Int; END_VAR\nBEGIN\n'
                      '%s\n%sEND_ORGANIZATION_BLOCK\n' % (line, end))
    read = {str(s) for s in walk_stmts(p.pous[0].body)}
    assert p.omitted or 'n := 7;' in read
    assert not p.warnings or '\ntitle' in line or line.startswith('"')


def test_region_and_title_can_be_names():
    p = program('region := 3;\ntitle := region + 1;', 'VAR region, title : INT; END_VAR')
    assert not p.warnings and values(p, [{}], 'title') == [(4,)]


@pytest.mark.parametrize('body', [
    'IF go THEN\nREGION Motor\'s reset\ny := 2;\nEND_REGION\nEND_IF;',
    'CASE y OF\n0:\nREGION Motor\'s reset\ny := 2;\nEND_REGION\nEND_CASE;',
    'REPEAT\nREGION Motor\'s reset\ny := 2;\nEND_REGION\nUNTIL TRUE END_REPEAT;'])
def test_a_region_inside_a_statement(body):
    p = parse_program('ORGANIZATION_BLOCK "m"\nVAR go : Bool := TRUE; y : Int; END_VAR\nBEGIN\n%s\n'
                      'END_ORGANIZATION_BLOCK' % body)
    assert not p.warnings and [r.values['M.Y'] for r in simulate(p, [{}])] == [2]


def test_a_variable_added_after_a_search():
    p = program('y := 1;', 'VAR y : INT; END_VAR', 'VAR_GLOBAL g : INT; END_VAR')
    pou = p.pous[0]
    assert pou.var('Y') is pou.vars[0] and pou.var('z') is None and pou.var('') is None
    assert p.shared_var('G') is p.global_vars[0] and p.shared_var('h') is None
    pou.vars.append(VarDecl('z', 'INT', 'Local'))
    p.global_vars.append(VarDecl('h', 'INT', 'Global'))
    assert pou.var('Z') is pou.vars[1] and p.shared_var('H') is p.global_vars[1]


def test_a_byte_order_mark(tmp_path):
    path = tmp_path / 'p.st'
    path.write_bytes(b'\xef\xbb\xbfPROGRAM main\nVAR y : INT; END_VAR\ny := 5;\nEND_PROGRAM\n')
    p = load_program(str(path))
    assert not p.warnings and values(p, [{}], 'y') == [(5,)]


# ------------------------------------------------------------ declarations
def test_types_written_in_a_declaration():
    p = program('y := 1;', 'VAR s : STRUCT a : INT; y : BOOL; END_STRUCT; e : (stop, run := 4) := run; '
                'q : POINTER TO INT; r : REF_TO main; t : REFERENCE TO ARRAY[0..1] OF INT; y : INT; END_VAR')
    assert not p.omitted and [v.name for v in p.pous[0].vars] == ['s', 'e', 'q', 'r', 't', 'y']
    assert values(p, [{}], 'y') == [(1,)]


def test_a_member_can_have_the_name_of_a_section():
    p = parse_program('TYPE t : STRUCT Program : Int; Function : Int; END_STRUCT; END_TYPE\nDATA_BLOCK db\n'
                      'STRUCT Configuration : Int; END_STRUCT\nBEGIN\nEND_DATA_BLOCK\n'
                      'PROGRAM main\nVAR y : INT; END_VAR\ny := 5;\nEND_PROGRAM')
    assert not p.omitted and values(p, [{}], 'y') == [(5,)]


def test_a_declaration_that_cannot_be_read_is_reported():
    p = program('y := 1;', 'VAR s : Level(ch := 1); y : INT; END_VAR')
    assert len(p.omitted) == 1 and values(p, [{}], 'y') == [(1,)]
    p = parse_program('FUNCTION_BLOCK "b"\nCONST a := 1;\nBEGIN\nEND_FUNCTION_BLOCK\n')
    assert [w for w in p.omitted if 'END_CONST' in w or 'BEGIN' in w]


def test_two_pous_with_one_name():
    p = program('y := 1;', after='PROGRAM Main\n;\nEND_PROGRAM')
    assert len(p.omitted) == 1 and 'PROGRAM Main has the name of another POU' in p.omitted[0]


@pytest.mark.parametrize('text,what', [
    ('TYPE t : STRUCT a : INT; END_STRUCT;', 'END_TYPE'), ('CONFIGURATION c\nRESOURCE r ON PLC', 'END_CONF'),
    ('DATA_BLOCK db\nSTRUCT a : INT; END_STRUCT', 'END_DATA_BLOCK')])
def test_a_missing_end_does_not_hide_the_code(text, what):
    p = parse_program(text + '\nPROGRAM main\nVAR y : INT; END_VAR\ny := 5;\nEND_PROGRAM')
    assert [w for w in p.omitted if what in w] and values(p, [{}], 'y') == [(5,)]
    p = parse_program('TYPE t : INT;\nVAR_GLOBAL g : INT; END_VAR\n' + MAIN_PROGRAM)
    assert len(p.omitted) == 1 and [v.name for v in p.shared_vars()] == ['g']


def test_the_lines_after_a_pragma_of_several_lines():
    p = program("{attribute 'a'\n'b'\n}\ny := 1;")
    assert p.pous[0].body[0].line == 6


def test_globals_of_a_resource():
    p = parse_program('CONFIGURATION c\nVAR_GLOBAL a : INT; END_VAR\nRESOURCE r ON PLC\nVAR_GLOBAL CONSTANT b : '
                      'INT := 3; END_VAR\nPROGRAM p1 : main;\nEND_RESOURCE\nEND_CONFIGURATION\n' + MAIN_PROGRAM)
    assert [(v.name, v.constant) for v in p.shared_vars()] == [('a', False), ('b', True)]


# ------------------------------------------------------- PLCopen projects
def test_two_elements_with_one_number_are_reported(tmp_path):
    p = load_program(project(tmp_path, [('a', 'BOOL')], [('y', 'BOOL'), ('z', 'BOOL')], [
        rail(1), contact(2, 'a', 1, 50, 20), coil(3, 'y', 2, 200, 20), coil(3, 'z', 1, 200, 60)]))
    assert [w for w in p.omitted if 'localId 3' in w]


@pytest.mark.parametrize('element,lost', [
    ('<inVariable><position x="1" y="1"/></inVariable>', True), ('<network/>', True),
    ('<documentation/>', False), ('<addData/>', False)])
def test_an_element_without_a_number(tmp_path, element, lost):
    p = load_program(project(tmp_path, [('a', 'BOOL')], [('y', 'BOOL')], [
        rail(1), contact(2, 'a', 1, 50, 20), coil(3, 'y', 2, 200, 20), element]))
    assert len(p.omitted) == lost


def test_two_elements_of_a_chart_with_one_number(tmp_path):
    run_n = RUN % (wire(3), '<inline name="">%s</inline>' % st('n := n + 1;'))
    p = load_program(chart(tmp_path, INLINE % ('', st('a')), run_n + run_n))
    assert len(p.omitted) == 1 and 'localId 6' in p.omitted[0]


def test_code_next_to_the_name_of_an_action(tmp_path):
    both = RUN % (wire(3), '<reference name="Add"/><inline name="">%s</inline>' % st('n := 9;'))
    p = load_program(chart(tmp_path, INLINE % ('', st('a')), both, ACTION_XML % ('Add', st('n := 1;'))))
    assert len(p.omitted) == 1 and 'next to the action Add' in p.omitted[0]


def test_a_statement_before_a_condition_calls_an_action(tmp_path):
    path = chart(tmp_path, INLINE % ('', st('Add(); := a;')), '', ACTION_XML % ('Add', st('n := n + 1;')))
    p = load_program(path)
    assert not p.omitted and values(p, [{}, {}], 'n') == [(1,), (2,)]


def test_a_block_in_the_condition_of_a_chart_is_used(tmp_path):
    gt = block(8, 'GT', [('IN1', 9), ('IN2', 10)], ['OUT'], 5, 5)
    path = chart(tmp_path, '<condition>%s</condition>' % wire(8), gt + invar(9, 'n', 1, 1) + invar(10, '5', 1, 9))
    assert not load_program(path).omitted


@pytest.mark.parametrize('more', [
    '<step name="S2"><position x="1" y="1"/></step>',
    '<macroStep localId="9" name="M"><position x="1" y="1"/></macroStep>'])
def test_an_element_that_a_chart_loses(tmp_path, more):
    assert load_program(chart(tmp_path, INLINE % ('', st('a')), more)).omitted


@pytest.mark.parametrize('data', [
    '<CFC><block localId="1" typeName="Hang"/></CFC>', '<LD>%s</LD>' % rail(1),
    '<pou xmlns="http://other" name="x"><body><FBD><inVariable/></FBD></body></pou>'])
def test_code_next_to_an_empty_body_is_reported(tmp_path, data):
    """CODESYS writes a CFC in the addData of an empty ST body."""
    extra = '<addData><data name="v/cfc">%s</data></addData>' % data
    p = load_program(st_body(project(tmp_path, [], [('y', 'INT')], []), '<ST/>' + extra))
    assert [w for w in p.omitted if 'addData' in w]


def test_the_lists_of_globals_of_the_editor_are_reported(tmp_path):
    path = st_body(project(tmp_path, [], [('y', 'INT')], []), st('y := 1;'))
    edit(path, '</project>', '<addData><data name="http://v/globalvars" handleUnknown="implementation"><globalVars '
         'name="GVL"><variable name="v" address="%IW0"><type><INT/></type></variable></globalVars></data><data '
         'name="http://v/globalvars"><globalVars name="Empty"/></data></addData></project>')
    p = load_program(path)
    assert len(p.omitted) == 1 and 'variables of GVL' in p.omitted[0]


def test_a_block_that_extends_another_one_is_reported(tmp_path):
    path = st_body(project(tmp_path, [], [('y', 'INT')], []), st('SUPER^();\ny := 1;'))
    edit(path, '</interface>', '</interface><addData><data name="http://v/pouinheritance"><Inheritance>'
         '<Extends>base</Extends></Inheritance></data></addData>')
    p = load_program(path)
    assert [w for w in p.omitted if 'has from base' in w] and [w for w in p.omitted if 'SUPER^()' in w]


def test_a_wire_from_an_in_out_pin_of_a_function(tmp_path):
    path = project(tmp_path, [], [('y', 'INT')], [
        block(3, 'F', [], ['OUT'], 60, 10).replace(
            '<inOutVariables/>', '<inOutVariables><variable formalParameter="v"><connectionPointOut/></variable>'
            '</inOutVariables>'), outvar(4, 'y', (3, 'v'), 120, 10)])
    assert [w for w in load_program(path).omitted if 'pin v of the function F' in w]


def test_a_negated_input_pin(tmp_path, timer):
    pin = timer.replace('formalParameter="IN"', 'formalParameter="IN" negated="true"')
    assert body_lines(timer_project(tmp_path, pin))[0] == 't(IN := NOT(a), PT := T#20ms);'


def test_the_type_of_a_copied_text(tmp_path):
    path = project(tmp_path, [], [('s', 'INT')], [invar(1, 's', 10, 10), block(3, 'MOVE', [('IN', 1)], ['OUT'], 60, 10)])
    edit(path, '<type><INT/></type>', '<type><string length="8"/></type>')
    assert '_TMP_MOVE3_OUT : STRING' in plcopen_to_st(path)[0]


def test_texts_in_an_array_and_in_a_structure(tmp_path):
    path = st_body(project(tmp_path, [], [('y', 'INT'), ('s', 'INT'), ('t', 'INT')], []), st('y := 5;'))
    edit(path, '<variable name="s"><type><INT/></type>', '<variable name="s"><type><array><dimension lower="0" '
         'upper="1"/><baseType><string/></baseType></array></type><initialValue><arrayValue><value><simpleValue '
         'value=":("/></value><value><simpleValue value="b"/></value></arrayValue></initialValue>')
    edit(path, '<variable name="t"><type><INT/></type>', '<variable name="t"><type><derived name="Rec"/></type>'
         '<initialValue><structValue><value member="a"><simpleValue value="x;y"/></value><value member="b">'
         '<simpleValue value="K + 1"/></value><value member="c"><simpleValue value="1) + (2"/></value>'
         '</structValue></initialValue>')
    text = plcopen_to_st(path)[0]
    assert "[':(', 'b']" in text and "(a := 'x;y', b := K + 1, c := '1) + (2')" in text
    assert values(load_program(path), [{}], 'y') == [(5,)]


@pytest.mark.parametrize('text,expected', [
    ("(* a; b *) a", [(0,), (1,)]), ('a (* ; *);', [(0,), (1,)]), ("s = 'x;y' OR a;", None),
    ('n := n + 1; // one; two\n := a;', [(1,), (3,)])])
def test_a_semicolon_in_a_comment_of_a_condition(tmp_path, text, expected):
    path = chart(tmp_path, INLINE % ('', st(text)), RUN % (
        wire(3), '<inline name="">%s</inline>' % st('n := n + 1;')))
    p = load_program(path)
    assert not p.omitted
    if expected:
        assert values(p, [{}, {'a': True}], 'n') == expected


def in_out(tmp_path, attributes='', name='v'):
    """A block that is always enabled, with y on the pin ``name`` of its VAR_IN_OUT."""
    call = block(3, 'Next', [('EN', 1)], ['ENO'], 60, 10, 'n1').replace(
        '<inOutVariables/>', '<inOutVariables><variable formalParameter="%s"%s>%s</variable></inOutVariables>'
        % (name, attributes, '<connectionPointIn><connection refLocalId="2"/></connectionPointIn>'
           '<connectionPointOut/>'))
    path = project(tmp_path, [('a', 'BOOL')], [('y', 'INT'), ('n1', 'INT')], [
        rail(1), '<inOutVariable localId="2"><position x="1" y="1"/><connectionPointOut/><expression>y'
        '</expression></inOutVariable>', call])
    edit(path, '<variable name="n1"><type><INT/>', '<variable name="n1"><type><derived name="Next"/>')
    edit(path, '<pous>', '<pous>' + SWAP % ('Next', 'functionBlock', '', IN_OUT, st('v := v + p + 3;')))
    return load_program(path)


def test_an_in_out_pin_without_a_name(tmp_path):
    p = in_out(tmp_path, name='')
    assert str(p.pou('main').body[0]) == 'n1(EN := TRUE, V := y);'


def test_a_negated_in_out_pin_is_reported(tmp_path):
    assert not in_out(tmp_path).omitted
    for attributes in (' negated="true"', ' edge="rising"', ' storage="set"'):
        assert [w for w in in_out(tmp_path, attributes).omitted if 'in-out' in w]


def test_positions_that_are_not_numbers(tmp_path):
    path = project(tmp_path, [('a', 'BOOL')], [('y', 'BOOL')], [
        rail(1), contact(2, 'a', 1, 50, 20), coil(3, 'y', 2, 200, 20)])
    edit(path, '<position x="50" y="20"/>', '<position x="50,5" y="top" />')
    assert body_lines(path) == ['y := a;'] and not load_program(path).omitted


def test_an_encoding_that_does_not_exist(tmp_path):
    path = tmp_path / 'plc.xml'
    path.write_text('<?xml version="1.0" encoding="nothing"?><project/>')
    with pytest.raises(PLCopenError):
        load_program(str(path))
    (tmp_path / 'p.st').write_text('PROGRAM main\n;\nEND_PROGRAM')
    assert not load_program(str(tmp_path / 'p.st')).omitted
