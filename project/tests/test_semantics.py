"""Regression tests: CONTINUE, typed counters, sound k-induction, the
Intrepid encoding (BMC alone, one-scan check, cone of influence, widening
casts), trigger categories, nondeterministic inputs, loader fall-back."""

import pytest

from plc_defuser.st import parse_program
from plc_defuser.cfg import build_cfg
from plc_defuser.triggers import detect
from plc_defuser.formal import simulate, build_transition_system, intrepyd_backend
from plc_defuser.formal.engine import CheckResult, UNKNOWN, REACHABLE, UNREACHABLE
from plc_defuser.formal.z3backend import Z3Checker
from plc_defuser.loader import load_program

from test_formal import run

CONTINUE_LOOP = """
PROGRAM main
VAR i : INT := 0; n : INT := 0; END_VAR
WHILE i < 4 DO
  i := i + 1;
  IF i = 2 THEN CONTINUE; END_IF;
  n := n + 1;
END_WHILE;
END_PROGRAM
"""

CONTINUE_BOMB = """
FUNCTION_BLOCK check
VAR_INPUT IN1 : INT; END_VAR
VAR_OUTPUT OUT : BOOL; END_VAR
VAR i : INT; END_VAR
OUT := FALSE;
i := 0;
WHILE i < 10 DO
  IF IN1 = 75 THEN CONTINUE; END_IF;
  i := i + 1;
END_WHILE;
OUT := TRUE;
END_FUNCTION_BLOCK
PROGRAM main
VAR level : INT; c : check; END_VAR
c(IN1 := level);
END_PROGRAM
"""


def test_continue_semantics():
    p = parse_program(CONTINUE_LOOP)
    v = simulate(p, [{}])[-1].values
    assert (v['MAIN.I'], v['MAIN.N']) == (4, 3)
    # FOR: CONTINUE still runs the increment
    p = parse_program(CONTINUE_LOOP.replace(
        'WHILE i < 4 DO\n  i := i + 1;', 'FOR i := 1 TO 4 DO').replace('END_WHILE', 'END_FOR'))
    v = simulate(p, [{}])[-1].values
    assert v['MAIN.N'] == 3
    # CFG: CONTINUE goes back to the loop test, not out of the loop
    cfg = build_cfg(parse_program(CONTINUE_LOOP))['main']
    header = next(b.id for b in cfg.blocks.values() if b.construct == 'WHILE')
    cont = next(b.id for b in cfg.blocks.values() if b.construct == 'IF')
    assert any(e.src == cont and e.dst == header and e.label == 'true' for e in cfg.edges)


def test_continue_bomb_is_llb(backend):
    res = run(CONTINUE_BOMB, backend=backend)
    assert res.verdict == 'LLB'


def test_typed_counter_preset():
    src = """
PROGRAM main
VAR go : BOOL; c : CTU_DINT; q : BOOL; END_VAR
c(CU := go, R := FALSE, PV := 100000);
q := c.Q;
END_PROGRAM
"""
    res = simulate(parse_program(src), [{'MAIN.GO': True}])
    assert res[-1].values['MAIN.C.PV'] == 100000 and res[-1].values['MAIN.Q'] is False


def test_induction_needs_a_clean_bmc(monkeypatch):
    """The target holds only in the initial state: 1-induction proves that it
    cannot hold later, which is a proof only if BMC checked scan 0."""
    src = """
PROGRAM main
VAR s : BOOL := TRUE; END_VAR
s := FALSE;
END_PROGRAM
"""
    ts = build_transition_system(parse_program(src))
    target = ts.states['MAIN.S'][0]
    assert Z3Checker(ts).check(target, depth=3).result == REACHABLE
    z = Z3Checker(ts)
    monkeypatch.setattr(z, 'bmc', lambda t, d, name='target': CheckResult(
        name, UNKNOWN, 'z3-bmc', 0, None, 0.0, 'solver returned unknown'))
    assert z.check(target, depth=3, free_checked=True).result == UNKNOWN


@pytest.mark.skipif(not intrepyd_backend.available(), reason='Intrepid native library not available')
def test_intrepid_bmc_alone_is_inconclusive():
    """BMC alone cannot prove absence: an inconclusive answer is None (the
    target is inconclusive, or goes to z3 with --z3-fallback)."""
    ts = build_transition_system(parse_program(CONTINUE_LOOP))
    tm = ts.tm
    n = ts.states['MAIN.N'][0]
    never = tm.gt(n, tm.const(10, n.sort))          # n is 3 after every scan
    assert intrepyd_backend.check_with_timeout(ts, never, 2, engine='bmc', timeout=None) is None


@pytest.mark.skipif(not intrepyd_backend.available(), reason='Intrepid native library not available')
def test_intrepid_one_scan_from_a_free_state():
    """The one-scan check from an arbitrary state is Intrepid's own: n is
    reset in every scan, so after a scan it is 0 or 1 whatever the state."""
    src = """
PROGRAM main
VAR_INPUT x : INT; END_VAR
VAR n : INT; END_VAR
n := 0;
IF x > 5 THEN n := n + 1; END_IF;
END_PROGRAM
"""
    ts = build_transition_system(parse_program(src))
    tm = ts.tm
    n = ts.next['MAIN.N']
    free = intrepyd_backend.FREE
    r = intrepyd_backend.check_with_timeout(ts, tm.gt(n, tm.const(1, n.sort)), 0, engine=free)
    assert r.result == UNREACHABLE and r.engine == 'intrepyd-free-state'
    r = intrepyd_backend.check_with_timeout(ts, tm.eq(n, tm.const(1, n.sort)), 0, engine=free)
    assert r.result == REACHABLE


@pytest.mark.skipif(not intrepyd_backend.available(), reason='Intrepid native library not available')
def test_intrepid_circuit_is_the_cone_of_influence():
    """Only the latches that can affect the target enter the Intrepid circuit:
    a counts the scans in which x > 5, b and c do not affect it."""
    src = """
PROGRAM main
VAR_INPUT x : INT; END_VAR
VAR a : INT; b : INT; c : INT; END_VAR
IF x > 5 THEN a := a + 1; END_IF;
b := b + c;
c := c + 1;
END_PROGRAM
"""
    ts = build_transition_system(parse_program(src))
    tm = ts.tm
    a = ts.states['MAIN.A'][0]
    checker = intrepyd_backend.IntrepydChecker(ts, 'bmc')
    assert checker._cone([tm.eq(a, tm.const(2, a.sort))]) == {'MAIN.A'}
    assert checker._cone([ts.next['MAIN.B']]) == {'MAIN.B', 'MAIN.C'}
    r = intrepyd_backend.check_with_timeout(ts, tm.eq(a, tm.const(2, a.sort)), 3, engine='bmc')
    assert r.result == REACHABLE and r.depth == 2


@pytest.mark.skipif(not intrepyd_backend.available(), reason='Intrepid native library not available')
def test_intrepid_widening_casts_follow_the_source_sign():
    """Intrepid extends by the signedness of the target type: UINT 40000 must
    stay positive as a DINT, SINT -1 must become 16#FFFFFFFF as a UDINT."""
    src = """
PROGRAM main
VAR_INPUT u : UINT; s : SINT; END_VAR
VAR d : DINT; w : UDINT; END_VAR
d := UINT_TO_DINT(u);
w := SINT_TO_UDINT(s);
END_PROGRAM
"""
    ts = build_transition_system(parse_program(src))
    tm = ts.tm
    d, w = ts.states['MAIN.D'][0], ts.states['MAIN.W'][0]
    negative = tm.lt(d, tm.const(0, d.sort))
    assert intrepyd_backend.check_with_timeout(ts, negative, 2, engine='bmc', timeout=None) is None
    all_ones = tm.eq(w, tm.const(0xFFFFFFFF, w.sort))
    r = intrepyd_backend.check_with_timeout(ts, all_ones, 2, engine='bmc', timeout=None)
    assert r is not None and r.result == REACHABLE


def test_empty_category_list_disables_every_category():
    p = parse_program(CONTINUE_BOMB)
    assert detect(p).triggers
    assert not detect(p, categories=[]).triggers


def test_initial_value_choices_are_not_inputs():
    """A non-constant initial value must not add nondeterministic inputs
    that the concrete runs do not have."""
    src = """
PROGRAM main
VAR x : INT := undeclared + 1; d : INT; out : BOOL; exc : __SYSTEM.ExceptionCode; END_VAR
__TRY
  out := FALSE;
__CATCH(exc)
  out := TRUE;
__ENDTRY;
END_PROGRAM
"""
    ts = build_transition_system(parse_program(src))
    faults = [n for n in ts.inputs if n.startswith('__FAULT')]
    assert len(faults) == 1 and not [n for n in ts.inputs if n.startswith('__INIT')]
    res = simulate(parse_program(src), [{faults[0]: True}])
    assert res[-1].values['MAIN.OUT'] is True


def test_fault_names_follow_the_code_location(backend):
    """The replay of a trace skips the branches not taken: the runtime
    faults are named by their location, so it reads the same inputs as the
    model (here the fault of the second __TRY, whose __CATCH loops)."""
    src = """
PROGRAM main
VAR_INPUT a : BOOL; END_VAR
VAR i : INT; exc : __SYSTEM.ExceptionCode; END_VAR
IF a THEN
  __TRY i := 1; __CATCH(exc) i := 2; __ENDTRY;
END_IF;
__TRY
  i := 3;
__CATCH(exc)
  WHILE i >= 0 DO i := 0; END_WHILE;
__ENDTRY;
END_PROGRAM
"""
    res = run(src, backend=backend, mode='standalone')
    assert res.verdict == 'LLB'
    assert any(t.kind == 'dos' and t.confirmed for t in res.targets)


def test_loader_fallback_skips_generated_st(tmp_path):
    (tmp_path / 'plc.xml').write_text('<project><unclosed></project>')
    (tmp_path / 'generated_plc.st').write_text('PROGRAM gen\nVAR a : INT; END_VAR\na := 1;\nEND_PROGRAM\n')
    (tmp_path / 'prog.st').write_text('PROGRAM mine\nVAR a : INT; END_VAR\na := 2;\nEND_PROGRAM\n')
    p = load_program(str(tmp_path), check_consistency=False)
    assert p.pou('mine') is not None and p.pou('gen') is None
