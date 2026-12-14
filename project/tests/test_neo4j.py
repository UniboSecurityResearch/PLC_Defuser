"""Optional Neo4j export: run only when a database is reachable.

    docker run -d -p 127.0.0.1:7687:7687 -e NEO4J_AUTH=neo4j/<password> neo4j:5
    NEO4J_BOLT_URL=bolt://neo4j:<password>@localhost:7687 python -m pytest tests/test_neo4j.py
"""
import os

import pytest

from plc_defuser.cfg import build_cfg
from plc_defuser.st import parse_program

from programs import LOOP_BOMB

neo4j = pytest.importorskip('neo4j', reason='the neo4j driver is not installed')
if not os.environ.get('NEO4J_BOLT_URL'):
    pytest.skip('NEO4J_BOLT_URL not set', allow_module_level=True)

from plc_defuser.cfg.neo4j_export import export_neo4j, _connect  # noqa: E402

ENTITY = 'plc-defuser-test'


@pytest.fixture
def session():
    driver = _connect()
    with driver.session() as s:
        yield s
        s.run('MATCH (n:Block {entity: $e}) DETACH DELETE n', e=ENTITY)
    driver.close()


def test_export_round_trip(session):
    pcfg = build_cfg(parse_program(LOOP_BOMB))
    n, r = export_neo4j(pcfg, entity=ENTITY, clear=True)
    blocks = {b.id: b for cfg in pcfg for b in cfg.blocks.values()}
    edges = {(e.src, e.dst, e.label) for cfg in pcfg for e in cfg.edges}
    assert n == len(blocks)
    got = {rec['name']: rec for rec in session.run(
        'MATCH (n:Block {entity: $e}) RETURN n.name AS name, labels(n) AS labels, '
        'n.condition AS cond', e=ENTITY)}
    assert set(got) == set(blocks)
    for bid, b in blocks.items():
        if b.condition is not None:
            assert got[bid]['cond'] == str(b.condition)
            assert 'ConditionBlock' in got[bid]['labels']
    assert {(rec['a'], rec['b'], rec['l']) for rec in session.run(
        'MATCH (a:Block {entity: $e})-[r:nextBlk]->(b) RETURN a.name AS a, b.name AS b, '
        'r.label AS l', e=ENTITY)} == edges
    # exporting again does not duplicate anything
    export_neo4j(pcfg, entity=ENTITY)
    assert session.run('MATCH (n:Block {entity: $e}) RETURN count(n) AS c',
                       e=ENTITY).single()['c'] == len(blocks)


def test_explorer_queries(session):
    """Cypher queries that walk the exported graph."""
    pcfg = build_cfg(parse_program(LOOP_BOMB))
    export_neo4j(pcfg, entity=ENTITY, clear=True)
    conds = session.run('MATCH (n:ConditionBlock {entity: $e}) RETURN n', e=ENTITY).values()
    assert len(conds) == sum(1 for cfg in pcfg for b in cfg.blocks.values()
                             if b.kind == 'decision')
    inits = session.run('MATCH (n:InitBlock {entity: $e}) RETURN n', e=ENTITY).values()
    assert inits and all('vars_local' in n for (n,) in inits)
    roots = {rec['name'] for rec in session.run(
        "MATCH (n:Block {entity: $e})-[r:nextBlk]-() WITH n, "
        "sum(CASE WHEN endnode(r) = n THEN 1 ELSE 0 END) AS indegree WHERE indegree = 0 "
        "RETURN n.name AS name", e=ENTITY)}
    assert {cfg.entry for cfg in pcfg} <= roots
