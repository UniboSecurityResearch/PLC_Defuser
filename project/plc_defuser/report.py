"""Human-readable report of an analysis."""

from .st import ast as A
from .formal.engine import REACHABLE, UNREACHABLE
from .triggers import formula_str

_MARK = {'LLB': 'LADDER LOGIC BOMB', 'BENIGN': 'benign', 'UNKNOWN': 'inconclusive',
         'SUSPICIOUS': 'suspicious (static analysis only)', 'CLEAN': 'clean (static analysis only)'}


def _short(text, n=160):
    text = ' '.join(str(text).split())
    return text if len(text) <= n else text[:n - 3] + '...'


def format_report(res, verbose=False):
    out = []
    p = res.program
    det = res.detection
    st = det.cfg.stats()
    out.append('PLC-Defuser report: %s' % res.source)
    out.append('  POUs: %s' % ', '.join('%s %s (%s)' % (x.kind, x.name, x.language)
                                        for x in p.pous))
    out.append('  CFG: %d blocks, %d edges, %d decision blocks' % (
        st['blocks'], st['edges'], st['decision_blocks']))
    for w in p.warnings:
        out.append('  warning: %s' % w)
    out.append('')
    out.append('Trigger Detector: %s' % ('%d suspicious path condition(s)' % len(det.triggers)
                                         if det.triggers else 'no suspicious trigger'))
    for i, t in enumerate(det.triggers):
        out.append('  [%d] %s, line %d (%s, edge %s) -> %s' % (
            i, t.pou, t.line, t.decision, t.edge or '-', ', '.join(t.categories)))
        out.append('      path condition: %s' % _short(formula_str(t.path_condition), 400))
        for r in t.reasons if verbose else []:
            out.append('      - %s' % r)
        extra = []
        if t.loops:
            extra.append('loops %s' % ', '.join(t.loops))
        if t.calls:
            extra.append('activates %s' % ', '.join(t.calls))
        if extra:
            out.append('      guarded region: %s' % '; '.join(extra))
    ver = res.verification
    if ver is not None:
        out.append('')
        out.append('Formal verification (%s, %s scope, back end %s, %.3fs):' % (
            ver.mode, ver.model.get('scope', '-'), ver.backend, ver.time))
        if not ver.targets:
            out.append('  no target to verify')
        for t in ver.targets:
            if not verbose and t.kind == 'requirement' and t.result == UNREACHABLE:
                continue
            out.append('  %-11s %-34s %-11s [%s%s] %s' % (
                t.kind, _short(t.name, 34), t.result, t.check.engine,
                '' if t.check.depth is None else ', depth %d' % t.check.depth,
                t.check.note))
            if t.result == REACHABLE and t.check.trace is not None:
                tr = t.check.trace
                for k, inp in enumerate(tr.inputs):
                    shown = {n: v for n, v in inp.items() if not n.startswith('__ND')}
                    out.append('      scan %d inputs: %s' % (k, _short(
                        ', '.join('%s=%s' % kv for kv in sorted(shown.items())), 150)))
        reqs = [t for t in ver.targets if t.kind == 'requirement']
        if reqs and not verbose:
            ok = sum(1 for t in reqs if t.result == UNREACHABLE)
            out.append('  requirements: %d/%d checked hold' % (ok, len(reqs)))
        for w in ver.warnings if verbose else ver.warnings[:3]:
            out.append('  note: %s' % w)
    out.append('')
    out.append('Verdict: %s' % _MARK.get(res.verdict, res.verdict))
    tm = res.timings
    out.append('Time: %s' % ', '.join('%s %.3fs' % (k, v) for k, v in tm.items()))
    return '\n'.join(out)


def format_st(program):
    """Pretty listing of the parsed POUs (used by ``plc_defuser st``)."""
    lines = []
    for pou in program.pous:
        lines.append('%s %s' % (pou.kind, pou.name))
        for v in pou.vars:
            lines.append('  %s %s : %s%s' % (v.klass, v.name, v.type,
                                            '' if v.init is None else ' := %s' % v.init))
        for s in A.walk_stmts(pou.body):
            lines.append('  L%-4d %s' % (s.line, A.stmt_to_str(s)))
    return '\n'.join(lines)
