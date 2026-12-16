"""
PLC-Defuser: detection of Ladder Logic Bombs in PLC control programs by
static analysis of the control flow graph and formal verification.

    from plc_defuser import analyze
    res = analyze('program.st')                                  # guided (PLC-Defuser)
    print(res.verdict)                                           # LLB, BENIGN or UNKNOWN
    res = analyze('program.st', mode='standalone', spec='swat')  # whole program and requirements
"""

__version__ = '2.0.0'

from .loader import load_program            # noqa: E402,F401
from .pipeline import analyze               # noqa: E402,F401
