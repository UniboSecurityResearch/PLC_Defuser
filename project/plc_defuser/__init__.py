"""
PLC-Defuser: detection of Ladder Logic Bombs in PLC control programs by
static analysis of the control flow graph and formal verification.

    from plc_defuser import analyze
    res = analyze('program.st', spec='swat')
    print(res.verdict)
"""

__version__ = '1.0.0'

from .loader import load_program            # noqa: E402,F401
from .pipeline import analyze               # noqa: E402,F401
