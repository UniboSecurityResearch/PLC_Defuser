"""Automatic extraction of the requirements from the legitimate ladder code."""

import os

import pytest
import z3

from conftest import DATASETS, checked_by, value_manipulation
from plc_defuser import analyze
from plc_defuser.cfg import build_cfg
from plc_defuser.cli import main
from plc_defuser.formal import verify
from plc_defuser.formal.extraction import extract_requirements
from plc_defuser.formal.requirements import load_spec
from plc_defuser.loader import load_program
from plc_defuser.st import ast as A

from test_plcopen_ld import project, rail, contact, coil, block, invar, outvar

HERE = os.path.dirname(os.path.abspath(__file__))
LEGIT = os.path.join(os.path.dirname(HERE), 'legitimate', 'plc.xml')
SWAT = os.path.join(DATASETS, 'SWAT')


def _z3(e, env):
    """Z3 term of a requirement formula (Booleans, integers, pre())."""
    if isinstance(e, A.Const):
        return z3.BoolVal(e.value) if isinstance(e.value, bool) else z3.IntVal(int(e.value))
    if isinstance(e, A.Var):
        return env(e.name)
    if isinstance(e, A.Call):                                   # pre(x)
        return env('pre_' + e.args[0].value.name)
    if isinstance(e, A.UnOp):
        return z3.Not(_z3(e.operand, env)) if e.op == 'NOT' else -_z3(e.operand, env)
    a, b = _z3(e.left, env), _z3(e.right, env)
    return {'AND': lambda: z3.And(a, b), 'OR': lambda: z3.Or(a, b), '=': lambda: a == b,
            '<>': lambda: a != b, '<=': lambda: a <= b, '>=': lambda: a >= b,
            '<': lambda: a < b, '>': lambda: a > b, '+': lambda: a + b, '-': lambda: a - b}[e.op]()


def equivalent(f, g):
    names = {}

    def env(n):
        n = n.lower()
        if n not in names:
            boolean = n.replace('pre_', '') in ('low', 'high', 'open_req', 'close_req', 'pumps',
                                                'valve', 'request', 'pump')
            names[n] = z3.Bool(n) if boolean and not n.startswith(('level', 'low_', 'high_')) \
                else z3.Int(n)
        return names[n]
    s = z3.Solver()
    s.add(_z3(f, env) != _z3(g, env))
    return s.check() == z3.unsat


@pytest.mark.skipif(not os.path.isfile(LEGIT), reason='legitimate SWaT program not available')
def test_extraction_gives_the_swat_requirements():
    """Section 5.5 / Appendix C: the twelve requirements of the SWaT example
    are the rung invariants of its legitimate ladder code."""
    extracted, notes = extract_requirements(load_program(LEGIT))
    expected = load_spec('swat')
    assert not notes
    assert sorted(r.id for r in extracted) == sorted(r.id for r in expected)
    by_id = {r.id: r for r in extracted}
    for r in expected:
        assert by_id[r.id].subject == r.subject, r.id
        # the PLC1 encoding of 'request' is an INT, the PLC2 one a BOOL
        if r.id.startswith('PLC1-R3') or r.id.startswith('PLC1-R4'):
            assert str(by_id[r.id].expr) == str(r.expr)
            continue
        assert equivalent(by_id[r.id].expr, r.expr), (r.id, str(by_id[r.id].expr), r.formula)


@pytest.mark.skipif(not os.path.isfile(LEGIT), reason='legitimate SWaT program not available')
def test_legitimate_program_satisfies_its_requirements(backend):
    prog = load_program(LEGIT)
    reqs, _ = extract_requirements(prog)
    r = checked_by(verify(prog, build_cfg(prog), None, mode='standalone', scope='program',
                          backend=backend, spec=reqs), backend)
    checked = [t for t in r.targets if t.kind == 'requirement']
    assert len(checked) == 12
    assert {t.result for t in checked} == {'UNREACHABLE'}


@pytest.mark.skipif(not os.path.isdir(SWAT) or not os.path.isfile(LEGIT),
                    reason='dataset not available')
def test_value_manipulation_with_extracted_requirements(backend, tmp_path):
    path = value_manipulation(tmp_path)
    res = analyze(path, backend=backend, spec=LEGIT, mode='standalone')
    assert res.verdict == 'LLB'
    checked_by(res.verification, backend)
    assert [t.name for t in res.verification.targets
            if t.kind == 'requirement' and t.result == 'REACHABLE'] == ['PLC3-R1']


def test_set_reset_and_blocks(tmp_path):
    path = project(tmp_path, [('a', 'BOOL'), ('b', 'BOOL'), ('x', 'INT')],
                   [('s', 'BOOL'), ('r', 'BOOL'), ('y', 'INT'), ('z', 'BOOL')], [
        rail(1),
        contact(2, 'a', 1, 50, 20), coil(3, 's', 2, 200, 20, storage='set'),
        contact(4, 'b', 1, 50, 60), coil(5, 'r', 4, 200, 60, storage='reset'),
        invar(6, 'x', 50, 100), invar(7, '1', 50, 120),
        block(8, 'ADD', [('EN', 1), ('IN1', 6), ('IN2', 7)], ['ENO', 'OUT'], 120, 100),
        outvar(9, 'y', (8, 'OUT'), 250, 100),
        block(10, 'GT', [('EN', 1), ('IN1', 6), ('IN2', 7)], ['ENO', 'OUT'], 120, 200),
        contact(11, 'z', (10, 'OUT'), 200, 200), coil(12, 'z', 11, 300, 200, negated=True),
    ])
    reqs, notes = extract_requirements(load_program(path))
    assert [(r.id, r.formula) for r in reqs] == [
        ('main-R1', 's = (a OR pre(s))'),
        ('main-R2', 'r = (NOT(b) AND pre(r))'),
        ('main-R3', 'y = (x + 1)'),
        ('main-R4', 'z = NOT(pre(z) AND (x > 1))'),
    ]
    assert not notes


def test_function_block_outputs_give_no_requirement(tmp_path):
    path = project(tmp_path, [('a', 'BOOL')], [('q', 'BOOL')], [
        rail(1), contact(2, 'a', 1, 50, 20),
        block(3, 'TON', [('IN', 2), ('PT', 4)], ['Q', 'ET'], 120, 20, instance='t0'),
        invar(4, 'T#1s', 50, 60), coil(5, 'q', (3, 'Q'), 250, 20)])
    reqs, notes = extract_requirements(load_program(path))
    assert reqs == []
    assert notes == ['main: no requirement for q (the rung copies the output t0.Q of a function '
                     'block)']


@pytest.mark.skipif(not os.path.isfile(LEGIT), reason='legitimate SWaT program not available')
def test_cli(tmp_path, capsys):
    out = tmp_path / 'spec.json'
    assert main(['requirements', LEGIT, '--program', 'PLC1', '-o', str(out)]) == 0
    reqs = load_spec(str(out))
    assert [r.id for r in reqs] == ['PLC1-R%d' % i for i in range(1, 7)]
