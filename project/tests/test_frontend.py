from plc_defuser.st import parse_program, parse_expression
from plc_defuser.st import ast as A
from plc_defuser.st.lexer import parse_time_literal

from programs import LOOP_BOMB, TRY_BOMB


def test_parse_pous_and_config():
    p = parse_program(LOOP_BOMB)
    assert [x.name for x in p.pous] == ['LE_0', 'main']
    assert p.pou('le_0').kind == 'FUNCTION_BLOCK'
    assert [r.name for r in p.root_programs()] == ['main']
    fb = p.pou('LE_0')
    assert [v.name for v in fb.inputs] == ['IN1', 'IN2']
    assert isinstance(fb.body[-1], A.If)
    loop = fb.body[-1].branches[0][1][0]
    assert isinstance(loop, A.While)


def test_parse_try():
    p = parse_program(TRY_BOMB)
    t = p.pou('DIV_0').body[0]
    assert isinstance(t, A.Try)
    assert t.catch_var == 'exc'
    assert isinstance(t.catch_body[1], A.While)


def test_expression_and_negation():
    from plc_defuser.st.exprutil import negate, simplify, conj, disj
    e = parse_expression('IN1 <= IN2')
    assert str(negate(e)) == 'IN1 > IN2'
    a = parse_expression('IN1 = 20')
    pc = disj(conj(a, e), conj(a, negate(e)))
    assert str(simplify(pc)) == 'IN1 = 20'


def test_time_literals():
    assert parse_time_literal('10s') == 10000
    assert parse_time_literal('1m30s') == 90000


def test_parser_recovery():
    # truncated POU keyword and ': =' (non-standard spellings accepted with a warning)
    src = """UNCTION_BLOCK F
  VAR_INPUT IN1 : INT; END_VAR
  VAR_OUTPUT OUT : INT; END_VAR
  OUT : = IN1;
END_FUNCTION_BLOCK"""
    p = parse_program(src)
    assert p.pou('F') is not None
    assert isinstance(p.pou('F').body[0], A.Assign)


def test_comments_do_not_nest_and_unknown_characters_are_skipped():
    # matiec, as OpenPLC runs it, ends a comment at the first *)
    p = parse_program("""PROGRAM main
VAR x : INT; t : INT; r : INT (0..100); END_VAR
(* see (*x *) x := 2;
t := 2²;
r := 3;
END_PROGRAM""")
    assert [A.stmt_to_str(s) for s in p.pous[0].body] == ['x := 2;', 'r := 3;']
    assert [v.type for v in p.pous[0].vars] == ['INT', 'INT', 'INT']
    assert len(p.warnings) == 1 and '²' in p.warnings[0]
