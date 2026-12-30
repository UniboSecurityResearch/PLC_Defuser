"""What a variable holds from one scan to the next: memory locations (%M),
globals declared elsewhere, inputs of called blocks, temporaries, initial
values of block instances."""

import pytest

from plc_defuser.cfg import build_cfg
from plc_defuser.formal import build_transition_system, simulate, verify
from plc_defuser.formal.terms import round_half_even
from plc_defuser.formal.z3backend import Z3Checker
from plc_defuser.st import parse_program
from plc_defuser.st.parser import parse_expression
from plc_defuser.formal.requirements import Requirement
from plc_defuser.triggers import detect

from conftest import checked_by


def scans(src, steps, *names):
    """The values of ``names`` (of the program main) at the end of each scan."""
    res = simulate(parse_program(src), steps)
    return [tuple(r.values['MAIN.' + n.upper()] for n in names) for r in res]


def holds(src, formula, backend, **options):
    """The result of the requirement ``formula`` of the program main."""
    p = parse_program(src)
    req = Requirement('R', 'main', formula, '', parse_expression(formula))
    r = checked_by(verify(p, build_cfg(p), None, mode='standalone', backend=backend, spec=[req],
                          **options), backend)
    return {t.name: t.result for t in r.targets}['R'], r


# ------------------------------------------------------- memory locations
COUNTER = """
PROGRAM main
VAR n AT %s : INT := 5; last : INT; END_VAR
last := n;
n := n + 1;
END_PROGRAM
"""


@pytest.mark.parametrize('location', ['%MW3', '%MD3', '%MX0.1', '%QW3'])
def test_a_location_keeps_the_value_that_the_program_writes(location):
    assert scans(COUNTER % location, [{}] * 3, 'last', 'n') == [(5, 6), (6, 7), (7, 8)]


LATCH = """
PROGRAM main
VAR_INPUT start : BOOL; END_VAR
VAR mark AT %s : BOOL; seen : BOOL; ok : BOOL; END_VAR
IF start THEN seen := TRUE; mark := TRUE; END_IF;
ok := seen OR NOT mark;
END_PROGRAM
"""


WORD_LATCH = LATCH.replace('mark AT %s : BOOL', 'mark AT %s : INT').replace(
    'mark := TRUE', 'mark := 1').replace('NOT mark', 'mark = 0')


@pytest.mark.parametrize('src,location', [(LATCH, '%MX0.1'), (WORD_LATCH, '%MW0')])
def test_an_external_client_can_write_the_memory(src, location, backend):
    """OpenPLC maps %MW, %MD and %ML to Modbus holding registers; other PLCs
    also let a client write the bits."""
    result, r = holds(src % location, 'ok = TRUE', backend)
    assert result == 'REACHABLE'
    assert [w for w in r.warnings if location in w and 'Modbus' in w]
    result, r = holds(src % location, 'ok = TRUE', backend, memory='program')
    assert result == 'UNREACHABLE' and not r.warnings


def test_a_written_output_changes_only_in_the_program(backend):
    result, r = holds(LATCH % '%QX0.1', 'ok = TRUE', backend)
    assert result == 'UNREACHABLE' and not r.warnings


@pytest.mark.parametrize('location', ['%MW3', '%M*'])
def test_memory_that_the_program_reads_is_reported(location):
    ts = build_transition_system(parse_program(COUNTER % location))
    assert [w for w in ts.warnings if '%s (n)' % location in w]


def test_memory_that_is_only_written_is_not_reported():
    ts = build_transition_system(parse_program(
        'PROGRAM main\nVAR n AT %MW0 : INT; END_VAR\nn := 1;\nEND_PROGRAM'))
    assert not ts.warnings


COMMAND = """
PROGRAM main
VAR cmd AT %s : INT; i : INT; k : INT; END_VAR
IF cmd = 75 THEN
  WHILE i < 4 DO i := i * 1; END_WHILE;
END_IF;
%s
END_PROGRAM
"""


@pytest.mark.parametrize('location,rest', [
    ('%MW0', 'cmd := 0;'),          # a command that the program acknowledges
    ('%QW0', 'FOR i := 0 TO 1 DO k := 0; END_FOR;'),
    ('%MW0', ''), ('%MX0.0', ''), ('%QW0', ''), ('%IW0', '')])
def test_a_bomb_started_from_outside(location, rest, backend):
    p = parse_program(COMMAND % (location, rest))
    for mode, det in (('guided', detect(p)), ('standalone', None)):
        cfg = det.cfg if det else build_cfg(p)
        r = checked_by(verify(p, cfg, det, mode=mode, backend=backend), backend)
        assert r.verdict == 'LLB', mode


LOOP = 'WHILE i < 4 DO i := i * 1; END_WHILE;'


def verdicts(src, backend, **options):
    """The verdicts of the guided and of the standalone verification."""
    p = parse_program(src.replace('LOOP', LOOP))
    det = detect(p)
    out = []
    for mode in ('guided', 'standalone'):
        cfg = det.cfg if mode == 'guided' else build_cfg(p)
        r = checked_by(verify(p, cfg, det if mode == 'guided' else None, mode=mode,
                              backend=backend, **options), backend)
        out.append(r.verdict)
    return out


TWO_NAMES = """
PROGRAM main
VAR_INPUT cmd : INT; END_VAR
VAR out AT %s : INT; fb AT %s : INT; i : INT; END_VAR
out := 0;
IF cmd = 75 AND fb = 0 THEN
  out := 1;
  IF fb = 1 THEN LOOP END_IF;
END_IF;
END_PROGRAM
"""


@pytest.mark.parametrize('location', ['%QW0', '%MW0'])
def test_a_write_changes_all_the_names_of_an_address(location, backend):
    src = TWO_NAMES % (location, location)
    assert verdicts(src, backend) == ['LLB', 'LLB']
    assert verdicts(TWO_NAMES % (location, location[:-1] + '1'), backend,
                    memory='program') == ['BENIGN', 'BENIGN']
    ts = build_transition_system(parse_program(src.replace('LOOP', '')), memory='program')
    assert not ts.warnings and {'MAIN.OUT', 'MAIN.FB'} <= set(ts.states)


@pytest.mark.parametrize('location', ['%IW0', '%MW0', '%QW0'])
def test_two_names_of_an_input_have_one_value(location, backend):
    src = """
PROGRAM main
VAR a AT %s : INT; b AT %s : INT; i : INT; END_VAR
IF a = 75 AND b <> 75 THEN LOOP END_IF;
%s
END_PROGRAM
"""
    for end in ('', 'a := 5;'):
        if end and location == '%IW0':
            continue
        assert verdicts(src % (location, location, end), backend) == ['BENIGN', 'BENIGN']
        assert verdicts((src % (location, location, end)).replace('<>', '='), backend)[1] == (
            'BENIGN' if location == '%QW0' and end else 'LLB')


def test_a_name_that_is_only_read(backend):
    """The value comes from a write of the previous scan."""
    src = """
PROGRAM main
VAR_INPUT v : INT; END_VAR
VAR a AT %QW0 : INT; b AT %QW0 : INT; i : INT; END_VAR
IF b = 75 THEN LOOP END_IF;
a := v;
END_PROGRAM
"""
    assert verdicts(src, backend) == ['LLB', 'LLB']
    assert verdicts(src.replace('a := v', '%QW0 := v').replace('a AT', 'c AT'), backend) == [
        'LLB', 'LLB']


@pytest.mark.parametrize('one,two,shared', [
    ('%MX2.0 : BOOL', '%MW1 : INT', True), ('%MX2.0 : BOOL', '%MW0 : INT', False),
    ('%MD0 : DINT', '%MW1 : INT', True), ('%MW0 : ARRAY [0..9] OF INT', '%MW5 : INT', True),
    ('%MW6 : ARRAY [0..9] OF INT', '%MW5 : INT', False), ('%QW0 : DWORD', '%QW0 : INT', True),
    ('%QX0.0 : BOOL', '%QX0.1 : BOOL', False), ('%QX0.0 : BOOL', '%Q0.0 : BOOL', False)])
def test_addresses_that_overlap(one, two, shared):
    """After a write to one the other can hold any value; two names of the
    same variable (``%Q0.0`` is ``%QX0.0``) are exact."""
    decls = 'PROGRAM main\nVAR a AT %s; b AT %s; END_VAR\n' % (one, two)
    write = 'a[3] := 1;' if 'ARRAY' in one else 'a := a;'
    ts = build_transition_system(parse_program(decls + write + '\nEND_PROGRAM'), memory='program')
    assert bool([n for n in ts.inputs if n.startswith('__MEM')]) == shared
    ts = build_transition_system(parse_program(decls + 'b := b;\na := b;\nEND_PROGRAM'),
                                 memory='program')
    assert bool([w for w in ts.warnings if 'share memory' in w]) == shared


def test_outputs_that_overlap_in_other_plcs_are_reported():
    src = 'PROGRAM main\nVAR w AT %QW0 : INT; b AT %QX0.0 : BOOL; c : BOOL; END_VAR\n%s\nEND_PROGRAM'
    ts = build_transition_system(parse_program(src.replace('%s', 'w := 1; b := TRUE; c := b;')))
    assert len(ts.warnings) == 1 and 'separate memories' in ts.warnings[0]
    assert not build_transition_system(parse_program(src.replace('%s', 'w := 1; b := TRUE;'))).warnings


def test_different_initial_values_at_one_address():
    ts = build_transition_system(parse_program(
        'PROGRAM main\nVAR a AT %QW0 : INT := 5; b AT %QW0 : INT; END_VAR\na := b;\nEND_PROGRAM'))
    assert 'MAIN.A' in ts.inputs and not {'MAIN.A', 'MAIN.B'} & set(ts.states)
    assert ts.warnings == ['%QW0 has different initial values under its names: it can hold any '
                           'value at every scan']


@pytest.mark.parametrize('first,second,known', [('', '', True), (' := 5', '', False), ('', ' := 5', False),
                                                (' := 5', ' := 5', False)])
def test_initial_values_of_addresses_that_overlap(first, second, known):
    """The bytes of one are not compared with those of the other."""
    ts = build_transition_system(parse_program(
        'PROGRAM main\nVAR a AT %%MW1 : INT%s; b AT %%MD0 : DINT%s; END_VAR\na := 1;\nb := 2;\n'
        'END_PROGRAM' % (first, second)), memory='program')
    assert {'MAIN.A', 'MAIN.B'} & set(ts.states) == ({'MAIN.A', 'MAIN.B'} if known else set())


PUMP = """
FUNCTION_BLOCK pump
VAR_INPUT x : INT; setting : INT; END_VAR
VAR_OUTPUT mode : INT; END_VAR
VAR %s i : INT; started : BOOL; END_VAR
%s
END_FUNCTION_BLOCK
"""


def test_an_address_in_two_instances_of_a_block(backend):
    """One instance writes the value that starts the loop of the other."""
    src = PUMP % ('w AT %QW0 : INT;', """
IF NOT started THEN mode := setting; started := TRUE; END_IF;
IF mode = 1 AND w = 75 THEN LOOP END_IF;
IF mode = 2 THEN w := 75; END_IF;""") + """
PROGRAM main
VAR p : pump; q : pump; END_VAR
p(setting := 1);
q(setting := 2);
END_PROGRAM
"""
    assert verdicts(src, backend) == ['LLB', 'LLB']
    # the same with a global variable instead of an address
    shared = src.replace('VAR w AT %QW0 : INT;', 'VAR_EXTERNAL w : INT; END_VAR VAR') + (
        'CONFIGURATION c\nVAR_GLOBAL w : INT; END_VAR\nEND_CONFIGURATION\n')
    assert verdicts(shared, backend) == ['LLB', 'LLB']
    assert verdicts(shared.replace('q(setting := 2)', 'q(setting := 3)').replace(
        'q : pump', 'q : TON').replace('q(setting := 3);', ''), backend)[1] == 'BENIGN'


def test_two_instances_of_a_program(backend):
    src = """
PROGRAM worker
VAR_EXTERNAL turn : INT; END_VAR
VAR n : INT; i : INT; END_VAR
IF n = 1 AND turn = 3 THEN LOOP END_IF;
turn := turn + 1;
n := turn;
END_PROGRAM
CONFIGURATION c
VAR_GLOBAL turn : INT; END_VAR
RESOURCE r ON PLC
TASK t(INTERVAL := T#20ms, PRIORITY := 0);
PROGRAM one WITH t : worker;
PROGRAM two WITH t : worker;
END_RESOURCE
END_CONFIGURATION
"""
    assert verdicts(src, backend) == ['LLB', 'LLB']
    p = parse_program(src.replace('LOOP', LOOP))
    assert [w for w in build_transition_system(p).warnings if 'worker has 2 instances' in w]
    one = src.replace('PROGRAM two WITH t : worker;', '')
    assert verdicts(one, backend) == ['BENIGN', 'BENIGN']


def test_a_block_that_never_runs_writes_nothing(backend):
    src = """
FUNCTION_BLOCK unused
VAR_EXTERNAL cmd : INT; END_VAR
cmd := 0;
END_FUNCTION_BLOCK
PROGRAM main
VAR_EXTERNAL cmd : INT; END_VAR
VAR i : INT; END_VAR
IF cmd = 75 THEN LOOP END_IF;
END_PROGRAM
CONFIGURATION c
VAR_GLOBAL cmd AT %QW0 : INT; END_VAR
END_CONFIGURATION
"""
    assert verdicts(src, backend) == ['LLB', 'LLB']


READER = """
%s
FUNCTION_BLOCK reader
VAR_OUTPUT y : INT; END_VAR
%s
END_FUNCTION_BLOCK
PROGRAM main
VAR r : reader; i : INT; END_VAR
%s
r();
IF %s = 75 THEN LOOP END_IF;
END_PROGRAM
"""
FROM_FUNCTION = """
FUNCTION level : INT
VAR_INPUT k : INT; END_VAR
VAR_EXTERNAL g : INT; END_VAR
level := g + k;
END_FUNCTION
CONFIGURATION c
VAR_GLOBAL g AT %IW3 : INT; END_VAR
END_CONFIGURATION
"""


@pytest.mark.parametrize('before,block,decls,value', [
    ('', 'VAR x AT %IW0 : INT; END_VAR y := x;', '', 'r.y'),
    ('', 'VAR_EXTERNAL x : INT; END_VAR y := x;', '', 'r.y'),
    ('', 'y := 1;', 'VAR_EXTERNAL m : reader; END_VAR', 'm.y'),
    ('', 'y := 1;', '', '%IW0'),
    (FROM_FUNCTION, 'y := 1;', '', 'level(0)'),
    (FROM_FUNCTION, 'y := level(k := 0);', '', 'r.y')])
def test_the_trigger_detector_follows_a_value_from_outside(before, block, decls, value, backend):
    assert verdicts(READER % (before, block, decls, value), backend) == ['LLB', 'LLB']


def test_a_value_that_a_block_computes_is_not_an_input():
    src = READER % ('', 'VAR_INPUT x : INT; END_VAR y := x;', '', 'r.y')
    assert not detect(parse_program(src.replace('LOOP', LOOP).replace('r();', 'r(x := 3);'))).suspicious


def test_a_global_block_with_memory_inside():
    src = """
FUNCTION_BLOCK count
VAR n AT %MW0 : INT; END_VAR
n := n + 1;
END_FUNCTION_BLOCK
PROGRAM main
VAR_EXTERNAL c : count; END_VAR
c();
END_PROGRAM
CONFIGURATION conf
VAR_GLOBAL c : count; END_VAR
END_CONFIGURATION
"""
    p = parse_program(src)
    assert [r.values['G.C.N'] for r in simulate(p, [{}, {}, {'G.C.N': 9}])] == [1, 2, 10]
    assert [w for w in build_transition_system(p).warnings if '%MW0 (n)' in w]


def test_memory_written_by_a_loop():
    p = parse_program('PROGRAM main\nVAR n AT %QW0 : INT; m : INT; END_VAR\nm := n;\n'
                      'FOR n := 1 TO 3 DO m := m; END_FOR;\nEND_PROGRAM')
    assert 'MAIN.N' in build_transition_system(p).states


def test_memory_written_through_an_in_out_parameter():
    src = """
FUNCTION_BLOCK step
VAR_IN_OUT n : INT; END_VAR
n := n + 1;
END_FUNCTION_BLOCK
PROGRAM main
VAR m AT %QW1 : INT; s : step; END_VAR
s(n := m);
END_PROGRAM
"""
    assert scans(src, [{}] * 3, 'm') == [(1,), (2,), (3,)]
    assert 'MAIN.M' in build_transition_system(parse_program(src)).states


# ----------------------------------------------- values from other places
CALLED = """
FUNCTION_BLOCK reader
VAR_OUTPUT y : BOOL; END_VAR
VAR x AT %IX0.0 : BOOL; END_VAR
y := x;
END_FUNCTION_BLOCK
PROGRAM main
VAR r : reader; out : BOOL; END_VAR
r();
out := r.y;
END_PROGRAM
"""


def test_an_input_location_of_a_called_block_is_an_input(backend):
    assert 'MAIN.R.X' in build_transition_system(parse_program(CALLED)).inputs
    assert holds(CALLED, 'out = FALSE', backend)[0] == 'REACHABLE'


EXTERNAL = """
FUNCTION_BLOCK writer
VAR_EXTERNAL level : INT; END_VAR
level := 7;
END_FUNCTION_BLOCK
PROGRAM main
VAR_EXTERNAL level : INT; END_VAR
VAR before : BOOL; after : BOOL; w : writer; END_VAR
before := level = 0;
w();
after := level = 7;
END_PROGRAM
"""


def test_a_global_that_is_declared_nowhere_can_hold_any_value(backend):
    p = parse_program(EXTERNAL)
    assert [w for w in p.warnings if 'level' in w and 'declared' in w]
    assert holds(EXTERNAL, 'before = TRUE', backend)[0] == 'REACHABLE'
    # one variable for all the POUs that name it
    assert holds(EXTERNAL, 'after = TRUE', backend)[0] == 'UNREACHABLE'


def test_a_bomb_behind_a_global_that_is_declared_nowhere(backend):
    p = parse_program("""
PROGRAM main
VAR_EXTERNAL cmd : INT; END_VAR
VAR i : INT; END_VAR
IF cmd = 75 THEN
  WHILE i < 4 DO i := i * 1; END_WHILE;
END_IF;
END_PROGRAM
""")
    det = detect(p)
    assert det.categories == ['Input Constraints']
    assert checked_by(verify(p, det.cfg, det, backend=backend), backend).verdict == 'LLB'


def test_a_function_reads_the_global_it_declares():
    src = """
FUNCTION twice : INT
VAR_INPUT k : INT; END_VAR
VAR_EXTERNAL g : INT; END_VAR
twice := g * k;
END_FUNCTION
PROGRAM main
VAR y : INT; END_VAR
y := twice(2);
END_PROGRAM
CONFIGURATION c
VAR_GLOBAL g : INT := 21; END_VAR
END_CONFIGURATION
"""
    assert scans(src, [{}], 'y') == [(42,)]


def test_a_global_variable_declared_in_a_program(backend):
    src = """
FUNCTION_BLOCK user
VAR_EXTERNAL g : INT; END_VAR
VAR i : INT; END_VAR
IF g = %d THEN LOOP END_IF;
END_FUNCTION_BLOCK
PROGRAM main
VAR_GLOBAL g : INT := 3; END_VAR
VAR u : user; END_VAR
u();
END_PROGRAM
"""
    assert not parse_program(src.replace('LOOP', LOOP) % 75).warnings
    assert verdicts(src % 75, backend) == ['BENIGN', 'BENIGN']
    assert verdicts(src % 3, backend)[1] == 'LLB'


def test_the_members_of_a_block_declared_elsewhere_can_hold_any_value():
    ts = build_transition_system(parse_program(
        'PROGRAM main\nVAR_EXTERNAL t : TON; END_VAR\nVAR q : BOOL; END_VAR\nq := t.Q;\nEND_PROGRAM'))
    assert {'G.T.Q', 'G.T.ET'} <= set(ts.inputs) and not [k for k in ts.states if k.startswith('G.')]


# ------------------------------------------------------------ temporaries
def test_a_variable_is_not_a_temporary_because_of_its_name():
    src = """
PROGRAM main
VAR _TMP_count : INT; END_VAR
_TMP_count := _TMP_count + 1;
END_PROGRAM
"""
    assert scans(src, [{}] * 3, '_TMP_count') == [(1,), (2,), (3,)]


def test_a_result_read_before_it_is_written_is_not_its_new_value():
    src = """
PROGRAM main
VAR_INPUT x : INT; END_VAR
VAR _TMP_ADD5_OUT : INT; y : INT; END_VAR
%s
END_PROGRAM
"""
    from plc_defuser.triggers import ld_definitions
    parts = ['y := _TMP_ADD5_OUT;', '_TMP_ADD5_OUT := ADD(x, 1);']
    known = [set(ld_definitions(parse_program(src % ' '.join(p)).pous[0], arithmetic=True))
             for p in (parts, parts[::-1])]
    assert known == [set(), {'_TMP_ADD5_OUT'}]


def test_a_condition_on_a_kept_result_is_a_state_dependency():
    det = detect(parse_program("""
PROGRAM main
VAR_INPUT run : BOOL; END_VAR
VAR _TMP_ADD5_OUT : INT; i : INT; END_VAR
IF _TMP_ADD5_OUT > 100 THEN i := 0; END_IF;
IF run THEN _TMP_ADD5_OUT := ADD(_TMP_ADD5_OUT, 1); END_IF;
END_PROGRAM
"""))
    assert 'State Dependencies' in det.categories


TEMP = """
FUNCTION_BLOCK count
VAR_OUTPUT y : INT; END_VAR
VAR_TEMP t : INT := 10; END_VAR
t := t + 1;
y := t;
END_FUNCTION_BLOCK
PROGRAM main
VAR c : count; a : INT; b : INT; END_VAR
c();
a := c.y;
c();
b := c.y;
END_PROGRAM
"""


def test_the_temporaries_of_a_block_start_anew_at_every_call(backend):
    assert scans(TEMP, [{}] * 2, 'a', 'b') == [(11, 11), (11, 11)]
    assert holds(TEMP, 'b = 11', backend)[0] == 'UNREACHABLE'


def test_a_temporary_block_starts_anew():
    src = """
PROGRAM main
VAR_INPUT up : BOOL; END_VAR
VAR_TEMP c : CTU; END_VAR
VAR a : INT; k : keep; b : INT; END_VAR
c(CU := up, PV := 5);
a := c.CV;
k(up := NOT up);
k(up := up);
b := k.y;
END_PROGRAM
FUNCTION_BLOCK keep
VAR_INPUT up : BOOL; END_VAR
VAR_OUTPUT y : INT; END_VAR
VAR_TEMP c : CTU; END_VAR
c(CU := up, PV := 5);
y := c.CV;
END_FUNCTION_BLOCK
"""
    steps = [{'MAIN.UP': bool(i % 2)} for i in range(6)]
    assert scans(src, steps, 'a', 'b') == [(0, 0), (1, 1)] * 3
    kept = scans(src.replace('VAR_TEMP', 'VAR'), steps, 'a', 'b')
    assert [a for a, _ in kept] == [0, 1, 1, 2, 2, 3] and kept[-1][1] > 1


# ------------------------------------------- initial values of an instance
def test_initial_values_of_a_block_instance():
    src = """
FUNCTION_BLOCK motor
VAR_INPUT speed : INT := 1; END_VAR
VAR_OUTPUT double : INT; END_VAR
VAR t : TON; END_VAR
double := speed * 2;
t(IN := TRUE);
END_FUNCTION_BLOCK
PROGRAM main
VAR
  t1 : TON := (PT := T#50ms);
  m1, m2 : motor := (speed := 21, t := (PT := T#40ms));
  m3 : motor;
  c1 : CTU := (PV := 2);
  a : INT; b : INT; c : INT; q : BOOL; e : TIME;
END_VAR
t1(IN := TRUE);
q := t1.Q;
m1(); m2(speed := 5); m3();
a := m1.double; b := m2.double; c := m3.double;
e := m1.t.PT;
c1();
END_PROGRAM
"""
    dt = {'__DT': 20}
    got = scans(src, [dt] * 4, 'q', 'a', 'b', 'c', 'e')
    assert [g[0] for g in got] == [False, False, False, True]
    assert got[0][1:] == (42, 10, 2, 40)
    assert not parse_program(src).warnings


def test_other_names_of_a_member_in_an_initial_value():
    src = 'PROGRAM main\nVAR c : CTU := (RESET := TRUE); v : BOOL; END_VAR\nv := c.R;\nEND_PROGRAM'
    assert scans(src, [{}], 'v') == [(True,)]


@pytest.mark.parametrize('declared,verdict', [
    ('p : pump := (mode := 1);', 'LLB'), ('p : pump := (mode := 3);', 'BENIGN'),
    ('p : pump := (mode := 3); q : pump := (mode := 1);', 'LLB'), ('p : pump;', 'BENIGN'),
    ('p : pump := (mode := 3); q : pump;', 'BENIGN'),
    ('o : outer := (inner := (mode := 1));', 'LLB'), ('o : outer;', 'BENIGN')])
def test_a_block_on_its_own_starts_like_its_instances(declared, verdict, backend):
    """The guided verification models the block without its callers."""
    src = PUMP % ('', 'IF mode = 1 AND x = 75 THEN LOOP END_IF;\nIF mode = 2 THEN mode := 0; END_IF;') + """
FUNCTION_BLOCK outer
VAR inner : pump; END_VAR
VAR_INPUT x : INT; END_VAR
inner(x := x);
END_FUNCTION_BLOCK
PROGRAM main
VAR_INPUT x : INT; END_VAR
VAR %s END_VAR
%s
END_PROGRAM
""" % (declared, ' '.join('%s(x := x);' % n for n in 'poq' if n + ' : ' in declared))
    # induction alone does not prove that ``mode`` never becomes 1
    if verdict == 'BENIGN' and backend == 'z3':
        verdict = 'UNKNOWN'
    assert verdicts(src, backend) == [verdict] * 2


def test_the_initial_values_of_an_instance_are_for_the_first_scan(backend):
    """They differ in the two instances. Neither the later scans nor the
    parameters get them again."""
    src = PUMP % ('', 'IF %s THEN LOOP END_IF;\nmode := 5; started := TRUE;') + """
PROGRAM main
VAR_INPUT v : INT; END_VAR
VAR p : pump := (mode := 3, x := 3); q : pump := (mode := 1, x := 1); END_VAR
p(x := v); q(x := v);
END_PROGRAM
"""
    for mode in (1, 3):
        condition = 'started AND mode = %d AND x = 75' % mode
        assert verdicts(src % condition, backend) == ['BENIGN', 'BENIGN']
        assert verdicts(src % ('NOT ' + condition), backend) == ['LLB', 'LLB']


def test_an_initial_value_that_is_not_modelled_is_reported():
    p = parse_program("""
PROGRAM main
VAR t1 : TON := (LIMIT := T#5s); t2 : TON := 5; END_VAR
t1(IN := TRUE); t2(IN := TRUE);
END_PROGRAM
""")
    ts = build_transition_system(p)
    assert [w for w in ts.warnings if 'LIMIT' in w] and [w for w in ts.warnings if 'T2' in w]


# ------------------------------------------------------ standard functions
def value(expr, inputs='', **steps):
    src = 'PROGRAM main\nVAR r : REAL; %s END_VAR\nVAR y : DINT; END_VAR\ny := %s;\nEND_PROGRAM' \
        % (inputs, expr)
    return scans(src, [{}], 'y')[0][0]


@pytest.mark.parametrize('expr,expected', [
    ('REAL_TO_INT(2.5)', 2), ('REAL_TO_INT(3.5)', 4), ('REAL_TO_INT(-2.5)', -2),
    ('REAL_TO_INT(-3.5)', -4), ('REAL_TO_INT(2.51)', 3), ('REAL_TO_INT(-0.5)', 0),
    ('LREAL_TO_DINT(0.49999999999999994)', 0), ('REAL_TO_DINT(8388609.0)', 8388609),
    ('REAL_TO_UINT(2.5)', 2), ('REAL_TO_UINT(-3.2)', 0), ('REAL_TO_INT(70000.0)', 4464),
    ('TRUNC(2.9)', 2)])
def test_conversion_of_a_real(expr, expected):
    """To the nearest integer, a half to the even one, and a negative number
    to 0 when the type is unsigned: the values that MATIEC computes."""
    assert value(expr) == expected


@pytest.mark.parametrize('expr,expected', [
    ('SUB(IN2 := 3, IN1 := 10)', 7), ('SUB(IN1 := 10, IN2 := 3)', 7),
    ('DIV(IN2 := 3, IN1 := 12)', 4), ('MOD(IN2 := 7, IN1 := 16)', 2),
    ('SEL(IN1 := 5, IN0 := 4, G := TRUE)', 5), ('SEL(IN1 := 5, G := FALSE, IN0 := 4)', 4),
    ('LIMIT(MX := 9, IN := 12, MN := 1)', 9),
    ('MUX(IN2 := 30, IN0 := 10, IN1 := 20, K := 1)', 20),
    ('SEL(GT(IN2 := 3, IN1 := 10), 0, 1)', 1), ('SEL(LT(IN2 := 3, IN1 := 10), 0, 1)', 0),
    ('SUB(IN2 := 3)', -3), ('SUB(IN1 := 10)', 10), ('SEL(GT(IN1 := -5), 0, 1)', 0),
    ('SEL(GT(IN1 := 5), 0, 1)', 1), ('REAL_TO_DINT(MUL(SUB(IN2 := 2.5), 2.0))', -5),
    ('SEL(G := TRUE, IN0 := 4)', 0)])
def test_named_arguments_have_no_order(expr, expected):
    assert value(expr) == expected


@pytest.mark.parametrize('condition', ['GT(IN2 := 74, IN1 := x)', 'GT(IN1 := x, IN2 := 74)'])
def test_the_trigger_detector_reads_the_names_of_the_arguments(condition):
    src = """
PROGRAM main
VAR_INPUT x : INT; END_VAR
VAR i : INT; END_VAR
IF %s THEN i := 1; END_IF;
END_PROGRAM
"""
    from plc_defuser.triggers import substitute
    body = parse_program(src % condition).pous[0].body
    assert str(substitute(body[0].branches[0][0], {})) == 'x > 74'


REAL_BOMB = """
PROGRAM main
VAR_INPUT x : REAL; END_VAR
VAR i : INT; END_VAR
IF x = 2.5 AND REAL_TO_INT(x) = %d THEN
  WHILE i < 4 DO i := i * 1; END_WHILE;
END_IF;
END_PROGRAM
"""


def test_a_comparison_without_a_value_is_not_rewritten():
    p = parse_program('PROGRAM main\nVAR_INPUT v : INT; END_VAR\nVAR b : BOOL; i : INT; END_VAR\n'
                      'b := GT(IN1 := v);\nIF b THEN i := 1; END_IF;\nIF GT(IN2 := v) THEN i := 2; '
                      'END_IF;\nEND_PROGRAM')
    assert detect(p).cfg['main'].blocks


def test_an_input_that_is_left_out_is_reported():
    for call, reported in (('GT(IN1 := y)', True), ('GT(y)', True), ('GT(y, 1)', False)):
        ts = build_transition_system(parse_program(
            'PROGRAM main\nVAR y : INT; b : BOOL; END_VAR\nb := %s;\nEND_PROGRAM' % call))
        assert bool(ts.warnings) == reported


@pytest.mark.parametrize('value', ['2.5', '-3.7', '70000.0', '-70000.0', '3.0E9', '5.0E9', '-0.5',
                                   '1.0E19'])
def test_model_and_simulation_convert_a_real_in_the_same_way(value):
    """Explicit and implicit conversions, also of values that do not fit."""
    types = ('SINT', 'USINT', 'INT', 'UINT', 'DINT', 'UDINT', 'LINT', 'ULINT')
    if abs(float(value)) >= 2.0 ** 63:          # C leaves the other conversions open
        types = ('ULINT',)
    src = 'PROGRAM main\nVAR_INPUT x : REAL; END_VAR\nVAR %s END_VAR\n%s\nEND_PROGRAM' % (
        ' '.join('a%s, b%s, c%s : %s;' % (s, s, s, s) for s in types),
        '\n'.join('a%s := REAL_TO_%s(x); b%s := x; c%s := TRUNC_%s(x);' % ((s,) * 5) for s in types))
    p = parse_program(src)
    x = float(value)
    want = simulate(p, [{'MAIN.X': x}])[0].values
    ts = build_transition_system(p)
    tm = ts.tm
    different = tm.or_(*[tm.ne(ts.values[k], tm.const(want[k], ts.executor.sorts[k]))
                         for k in want if k.startswith('MAIN.') and k != 'MAIN.X'])
    bad = tm.and_(tm.eq(ts.inputs['MAIN.X'], tm.const(x, ts.executor.sorts['MAIN.X'])), different)
    assert Z3Checker(ts).check(bad, 0, 'different').result != 'REACHABLE'


def test_a_number_that_rounds_to_zero_keeps_its_sign():
    assert [str(round_half_even(x)) for x in (-0.4, -0.5, 0.5, -1.5)] == ['-0.0', '-0.0', '0.0', '-2.0']


def test_the_model_rounds_like_the_simulation():
    for n, verdict in ((2, 'LLB'), (3, 'BENIGN')):
        p = parse_program(REAL_BOMB % n)
        det = detect(p)
        assert verify(p, det.cfg, det, backend='z3').verdict == verdict
