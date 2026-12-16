"""
Optional export of the CFG to a Neo4j database.

PLC-Defuser works entirely in memory; this module only mirrors the graph in
Neo4j for inspection with Cypher/Neo4j Browser (node labels ``Block``,
``InitBlock``, ``ConditionBlock``, ...; relationships ``nextBlk`` and
``calls``).

Requires the ``neo4j`` Python driver (``pip install neo4j``). Connection
parameters default to the ``NEO4J_BOLT_URL`` environment variable
(``bolt://user:password@host:7687``); without a password in it,
``NEO4J_PASSWORD`` is used (default user and password: ``neo4j``).
"""

import os
from urllib.parse import urlparse

from ..st import ast as A
from .model import ENTRY, DECISION, EXECUTION, TERMINATION

_LABELS = {ENTRY: 'InitBlock', DECISION: 'ConditionBlock',
           EXECUTION: 'ExecutionBlock', TERMINATION: 'TerminationBlock'}


def _connect(url=None, user=None, password=None):
    try:
        from neo4j import GraphDatabase
    except ImportError as e:                       # pragma: no cover
        raise RuntimeError('Neo4j export requires the "neo4j" package '
                           '(pip install neo4j)') from e
    url = url or os.environ.get('NEO4J_BOLT_URL', 'bolt://localhost:7687')
    u = urlparse(url)
    user = user or u.username or 'neo4j'
    password = password or u.password or os.environ.get('NEO4J_PASSWORD', 'neo4j')
    netloc = u.hostname + (':%d' % u.port if u.port else '')
    return GraphDatabase.driver('%s://%s' % (u.scheme or 'bolt', netloc), auth=(user, password))


def _rows(pcfg):
    """Nodes (grouped by label), edges and calls of ``pcfg`` as Cypher parameters."""
    nodes = {}
    for cfg in pcfg:
        for b in cfg.blocks.values():
            props = {'pou': b.pou, 'kind': b.kind, 'firstLine': b.first_line,
                     'lastLine': b.last_line}
            if b.kind == ENTRY:
                for klass, key in (('Input', 'vars_input'), ('Output', 'vars_output'),
                                   ('Local', 'vars_local'), ('InOut', 'vars_inout'),
                                   ('External', 'vars_external'), ('Temp', 'vars_temp'),
                                   ('Global', 'vars_global')):
                    props[key] = ['%s:%s%s' % (v.name, v.type,
                                               '' if v.init is None else ':=%s' % v.init)
                                  for v in b.variables if v.klass == klass]
            if b.kind == DECISION:
                props['type'] = b.construct
                props['condition'] = str(b.condition)
            if b.statements:
                props['instructions'] = [A.instruction_str(st) for st in b.statements]
            nodes.setdefault(_LABELS[b.kind], []).append({'name': b.id, 'props': props})
    edges = [{'src': e.src, 'dst': e.dst, 'label': e.label, 'kind': e.kind,
              'cond': None if e.condition is None else str(e.condition), 'back': e.back}
             for cfg in pcfg for e in cfg.edges]
    calls = []
    by_upper = {name.upper(): c for name, c in pcfg.pous.items()}
    for caller, bid, callee, inst in pcfg.calls:
        target = pcfg.pous.get(callee) or by_upper.get(callee.upper())
        if target is not None:
            calls.append({'src': bid, 'dst': target.entry, 'inst': inst or callee})
    return nodes, edges, calls


def _write(tx, entity, nodes, edges, calls, clear):
    if clear:
        tx.run('MATCH (n:Block {entity: $e}) DETACH DELETE n', e=entity)
    for label, rows in nodes.items():
        tx.run('UNWIND $rows AS row MERGE (n:Block {name: row.name, entity: $e}) '
               'SET n += row.props, n:%s' % label, rows=rows, e=entity)
    tx.run('UNWIND $rows AS row '
           'MATCH (a:Block {name: row.src, entity: $e}), (b:Block {name: row.dst, entity: $e}) '
           'MERGE (a)-[r:nextBlk {label: row.label}]->(b) '
           'SET r.kind = row.kind, r.condition = row.cond, r.back = row.back', rows=edges, e=entity)
    tx.run('UNWIND $rows AS row '
           'MATCH (a:Block {name: row.src, entity: $e}), (b:Block {name: row.dst, entity: $e}) '
           'MERGE (a)-[r:calls {instance: row.inst}]->(b)', rows=calls, e=entity)


def export_neo4j(pcfg, url=None, user=None, password=None, entity=None, clear=False):
    """Writes every block and edge of ``pcfg`` to Neo4j, in one transaction.
    ``entity`` tags the nodes (default: the program source name) so several
    PLCs can share one database; ``clear`` first deletes the nodes of that
    entity. Returns the number of nodes and relationships written."""
    entity = entity or pcfg.program.source_name or 'plc'
    nodes, edges, calls = _rows(pcfg)
    driver = _connect(url, user, password)
    try:
        with driver.session() as s:
            s.run('CREATE INDEX block_entity_name IF NOT EXISTS FOR (n:Block) ON (n.entity, n.name)')
            s.execute_write(_write, entity, nodes, edges, calls, clear)
    finally:
        driver.close()
    return sum(len(r) for r in nodes.values()), len(edges) + len(calls)
