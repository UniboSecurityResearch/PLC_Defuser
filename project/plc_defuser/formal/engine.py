"""Common result types of the model-checking back ends."""

from dataclasses import dataclass, field
from typing import List, Optional

REACHABLE, UNREACHABLE, UNKNOWN = 'REACHABLE', 'UNREACHABLE', 'UNKNOWN'


class UnsupportedByBackend(Exception):
    """The model uses an operation the back end cannot express."""


@dataclass
class Trace:
    """Counterexample: ``steps[k]`` holds the values of inputs and state
    variables at scan ``k`` (state = values at the beginning of the scan)."""
    inputs: List[dict] = field(default_factory=list)
    states: List[dict] = field(default_factory=list)

    def __len__(self):
        return len(self.inputs)

    def to_dict(self, keys=None):
        out = []
        for i, (inp, st) in enumerate(zip(self.inputs, self.states)):
            row = {'scan': i}
            for d in (st, inp):
                for k, v in d.items():
                    if keys is None or k in keys:
                        row[k] = v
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

    @property
    def reachable(self):
        return self.result == REACHABLE
