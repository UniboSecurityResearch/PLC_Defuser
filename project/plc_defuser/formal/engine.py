"""Common result types of the model-checking back ends."""

from dataclasses import dataclass, field
from typing import List, Optional

REACHABLE, UNREACHABLE, UNKNOWN = 'REACHABLE', 'UNREACHABLE', 'UNKNOWN'


class UnsupportedByBackend(Exception):
    """The model uses an operation the back end cannot express."""


@dataclass
class Trace:
    """Counterexample: ``inputs[k]`` and ``states[k]`` hold the values of
    the inputs and of the state variables at scan ``k`` (the state at the
    beginning of the scan)."""
    inputs: List[dict] = field(default_factory=list)
    states: List[dict] = field(default_factory=list)

    def __len__(self):
        return len(self.inputs)

    def to_dict(self):
        out = []
        for i, (inp, st) in enumerate(zip(self.inputs, self.states)):
            row = {'scan': i}
            row.update(st)
            row.update(inp)
            out.append(row)
        return out


@dataclass
class CheckResult:
    target: str
    result: str
    engine: str
    depth: Optional[int] = None
    trace: Optional[Trace] = None
    time: float = 0.0
    note: str = ''
