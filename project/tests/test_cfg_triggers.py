from plc_defuser.st import parse_program
from plc_defuser.st import ast as A
from plc_defuser.cfg import build_cfg, DECISION
from plc_defuser.triggers import detect, path_conditions, formula_str

from programs import LOOP_BOMB, LEGIT_LE, TRY_BOMB, TIMER_BOMB, LATCH


def test_cfg_structure_fig8():
    # Fig. 6 / Fig. 8: two IF decision blocks, the WHILE loop
    # inside the execution block b5, edge attributes IN1 <= IN2, IN1 > IN2,
    # IN1 = 75 and IN1 <> 75
    p = parse_program(LOOP_BOMB)
    cfg = build_cfg(p)['LE_0']
    blocks = list(cfg.blocks.values())
    assert [b.kind for b in blocks] == ['entry', 'execution', 'decision', 'execution',
                                        'execution', 'decision', 'execution', 'termination']
    assert [b.construct for b in cfg.decision_blocks()] == ['IF', 'IF']
    assert not any(e.back for e in cfg.edges)
    assert [A.instruction_str(s) for s in blocks[6].statements] == \
        ['WHILE i < 4 DO OUT := TRUE; END_WHILE;']
    assert sorted(str(e.condition) for e in cfg.edges if e.condition is not None) == \
        ['IN1 <= IN2', 'IN1 <> 75', 'IN1 = 75', 'IN1 > IN2']
    entry = cfg.blocks[cfg.entry]
    assert {(v.name, v.type, v.klass) for v in entry.variables} == {
        ('IN1', 'INT', 'Input'), ('IN2', 'INT', 'Input'), ('OUT', 'BOOL', 'Output'),
        ('i', 'INT', 'Local')}
    assert all(b.pou == 'LE_0' for b in blocks)


def test_path_condition_of_loop():
    p = parse_program(LOOP_BOMB)
    cfg = build_cfg(p)['LE_0']
    pcs = path_conditions(cfg)
    loop = [b for b in cfg.blocks.values() if cfg.loops_in(b.id)][0]
    assert str(pcs[loop.id]) == 'IN1 = 75'
    assert str(pcs[cfg.exit]) == 'TRUE'


def test_loop_with_branches_gets_a_decision_block():
    p = parse_program(LOOP_BOMB.replace('      OUT := TRUE;\n    END_WHILE;',
                                        '      IF IN2 = 3 THEN EXIT; END_IF;\n    END_WHILE;'))
    cfg = build_cfg(p)['LE_0']
    assert [b.construct for b in cfg.decision_blocks()] == ['IF', 'IF', 'WHILE', 'IF']
    assert any(e.back for e in cfg.edges)


def test_input_constraint_detected():
    r = detect(parse_program(LOOP_BOMB))
    assert r.suspicious
    t = r.triggers[0]
    assert t.categories == ['Input Constraints']
    assert t.pou == 'LE_0' and t.loops
    # the boolean formula of block b5 in Section 5.3
    assert formula_str(t.path_condition) == 'IN1 = 75 ∧ (IN1 <= IN2 ∨ IN1 > IN2)'


def test_legit_comparison_not_suspicious():
    assert not detect(parse_program(LEGIT_LE)).suspicious


def test_error_handling_and_time():
    assert 'Error Handling' in detect(parse_program(TRY_BOMB)).categories
    assert 'Time Dependencies' in detect(parse_program(TIMER_BOMB)).categories


def test_state_dependency():
    r = detect(parse_program(LATCH))
    assert r.categories == []          # the latch only drives an assignment, no decision
    src = LATCH.replace('pump := running AND level < 80;',
                        'IF running THEN pump := level < 80; END_IF;')
    assert 'State Dependencies' in detect(parse_program(src)).categories


def test_category_selection():
    r = detect(parse_program(TRY_BOMB), categories=['Time Dependencies'])
    assert not r.suspicious
