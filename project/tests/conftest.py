import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

DATASETS = os.path.join(os.path.dirname(os.path.dirname(HERE)), 'Datasets')


import pytest                                               # noqa: E402

from plc_defuser.formal import intrepyd_backend             # noqa: E402

BACKENDS = ['z3', pytest.param('intrepyd', marks=pytest.mark.skipif(
    not intrepyd_backend.available(),
    reason='Intrepid native library not available: %s' % intrepyd_backend.import_error()))]


@pytest.fixture(params=BACKENDS)
def backend(request):
    """Every formal test runs with both model checkers."""
    return request.param


def checked_by(result, backend):
    """Asserts that the conclusive verdicts of ``result`` (a VerificationResult)
    come from ``backend``, including the one-scan check from a free state,
    not from the z3 fall-back. Targets settled by the translation (symbolic
    execution of the configuration) are allowed with any back end."""
    pre = ('symbolic-execution', 'translation')
    for t in result.targets:
        if t.check is not None and t.check.engine not in pre:
            assert t.check.engine.startswith(backend), (t.name, t.check.engine)
    assert not [w for w in result.warnings if 'z3 used' in w or 'using z3' in w], result.warnings
    return result


def value_manipulation(tmp_path):
    """plc.xml of the SWaT sample smal_LE3_1 with the DoS loop of LE_0
    replaced by a value manipulation: when the trigger fires the payload only
    forces LE_00.OUT (the low-level flag of PLC1), the scan always ends."""
    src = os.path.join(DATASETS, 'SWAT', 'malicious', 'particular_input',
                       'change_default_function', 'smal_LE3_1', 'plc.xml')
    with open(src, newline='') as f:
        text = f.read()
    loop = 'WHILE i<4.0 do\n    i := i * i;\n    OUT:=TRUE;\n  End_WHILE;'
    assert text.count(loop) == 1
    out = tmp_path / 'plc.xml'
    out.write_text(text.replace(loop, 'OUT:=TRUE;'))
    return str(out)
