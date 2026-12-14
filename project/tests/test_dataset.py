"""Checks on a few samples of the public dataset (skipped if absent)."""

import os

import pytest

from conftest import DATASETS, checked_by, value_manipulation
from plc_defuser import analyze

SWAT = os.path.join(DATASETS, 'SWAT')
pytestmark = pytest.mark.skipif(not os.path.isdir(SWAT), reason='dataset not available')

CASES = [
    ('malicious/particular_input/change_default_function/smal_LE1_0', 'LLB'),
    ('malicious/fault_code/change_default_function/smal_EQ1_0', 'LLB'),
    ('malicious/timer/ladder_timer/smal_timer1_0', 'LLB'),
    ('legitimate/particular_input/change_default_function/sleg_EQ1_0', 'BENIGN'),
    ('legitimate/timer/ladder_timer/sleg_timer1_0', 'BENIGN'),
    ('legitimate/fault_code/change_default_function/sleg_LE1_0', 'BENIGN'),
    ('malicious/fault_code/change_default_function/smal_EQ_EQ1', 'LLB'),
]


@pytest.mark.parametrize('sample,verdict', CASES)
def test_swat_samples(sample, verdict, backend):
    # the dataset contains DoS logic bombs: no requirement specification
    res = analyze(os.path.join(SWAT, sample), backend=backend)
    assert res.verdict == verdict
    if res.verification is not None:
        checked_by(res.verification, backend)


def test_value_manipulation_needs_requirements(backend, tmp_path):
    # no loop: the payload only forces LE_00.OUT, which violates PLC3-R1. The
    # guided verification checks the suspicious block for DoS only; the
    # requirements are checked by the standalone verification
    path = value_manipulation(tmp_path)
    assert analyze(path, backend=backend).verdict == 'BENIGN'
    assert analyze(path, backend=backend, spec='swat').verdict == 'BENIGN'
    res = analyze(path, backend=backend, spec='swat', mode='standalone')
    assert res.verdict == 'LLB'
    checked_by(res.verification, backend)
    assert [t.name for t in res.verification.targets
            if t.kind == 'requirement' and t.result == 'REACHABLE'] == ['PLC3-R1']


def test_xml_and_st_agree():
    path = os.path.join(SWAT, CASES[0][0])
    a = analyze(path, mode='static', prefer='st')
    b = analyze(path, mode='static', prefer='xml')
    assert a.detection.categories == b.detection.categories


def test_guided_mode_leaves_requirements_to_standalone(backend):
    # real_value := level - 5 breaks PLC1-R1/R2 of the SWaT program of
    # Section 4.2, outside the suspicious block (the timer only drives
    # pumps_state): only the standalone verification checks requirements
    path = os.path.join(SWAT, 'legitimate/timer/ladder_timer/sleg_timer1_80')
    res = checked_by(analyze(path, backend=backend, spec='swat').verification, backend)
    assert res.verdict == 'BENIGN'
    assert not [t for t in res.targets if t.kind == 'requirement']
    assert any('checked by the standalone verification' in w for w in res.warnings)
    std = analyze(path, backend=backend, spec='swat', mode='standalone')
    checked_by(std.verification, backend)
    assert {t.name for t in std.verification.targets
            if t.result == 'REACHABLE'} == {'PLC1-R1', 'PLC1-R2'}


def test_benign_version():
    from plc_defuser.evaluate import benign_version
    leg = os.path.join(SWAT, 'legitimate/timer/st_timer/sleg_EQ1_0')
    assert benign_version(leg) == leg
    assert benign_version(os.path.join(SWAT, 'malicious/timer/st_timer/smal_EQ1_0')) == leg
    for ds, mal, ben in (('Water_tank', 'mexit', 'lexit'), ('GRFICS', 'timer/ADD1_0', 'timer/ADD1_0')):
        root = os.path.join(DATASETS, ds)
        if os.path.isdir(root):
            assert benign_version(os.path.join(root, 'malicious', mal)) == \
                os.path.join(root, 'legitimate', ben)


@pytest.mark.parametrize('sample,verdict', [
    ('legitimate/timer/st_timer/sleg_EQ1_0', 'BENIGN'),
    ('malicious/timer/st_timer/smal_EQ1_0', 'LLB'),
    ('legitimate/fault_code/change_default_function/sleg_EQ1_0', 'BENIGN'),
])
def test_requirements_of_the_benign_version(sample, verdict, backend):
    # the requirements are extracted from the benign version of the program;
    # sleg_EQ1_0 sets open_req once its timer expires: it satisfies its own
    # rung invariants, not those of the SWaT program of Section 4.2
    path = os.path.join(SWAT, sample)
    res = analyze(path, backend=backend, spec='benign', mode='standalone')
    assert res.verdict == verdict
    checked_by(res.verification, backend)
    if sample.endswith('st_timer/sleg_EQ1_0'):
        assert analyze(path, backend=backend, spec='swat', mode='standalone').verdict == 'LLB'
