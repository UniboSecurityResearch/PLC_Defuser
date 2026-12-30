"""
The PLC-Defuser pipeline: CFG builder -> Trigger Detector -> formal
verification (Fig. 7).
"""

import time
from dataclasses import dataclass, field
from typing import Optional

from .loader import load_program
from .cfg import build_cfg
from .triggers import detect

STATIC, GUIDED, STANDALONE = 'static', 'guided', 'standalone'
MODES = (STATIC, GUIDED, STANDALONE)
BENIGN_SPEC = 'benign'     # requirements extracted from the benign version of each sample


@dataclass
class AnalysisResult:
    source: str
    mode: str
    verdict: str                        # LLB | BENIGN | UNKNOWN | SUSPICIOUS | CLEAN
    program: object
    detection: object
    verification: Optional[object] = None
    timings: dict = field(default_factory=dict)

    @property
    def suspicious(self):
        return self.detection.suspicious

    @property
    def positive(self):
        """Program classified as (potentially) malicious by this mode."""
        return self.verdict in ('LLB', 'UNKNOWN', 'SUSPICIOUS')

    def to_dict(self, with_pcs=False):
        d = {'source': self.source, 'mode': self.mode, 'verdict': self.verdict,
             'timings': self.timings, 'warnings': list(self.program.warnings),
             'static': self.detection.to_dict(with_pcs)}
        if self.verification is not None:
            d['formal'] = self.verification.to_dict()
        return d


def analyze(path, mode=GUIDED, spec=None, backend='intrepyd', prefer='xml', categories=None,
            unroll=4, depth=10, scope='pou', check_faults=False, timeout_ms=None,
            max_iter=100000, program=None, faults='environment', intrepyd_timeout=20.0,
            intrepyd_engine='portfolio', ld_order='rung', standalone_scope='program',
            z3_fallback=False, targets='auto', memory='environment'):
    """Analyses a PLC program (``.st`` file, PLCopen ``.xml`` project or
    dataset sample directory).

    ``mode`` is ``static`` (Trigger Detector only), ``guided`` (PLC-Defuser:
    formal verification guided by the suspicious path conditions) or
    ``standalone`` (formal verification without static guidance, the
    ablation of Table 3). ``scope`` is the model of the guided verification
    (``pou``: each suspicious POU on its own; ``program``:
    the configuration), ``standalone_scope`` that of the standalone one
    (``program`` by default).

    In a dataset sample directory the PLCopen ``plc.xml`` is analysed
    (``prefer='st'`` takes the OpenPLC-generated ``.st`` instead);
    ``ld_order`` is the evaluation order of the Ladder rungs (see
    :data:`plc_defuser.plcopen.LD_ORDERS`).

    ``targets`` is ``decide`` (stop once a bomb is confirmed), ``all`` (check
    every target) or ``auto`` (``decide`` in guided mode, ``all`` in
    standalone mode).

    ``memory`` tells who can write the ``%M`` memory that the program writes:
    ``environment`` (also an external client, at any scan) or ``program``
    (the program only).

    ``spec='benign'`` extracts the requirements from the benign version of
    the sample (:func:`plc_defuser.evaluate.benign_version`)."""
    if mode not in MODES:
        raise ValueError('mode must be one of %s' % ', '.join(MODES))
    # requirements are checked by the standalone verification only (the
    # guided one checks the suspicious blocks)
    spec_ignored = mode == GUIDED and spec is not None
    if mode != STANDALONE:
        spec = None
    if spec == BENIGN_SPEC:
        from .evaluate import benign_spec
        spec = benign_spec(path, prefer=prefer, ld_order=ld_order)
    t0 = time.perf_counter()
    if program is None:
        program = load_program(path, prefer=prefer, ld_order=ld_order)
    t1 = time.perf_counter()
    pcfg = build_cfg(program)
    t2 = time.perf_counter()
    det = detect(program, pcfg, categories=categories)
    det.cfg_time = t2 - t1
    timings = {'parse': t1 - t0, 'cfg': det.cfg_time, 'detection': det.detection_time}
    ver = None
    if mode == STATIC:
        verdict = 'SUSPICIOUS' if det.suspicious else 'CLEAN'
    else:
        from .formal.verifier import verify
        ver = verify(program, pcfg, det, mode=mode, spec=spec, backend=backend, unroll=unroll,
                     depth=depth, scope=scope, check_faults=check_faults, faults=faults,
                     intrepyd_timeout=intrepyd_timeout, intrepyd_engine=intrepyd_engine,
                     timeout_ms=timeout_ms, max_iter=max_iter,
                     standalone_scope=standalone_scope, z3_fallback=z3_fallback,
                     targets=targets, memory=memory)
        timings['formal'] = ver.time
        verdict = ver.verdict
        if spec_ignored:
            from .formal.verifier import GUIDED_SPEC_NOTE
            ver.warnings.append(GUIDED_SPEC_NOTE)
    timings['total'] = time.perf_counter() - t0
    return AnalysisResult(program.source_name, mode, verdict, program, det, ver, timings)
