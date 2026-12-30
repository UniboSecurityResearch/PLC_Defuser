"""Command line: exit status, errors, evaluation summary."""

import os

import pytest

from conftest import DATASETS
from plc_defuser.cli import main
from plc_defuser.evaluate import benign_version, summarize, format_summary

WATER = os.path.join(DATASETS, 'Water_tank')
needs_data = pytest.mark.skipif(not os.path.isdir(WATER), reason='dataset not available')


@needs_data
def test_exit_status(backend, capsys):
    mal = os.path.join(WATER, 'malicious', 'mexit')
    leg = os.path.join(WATER, 'legitimate', 'lexit')
    assert main(['analyze', mal, '--backend', backend]) == 2
    assert main(['analyze', leg, '--backend', backend]) == 0
    standalone = ['--mode', 'standalone', '--spec', 'benign', '--backend', backend]
    assert main(['analyze', mal] + standalone) == 2
    assert main(['analyze', leg] + standalone) == 0
    assert main(['analyze', mal, '--mode', 'static']) == 2
    capsys.readouterr()


def test_memory_model(tmp_path, backend, capsys):
    path = tmp_path / 'p.st'
    path.write_text("""
PROGRAM main
VAR n AT %MW0 : INT; i : INT; END_VAR
IF n = 75 THEN WHILE i < 4 DO i := i * 1; END_WHILE; END_IF;
n := 3;
END_PROGRAM
""")
    for more, status in (([], 2), (['--memory-model', 'environment'], 2),
                         (['--memory-model', 'program'], 0)):
        for mode in 'guided', 'standalone':
            args = ['analyze', str(path), '--backend', backend, '--mode', mode] + more
            assert main(args) == status, args
    capsys.readouterr()


def test_errors_exit_with_status_1(tmp_path, capsys):
    assert main(['analyze', str(tmp_path / 'missing.st'), '--backend', 'z3']) == 1
    bad = tmp_path / 'plc.xml'
    bad.write_text('<project><types></project>')
    assert main(['analyze', str(bad), '--backend', 'z3']) == 1
    assert main(['st', str(bad)]) == 1
    assert 'malformed XML' in capsys.readouterr().err
    assert main(['evaluate', str(tmp_path / 'missing'), '--backend', 'z3']) == 1
    with pytest.raises(SystemExit) as e:
        main(['analyze', '--no-such-option'])
    assert e.value.code == 1
    capsys.readouterr()


@needs_data
def test_benign_version_of_files_and_relative_paths(monkeypatch):
    mal = os.path.join(WATER, 'malicious', 'mexit')
    leg = os.path.join(WATER, 'legitimate', 'lexit')
    assert benign_version(os.path.join(mal, 'plc.xml')) == os.path.abspath(leg)
    monkeypatch.chdir(mal)
    assert benign_version('.') == os.path.abspath(leg)
    with pytest.raises(ValueError):
        benign_version(os.path.dirname(DATASETS))


def test_summary_reports_errors():
    rows = [{'sample': 'a', 'label': 1, 'category': 'x', 'error': 'ValueError: boom'}]
    s = summarize(rows, ['guided'])
    assert s['errors'] == 1 and s['failed'][0]['sample'] == 'a'
    assert 'error: a: ValueError: boom' in format_summary(s, ['guided'])


@needs_data
def test_dataset_catalogue_lists_every_pair(tmp_path):
    import sys
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), 'scripts'))
    import dataset_catalogue
    dataset_catalogue.main(['--datasets', os.path.relpath(DATASETS), '--out', str(tmp_path), 'Water_tank'])
    rows = [l for l in open(str(tmp_path / 'Water_tank.md')) if l.startswith('| `')]
    assert len(rows) == 30
    # every malicious program adds exactly one loop that never ends, with its trigger
    bombs = [r.split(' | ')[2] for r in rows]
    assert all(b.startswith('`WHILE') and '<br>' not in b and ', if ' in b for b in bombs)
    assert any('`VALUE = 50`' in b or 'EQ(IN1 := VALUE, IN2 := 50)' in b for b in bombs)   # mexit
