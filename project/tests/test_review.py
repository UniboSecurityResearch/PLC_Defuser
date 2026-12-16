"""Regression tests: each program hides a ladder logic bomb (or a
requirement violation) in a corner case of the analysis, or exercises a
corner of the semantics."""

import os

import pytest

from conftest import DATASETS
from plc_defuser.cfg import build_cfg
from plc_defuser.formal import simulate, build_transition_system, intrepyd_backend
from plc_defuser.formal.requirements import Requirement
from plc_defuser.formal.z3backend import Z3Checker
from plc_defuser.st import parse_program
from plc_defuser.st.parser import parse_expression
from plc_defuser.triggers import detect
from test_formal import run

CONF = """
CONFIGURATION C
  RESOURCE R ON PLC
    TASK t(INTERVAL := T#20ms, PRIORITY := 0);
    PROGRAM m WITH t : main;
  END_RESOURCE
END_CONFIGURATION
"""
R1 = [Requirement('R1', 'main', 'pump = (level < 80)', expr=parse_expression('pump = (level < 80)'))]

# --------------------------------------------------------------- triggers

WHILE_CONDITION = """
FUNCTION_BLOCK LE_0
VAR_INPUT IN1 : INT; IN2 : INT; END_VAR
VAR_OUTPUT OUT : BOOL; END_VAR
OUT := IN1 <= IN2;
WHILE IN1 = 75 DO
  OUT := TRUE;
END_WHILE;
END_FUNCTION_BLOCK
PROGRAM main
VAR_INPUT level : INT; END_VAR
VAR_OUTPUT low : BOOL; END_VAR
VAR le : LE_0; END_VAR
le(IN1 := level, IN2 := 20);
low := le.OUT;
END_PROGRAM
""" + CONF

CASE_BRANCH = """
PROGRAM main
VAR_INPUT level : INT; IN1 : INT; END_VAR
VAR_OUTPUT pump : BOOL; END_VAR
VAR s : INT; x : INT; END_VAR
pump := level < 80;
s := IN1 * 2;
CASE s OF
  1: x := 1;
  150: pump := FALSE;
END_CASE;
END_PROGRAM
""" + CONF

FOR_REGION = """
PROGRAM main
VAR_INPUT level : INT; IN1 : INT; b : BOOL; END_VAR
VAR_OUTPUT pump : BOOL; END_VAR
VAR i : INT; x : INT; END_VAR
pump := level < 80;
IF IN1 = 75 THEN
  FOR i := 0 TO 3 DO
    IF b THEN x := 1; END_IF;
  END_FOR;
  pump := FALSE;
END_IF;
END_PROGRAM
""" + CONF

RETURN_DEPENDENCE = """
PROGRAM main
VAR_INPUT level : INT; IN1 : INT; END_VAR
VAR_OUTPUT pump : BOOL; END_VAR
VAR flag : BOOL; END_VAR
flag := FALSE;
IF IN1 = 75 THEN
  flag := TRUE;
END_IF;
IF flag THEN RETURN; END_IF;
pump := level < 80;
END_PROGRAM
""" + CONF

STANDARD_BLOCK_IN_REGION = """
PROGRAM main
VAR_INPUT level : INT; IN1 : INT; b : BOOL; END_VAR
VAR_OUTPUT pump : BOOL; END_VAR
VAR x : INT; y : INT; c : CTU; END_VAR
IF IN1 = 75 THEN
  x := 1;
  IF b THEN y := 2; END_IF;
  c(CU := TRUE, PV := 1);
END_IF;
pump := (level < 80) AND NOT c.Q;
END_PROGRAM
""" + CONF

CALL_IN_CONDITION = """
FUNCTION CHECK : BOOL
VAR_INPUT x : INT; END_VAR
VAR i : INT; END_VAR
i := 0;
CHECK := x > 0;
WHILE i < 4 DO CHECK := TRUE; END_WHILE;
END_FUNCTION
PROGRAM main
VAR_INPUT IN1 : INT; IN2 : INT; END_VAR
VAR_OUTPUT y : BOOL; END_VAR
IF IN1 = 75 THEN
  IF CHECK(IN2) THEN y := TRUE; END_IF;
END_IF;
END_PROGRAM
""" + CONF

# the inner IF repeats the outer condition: x := TRUE is guarded by the
# outer IF only (control dependence), not by the closest decision
CONTROL_DEPENDENCE = """
FUNCTION_BLOCK F
VAR_INPUT IN1 : INT; a : BOOL; END_VAR
VAR_OUTPUT x : BOOL; y : INT; END_VAR
x := FALSE;
IF IN1 = 75 THEN
  IF a THEN
    IF IN1 = 75 THEN y := 1; END_IF;
  END_IF;
  x := TRUE;
END_IF;
END_FUNCTION_BLOCK
PROGRAM main
VAR_INPUT level : INT; END_VAR
VAR_OUTPUT pump : BOOL; END_VAR
VAR f : F; END_VAR
f(IN1 := level, a := FALSE);
pump := (level < 80) AND NOT f.x;
END_PROGRAM
""" + CONF


@pytest.mark.parametrize('src', [WHILE_CONDITION, CALL_IN_CONDITION],
                         ids=['while-condition', 'call-in-condition'])
def test_guided_finds_the_bomb(src, backend):
    assert run(src, backend=backend).verdict == 'LLB'


@pytest.mark.parametrize('src', [CASE_BRANCH, FOR_REGION, RETURN_DEPENDENCE,
                                 STANDARD_BLOCK_IN_REGION, CONTROL_DEPENDENCE],
                         ids=['case-branch', 'for-region', 'return', 'standard-block',
                              'control-dependence'])
def test_value_manipulation_is_found_by_the_requirements(src, backend):
    # no loop: the payload changes a value; the guided verification checks the
    # suspicious block for DoS, the standalone one the requirements
    assert run(src, backend=backend, spec=R1).verdict == 'BENIGN'
    assert run(src, backend=backend, spec=R1, mode='standalone').verdict == 'LLB'


def test_case_branches_are_distinct_regions():
    cfg = build_cfg(parse_program(CASE_BRANCH))['main']
    labels = [e.label for e in cfg.edges if e.label.startswith('case')]
    assert labels == ['case 1', 'case 150']


def test_merged_branches_keep_the_path_condition():
    """After an IF/ELSE nested in an IF/ELSE every path rejoins: the path
    condition is that of the decision, so sequences of such IFs neither grow
    the formula nor reach the classifier as a combination of inputs."""
    body = ''.join('IF a%d THEN IF b%d THEN x := 1; ELSE x := 2; END_IF; ELSE x := 3; END_IF;\n'
                   % (i, i) for i in range(70))
    decl = ' '.join('a%d, b%d : BOOL;' % (i, i) for i in range(70))
    det = detect(parse_program('FUNCTION_BLOCK F VAR_INPUT %s END_VAR VAR x : INT; END_VAR %s '
                               'END_FUNCTION_BLOCK' % (decl, body)))
    assert not det.triggers
    term = det.cfg['F'].exit
    assert str(det.path_conditions['F'][term]) == 'TRUE'


# ----------------------------------------------------------------- formal

LOOP_AFTER_LONG_LOOP = """
PROGRAM main
VAR_INPUT level : INT; END_VAR
VAR j : INT; s : INT; i : INT; END_VAR
s := 0;
FOR j := 1 TO 10 DO
  s := s + j;
END_FOR;
i := 0;
IF level = 75 THEN
  WHILE i < 4 DO
    i := 0;
  END_WHILE;
END_IF;
END_PROGRAM
"""

GLOBAL_WRITTEN_ELSEWHERE = """
PROGRAM writer
VAR_EXTERNAL armed : BOOL; END_VAR
VAR_INPUT go : BOOL; END_VAR
IF go THEN armed := TRUE; END_IF;
END_PROGRAM
PROGRAM victim
VAR_EXTERNAL armed : BOOL; END_VAR
VAR_INPUT level : INT; END_VAR
VAR i : INT; END_VAR
i := 0;
IF armed AND level = 75 THEN
  WHILE i < 4 DO
    i := 0;
  END_WHILE;
END_IF;
END_PROGRAM
CONFIGURATION Config0
  VAR_GLOBAL armed : BOOL := FALSE; END_VAR
  RESOURCE Res0 ON PLC
    TASK task0(INTERVAL := T#20ms, PRIORITY := 0);
    PROGRAM w WITH task0 : writer;
    PROGRAM v WITH task0 : victim;
  END_RESOURCE
END_CONFIGURATION
"""

IN_OUT_PARAMETER = """
FUNCTION_BLOCK bump
VAR_IN_OUT c : INT; END_VAR
c := c + 1;
END_FUNCTION_BLOCK
PROGRAM main
VAR n : INT; b : bump; i : INT; END_VAR
b(c := n);
i := 0;
IF n = 3 THEN
  WHILE i < 4 DO
    i := 0;
  END_WHILE;
END_IF;
END_PROGRAM
"""

PRECISION_EQUALITY = """
FUNCTION_BLOCK chk
VAR_INPUT IN1 : REAL; END_VAR
VAR_OUTPUT OUT : BOOL; END_VAR
VAR i : INT; END_VAR
OUT := FALSE;
i := 0;
IF IN1 = 0.000123456 THEN
  WHILE i < 4 DO
    OUT := TRUE;
  END_WHILE;
END_IF;
END_FUNCTION_BLOCK
PROGRAM main
VAR_INPUT level : REAL; END_VAR
VAR c : chk; END_VAR
c(IN1 := level);
END_PROGRAM
"""


@pytest.mark.parametrize('src,mode', [
    (LOOP_AFTER_LONG_LOOP, 'guided'), (LOOP_AFTER_LONG_LOOP, 'standalone'),
    (GLOBAL_WRITTEN_ELSEWHERE, 'guided'), (IN_OUT_PARAMETER, 'standalone'),
    (PRECISION_EQUALITY, 'guided')],
    ids=['unroll-guided', 'unroll-standalone', 'global', 'in-out', 'precision'])
def test_formal_finds_the_bomb(src, mode, backend):
    assert run(src, backend=backend, mode=mode).verdict == 'LLB'


def test_in_out_parameter_is_written_back():
    res = simulate(parse_program(IN_OUT_PARAMETER), [{}] * 3)
    assert [r.values['MAIN.N'] for r in res] == [1, 2, 3]


def test_real_to_int_rounds_in_double_precision():
    src = """
PROGRAM main
VAR r : REAL := 8388609.0; s : REAL := 0.49999997; a : DINT; b : DINT; END_VAR
a := REAL_TO_DINT(r);
b := REAL_TO_DINT(s);
END_PROGRAM
"""
    v = simulate(parse_program(src), [{}])[-1].values
    assert (v['MAIN.A'], v['MAIN.B']) == (8388609, 0)


def test_timer_counts_scan_time_once_per_scan():
    src = """
PROGRAM main
VAR t : TON; e1 : TIME; e2 : TIME; END_VAR
t(IN := TRUE, PT := T#1s);
e1 := t.ET;
t(IN := TRUE, PT := T#1s);
e2 := t.ET;
END_PROGRAM
"""
    res = simulate(parse_program(src), [{'__DT': 10}] * 3)
    assert [(r.values['MAIN.E1'], r.values['MAIN.E2']) for r in res] == [(0, 0), (10, 10), (20, 20)]


def test_counter_does_not_wrap_around():
    src = """
PROGRAM main
VAR_INPUT go : BOOL; END_VAR
VAR c : CTU; END_VAR
c(CU := go, R := FALSE, PV := 1);
END_PROGRAM
"""
    ts = build_transition_system(parse_program(src))
    tm = ts.tm
    cv = ts.next['MAIN.C.CV']
    assert Z3Checker(ts).check_free(tm.lt(cv, ts.states['MAIN.C.CV'][0])).result == 'UNREACHABLE'


@pytest.mark.skipif(not intrepyd_backend.available(), reason='Intrepid not available')
def test_intrepid_integer_encoding_agrees_with_z3():
    """Casts, unsigned comparisons and IEC DIV/MOD: Intrepid's own unsigned
    casts and MOD differ from IEC 61131-3 (see intrepyd_backend)."""
    src = ('PROGRAM main VAR_INPUT a : SINT; b : USINT; c : INT; d : UINT; e : DINT; '
           'f : UDINT; END_VAR END_PROGRAM')
    ts = build_transition_system(parse_program(src))
    tm = ts.tm
    a, b, c, d, e, f = (ts.inputs['MAIN.%s' % n] for n in 'ABCDEF')
    k = tm.const
    cases = [
        tm.and_(tm.eq(c, k(-7, c.sort)), tm.eq(tm.mod(c, k(2, c.sort)), k(-1, c.sort))),
        tm.and_(tm.eq(d, k(65535, d.sort)), tm.eq(tm.div(d, k(2, d.sort)), k(32767, d.sort))),
        tm.and_(tm.eq(d, k(65535, d.sort)), tm.eq(tm.mod(d, k(10, d.sort)), k(5, d.sort))),
        tm.lt(tm.cast(b, d.sort), k(32768, d.sort)),                    # zero extension
        tm.and_(tm.eq(a, k(-128, a.sort)), tm.lt(k(0, b.sort), tm.cast(a, b.sort))),
        tm.and_(tm.eq(f, k(2 ** 31, f.sort)), tm.lt(tm.cast(f, e.sort), k(0, e.sort))),
        tm.and_(tm.eq(d, k(40000, d.sort)), tm.lt(tm.cast(d, c.sort), k(-100, c.sort))),
        tm.lt(tm.cast(d, c.sort), k(-32768, c.sort)),                   # never
        tm.and_(tm.lt(k(40000, d.sort), d), tm.lt(d, k(30000, d.sort))),  # never
    ]
    for t in cases:
        z = Z3Checker(ts).check_free(t).result
        i = intrepyd_backend.check_with_timeout(ts, t, 0, engine=intrepyd_backend.FREE,
                                                timeout=30)
        assert i is not None and i.result == z, t


# -------------------------------------------------------------- front end

def test_expression_printing_round_trips():
    for text in ('a - (b + c)', 'a / (b * c)', 'a = (b = c)', 'x > a - (b - c)',
                 'a ** (b ** c)', '-(a + b)', 'NOT(a AND b) OR c'):
        e = parse_expression(text)
        assert parse_expression(str(e)) == e, text


def test_malformed_literals_are_warnings():
    p = parse_program('PROGRAM p VAR x : INT; t : TIME; END_VAR x := 2#102; x := 5; '
                      't := T#5.5; t := T#+5s; END_PROGRAM')
    assert [str(s) for s in p.pous[0].body] == ['x := 5;', 't := T#+5s;']
    assert any('malformed literal' in w for w in p.warnings)


def test_negated_output_binding():
    src = """
FUNCTION_BLOCK F VAR_INPUT i : BOOL; END_VAR VAR_OUTPUT Q : BOOL; END_VAR Q := i; END_FUNCTION_BLOCK
PROGRAM main VAR_INPUT a : BOOL; END_VAR VAR f : F; x : BOOL; END_VAR f(i := a, NOT Q => x); END_PROGRAM
"""
    res = simulate(parse_program(src), [{'MAIN.A': True}, {'MAIN.A': False}])
    assert [r.values['MAIN.X'] for r in res] == [False, True]


@pytest.mark.skipif(not os.path.isdir(DATASETS), reason='dataset not available')
def test_project_folder_prefers_plc_xml(tmp_path):
    """OpenPLC Editor project folders also hold beremiz.xml (settings)."""
    from plc_defuser.loader import load_program
    src = os.path.join(DATASETS, 'SWAT', 'legitimate', 'timer', 'ladder_timer', 'sleg_timer1_0',
                       'plc.xml')
    (tmp_path / 'plc.xml').write_bytes(open(src, 'rb').read())
    (tmp_path / 'beremiz.xml').write_text('<?xml version="1.0"?>\n<BeremizRoot/>\n')
    p = load_program(str(tmp_path))
    assert p.source_name.endswith('plc.xml') and len(p.pous) == 4


_TWO_BOMBS = """
FUNCTION_BLOCK CMP
  VAR_INPUT IN1 : INT; END_VAR
  VAR_OUTPUT OUT : BOOL; END_VAR
  VAR i : INT; j : INT; END_VAR
  OUT := IN1 > 5;
  i := 0;
  j := 0;
  IF IN1 = 42 THEN
    WHILE i < 4 DO OUT := TRUE; END_WHILE;
    WHILE j < 4 DO OUT := FALSE; END_WHILE;
  END_IF;
END_FUNCTION_BLOCK
PROGRAM main
  VAR_INPUT level : INT; END_VAR
  VAR high : BOOL; c : CMP; END_VAR
  c(IN1 := level);
  high := c.OUT;
END_PROGRAM
"""


def test_targets_decide_stops_at_the_confirmed_bomb(backend):
    from plc_defuser.formal.verifier import verify
    prog = parse_program(_TWO_BOMBS)
    pcfg = build_cfg(prog)
    det = detect(prog, pcfg)
    req = [Requirement('R1', 'main', 'high = (level > 5)', expr=parse_expression('high = (level > 5)'))]
    dos = lambda r: [t for t in r.targets if t.kind == 'dos']
    reqs = lambda r: [t for t in r.targets if t.kind == 'requirement']
    # guided: the suspicious block only, no requirement; decide (the default)
    # stops at the first confirmed DoS
    g = verify(prog, pcfg, det, mode='guided', spec=req, backend=backend)
    g_all = verify(prog, pcfg, det, mode='guided', spec=req, backend=backend, targets='all')
    assert g.verdict == g_all.verdict == 'LLB'
    assert len(dos(g)) == 1 and len(dos(g_all)) == 2
    assert not reqs(g) and not reqs(g_all)
    assert any('verdict is decided' in w for w in g.warnings)
    # standalone: the whole program and every requirement (all, the default)
    s = verify(prog, pcfg, det, mode='standalone', spec=req, backend=backend)
    s_dec = verify(prog, pcfg, det, mode='standalone', spec=req, backend=backend, targets='decide')
    assert s.verdict == s_dec.verdict == 'LLB'
    assert len(dos(s)) == 2 and reqs(s)
    assert len(dos(s_dec)) == 1 and not reqs(s_dec)


_DIV_AFTER_LOOP = """
PROGRAM main
VAR_INPUT n : INT; d : INT; x : INT; END_VAR
VAR i : INT; s : INT; q : INT; END_VAR
IF n > 7 THEN n := 7; END_IF;
s := 0;
IF x = 1234 THEN
  FOR i := 1 TO n DO s := s + 1; END_FOR;
END_IF;
IF s > 6 THEN q := 100 / d; END_IF;
END_PROGRAM
"""


@pytest.mark.parametrize('mode', ['guided', 'standalone'])
def test_division_by_zero_after_a_long_loop(mode, backend):
    # the division is reached only after 7 iterations, past the initial
    # unrolling bound: its proof of absence must not stand on the cut model
    r = run(_DIV_AFTER_LOOP, backend=backend, mode=mode, check_faults=True)
    assert r.verdict == 'LLB'
    assert [t.result for t in r.targets if t.kind == 'fault'] == ['REACHABLE']


def test_division_by_zero_in_a_pou_without_loops(backend):
    src = 'PROGRAM main\nVAR_INPUT d : INT; END_VAR\nVAR q : INT; END_VAR\nq := 100 / d;\nEND_PROGRAM\n'
    for scope in ('program', 'pou'):
        r = run(src, backend=backend, mode='standalone', check_faults=True, standalone_scope=scope)
        assert r.verdict == 'LLB', scope


@pytest.mark.skipif(not intrepyd_backend.available(), reason='Intrepid not available')
def test_intrepid_ignores_inputs_outside_the_cone():
    # a 64-bit input that the target does not read does not make the query
    # unsupported; a circuit whose target reads no input is still correct
    from plc_defuser.formal.engine import REACHABLE as R
    src = """
PROGRAM main
VAR_INPUT x : INT; big : LINT; END_VAR
VAR n : INT; acc : LINT; END_VAR
n := 0;
acc := big;
IF x > 5 THEN n := n + 1; END_IF;
END_PROGRAM
"""
    ts = build_transition_system(parse_program(src))
    tm = ts.tm
    n = ts.states['MAIN.N'][0]
    for kw in (dict(engine='br'), dict(engine='br', free_first=True)):
        r = intrepyd_backend.check_with_timeout(ts, tm.eq(n, tm.const(1, n.sort)), 3, timeout=20, **kw)
        assert r is not None and r.result == R
    ts = build_transition_system(parse_program(IN_OUT_PARAMETER))
    hang = list(ts.hangs.values())[0]
    with intrepyd_backend._workdir():           # trace.cpp goes there
        r = intrepyd_backend.IntrepydChecker(ts, 'bmc').check(hang, 10, 'hang')
    assert r.result == R and r.depth == 2


@pytest.mark.skipif(not intrepyd_backend.available(), reason='Intrepid not available')
def test_intrepid_processes_leave_no_files_and_need_no_timeout(tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setenv('TMPDIR', str(tmp_path))
    monkeypatch.setattr(tempfile, 'tempdir', None)
    r = run(WHILE_CONDITION, backend='intrepyd', intrepyd_timeout=None)
    assert r.verdict == 'LLB'
    assert not [p for p in tmp_path.iterdir() if p.name.startswith('plc_defuser_intrepid_')
                and any(p.iterdir())]


# ------------------------------------------------- replay, requirements, FBs

IDLE_PROGRAM_WRITES_GLOBAL = """
PROGRAM runner
VAR_EXTERNAL g : INT; END_VAR
VAR i : INT; END_VAR
g := g + 1;
i := 0;
IF g = 3 THEN
  WHILE i < 4 DO i := 0; END_WHILE;
END_IF;
END_PROGRAM
PROGRAM idle
VAR_EXTERNAL g : INT; END_VAR
g := 0;
END_PROGRAM
CONFIGURATION C
  VAR_GLOBAL g : INT; END_VAR
  RESOURCE R ON PLC
    TASK t(INTERVAL := T#20ms, PRIORITY := 0);
    PROGRAM r WITH t : runner;
  END_RESOURCE
END_CONFIGURATION
"""


def test_replay_models_the_same_pous(backend):
    # idle is never executed: the replay of the whole configuration must not
    # turn the global it writes into a free input
    assert run(IDLE_PROGRAM_WRITES_GLOBAL, backend=backend, mode='standalone').verdict == 'LLB'


def _set_coil(body, formula):
    src = ('PROGRAM main\nVAR_INPUT a : BOOL; b : BOOL; END_VAR\nVAR s : BOOL; END_VAR\n'
           '%s\nEND_PROGRAM\n%s' % (body, CONF))
    return src, [Requirement('R1', 'main', formula, expr=parse_expression(formula))]


@pytest.mark.parametrize('body', [
    'IF a THEN s := TRUE; END_IF;\na := b;',         # a later rung writes the condition
    's := b;\nIF a THEN s := TRUE; END_IF;',         # an earlier rung writes s
], ids=['later-condition', 'earlier-rung'])
def test_set_coil_is_checked_where_it_runs(body, backend):
    src, req = _set_coil(body, 's = (a OR pre(s))')
    assert run(src, backend=backend, mode='standalone', spec=req).verdict == 'BENIGN'


def test_reset_after_set_violates_the_set_coil(backend):
    src, req = _set_coil('IF a THEN s := TRUE; END_IF;\nIF b THEN s := FALSE; END_IF;',
                         's = (a OR pre(s))')
    assert run(src, backend=backend, mode='standalone', spec=req).verdict == 'LLB'


@pytest.mark.parametrize('formula', ['pump = ABS(level)', 'pump = pre(level)'])
def test_requirement_that_cannot_be_encoded_is_inconclusive(formula):
    src = ('PROGRAM main\nVAR_INPUT level : INT; END_VAR\nVAR pump : INT; END_VAR\n'
           'pump := level;\nEND_PROGRAM\n' + CONF)
    req = [Requirement('R1', 'main', formula, expr=parse_expression(formula))]
    res = run(src, mode='standalone', spec=req)
    assert res.verdict == 'UNKNOWN'
    assert any(w.startswith('requirement R1 cannot be checked: ') for w in res.warnings)


def test_requirements_of_programs_outside_the_model_are_reported():
    src = 'PROGRAM main\nVAR pump : BOOL; END_VAR\npump := TRUE;\nEND_PROGRAM\n' + CONF
    req = [Requirement('R1', 'PLC1', 'low = TRUE', expr=parse_expression('low = TRUE'))]
    res = run(src, mode='standalone', spec=req)
    assert any('not checked: PLC1' in w for w in res.warnings)


def test_ctud_ignores_simultaneous_edges_at_its_limits():
    src = """
PROGRAM main
VAR c : CTUD; cv : INT; END_VAR
c(CU := TRUE, CD := TRUE, R := FALSE, LD := FALSE, PV := 10);
cv := c.CV;
END_PROGRAM
"""
    for start in (32767, -32768):
        res = simulate(parse_program(src), [{}], init_state={'MAIN.C.CV': start})
        assert res[0].values['MAIN.CV'] == start


def test_sel_of_literals_stays_in_the_target_type(backend):
    src = """
PROGRAM main
VAR_INPUT g : BOOL; level : INT; END_VAR
VAR y : INT; i : INT; END_VAR
y := SEL(g, 0, 1);
i := 0;
IF level = 75 THEN
  WHILE i < 4 DO i := y; END_WHILE;
END_IF;
END_PROGRAM
"""
    assert run(src, backend=backend).verdict == 'LLB'       # Intrepid has no 64-bit sort


def test_signed_zeros_are_distinct_constants():
    from plc_defuser.formal.terms import TermManager, F32
    tm = TermManager()
    assert tm.const(-0.0, F32) is not tm.const(0.0, F32)
    assert tm.div(tm.const(1.0, F32), tm.const(0.0, F32)).val == float('inf')


def test_unrolling_bound_must_be_positive():
    with pytest.raises(ValueError):
        run(WHILE_CONDITION, unroll=0)


def test_mixed_signedness_model_agrees_with_simulation(backend):
    # UINT and INT are compared in DINT: 40000 > 0 holds in the model as in
    # the replay
    src = """
PROGRAM main
VAR_INPUT u : UINT; i : INT; END_VAR
VAR x : BOOL; k : INT; END_VAR
x := u > i;
k := 0;
IF x AND i = 0 AND u = 40000 THEN
  WHILE k < 4 DO k := 0; END_WHILE;
END_IF;
END_PROGRAM
"""
    assert run(src, backend=backend).verdict == 'LLB'
    v = simulate(parse_program(src.replace('WHILE k < 4 DO k := 0; END_WHILE;', '')),
                 [{'MAIN.U': 40000, 'MAIN.I': 0}])[-1].values
    assert v['MAIN.X'] is True
