"""Per-sample catalogue of the datasets (``docs/datasets/<dataset>.md``).

For every malicious sample and its benign version, the catalogue shows what
the benign program changes with respect to the base program of the dataset,
and what the malicious program changes with respect to the benign one: the
trigger, the payload, the place where the bomb is called, and the full
difference. Ladder rungs are written in the Structured Text that PLC-Defuser
produces from them (``rung`` order), with the temporaries of standard
functions folded into the expressions that use them.

The base program is the most common form of each POU among the legitimate
samples (SWaT, GRFICS) or the nearest of a few reference samples (Water tank).

    python scripts/dataset_catalogue.py [--datasets ../Datasets] [--out docs/datasets]
"""
import argparse
import collections
import difflib
import os
import re
import sys

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

from plc_defuser.evaluate import benign_version, find_samples, label_of     # noqa: E402
from plc_defuser.loader import load_program                                  # noqa: E402
from plc_defuser.st.ast import (Assign, BinOp, CallStmt, Case, Continue, Exit, For, If,  # noqa: E402
                                Repeat, Return, Try, While, stmt_exprs, walk_expr, walk_stmts)

DATASETS = collections.OrderedDict([
    ('SWAT', {'title': 'SWaT', 'references': None}),
    ('GRFICS', {'title': 'GRFICS (Tennessee Eastman process)', 'references': None}),
    ('Water_tank', {'title': 'Water tank',
                    'references': ['legitimate/lvalves_handler', 'legitimate/lvalves_handler1']}),
])

SECTION = {'Input': 'VAR_INPUT', 'Output': 'VAR_OUTPUT', 'InOut': 'VAR_IN_OUT', 'Local': 'VAR',
           'Temp': 'VAR_TEMP', 'External': 'VAR_EXTERNAL', 'Global': 'VAR_GLOBAL'}
LOOPS = (While, For, Repeat)

# --------------------------------------------------------------------------
# Source text
# --------------------------------------------------------------------------


def _arg_value(text, name):
    """value of ``name := ...`` in a call text, respecting parentheses"""
    m = re.search(r'\b%s := ' % name, text)
    if not m:
        return None
    depth, i = 0, m.end()
    for j in range(i, len(text)):
        c = text[j]
        if c == '(':
            depth += 1
        elif c == ')':
            if depth == 0:
                return text[i:j]
            depth -= 1
        elif c == ',' and depth == 0:
            return text[i:j]
    return text[i:]


def _closes_at_end(text):
    """``F(...)`` whose first parenthesis closes at the last character"""
    m = re.match(r'^\w+\(', text)
    if not m or not text.endswith(')'):
        return False
    depth, quote = 0, None
    for j in range(m.end() - 1, len(text)):
        c = text[j]
        if quote:
            quote = None if c == quote else quote
        elif c in '\'"':
            quote = c
        elif c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
            if depth == 0:
                return j == len(text) - 1
    return False


def _atom(text):
    """``text`` usable as an operand: parenthesised unless it is a name, a
    literal or a single call"""
    return text if re.match(r'^[\w.#]+$', text) or _closes_at_end(text) else '(%s)' % text


def clean_call(text):
    text = re.sub(r'\bEN := TRUE, ', '', text)
    text = re.sub(r',?\s*ENO => _TMP_\w+', '', text)
    return text.replace('(, ', '(')


def stmt_lines(stmts, ind=0):
    pad = '  ' * ind
    out = []
    for s in stmts:
        if isinstance(s, (Assign, CallStmt)):
            out.append(pad + str(s))
        elif isinstance(s, If):
            for i, (c, body) in enumerate(s.branches):
                out.append(pad + ('IF %s THEN' if i == 0 else 'ELSIF %s THEN') % c)
                out += stmt_lines(body, ind + 1)
            if s.else_body:
                out.append(pad + 'ELSE')
                out += stmt_lines(s.else_body, ind + 1)
            out.append(pad + 'END_IF;')
        elif isinstance(s, Case):
            out.append(pad + 'CASE %s OF' % s.selector)
            for labels, body in s.cases:
                out.append(pad + '  %s:' % ', '.join(str(l) for l in labels))
                out += stmt_lines(body, ind + 2)
            if s.else_body:
                out.append(pad + '  ELSE')
                out += stmt_lines(s.else_body, ind + 2)
            out.append(pad + 'END_CASE;')
        elif isinstance(s, While):
            out.append(pad + 'WHILE %s DO' % s.cond)
            out += stmt_lines(s.body, ind + 1)
            out.append(pad + 'END_WHILE;')
        elif isinstance(s, For):
            out.append(pad + 'FOR %s := %s TO %s%s DO' % (
                s.var, s.start, s.end, '' if s.step is None else ' BY %s' % s.step))
            out += stmt_lines(s.body, ind + 1)
            out.append(pad + 'END_FOR;')
        elif isinstance(s, Repeat):
            out.append(pad + 'REPEAT')
            out += stmt_lines(s.body, ind + 1)
            out.append(pad + 'UNTIL %s END_REPEAT;' % s.until)
        elif isinstance(s, Try):
            out.append(pad + '__TRY')
            out += stmt_lines(s.body, ind + 1)
            out.append(pad + '__CATCH(%s)' % (s.catch_var or ''))
            out += stmt_lines(s.catch_body, ind + 1)
            if s.finally_body:
                out.append(pad + '__FINALLY')
                out += stmt_lines(s.finally_body, ind + 1)
            out.append(pad + '__ENDTRY;')
        elif isinstance(s, Exit):
            out.append(pad + 'EXIT;')
        elif isinstance(s, Continue):
            out.append(pad + 'CONTINUE;')
        elif isinstance(s, Return):
            out.append(pad + 'RETURN;')
    return out


def fold_temporaries(lines):
    """Ladder translation: ``_TMP_X_OUT := F(EN := e, ..); y := _TMP_X_OUT;``
    becomes ``y := F(..);``; ``IF _TMP_X_ENO THEN`` becomes ``IF e THEN``, and
    disappears when ``e`` is TRUE."""
    calls, out = {}, []

    def sub(text):
        text = re.sub(r'\b(_TMP_\w+?)_OUT\b',
                      lambda k: calls[k.group(1)][0] if k.group(1) in calls else k.group(0), text)
        if re.match(r'^\s*IF _TMP_\w+?_ENO THEN$', text):
            return re.sub(r'\b(_TMP_\w+?)_ENO\b',
                          lambda k: calls[k.group(1)][1] if k.group(1) in calls else k.group(0), text)
        return re.sub(r'\b(_TMP_\w+?)_ENO\b',
                      lambda k: _atom(calls[k.group(1)][1]) if k.group(1) in calls else k.group(0),
                      text)

    for ln in lines:
        m = re.match(r'^\s*(_TMP_\w+?)_OUT := (.*);$', ln)
        if m:
            raw = m.group(2)
            calls[m.group(1)] = (sub(clean_call(raw)), sub(_arg_value(raw, 'EN') or 'TRUE'))
            continue
        out.append(sub(clean_call(ln)))
    # drop IF TRUE THEN ... END_IF wrappers
    res, skip = [], []
    for ln in out:
        ind = len(ln) - len(ln.lstrip())
        if ln.strip() == 'IF TRUE THEN':
            skip.append(ind)
            continue
        if skip and ln.strip() == 'END_IF;' and ind == skip[-1]:
            skip.pop()
            continue
        res.append(ln[2 * len(skip):] if skip else ln)
    return res


def decl_lines(pou):
    out = []
    for v in pou.vars:
        if v.name.upper().startswith('_TMP_'):
            continue
        d = '%s %s' % (SECTION.get(v.klass, v.klass), v.name)
        if v.location:
            d += ' AT %s' % v.location
        d += ' : %s' % v.type
        if v.init is not None:
            d += ' := %s' % v.init
        out.append(d + ';')
    return out


class Sample:
    def __init__(self, path):
        self.path = path
        self.program = load_program(path)
        self.pous = collections.OrderedDict()
        for pou in self.program.pous:
            body = stmt_lines(pou.body)
            body = fold_temporaries(body) if pou.language.upper() != 'ST' else [clean_call(b) for b in body]
            self.pous[pou.name] = {'kind': pou.kind, 'lang': pou.language.upper(),
                                   'decl': decl_lines(pou), 'body': body, 'ast': pou}


def consensus(samples):
    n = len(samples)
    names = collections.Counter(name for s in samples for name in s.pous)
    base = collections.OrderedDict()
    for name, c in names.items():
        if c * 2 <= n:
            continue
        forms = collections.Counter(
            (s.pous[name]['kind'], s.pous[name]['lang'], tuple(s.pous[name]['decl']),
             tuple(s.pous[name]['body'])) for s in samples if name in s.pous)
        (kind, lang, decl, body), _ = forms.most_common(1)[0]
        base[name] = {'kind': kind, 'lang': lang, 'decl': list(decl), 'body': list(body)}
    return base


# --------------------------------------------------------------------------
# Differences
# --------------------------------------------------------------------------


def _udiff(a, b, n):
    out = []
    for ln in difflib.unified_diff(a, b, n=n, lineterm=''):
        if ln.startswith(('---', '+++')):
            continue
        out.append('  ...' if ln.startswith('@@') else ln)
    return out


def diff(a, b):
    """``(added POUs, removed POUs, {POU: (declaration diff, body diff)})`` from ``a`` to ``b``"""
    added = [n for n in b if n not in a]
    removed = [n for n in a if n not in b]
    changed = collections.OrderedDict()
    for n in b:
        if n in a:
            dd = [l for l in _udiff(a[n]['decl'], b[n]['decl'], 0) if l[:1] in '+-']
            bd = _udiff(a[n]['body'], b[n]['body'], 1)
            if dd or bd:
                changed[n] = (dd, bd)
    return added, removed, changed


def diff_size(a, b):
    added, removed, changed = diff(a, b)
    return (sum(len(b[n]['body']) + len(b[n]['decl']) for n in added) + len(removed) * 5 +
            sum(len([l for l in dd + bd if l[:1] in '+-']) for dd, bd in changed.values()))


def render_diff(a, b):
    added, removed, changed = diff(a, b)
    out = []
    for n in removed:
        out.append('- %s %s  (removed)' % (a[n]['kind'], n))
    for n in added:
        v = b[n]
        out.append('+ %s %s  (%s)' % (v['kind'], n, v['lang']))
        out += ['+   ' + d for d in v['decl']]
        out += ['+   ' + d for d in v['body']]
    for n, (dd, bd) in changed.items():
        out.append('  %s %s' % (b[n]['kind'], n))
        out += [l[0] + '   ' + l[1:] for l in dd]
        out += [(l[0] + '   ' + l[1:]) if l[:1] in '+- ' else l for l in bd]
    return out


def _decl_name(line):
    m = re.match(r'^(VAR\w*) (\w+)( AT \S+)? : (.*?)(?: := (.*))?;$', line)
    return m.groups() if m else None


def decl_changes(dd, pous=()):
    """declarations added, dropped or changed in place (instances of the
    program's own function blocks are left out: the body change shows them)"""
    old, new = {}, {}
    for l in dd:
        g = _decl_name(l[1:])
        if g:
            (old if l[0] == '-' else new)[g[1]] = g
    out = []
    for name in new:
        if name not in old and new[name][3] not in pous:
            out.append('declares `%s : %s`' % (name, new[name][3]))
    for name in old:
        if name not in new:
            out.append('drops `%s`' % name)
    for name in new:
        if name in old and old[name] != new[name]:
            o, n = old[name], new[name]
            parts = []
            if o[0] != n[0]:
                parts.append('%s→%s' % (o[0], n[0]))
            if o[3] != n[3]:
                parts.append('%s→%s' % (o[3], n[3]))
            if o[4] != n[4]:
                parts.append(':= %s→%s' % (o[4], n[4]))
            out.append('`%s` %s' % (name, ', '.join(parts)))
    return out


# --------------------------------------------------------------------------
# Trigger and payload
# --------------------------------------------------------------------------


def _compact(stmts):
    return ' '.join(l.strip() for l in stmt_lines(stmts))


def loops(pou):
    """``(loop text, guards, try body)`` for every loop of ``pou``"""
    found = []

    def walk(stmts, guards, tries):
        for s in stmts:
            if isinstance(s, If):
                for c, body in s.branches:
                    walk(body, guards + [str(c)], tries)
                if s.else_body:
                    walk(s.else_body, guards + ['NOT (%s)' % ' OR '.join(str(c) for c, _ in s.branches)],
                         tries)
            elif isinstance(s, Case):
                for labels, body in s.cases:
                    walk(body, guards + ['%s IN {%s}' % (s.selector, ', '.join(str(l) for l in labels))],
                         tries)
                if s.else_body:
                    walk(s.else_body, guards + ['%s NOT IN {%s}' % (s.selector, ', '.join(
                        str(l) for labels, _ in s.cases for l in labels))], tries)
            elif isinstance(s, Try):
                walk(s.body, guards, tries)
                walk(s.catch_body, guards + ['__CATCH'], tries + [s.body])
                walk(s.finally_body, guards, tries)
            elif isinstance(s, LOOPS):
                found.append((_compact([s]), guards, tries[-1] if tries else None))
                walk(s.body, guards, tries)

    walk(pou.body, [], [])
    return found


def call_sites(sample, pou_name):
    """``(host POU, call statement)`` of every call of the function block ``pou_name``"""
    sites = []
    for host in sample.program.pous:
        instances = {v.name.upper() for v in host.vars if v.type.upper() == pou_name.upper()}
        if not instances:
            continue

        def walk(stmts):
            for s in stmts:
                if isinstance(s, CallStmt) and s.name.upper() in instances:
                    sites.append((host, s))
                for attr in ('body', 'else_body', 'catch_body', 'finally_body'):
                    sub = getattr(s, attr, None)
                    if sub:
                        walk(sub)
                if isinstance(s, If):
                    for _, b in s.branches:
                        walk(b)
                if isinstance(s, Case):
                    for _, b in s.cases:
                        walk(b)
        walk(host.body)
    return sites


def _timer_pt(pou, instance):
    def walk(stmts):
        for s in stmts:
            if isinstance(s, CallStmt) and s.name.upper() == instance.upper():
                pt = s.arg('PT')
                if pt is not None:
                    return str(pt)
            for attr in ('body', 'else_body', 'catch_body'):
                sub = getattr(s, attr, None)
                if sub:
                    r = walk(sub)
                    if r:
                        return r
            if isinstance(s, If):
                for _, b in s.branches:
                    r = walk(b)
                    if r:
                        return r
        return None
    return walk(pou.body)


def _substitute(text, args):
    """formal parameters replaced by the actual arguments, in one pass"""
    if not args:
        return text
    table = {k.upper(): v for k, v in args.items()}

    def actual(m):
        return _atom(table[m.group(0).upper()])
    # not the members of an instance (inst.IN1)
    return re.sub(r'(?<![\w.])(%s)\b' % '|'.join(re.escape(k) for k in args), actual, text,
                  flags=re.I)


def _split_args(call_text):
    """``{name: value}`` of the inputs of a call written as text"""
    inner = call_text[call_text.index('(') + 1:call_text.rindex(')')]
    parts, depth, cur, quote = [], 0, '', None
    for c in inner:
        if quote:
            quote = None if c == quote else quote
        elif c in '\'"':
            quote = c
        elif c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
        if c == ',' and depth == 0 and not quote:
            parts.append(cur)
            cur = ''
        else:
            cur += c
    parts.append(cur)
    args = collections.OrderedDict()
    for p in parts:
        m = re.match(r'^\s*(\w+) := (.*?)\s*$', p)
        if m:
            args[m.group(1)] = m.group(2)
    return args


def _call_text(sample, host, call, index=0):
    """the ``index``-th call of the instance as written in the (folded) body
    of ``host``"""
    lines = [l.strip() for l in sample.pous[host.name]['body']
             if l.strip().upper().startswith(call.name.upper() + '(')]
    return lines[index] if index < len(lines) else clean_call(str(call))


def bomb(legit, mal):
    """the loops of ``mal`` that ``legit`` does not have, with their triggers"""
    known = set()
    for name, v in legit.pous.items():
        known.update((name, l[0]) for l in loops(v['ast']))
    out = []
    for name, v in mal.pous.items():
        for loop, guards, trybody in loops(v['ast']):
            if (name, loop) in known:
                continue
            pou = v['ast']
            sites = call_sites(mal, name) if pou.kind == 'FUNCTION_BLOCK' else []
            args, calls, enable = {}, [], []
            seen = collections.Counter()
            for host, call in sites:
                ctext = _call_text(mal, host, call, seen[(host.name, call.name.upper())])
                seen[(host.name, call.name.upper())] += 1
                calls.append((host.name, ctext))
                cargs = _split_args(ctext)
                args.update((k, a) for k, a in cargs.items() if k.upper() != 'EN')
                en = cargs.get('EN')
                if en is not None and en != 'TRUE':
                    m = re.match(r'^(\w+)\.Q$', en)
                    pt = _timer_pt(host, m.group(1)) if m else None
                    enable.append('`%s` enables `%s`%s' % (en, call.name, ' (TON, PT = %s)' % pt if pt else ''))
            triggers = []
            for g in guards:
                if g == '__CATCH':
                    divs = []
                    for s in walk_stmts(trybody or []):
                        for e in stmt_exprs(s):
                            for x in walk_expr(e):
                                if isinstance(x, BinOp) and x.op == '/' and str(x) not in divs:
                                    divs.append(str(x))
                    what = 'a runtime exception in `__TRY`'
                    if divs:
                        what += ' (a division by zero in %s)' % ', '.join(
                            _code(_substitute(d, args) if len(sites) == 1 else d) for d in divs)
                    triggers.append(what)
                    continue
                m = re.match(r'^(\w+)\.Q = TRUE$', g)
                pt = _timer_pt(pou, m.group(1)) if m else None
                cond = _substitute(g, args) if len(sites) == 1 else g
                triggers.append('`%s`%s' % (cond, ' (TON, PT = %s)' % pt if pt else ''))
            triggers = enable + triggers
            out.append({'pou': name, 'loop': loop, 'triggers': triggers or ['none: the loop runs whenever `%s` runs' % name],
                        'calls': calls})
    return out


# --------------------------------------------------------------------------
# Markdown
# --------------------------------------------------------------------------


def _code(text):
    return '`%s`' % text.replace('|', '\\|')


def legit_summary(base, legit):
    added, removed, changed = diff(base, legit.pous)
    parts = []
    for n in added:
        parts.append('adds %s `%s` (%s)' % (legit.pous[n]['kind'].replace('_', ' ').lower(), n,
                                            legit.pous[n]['lang']))
    for n in removed:
        parts.append('removes `%s`' % n)
    for n, (dd, bd) in changed.items():
        items = body_changes(bd, legit.pous[n]['ast'], legit.pous)
        ch = decl_changes(dd, legit.pous)
        if items or ch:
            parts.append('%s: %s' % (n, '; '.join(items + ch)))
    return '; '.join(parts) or 'identical to the base program'


_STRUCT = ('END_', 'ELSE', '...')


def body_changes(bd, pou, pous):
    """the changed lines of a body diff, matched by assigned variable:
    ``x := e`` -> function block ``T`` / ``x := e'``, removed and added lines"""
    rem = [l[1:].strip() for l in bd if l[:1] == '-' and not l[1:].strip().startswith(_STRUCT)]
    add = [l[1:].strip() for l in bd if l[:1] == '+' and not l[1:].strip().startswith(_STRUCT)]
    moved = set(rem) & set(add)
    rem = [r for r in rem if r not in moved]
    add = [a for a in add if a not in moved]
    eno = re.compile(r'^IF \w+\.ENO THEN$')
    rem = [r for r in rem if not eno.match(r)]
    add = [a for a in add if not eno.match(a)]
    if len(rem) + len(add) > 6:
        return ['%d line(s) removed, %d added%s' % (
            len(rem), len(add), ', %d moved' % len(moved) if moved else '')]
    types = {v.name.upper(): v.type for v in pou.vars}

    def target(line):
        m = re.match(r'^(\w+) := (.*);$', line)
        return (m.group(1), m.group(2)) if m else (None, None)

    items, used = [], set()
    for r in rem:
        t, e = target(r)
        match = [a for a in add if t and target(a)[0] == t]
        if match:
            a = match[0]
            used.add(a)
            m = re.match(r'^(\w+)\.\w+$', target(a)[1])
            fb = types.get(m.group(1).upper()) if m else None
            if fb in pous:
                items.append('%s → function block `%s`' % (_code(r), fb))
                used.update(x for x in add if x.startswith(m.group(1) + '('))
            else:
                items.append('%s → %s' % (_code(r), _code(a)))
        else:
            items.append('removes %s' % _code(r))
    rest = [a for a in add if a not in used]
    for a in rest[:3]:
        items.append('adds %s' % _code(a))
    if len(rest) > 3:
        items.append('%d more added lines' % (len(rest) - 3))
    if moved:
        items.append('%d line(s) moved' % len(moved))
    return items


def mal_other(legit, mal, bomb_pous):
    added, removed, changed = diff(legit.pous, mal.pous)
    parts = []
    for n in added:
        if n not in bomb_pous:
            parts.append('adds `%s`' % n)
    for n in removed:
        parts.append('removes `%s`' % n)
    for n, (dd, bd) in changed.items():
        items = decl_changes(dd, mal.pous)
        if n in bomb_pous:
            items = [c for c in items if not c.startswith('declares')]
        else:
            items = body_changes(bd, mal.pous[n]['ast'], mal.pous) + items
        if items:
            parts.append('%s: %s' % (n, '; '.join(items)))
    return '; '.join(parts) or '—'


def family_of(ds_root, mal_path):
    """the folders between the label folder and the sample"""
    parts = os.path.relpath(os.path.dirname(mal_path), ds_root).split(os.sep)[1:]
    return '/'.join(parts)


def render(ds, cfg, root):
    root = os.path.abspath(root)
    ds_root = os.path.join(root, ds)
    paths = find_samples(ds_root)
    samples = {p: Sample(p) for p in paths}
    legit = [s for p, s in samples.items() if label_of(p) == 0]
    if cfg['references']:
        bases = collections.OrderedDict(
            (r, samples[os.path.join(ds_root, r)].pous) for r in cfg['references'])
    else:
        bases = collections.OrderedDict([('', consensus(legit))])
    fams = collections.OrderedDict()
    for p in sorted(paths):
        if label_of(p) == 1:
            fams.setdefault(family_of(ds_root, p), []).append(p)
    out = ['# %s: catalogue of the samples' % cfg['title'], '',
           'Generated by `scripts/dataset_catalogue.py` from `Datasets/%s`; see '
           '[../datasets.md](../datasets.md) for the description of the dataset.' % ds, '',
           'For every pair, *Legitimate* is the change of the benign program with respect to the base '
           'program, *Bomb* the loop that the malicious program adds (its payload), with the conditions '
           'under which it runs (formal parameters replaced by the arguments of the call when the block is '
           'called once), and *Other changes* what else the malicious program changes. The code of each pair '
           'is in the collapsed sections: Ladder rungs are written in the Structured Text that PLC-Defuser '
           'derives from them, rung by rung from the top, with standard functions written inline.', '']
    out.append('## Base program%s' % ('s' if len(bases) > 1 else ''))
    out.append('')
    for ref, base in bases.items():
        if ref:
            out.append('`%s`:' % ref)
            out.append('')
        out.append('```')
        for n, v in base.items():
            out.append('%s %s  (* %s *)' % (v['kind'], n, v['lang']))
            out += ['  ' + d for d in v['decl']]
            out += ['  ' + b for b in v['body']]
            out.append('END_%s' % v['kind'])
            out.append('')
        out[-1] = '```'
        out.append('')
    out.append('## Contents')
    out.append('')
    out.append('| Family | Pairs |')
    out.append('|--------|-------|')
    for fam, mals in fams.items():
        anchor = re.sub(r'[^a-z0-9 _-]', '', (fam or 'samples').lower()).replace(' ', '-')
        out.append('| [%s](#%s) | %d |' % (fam or 'samples', anchor, len(mals)))
    out.append('')
    for fam, mals in fams.items():
        out.append('## %s' % (fam or 'samples'))
        out.append('')
        out.append('| Legitimate / malicious | Legitimate: change from the base program | Bomb: payload loop, '
                   'and conditions | Called as | Other changes in the malicious program |')
        out.append('|---|---|---|---|---|')
        details = []
        for m in mals:
            l = benign_version(m)
            L, M = samples[l], samples[m]
            ref, base = min(bases.items(), key=lambda kv: diff_size(kv[1], L.pous))
            bombs = bomb(L, M)
            bomb_cell = '<br>'.join('%s in `%s`, if %s' % (_code(b['loop']), b['pou'], ' and '.join(b['triggers']))
                                    for b in bombs) or '—'
            calls = []
            for b in bombs:
                calls += ['%s: %s' % (h, _code(c)) for h, c in b['calls']]
            lname, mname = os.path.basename(l), os.path.basename(m)
            legit_cell = legit_summary(base, L)
            if ref:
                legit_cell = '(from `%s`) %s' % (os.path.basename(ref), legit_cell)
            out.append('| `%s` / `%s` | %s | %s | %s | %s |' % (
                lname, mname, legit_cell, bomb_cell, '<br>'.join(sorted(set(calls))) or '—',
                mal_other(L, M, {b['pou'] for b in bombs})))
            details += ['<details><summary><code>%s</code> / <code>%s</code></summary>' % (lname, mname), '',
                        'Legitimate (`%s`), change from the base program%s:' % (
                            os.path.relpath(l, root), ' `%s`' % ref if ref else ''), '',
                        '```diff'] + (render_diff(base, L.pous) or ['  (none)']) + ['```', '',
                        'Malicious (`%s`), change from the legitimate program:' % os.path.relpath(m, root), '',
                        '```diff'] + (render_diff(L.pous, M.pous) or ['  (none)']) + ['```', '', '</details>', '']
        out.append('')
        out += details
    return '\n'.join(out).rstrip() + '\n'


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--datasets', default=os.path.join(os.path.dirname(PROJECT), 'Datasets'))
    ap.add_argument('--out', default=os.path.join(PROJECT, 'docs', 'datasets'))
    ap.add_argument('names', nargs='*', default=list(DATASETS))
    args = ap.parse_args(argv)
    os.makedirs(args.out, exist_ok=True)
    for ds in args.names:
        path = os.path.join(args.out, '%s.md' % ds)
        with open(path, 'w') as f:
            f.write(render(ds, DATASETS[ds], args.datasets))
        print(path)


if __name__ == '__main__':
    main()
