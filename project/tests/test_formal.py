import pytest

from plc_defuser.st import parse_program
from plc_defuser.cfg import build_cfg
from plc_defuser.triggers import detect
from plc_defuser.formal import verify, simulate, build_transition_system, intrepyd_backend
from plc_defuser.formal.terms import TermManager, I16, U8, F32, evaluate
from plc_defuser.formal.requirements import Requirement
from plc_defuser.st.parser import parse_expression

from programs import (LOOP_BOMB, LEGIT_LE, TRY_BOMB, TIMER_BOMB, TERMINATING_LOOP, LATCH,
                      GUARDED_BY_STATE, DORMANT_BOMB)
from conftest import checked_by


def run(src, **kw):
    p = parse_program(src)
    det = detect(p)
    kw.setdefault('backend', 'z3')
    return checked_by(verify(p, det.cfg, det, **kw), kw['backend'])


def test_term_semantics():
    tm = TermManager()
    a = tm.const(32767, I16)
    assert tm.add(a, tm.const(1, I16)).val == -32768            # wrap-around
    assert tm.div(tm.const(-7, I16), tm.const(2, I16)).val == -3  # truncation
    assert tm.mod(tm.const(-7, I16), tm.const(2, I16)).val == -1
    assert tm.div(tm.const(5, I16), tm.const(0, I16)).val == 0
    assert tm.cast(tm.const(300, I16), U8).val == 44
    x = tm.mul(tm.const(0.1, F32), tm.const(3.0, F32))
    assert abs(x.val - 0.3) < 1e-6 and x.val != 0.3              # single precision
    s = tm.sym('s', I16)
    t = tm.ite(tm.eq(s, tm.const(3, I16)), tm.const(1, I16), tm.const(2, I16))
    assert evaluate(t, {'s': 3}) == 1 and evaluate(t, {'s': 4}) == 2


def test_loop_bomb_is_llb(backend):
    r = run(LOOP_BOMB, backend=backend)
    assert r.verdict == 'LLB'
    dos = [t for t in r.targets if t.kind == 'dos'][0]
    assert dos.confirmed
    assert dos.check.trace.inputs[0]['LE_0.IN1'] == 75


def test_legit_is_benign_without_formal_targets(backend):
    r = run(LEGIT_LE, backend=backend)
    assert r.verdict == 'BENIGN'


def test_terminating_loop_is_benign(backend):
    r = run(TERMINATING_LOOP, backend=backend)
    assert r.verdict == 'BENIGN'


def test_try_bomb_scopes(backend):
    # in isolation the division by zero is possible ...
    assert run(TRY_BOMB, scope='pou', faults='code', backend=backend).verdict == 'LLB'
    # ... but the program always calls the FB with IN1 := 1
    assert run(TRY_BOMB, scope='program', faults='code', backend=backend).verdict == 'BENIGN'
    # a runtime fault can still abort the __TRY body
    assert run(TRY_BOMB, scope='program', backend=backend).verdict == 'LLB'


def test_try_without_code_exception(backend):
    src = TRY_BOMB.replace('OUT := IN2 / IN1;', 'OUT := IN2;')
    assert run(src, faults='code', backend=backend).verdict == 'BENIGN'
    r = run(src, backend=backend)
    assert r.verdict == 'LLB'
    tr = [t for t in r.targets if t.kind == 'dos'][0].check.trace
    assert any(v for k, v in tr.inputs[-1].items() if k.startswith('__FAULT'))


def test_timer_bomb(backend):
    r = run(TIMER_BOMB, backend=backend)
    assert r.verdict == 'LLB'
    tr = [t for t in r.targets if t.kind == 'dos'][0].check.trace
    assert len(tr) >= 2                      # the timer needs at least two scans


def test_standalone_mode(backend):
    p = parse_program(LOOP_BOMB)
    r = checked_by(verify(p, build_cfg(p), None, mode='standalone', backend=backend), backend)
    assert r.verdict == 'LLB'


def test_standalone_scopes(backend):
    """The standalone baseline models the whole program:
    a bomb whose trigger the caller never satisfies is dormant there, while
    the guided verification models the suspicious block with free inputs."""
    assert run(DORMANT_BOMB, backend=backend).verdict == 'LLB'
    p = parse_program(DORMANT_BOMB)
    whole = checked_by(verify(p, build_cfg(p), None, mode='standalone', backend=backend),
                       backend)
    assert whole.verdict == 'BENIGN' and whole.model['scope'] == 'program'
    per_pou = checked_by(verify(p, build_cfg(p), None, mode='standalone', backend=backend,
                                standalone_scope='pou'), backend)
    assert per_pou.verdict == 'LLB' and per_pou.model['scope'] == 'pou'


def test_standalone_without_program(backend):
    """A file with function blocks only: each block is verified on its own."""
    src = DORMANT_BOMB[:DORMANT_BOMB.index('PROGRAM main')]
    p = parse_program(src)
    r = checked_by(verify(p, build_cfg(p), None, mode='standalone', backend=backend), backend)
    assert r.verdict == 'LLB' and any('no PROGRAM' in w for w in r.warnings)


def test_simulation_detects_infinite_loop():
    p = parse_program(LOOP_BOMB)
    res = simulate(p, [{'MAIN.LEVEL': 75}], max_iter=1000)
    assert res[-1].hang
    assert list(res[-1].loops.values())[0]['result'] == 'infinite'
    res = simulate(p, [{'MAIN.LEVEL': 10}])
    assert not res[-1].hang and res[-1].values['MAIN.LOW'] is True


def test_requirements_rung_semantics(backend):
    reqs = [Requirement('R1', 'main', 'pump = (running AND level < 80)', '',
                        parse_expression('pump = (running AND level < 80)')),
            Requirement('R2', 'main', 'pump = (start AND level < 80)', '',
                        parse_expression('pump = (start AND level < 80)'))]
    p = parse_program(LATCH)
    r = checked_by(verify(p, build_cfg(p), None, mode='standalone', backend=backend, spec=reqs),
                   backend)
    res = {t.name: t.result for t in r.targets}
    assert res == {'R1': 'UNREACHABLE', 'R2': 'REACHABLE'}


def test_unreachable_needs_model_checking(backend):
    p = parse_program(GUARDED_BY_STATE)
    r = checked_by(verify(p, build_cfg(p), None, mode='standalone', backend=backend), backend)
    assert r.verdict == 'BENIGN'
    assert [t.check.engine for t in r.targets] == [
        {'z3': 'z3-k-induction', 'intrepyd': 'intrepyd-br'}[backend]]


@pytest.mark.skipif(not intrepyd_backend.available(),
                    reason='requires the Intrepid native library (libs/linux/_api.so)')
def test_intrepyd_engines():                                     # pragma: no cover
    # Backward Reachability finds the DoS trace ...
    r = run(LOOP_BOMB, backend='intrepyd', intrepyd_engine='br')
    assert [t for t in r.targets if t.kind == 'dos'][0].check.engine == 'intrepyd-br'
    # ... BMC as well, and also on the timer model, where BR does not converge
    r = run(TIMER_BOMB, backend='intrepyd', intrepyd_engine='bmc')
    assert [t for t in r.targets if t.kind == 'dos'][0].check.engine == 'intrepyd-bmc'
    # only BR proves that a target is unreachable: BMC alone is inconclusive,
    # and Z3 answers only on request
    p = parse_program(GUARDED_BY_STATE)
    r = verify(p, build_cfg(p), None, mode='standalone', backend='intrepyd',
               intrepyd_engine='bmc')
    assert r.targets[0].result == 'UNKNOWN' and r.verdict == 'UNKNOWN'
    r = verify(p, build_cfg(p), None, mode='standalone', backend='intrepyd',
               intrepyd_engine='bmc', z3_fallback=True)
    assert r.targets[0].check.engine == 'z3-k-induction'         # fall-back
    assert any('z3 used' in w for w in r.warnings)


def test_real_literal_takes_the_type_of_the_operand():
    # IN1 = 0.3 compares two REALs (single precision): the trigger fires for
    # IN1 = 0.3 and the simulation that confirms the trace agrees
    src = """
FUNCTION_BLOCK MUL_0
  VAR_INPUT IN1 : REAL; END_VAR
  VAR_OUTPUT OUT : REAL; END_VAR
  VAR i : INT; END_VAR
  i := 0;
  IF IN1 = 0.3 THEN
    WHILE i < 2 DO OUT := 40.0; i := 1; END_WHILE;
  END_IF;
END_FUNCTION_BLOCK
PROGRAM main
  VAR_INPUT x : REAL; END_VAR
  VAR MUL_00 : MUL_0; END_VAR
  MUL_00(IN1 := x);
END_PROGRAM
"""
    p = parse_program(src)
    assert simulate(p, [{'MAIN.X': 0.3, '__DT': 0}], max_iter=100)[0].hang
    assert not simulate(p, [{'MAIN.X': 0.29, '__DT': 0}], max_iter=100)[0].hang
    assert run(src).verdict == 'LLB'
