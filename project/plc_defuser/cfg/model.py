"""
Control Flow Graph data model (Sections 2.3 and 5.2).

A CFG ``G = (B, E)`` is built for every POU. Blocks are classified as entry,
decision, execution or termination blocks; edges are either sequential or
conditional, and conditional edges carry the condition that must hold for the
control to flow along them.

The graph lives in memory; exporting it to Neo4j is optional
(:mod:`plc_defuser.cfg.neo4j_export`).
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from ..st import ast as A

ENTRY, DECISION, EXECUTION, TERMINATION = 'entry', 'decision', 'execution', 'termination'
SEQUENTIAL, CONDITIONAL = 'sequential', 'conditional'


@dataclass
class Block:
    id: str
    pou: str
    kind: str
    construct: Optional[str] = None      # IF, ELSIF, CASE, TRY, ENABLE; WHILE, FOR, REPEAT
                                         # for loops whose body branches
    condition: Optional[A.Expr] = None   # decision blocks: condition / CASE selector
    statements: List[A.Stmt] = field(default_factory=list)
    variables: List[A.VarDecl] = field(default_factory=list)   # entry block attributes
    first_line: int = 0
    last_line: int = 0
    node: Optional[A.Stmt] = None        # AST node of a decision block

    @property
    def index(self):
        return int(self.id[1:])

    def label(self):
        if self.kind == ENTRY:
            return 'ENTRY %s' % self.pou
        if self.kind == TERMINATION:
            return 'END %s' % self.pou
        if self.kind == DECISION:
            if self.construct == 'TRY':
                return '__TRY'
            return '%s %s' % (self.construct, self.condition)
        return '\n'.join(A.instruction_str(s) for s in self.statements)

    def to_dict(self):
        d = {'id': self.id, 'pou': self.pou, 'kind': self.kind,
             'first_line': self.first_line, 'last_line': self.last_line}
        if self.construct:
            d['construct'] = self.construct
        if self.condition is not None:
            d['condition'] = str(self.condition)
        if self.statements:
            d['instructions'] = [A.instruction_str(s) for s in self.statements]
        if self.variables:
            d['variables'] = [v.to_dict() for v in self.variables]
        return d


@dataclass
class Edge:
    src: str
    dst: str
    kind: str = SEQUENTIAL
    condition: Optional[A.Expr] = None
    label: str = ''                     # true/false/case/else/loop_body/loop_exit/try/catch/enable/skip
    back: bool = False                  # loop back edge

    def to_dict(self):
        d = {'src': self.src, 'dst': self.dst, 'kind': self.kind, 'label': self.label}
        if self.condition is not None:
            d['condition'] = str(self.condition)
        if self.back:
            d['back'] = True
        return d


class PouCFG:
    """CFG of a single POU (one entry block, one termination block)."""

    def __init__(self, pou):
        self.pou = pou
        self.blocks: Dict[str, Block] = {}
        self.edges: List[Edge] = []
        self.entry: Optional[str] = None
        self.exit: Optional[str] = None
        self._succ = {}
        self._pred = {}

    @property
    def name(self):
        return self.pou.name

    def add_block(self, block):
        self.blocks[block.id] = block
        self._succ.setdefault(block.id, [])
        self._pred.setdefault(block.id, [])
        return block

    def add_edge(self, edge):
        for e in self._succ[edge.src]:
            if e.dst == edge.dst and e.label == edge.label and str(e.condition) == str(edge.condition):
                return e
        self.edges.append(edge)
        self._succ[edge.src].append(edge)
        self._pred[edge.dst].append(edge)
        return edge

    def succ(self, bid):
        return self._succ.get(bid, [])

    def pred(self, bid):
        return self._pred.get(bid, [])

    def topological_order(self):
        """Blocks ordered so that every non-back edge goes forward."""
        order = []
        seen = set()
        indeg = {b: 0 for b in self.blocks}
        for e in self.edges:
            if not e.back:
                indeg[e.dst] += 1
        ready = [b for b in self.blocks if indeg[b] == 0]
        ready.sort(key=lambda b: self.blocks[b].index)
        while ready:
            b = ready.pop(0)
            if b in seen:
                continue
            seen.add(b)
            order.append(b)
            for e in self.succ(b):
                if e.back:
                    continue
                indeg[e.dst] -= 1
                if indeg[e.dst] == 0:
                    ready.append(e.dst)
            ready.sort(key=lambda x: self.blocks[x].index)
        # unreachable leftovers (dead code after EXIT/RETURN)
        for b in sorted(self.blocks, key=lambda x: self.blocks[x].index):
            if b not in seen:
                order.append(b)
        return order

    def reachable_from(self, bid, include_back=False):
        out = set()
        stack = [bid]
        while stack:
            b = stack.pop()
            if b in out:
                continue
            out.add(b)
            for e in self.succ(b):
                if include_back or not e.back:
                    stack.append(e.dst)
        return out

    def decision_blocks(self):
        return [b for b in self.blocks.values() if b.kind == DECISION]

    def loops_in(self, bid):
        """Loop statements of a block: the loop of a loop decision block, or
        the loops kept whole in an execution block."""
        b = self.blocks[bid]
        if b.kind == DECISION:
            return [b.node] if b.construct in ('WHILE', 'FOR', 'REPEAT') else []
        return [s for s in b.statements if isinstance(s, (A.While, A.For, A.Repeat))]

    def to_dict(self):
        return {'pou': self.pou.name, 'pou_type': self.pou.kind, 'language': self.pou.language,
                'entry': self.entry, 'termination': self.exit,
                'blocks': [b.to_dict() for b in self.blocks.values()],
                'edges': [e.to_dict() for e in self.edges]}


class ProgramCFG:
    """The CFGs of every POU of a PLC program, plus the call relations
    between POUs (which program/FB instance invokes which user POU)."""

    def __init__(self, program):
        self.program = program
        self.pous: Dict[str, PouCFG] = {}
        # (caller POU, block id, callee POU type, instance name)
        self.calls = []

    def __iter__(self):
        return iter(self.pous.values())

    def __getitem__(self, name):
        return self.pous[name]

    def block(self, bid):
        for cfg in self.pous.values():
            if bid in cfg.blocks:
                return cfg, cfg.blocks[bid]
        raise KeyError(bid)

    def callers_of(self, pou_name):
        return [c for c in self.calls if c[2].upper() == pou_name.upper()]

    def stats(self):
        nb = sum(len(c.blocks) for c in self)
        ne = sum(len(c.edges) for c in self)
        nd = sum(len(c.decision_blocks()) for c in self)
        return {'pous': len(self.pous), 'blocks': nb, 'edges': ne, 'decision_blocks': nd}

    def to_dict(self):
        return {'source': self.program.source_name,
                'pous': [c.to_dict() for c in self],
                'calls': [{'caller': a, 'block': b, 'callee': c, 'instance': d}
                          for a, b, c, d in self.calls]}
