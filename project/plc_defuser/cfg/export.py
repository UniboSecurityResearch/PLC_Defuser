"""Exports of the in-memory CFG: JSON and Graphviz DOT."""

import json

from .model import ENTRY, DECISION, TERMINATION, CONDITIONAL

_SHAPES = {ENTRY: 'invhouse', DECISION: 'diamond', TERMINATION: 'house'}
_COLORS = {ENTRY: '#d5e8d4', DECISION: '#fff2cc', TERMINATION: '#f8cecc'}


def to_json(pcfg, path=None, indent=2):
    text = json.dumps(pcfg.to_dict(), indent=indent)
    if path:
        with open(path, 'w') as f:
            f.write(text)
    return text


def _esc(text, limit=60):
    lines = []
    for line in str(text).split('\n'):
        if len(line) > limit:
            line = line[:limit - 3] + '...'
        lines.append(line.replace('\\', '\\\\').replace('"', '\\"'))
    if len(lines) > 12:
        lines = lines[:11] + ['... (%d more)' % (len(lines) - 11)]
    return '\\l'.join(lines) + '\\l'


def to_dot(pcfg, path=None, pous=None, highlight=()):
    """Graphviz rendering; ``highlight`` is a set of block ids (e.g. the
    blocks of a suspicious path) drawn in red."""
    highlight = set(highlight)
    out = ['digraph CFG {', '  node [fontname="monospace", fontsize=9, style=filled];',
           '  edge [fontname="monospace", fontsize=8];', '  compound=true;']
    for i, cfg in enumerate(pcfg):
        if pous and cfg.name not in pous:
            continue
        out.append('  subgraph cluster_%d {' % i)
        out.append('    label="%s %s";' % (cfg.pou.kind, cfg.name))
        for b in cfg.blocks.values():
            attrs = {'shape': _SHAPES.get(b.kind, 'box'),
                     'fillcolor': _COLORS.get(b.kind, '#dae8fc')}
            text = '%s: %s' % (b.id, b.label())
            if b.kind == ENTRY:
                text += '\n' + '\n'.join('%s %s : %s' % (v.klass, v.name, v.type)
                                         for v in b.variables)
            if b.id in highlight:
                attrs['color'] = 'red'
                attrs['penwidth'] = '2'
            a = ', '.join('%s="%s"' % kv for kv in attrs.items())
            out.append('    %s [label="%s", %s];' % (b.id, _esc(text), a))
        for e in cfg.edges:
            attrs = []
            if e.kind == CONDITIONAL:
                attrs.append('label="%s"' % _esc('%s: %s' % (e.label, e.condition), 40)[:-2])
            if e.back:
                attrs.append('style=dashed')
            if e.src in highlight and e.dst in highlight:
                attrs.append('color=red')
            out.append('    %s -> %s%s;' % (e.src, e.dst,
                                            ' [%s]' % ', '.join(attrs) if attrs else ''))
        out.append('  }')
    out.append('}')
    text = '\n'.join(out)
    if path:
        with open(path, 'w') as f:
            f.write(text)
    return text
