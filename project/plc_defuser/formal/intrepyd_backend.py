"""
Intrepid back end (the default model checker).

The transition system is rebuilt as an Intrepid sequential circuit: state
variables become latches (``set_latch_init_next``), inputs become primary
inputs and targets are checked with the Backward Reachability engine, which
is complete for these finite-state models, or with BMC.

The ``intrepyd`` package (a copy is in ``project/intrepyd``) needs Intrepid's
native library ``_api.so``, the Linux build of intrepyd 0.11.0 for CPython
3.9 on Linux x86-64. It is looked for, in this order, in
``$INTREPID_API`` (a path to ``_api.so``), next to the ``intrepyd`` package
(where the Dockerfile puts it) and in ``project/libs/linux/_api.so``.
:func:`available` tells whether it could be loaded, :func:`import_error` why
not.
"""

import atexit
import contextlib
import ctypes
import decimal
import importlib.machinery
import importlib.util
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time

from .engine import CheckResult, Trace, REACHABLE, UNREACHABLE, UNKNOWN, UnsupportedByBackend
from .terms import coerce_value

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LIBPYTHON = 'libpython3.9.so.1.0'


def _candidates():
    env = os.environ.get('INTREPID_API')
    if env:
        yield env
    spec = importlib.util.find_spec('intrepyd')
    if spec is not None and spec.submodule_search_locations:
        for d in spec.submodule_search_locations:
            yield os.path.join(d, '_api.so')
    yield os.path.join(PROJECT_DIR, 'libs', 'linux', '_api.so')


def _libpython_stub():
    """``_api.so`` is linked against ``libpython3.9.so.1.0``. A statically
    linked interpreter (e.g. Debian/Ubuntu's ``python3.9`` without the
    ``libpython3.9`` package) exports the Python C API itself and only lacks
    a library with that name: an empty one is enough, as it is loaded
    before ``_api.so`` its symbols are taken from the interpreter."""
    main = ctypes.CDLL(None)
    if not hasattr(main, 'Py_Initialize'):
        raise ImportError('%s not found and the interpreter does not export the Python '
                          'C API: install libpython3.9' % LIBPYTHON)
    cache = os.path.join(os.environ.get('XDG_CACHE_HOME') or os.path.expanduser('~/.cache'),
                         'plc_defuser')
    stub = os.path.join(cache, LIBPYTHON)
    if not os.path.exists(stub):
        cc = shutil.which(os.environ.get('CC', 'cc')) or shutil.which('gcc')
        if cc is None:
            raise ImportError('%s not found: install libpython3.9 (or a C compiler, to '
                              'build a stub for the statically linked interpreter)' % LIBPYTHON)
        os.makedirs(cache, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, 'empty.c')
            with open(src, 'w') as f:
                f.write('/* stand-in for libpython3.9.so.1.0 */\n')
            out = os.path.join(tmp, LIBPYTHON)
            subprocess.run([cc, '-shared', '-fPIC', '-Wl,-soname,' + LIBPYTHON, '-o', out, src],
                           check=True, capture_output=True)
            shutil.move(out, stub)
    ctypes.CDLL(stub, mode=ctypes.RTLD_GLOBAL)


def _load_native(path):
    loader = importlib.machinery.ExtensionFileLoader('intrepyd._api', path)
    spec = importlib.util.spec_from_file_location('intrepyd._api', path, loader=loader)
    try:
        module = importlib.util.module_from_spec(spec)      # dlopen happens here
    except ImportError as e:
        if LIBPYTHON not in str(e):
            raise
        _libpython_stub()
        module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    sys.modules['intrepyd._api'] = module


_WORKDIR = None


@contextlib.contextmanager
def _workdir():
    """The native library writes a trace of its API calls (``trace.cpp``)
    into the working directory, and aborts if it cannot: Intrepid runs in a
    private temporary directory."""
    global _WORKDIR
    if _WORKDIR is None or not os.path.isdir(_WORKDIR):
        _WORKDIR = tempfile.mkdtemp(prefix='plc_defuser_intrepid_')
        atexit.register(shutil.rmtree, _WORKDIR, True)
    old = os.getcwd()
    os.chdir(_WORKDIR)
    try:
        yield
    finally:
        os.chdir(old)


def _import():
    if sys.version_info[:2] != (3, 9):
        raise ImportError('Intrepid\'s native library is built for CPython 3.9 (this is %d.%d)'
                          % sys.version_info[:2])
    if 'intrepyd._api' not in sys.modules:
        paths = [p for p in _candidates() if os.path.isfile(p)]
        if not paths:
            raise ImportError('Intrepid native library _api.so not found (set INTREPID_API '
                              'or copy it to %s)' % os.path.join(PROJECT_DIR, 'libs', 'linux'))
        _load_native(paths[0])
    if importlib.util.find_spec('intrepyd') is None and PROJECT_DIR not in sys.path:
        # the Python part of Intrepid is in the project folder (project/intrepyd)
        sys.path.append(PROJECT_DIR)
    import intrepyd
    from intrepyd.context import Context
    return intrepyd, Context


_IMPORT_ERROR = None
try:                                                    # pragma: no cover - optional
    ip, Context = _import()
except Exception as e:                                  # ImportError, OSError, ...
    ip = None
    Context = None
    _IMPORT_ERROR = e


def available():
    return ip is not None


def import_error():
    return _IMPORT_ERROR


class IntrepydChecker:
    name = 'intrepyd'

    def __init__(self, ts, engine='br'):
        if ip is None:
            raise UnsupportedByBackend('intrepyd not available: %s' % _IMPORT_ERROR)
        self.ts = ts
        self.engine = engine

    # ------------------------------------------------------------- circuit
    def _type(self, ctx, s):
        if s.is_bool:
            return ctx.mk_boolean_type()
        if s.is_float:
            return ctx.mk_float32_type() if s.width == 32 else ctx.mk_float64_type()
        if s.width > 32:
            # Intrepid's 64-bit arithmetic is unreliable (with x = 5 and
            # y = 7 it finds no model of y - x > 0): not encoded
            raise UnsupportedByBackend('64-bit integers')
        # Unsigned integers are encoded as signed ones of the same width (the
        # same bits): Intrepid compares the result of a cast to an unsigned
        # type as if it were signed, while its signed operations and casts
        # between signed types are right. Unsigned comparisons, extensions
        # and divisions are built from signed ones (_lt, _cast, _int_div).
        return getattr(ctx, 'mk_int%d_type' % s.width)()

    def _number(self, ctx, t):
        s = t.sort
        if s.is_bool:
            return ctx.mk_true() if t.val else ctx.mk_false()
        if s.is_float:
            if math.isnan(t.val) or math.isinf(t.val):
                raise UnsupportedByBackend('non-finite float constant')
            # the exact decimal expansion of the value (Intrepid rounds a
            # shorter decimal toward zero: 75.3 would become 75.29999542)
            return ctx.mk_number(str(decimal.Decimal(float(t.val))), self._type(ctx, s))
        v = int(t.val)
        if not s.signed and v >= 1 << (s.width - 1):
            v -= 1 << s.width                   # the same bits, as a signed number
        return ctx.mk_number(str(v), self._type(ctx, s))

    def _int(self, ctx, v, width):
        return ctx.mk_number(str(v), getattr(ctx, 'mk_int%d_type' % width)())

    def _flip(self, ctx, x, sort):
        """x with its top bit flipped: unsigned order becomes signed order."""
        return ctx.mk_sub(x, self._int(ctx, -(1 << (sort.width - 1)), sort.width))

    def _cmp(self, ctx, op, sort, x, y):
        f = ctx.mk_lt if op == 'lt' else ctx.mk_leq
        if sort.is_int and not sort.signed:
            return f(self._flip(ctx, x, sort), self._flip(ctx, y, sort))
        return f(x, y)

    def _signed_cast(self, ctx, width, x):
        return getattr(ctx, 'mk_cast_to_int%d' % width)(x)

    def _cast(self, ctx, src, dst, x):
        """Integer conversion between signed encodings: truncation, sign
        extension, or zero extension of an unsigned value."""
        if dst.width == src.width:
            return x                            # same bits
        y = self._signed_cast(ctx, dst.width, x)
        if dst.width > src.width and not src.signed:
            neg = ctx.mk_lt(x, self._int(ctx, 0, src.width))
            y = ctx.mk_ite(neg, ctx.mk_add(y, self._int(ctx, 1 << src.width, dst.width)), y)
        return y

    def _cone(self, targets):
        """Names of the state variables in the cone of influence of
        ``targets``: those they read, and those read by their next-state and
        initial-value functions, transitively. The others cannot affect the
        targets; Intrepid processes every latch of a circuit, so they are
        left out of it."""
        by_tid = {sym.tid: name for name, (sym, _) in self.ts.states.items()}
        cone, seen, todo = set(), set(), list(targets)
        while todo:
            t = todo.pop()
            if t.tid in seen:
                continue
            seen.add(t.tid)
            name = by_tid.get(t.tid)
            if name is not None and name not in cone:
                cone.add(name)
                todo.append(self.ts.next[name])
                init = self.ts.states[name][1]
                if init is not None:
                    todo.append(init)
            todo.extend(t.args)
        return cone

    def _build(self, targets, free=False):
        """The circuit of the transition system, restricted to the cone of
        influence of ``targets``; with ``free`` the state variables are
        primary inputs too (a single scan from an arbitrary state)."""
        ctx = Context()
        nets = {}
        latches = {}
        cone = None if free else self._cone(targets)
        # only the primary inputs that the targets and the latches of their
        # cone read, so that an unrelated input of a type Intrepid cannot
        # encode (64-bit) does not make the query unsupported. They are
        # created before the latches: Intrepid's BMC is wrong otherwise
        leaves = [(name, sym) for name, sym in self.ts.inputs.items()]
        if free:
            leaves += [(name, sym) for name, (sym, _) in self.ts.states.items()]
        roots = list(targets)
        for name in (cone or ()):
            roots += [self.ts.states[name][1], self.ts.next[name]]
        seen, stack = set(), [t for t in roots if t is not None]
        while stack:
            t = stack.pop()
            if t.tid not in seen:
                seen.add(t.tid)
                stack.extend(t.args)
        for name, sym in leaves:
            if sym.tid in seen:
                nets[sym.tid] = ctx.mk_input(name, self._type(ctx, sym.sort))
        if not nets:
            # Intrepid's engines misbehave on a circuit without primary
            # inputs (BMC reports any target reachable at depth 0)
            ctx.mk_input('__unused', ctx.mk_boolean_type())
        if not free:
            for name, (sym, init) in self.ts.states.items():
                if name in cone:
                    latches[name] = ctx.mk_latch(name, self._type(ctx, sym.sort))
                    nets[sym.tid] = latches[name]

        def tr(term):
            stack = [term]
            while stack:
                t = stack[-1]
                if t.tid in nets:
                    stack.pop()
                    continue
                pending = [a for a in t.args if a.tid not in nets]
                if pending:
                    stack.extend(pending)
                    continue
                stack.pop()
                nets[t.tid] = self._node(ctx, t, [nets[a.tid] for a in t.args])
            return nets[term.tid]

        for name, latch in latches.items():
            init = self.ts.states[name][1]
            if init is None:
                raise UnsupportedByBackend('free initial state')
            ctx.set_latch_init_next(latch, tr(init), tr(self.ts.next[name]))
        tnets = [tr(t) for t in targets]
        return ctx, tnets

    def _node(self, ctx, t, a):
        op = t.op
        if op == 'const':
            return self._number(ctx, t)
        if op == 'not':
            return ctx.mk_not(a[0])
        if op == 'and':
            return ctx.mk_and(a[0], a[1])
        if op == 'or':
            return ctx.mk_or(a[0], a[1])
        if op == 'xor':
            return ctx.mk_xor(a[0], a[1])
        if op == 'ite':
            return ctx.mk_ite(a[0], a[1], a[2])
        if op == 'eq':
            if t.args[0].sort.is_float:
                # IEEE equality (mk_eq compares the bits: -0.0 <> 0.0, NaN = NaN)
                return ctx.mk_and(ctx.mk_leq(a[0], a[1]), ctx.mk_leq(a[1], a[0]))
            return ctx.mk_eq(a[0], a[1])
        if op in ('lt', 'le'):
            return self._cmp(ctx, op, t.args[0].sort, a[0], a[1])
        if op == 'add':
            return ctx.mk_add(a[0], a[1])
        if op == 'sub':
            return ctx.mk_sub(a[0], a[1])
        if op == 'mul':
            return ctx.mk_mul(a[0], a[1])
        if op in ('div', 'mod'):
            if t.sort.is_float:
                if op == 'mod':
                    raise UnsupportedByBackend('floating point MOD')
                return ctx.mk_div(a[0], a[1])
            return self._int_div(ctx, op, t.sort, a[0], a[1])
        if op == 'neg':
            return ctx.mk_minus(a[0])
        if op == 'cast':
            src, dst = t.args[0].sort, t.sort
            if src.is_int and dst.is_int:
                return self._cast(ctx, src, dst, a[0])
            raise UnsupportedByBackend('cast %r -> %r' % (src, dst))
        raise UnsupportedByBackend(op)

    def _int_div(self, ctx, op, sort, x, y):
        """IEC integer DIV/MOD: truncation toward zero, MOD with the sign of
        the dividend, x / 0 = x MOD 0 = 0. Intrepid's signed division
        truncates toward zero, but its MOD takes the sign of the divisor and
        its unsigned DIV/MOD compute signed results: MOD is x - y * (x / y),
        and unsigned operands are zero-extended to a wider signed type."""
        zero = self._int(ctx, 0, sort.width)
        if sort.signed:
            q = ctx.mk_div(x, y)
            r = q if op == 'div' else ctx.mk_sub(x, ctx.mk_mul(y, q))
        else:
            if sort.width >= 32:
                raise UnsupportedByBackend('unsigned %d-bit DIV/MOD' % sort.width)
            from .terms import Sort
            w = 2 * sort.width
            wide = Sort('I', w, True)
            xw, yw = self._cast(ctx, sort, wide, x), self._cast(ctx, sort, wide, y)
            q = ctx.mk_div(xw, yw)
            r = q if op == 'div' else ctx.mk_sub(xw, ctx.mk_mul(yw, q))
            r = self._signed_cast(ctx, sort.width, r)
        return ctx.mk_ite(ctx.mk_eq(y, zero), zero, r)

    # -------------------------------------------------------------- checks
    def _parse(self, value, sort):
        if value is None:
            return None
        s = str(value).strip()
        if sort.is_bool:
            return s in ('T', 'TRUE', 'True', '1')
        try:
            if sort.is_float:
                return coerce_value(float(s), sort)
            try:
                return coerce_value(int(s), sort)
            except ValueError:
                return coerce_value(int(float(s)), sort)
        except ValueError:
            return None

    def check(self, target, depth=10, name='target'):
        if self.engine == FREE:
            return self.check_free(target, name)
        t0 = time.perf_counter()
        ctx, (tnet,) = self._build([target])
        if self.engine == 'br':
            eng = ctx.mk_backward_reach()
            eng.add_target(tnet)
            r = eng.reach_targets()
        else:
            # iterative deepening, with a new engine for each bound (an
            # engine cannot be reused after reach_targets): the shallow
            # traces of the DoS targets are found much faster than with a
            # single call at the full depth
            for d in range(depth + 1):
                eng = ctx.mk_bmc()
                eng.add_target(tnet)
                eng.set_allow_targets_at_any_depth()
                eng.set_current_depth(d)
                r = eng.reach_targets()
                if r == ip.engine.EngineResult.REACHABLE:
                    break
        res = {ip.engine.EngineResult.REACHABLE: REACHABLE,
               ip.engine.EngineResult.UNREACHABLE: UNREACHABLE}.get(r, UNKNOWN)
        if self.engine != 'br' and res == UNREACHABLE:
            res = UNKNOWN                 # BMC only proves absence up to the bound
        trace = None
        if res == REACHABLE:
            trace = self._trace(ctx, eng)
        return CheckResult(name, res, 'intrepyd-' + self.engine,
                           None if trace is None else len(trace) - 1, trace,
                           time.perf_counter() - t0)

    def check_free(self, target, name='target'):
        """Single scan from an arbitrary state: the state variables are
        inputs of a circuit without latches, checked by BMC with induction
        (BMC alone never proves absence, BR does not terminate on circuits of
        this kind). Without latches the induction step holds only if no
        input, hence no state, lets the scan hit the target: UNREACHABLE
        proves that no scan, from any state, can hit it."""
        t0 = time.perf_counter()
        ctx, (tnet,) = self._build([target], free=True)
        eng = ctx.mk_bmc()
        eng.add_target(tnet)
        eng.set_use_induction()
        eng.set_allow_targets_at_any_depth()
        eng.set_current_depth(1)
        r = eng.reach_targets()
        res = {ip.engine.EngineResult.REACHABLE: REACHABLE,
               ip.engine.EngineResult.UNREACHABLE: UNREACHABLE}.get(r, UNKNOWN)
        return CheckResult(name, res, 'intrepyd-free-state', 0, None, time.perf_counter() - t0)

    def _trace(self, ctx, eng):
        tr_ip = eng.get_last_trace()
        tr = Trace()
        depth = tr_ip.get_max_depth() if hasattr(tr_ip, 'get_max_depth') else None
        if depth is None:
            df = tr_ip.get_as_dataframe(ctx.net2name)
            depth = len(df.columns) - 1
        for k in range(depth + 1):
            inp, st = {}, {}
            for name, sym in self.ts.inputs.items():
                v = self._value(tr_ip, ctx, name, k, sym.sort)
                if v is not None:
                    inp[name] = v
            for name, (sym, _) in self.ts.states.items():
                v = self._value(tr_ip, ctx, name, k, sym.sort)
                if v is not None:
                    st[name] = v
            tr.inputs.append(inp)
            tr.states.append(st)
        return tr

    def _value(self, tr_ip, ctx, name, k, sort):
        net = ctx.nets.get(name)
        if net is None:
            return None
        try:
            return self._parse(tr_ip.get_value(net, k), sort)
        except Exception:
            return None


def _child(conn, ts, target, depth, name, engine, workdir):
    try:
        os.chdir(workdir)                       # trace.cpp goes there (see _workdir)
        conn.send(('ok', IntrepydChecker(ts, engine).check(target, depth, name)))
    except UnsupportedByBackend as e:
        conn.send(('unsupported', str(e)))
    except Exception as e:                      # noqa: BLE001 - reported to the parent
        conn.send(('error', '%s: %s' % (type(e).__name__, e)))
    finally:
        conn.close()


ENGINES = ('br', 'bmc')
FREE = 'free-state'         # one scan from an arbitrary state (IntrepydChecker.check_free)


def _conclusive(engine, value, racing=False):
    """A trace from either engine, or a proof of absence from BR or from the
    one-scan check. When the one-scan check races the engines, its traces do
    not end the query: they start from an arbitrary state, not necessarily a
    reachable one."""
    if engine == FREE:
        return value.result == UNREACHABLE or (not racing and value.result == REACHABLE)
    return value.result == REACHABLE or (engine == 'br' and value.result == UNREACHABLE)


def check_with_timeout(ts, target, depth=10, name='target', engine='portfolio', timeout=None,
                       reasons=None, free_first=False):
    """Checks ``target`` with Intrepid in forked processes (the native
    engines cannot be interrupted).

    ``engine`` is ``'br'`` (Backward Reachability: complete,
    it also proves that no trace exists), ``'bmc'`` (bounded to ``depth``)
    or ``'portfolio'``: both run in parallel and the first conclusive answer
    wins, a trace from either engine or a proof from BR (BR alone does not
    converge in reasonable time on some timer models, where BMC finds the
    trace in a few seconds). ``FREE`` checks a single scan from an arbitrary
    state. With ``free_first`` that check runs in parallel with the engines,
    and its proof of absence ends the query as a proof from BR would (it
    settles legitimate programs, while a bomb is found faster from the
    initial state). Returns ``None`` if no conclusive answer arrives (within
    ``timeout`` seconds, when given), with the reason of each engine appended to
    ``reasons``; raises :class:`UnsupportedByBackend` if the model cannot be
    encoded."""
    if reasons is None:
        reasons = []
    engines = ENGINES if engine == 'portfolio' else (engine,)
    if free_first and engine != FREE:
        engines = (FREE,) + tuple(engines)
    if not timeout and len(engines) == 1:
        with _workdir():
            value = IntrepydChecker(ts, engine).check(target, depth, name)
        if _conclusive(engine, value):
            return value
        reasons.append(_inconclusive(engine, depth))
        return None
    import multiprocessing as mp
    from multiprocessing.connection import wait
    ctx = mp.get_context('fork')
    # the children exit without running atexit handlers: their working
    # directories are created and removed here
    base = tempfile.mkdtemp(prefix='plc_defuser_intrepid_')
    running = {}
    deadline = None if not timeout else time.monotonic() + timeout
    errors = []
    try:
        for eng in engines:
            workdir = os.path.join(base, eng)
            os.mkdir(workdir)
            parent, child = ctx.Pipe(duplex=False)
            p = ctx.Process(target=_child, args=(child, ts, target, 0 if eng == FREE else depth,
                                                 name, eng, workdir), daemon=True)
            p.start()
            child.close()
            running[parent] = (eng, p)
        while running:
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                break
            for conn in wait(list(running), left):
                eng, p = running.pop(conn)
                try:
                    status, value = conn.recv()
                except EOFError:
                    status, value = 'error', 'Intrepid process terminated unexpectedly'
                conn.close()
                p.join()
                if status != 'ok':
                    errors.append((status, value))
                    reasons.append('%s: %s' % (eng, value))
                elif _conclusive(eng, value, racing=len(engines) > 1):
                    return value
                else:
                    reasons.append(_inconclusive(eng, depth))
    finally:
        expired = deadline is not None and time.monotonic() >= deadline
        for conn, (eng, p) in running.items():
            if p.is_alive():
                p.kill()
                if expired:
                    reasons.append('%s: no answer within %gs' % (eng, timeout))
            p.join()
            conn.close()
        shutil.rmtree(base, True)
    if errors and all(st == 'unsupported' for st, _ in errors) and len(errors) == len(engines):
        raise UnsupportedByBackend(errors[0][1])
    return None


def _inconclusive(engine, depth):
    if engine == 'bmc':
        return 'bmc: no trace within %d scans (BMC does not prove absence)' % depth
    if engine == FREE:
        return 'one-scan check: not proved'
    return '%s: no conclusive answer' % engine
