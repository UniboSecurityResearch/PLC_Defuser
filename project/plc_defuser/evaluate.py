"""
Dataset evaluation (Section 7): detection performance of the
static analysis and of the complete pipeline (Table 2), comparison with
formal verification without static guidance (Table 3) and processing time
of each phase (Table 4).

A sample is a directory containing a ``.st`` program and/or a ``plc.xml``
project; its label comes from the path (``malicious`` / ``legitimate``).
With ``spec='benign'`` the requirements of each sample are extracted from its
benign version (:func:`benign_version`).
"""

import csv
import json
import math
import os
import time
import traceback
from concurrent.futures import ProcessPoolExecutor

from .pipeline import analyze, BENIGN_SPEC, GUIDED, STANDALONE


def find_samples(root):
    out = set()
    for d, _, files in os.walk(root):
        if any(f.endswith('.st') or f.endswith('.xml') for f in files):
            out.add(d)
    return sorted(out)


def _parts(path):
    return os.path.abspath(path).replace('\\', '/').split('/')


def _label_index(parts):
    """Index of the innermost ``legitimate`` / ``malicious`` directory."""
    low = [p.lower() for p in parts]
    for i in range(len(low) - 1, -1, -1):
        if low[i] in ('malicious', 'legitimate'):
            return i
    return None


def label_of(path):
    """1 for a sample under ``malicious``, 0 under ``legitimate``, None
    outside a labelled dataset (the innermost of the two directories counts)."""
    parts = _parts(path)
    i = _label_index(parts)
    if i is None:
        return None
    return 1 if parts[i].lower() == 'malicious' else 0


def category_of(path):
    """The trigger category of a sample (the directory below ``legitimate`` /
    ``malicious``), prefixed by the dataset (the directory above it)."""
    parts = _parts(path)
    i = _label_index(parts)
    if i is None:
        return ''
    dataset = parts[i - 1] if i > 0 else ''
    cat = parts[i + 1] if i + 1 < len(parts) - 1 else ''
    return '%s/%s' % (dataset, cat) if cat else dataset


# name prefixes of the malicious samples and of their benign versions
# (SWaT: smal_/sleg_, Water tank: m/l; GRFICS uses the same names)
BENIGN_PREFIXES = (('smal_', 'sleg_'), ('mal_', 'leg_'), ('m', 'l'))


def benign_version(path):
    """The benign version of a dataset sample (a directory, or a file in it):
    the sample itself if it is legitimate; for a malicious sample, the sample
    with the same position under ``legitimate`` and the name of the benign
    version."""
    path = os.path.abspath(path)
    label = label_of(path)
    if label is None:
        raise ValueError('--spec benign needs a sample of a labelled dataset (under '
                         'legitimate/ or malicious/): %s' % path)
    if label == 0:
        return path
    if os.path.isfile(path):
        path = os.path.dirname(path)
    parts = path.split(os.sep)
    low = [p.lower() for p in parts]
    i = len(low) - 1 - low[::-1].index('malicious')
    parts[i] = 'Legitimate' if parts[i][0].isupper() else 'legitimate'
    cand = os.sep.join(parts)
    if os.path.isdir(cand):
        return cand
    head, name = os.path.split(cand)
    for mal, leg in BENIGN_PREFIXES:
        if name.startswith(mal):
            alt = os.path.join(head, leg + name[len(mal):])
            if os.path.isdir(alt):
                return alt
    raise FileNotFoundError('no benign version of %s' % path)


def benign_spec(path, prefer='xml', ld_order='rung'):
    """The requirements (rung invariants) of the benign version of ``path``."""
    from .formal.requirements import load_spec
    return load_spec(benign_version(path), prefer=prefer, ld_order=ld_order)


def _run_one(args):
    path, options, modes = args
    row = {'sample': path, 'label': label_of(path), 'category': category_of(path)}
    try:
        if options.get('spec') == BENIGN_SPEC and STANDALONE in modes:
            # extracted once, outside the measured time, like a specification
            row['spec'] = benign_version(path)
            options = dict(options, spec=benign_spec(path, options.get('prefer', 'xml'),
                                                     options.get('ld_order', 'rung')))
        res = None
        for mode in modes:
            t0 = time.perf_counter()
            # requirements are checked by the standalone verification only
            res_m = analyze(path, mode=mode, **(options if mode == STANDALONE
                                                 else dict(options, spec=None)))
            wall = time.perf_counter() - t0
            if res is None:
                res = res_m
                det = res.detection
                row.update({
                    'static_suspicious': int(det.suspicious),
                    'static_categories': ';'.join(det.categories),
                    'triggers': len(det.triggers),
                    'blocks': det.cfg.stats()['blocks'],
                    'cfg_time': res.timings['cfg'],
                    'detection_time': res.timings['detection'],
                    'parse_time': res.timings['parse'],
                })
            ver = res_m.verification
            row['%s_verdict' % mode] = res_m.verdict
            row['%s_positive' % mode] = int(res_m.positive)
            row['%s_formal_time' % mode] = res_m.timings.get('formal', 0.0)
            row['%s_total_time' % mode] = wall
            row['%s_targets' % mode] = len(ver.targets) if ver else 0
            decisive = list(ver.targets) if ver else []
            row['%s_reachable' % mode] = ';'.join(
                t.name for t in decisive if t.result == 'REACHABLE')
            row['%s_unknown' % mode] = ';'.join(
                t.name for t in decisive if t.result == 'UNKNOWN')
            row['%s_warnings' % mode] = ' | '.join(ver.warnings) if ver else ''
    except Exception as e:                      # reported in the summary and in errors.txt
        row['error'] = '%s: %s' % (type(e).__name__, e)
        row['traceback'] = traceback.format_exc()
    return row


def metrics(rows, key):
    tp = fp = tn = fn = 0
    for r in rows:
        if r.get('label') is None or key not in r:
            continue
        pos = bool(r[key])
        if r['label']:
            tp += pos
            fn += not pos
        else:
            fp += pos
            tn += not pos
    n = tp + fp + tn + fn
    acc = (tp + tn) / n if n else 0.0
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    return {'TP': tp, 'FP': fp, 'TN': tn, 'FN': fn, 'accuracy': acc, 'precision': prec,
            'recall': rec, 'f1': f1}


def time_stats(values):
    values = [v for v in values if v is not None]
    if not values:
        return {'mean': 0.0, 'std': 0.0, 'max': 0.0, 'min': 0.0}
    m = sum(values) / len(values)
    sd = math.sqrt(sum((v - m) ** 2 for v in values) / len(values))
    return {'mean': m, 'std': sd, 'max': max(values), 'min': min(values)}


def evaluate(root, modes=(GUIDED,), jobs=1, progress=None, **options):
    if not os.path.isdir(root):
        raise FileNotFoundError('no such dataset directory: %s' % root)
    samples = find_samples(root)
    tasks = [(s, options, list(modes)) for s in samples]
    rows = []
    if jobs > 1:
        with ProcessPoolExecutor(jobs) as pool:
            for i, row in enumerate(pool.map(_run_one, tasks)):
                rows.append(row)
                if progress:
                    progress(i + 1, len(tasks), row)
    else:
        for i, t in enumerate(tasks):
            row = _run_one(t)
            rows.append(row)
            if progress:
                progress(i + 1, len(tasks), row)
    return rows, summarize(rows, modes)


def _static_time(r):
    # static analysis: parsing the input, CFG construction and trigger detection
    return r['parse_time'] + r['cfg_time'] + r['detection_time']


def summarize(rows, modes):
    ok = [r for r in rows if 'error' not in r]
    legit = [r for r in ok if r['label'] == 0]
    mal = [r for r in ok if r['label'] == 1]
    times = {'parse': time_stats([r['parse_time'] for r in ok]),
             'cfg': time_stats([r['cfg_time'] for r in ok]),
             'detection': time_stats([r['detection_time'] for r in ok]),
             'static': time_stats([_static_time(r) for r in ok]),
             'static_legitimate': time_stats([_static_time(r) for r in legit]),
             'static_malicious': time_stats([_static_time(r) for r in mal])}
    summary = {'samples': len(rows), 'errors': len(rows) - len(ok),
               'failed': [{'sample': r['sample'], 'error': r['error']}
                          for r in rows if 'error' in r],
               'static': metrics(ok, 'static_suspicious'), 'time': times}
    for mode in modes:
        summary[mode] = metrics(ok, '%s_positive' % mode)
        times[mode] = time_stats([r['%s_total_time' % mode] for r in ok])
        key = '%s_formal_time' % mode
        if mode == GUIDED:
            # Fig. 14(b) and Table 4: only the programs flagged by the static analysis
            # reach the model checker
            flagged = [r for r in ok if r.get('static_suspicious')]
            summary['%s_flagged' % mode] = metrics(flagged, '%s_positive' % mode)
        else:
            flagged = ok
        times['%s_formal' % mode] = time_stats([r[key] for r in flagged])
        times['%s_formal_legitimate' % mode] = time_stats(
            [r[key] for r in flagged if r['label'] == 0])
        times['%s_formal_malicious' % mode] = time_stats(
            [r[key] for r in flagged if r['label'] == 1])
    cats = sorted({r['category'] for r in ok})
    summary['by_category'] = {
        c: {'static': metrics([r for r in ok if r['category'] == c], 'static_suspicious'),
            **{m: metrics([r for r in ok if r['category'] == c], '%s_positive' % m)
               for m in modes}} for c in cats}
    return summary


def write_csv(rows, path):
    keys = []
    for r in rows:
        for k in r:
            if k not in keys and k != 'traceback':
                keys.append(k)
    with open(path, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=keys, extrasaction='ignore')
        w.writeheader()
        for r in rows:
            w.writerow(r)


def format_summary(summary, modes):
    def pct(x):
        return '%5.1f%%' % (100 * x)

    lines = ['Samples: %d (errors: %d)' % (summary['samples'], summary['errors'])]
    for f in summary.get('failed', []):
        lines.append('  error: %s: %s' % (f['sample'], f['error']))
    lines += ['', 'Detection performance (Tables 2-3)',
              '  %-32s %8s %9s %8s %8s   %s' % ('Analysis', 'Accuracy', 'Precision', 'Recall',
                                              'F1', 'TP/FP/TN/FN')]
    names = {'static': 'Static analysis', GUIDED: 'PLC-Defuser (guided)',
             GUIDED + '_flagged': 'Formal, flagged programs only',
             STANDALONE: 'Formal (standalone)'}
    keys = ['static']
    for mode in modes:
        keys += [mode, mode + '_flagged'] if mode == GUIDED else [mode]
    for k in keys:
        m = summary[k]
        lines.append('  %-32s %8s %9s %8s %8s   %d/%d/%d/%d' % (
            names.get(k, k), pct(m['accuracy']), pct(m['precision']), pct(m['recall']),
            pct(m['f1']), m['TP'], m['FP'], m['TN'], m['FN']))
    lines += ['', 'Processing time in seconds (Tables 3-4)',
              '  %-40s %9s %9s %9s %9s' % ('Phase', 'Mean', 'Std', 'Max', 'Min')]
    labels = [('parse', 'Parsing'), ('cfg', 'CFG construction'),
              ('detection', 'Trigger detection'),
              ('static', 'Static analysis (total)'),
              ('static_legitimate', '  legitimate'), ('static_malicious', '  malicious')]
    for mode in modes:
        labels += [('%s_formal' % mode, 'Formal, %s (%s)' % (
                       mode, 'flagged programs' if mode == GUIDED else 'all programs')),
                   ('%s_formal_legitimate' % mode, '  legitimate'),
                   ('%s_formal_malicious' % mode, '  malicious'),
                   (mode, 'End-to-end, %s' % mode)]
    for k, lab in labels:
        t = summary['time'].get(k)
        if t:
            lines.append('  %-40s %9.4f %9.4f %9.4f %9.4f' % (lab, t['mean'], t['std'],
                                                              t['max'], t['min']))
    lines += ['', 'By category (accuracy / recall)']
    for c, ms in summary['by_category'].items():
        lines.append('  %-32s ' % (c or '-') + '  '.join(
            '%s %s/%s' % (k, pct(v['accuracy']).strip(), pct(v['recall']).strip())
            for k, v in ms.items()))
    return '\n'.join(lines)


def save(rows, summary, out_dir, modes):
    os.makedirs(out_dir, exist_ok=True)
    write_csv(rows, os.path.join(out_dir, 'results.csv'))
    with open(os.path.join(out_dir, 'summary.json'), 'w') as f:
        json.dump(summary, f, indent=2)
    with open(os.path.join(out_dir, 'summary.txt'), 'w') as f:
        f.write(format_summary(summary, modes) + '\n')
    failed = [r for r in rows if 'error' in r]
    if failed:
        with open(os.path.join(out_dir, 'errors.txt'), 'w') as f:
            for r in failed:
                f.write('%s\n%s\n' % (r['sample'], r.get('traceback', r['error'])))
