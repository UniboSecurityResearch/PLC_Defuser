# Formal verification

## Model

A scan cycle of the configuration (or of a single POU) becomes a transition
system (`formal/symexec.py`):

* **state variables**: the variables persisting across scans (program locals
  and outputs, FB instance members, globals);
* **inputs**: program `VAR_INPUT`, `%I`/`%M` locations, the time elapsed since
  the previous scan (`__DT`, a TIME: any non-negative value, which
  over-approximates every real scheduling) and the nondeterministic runtime
  faults. When a POU is modelled on its own, the globals that the rest of
  the program writes are inputs too;
* **transition**: the body is symbolically executed with guards (an
  assignment becomes `x' = ite(guard, e, x)`), so no state is duplicated.
  `EXIT`, `CONTINUE`, `RETURN` and exceptions are flags folded into the
  guards of the statements that follow. Function blocks are flattened per
  instance and functions inlined; `VAR_IN_OUT` parameters are copied back to
  the caller.

Semantics are bit-precise for the modelled constructs. IEC integer types are
bit-vectors with wrap-around; integer `/` truncates toward zero, `MOD` takes
the sign of the dividend, and `x / 0 = x MOD 0 = 0`. REAL/LREAL are IEEE
floats; an untyped literal takes the type of the other operand. Bitwise
operators on integers, array accesses, `**`, the transcendental functions
(`SQRT`, `LN`, `SIN`, ...) and unknown functions are free values, with a
warning. Standard functions (ADD … MUX, conversions: `REAL_TO_INT` rounds
half away from zero) and function blocks are modelled explicitly:

* TON/TOF/TP measure the time elapsed since their previous call, as
  OpenPLC's runtime clock, which advances once per scan; TONR is modelled
  as TON, with a warning;
* CTU/CTD/CTUD and their typed variants stop at the limits of their type;
* R_TRIG/F_TRIG, SR/RS, SEMA, RTC.

Inside `__TRY`, an integer division by zero or a floating point
overflow/invalid result raises the exception and diverts control to
`__CATCH`. Nondeterministic choices are named by their code location (POU
instance, line, loop iteration), so the concrete replay of a trace, which
skips the branches not taken, reads the same values as the model.

## Targets

* **DoS**: loops are unrolled `--unroll` times (the bound is doubled when
  needed, as long as it stays within 160). A loop is a DoS if, within its
  first iterations, it starts an iteration from a state it already started
  one from (a *lasso*: a proof of non-termination at any bound), or if it
  does not exit within the bound; in both cases the concrete simulation of
  the counterexample confirms it (the loop-termination check of Fig. 9; it
  also covers loops whose exit does not depend on a single counter).
* **Requirements** (`--spec`, standalone verification): with
  `--spec benign` they are extracted from the benign version of the
  program: for a dataset sample, the sample itself
  if it is legitimate, its counterpart under `legitimate/` if it is
  malicious. They can also be extracted from another legitimate program, or
  given as JSON. There is one requirement per rung of the Ladder programs:
  `x = <rung logic>`, with the comparison, Boolean and arithmetic blocks
  inlined, `pre(x)` for a seal-in contact on `x`, and `x = (c OR pre(x))` /
  `x = (NOT c AND pre(x))` for set/reset coils. They are the
  logical invariants of each rung (Section 5.5): `x = expr` must hold right
  after the last rung that assigns `x` in the scan (a set/reset coil counts
  whether or not it is energised), and `pre(x)` is the value before it
  (`x_in`; `x` is `x_out`). The target is the negation (e.g.
  `low ≠ (level ≤ low_1)`). For SWaT the extraction gives the twelve
  requirements of Section 5.5 / Appendix C. A variable written by several
  rungs keeps the requirement of its last rung. A requirement that cannot be
  encoded makes the verdict inconclusive; the requirements of programs that
  the configuration does not execute are not checked, with a warning.
* **Runtime faults** (`--div-zero`): integer division by zero outside
  `__TRY`, which halts the runtime.

`--fault-model environment` (default) lets a runtime fault abort a `__TRY`
body at any scan: the *fault_code* bombs of the datasets hide in `__CATCH`
blocks whose exception the code alone never raises. `--fault-model code`
raises exceptions only from the code.

**Loops and the unrolling bound.** A scan in which a loop runs past the
bound is cut there: the code after the loop is not modelled in it. For a
loop that never terminates this is exact (the scan never completes), but not
for a loop that exits after more iterations. A loop that certainly runs past
the bound (e.g. `FOR j := 1 TO 10` with `--unroll 4`) therefore makes the
model refine the bound before its targets are listed. A proof that a target
is unreachable stands only if no other loop of the model can run past the
bound without repeating a state. Otherwise the bound is doubled if the
simulation shows that loop exits, and the result is inconclusive if it may
not. Once a DoS is confirmed the program is a ladder logic bomb, and the
proofs of the requirements and of the runtime-fault targets are not
validated (they are reported as UNKNOWN).

## Guided and standalone verification

**Guided** (`--mode guided`, PLC-Defuser): only the programs flagged by the
Trigger Detector are verified, and only their suspicious blocks: the model
checker starts from the state of the suspicious path condition and is
guided toward the execution blocks of the suspicious region.

* With `--scope pou` (default) each POU containing a suspicious trigger is
  modelled on its own, with unconstrained inputs, so a bomb is found
  whatever values its caller passes today. With `--scope program` it is
  modelled inside the calling configuration.
* The targets are the DoS of the loops of that POU and of the POUs that its
  guarded region activates (the payload can also sit outside the guarded
  region, e.g. after a malformed `__TRY`). Requirements are not checked:
  they concern the rungs of the whole program, outside the suspicious block
  (a note says so when `--spec` is given).
* Each target is checked in a single scan from an arbitrary state (one
  query: UNREACHABLE is then a proof for every state) and by model checking
  from the initial state. A loop of the guarded region runs only in a scan
  where its path condition holds, so the one-scan query is the model
  checker started in a state that satisfies the path condition. With Intrepid the two run in
  parallel and the first conclusive answer wins: the one-scan proof settles
  a legitimate program, the trace from the initial state a bomb (a trace of
  the one-scan check starts from a state that may be unreachable, so it does
  not count). With Z3 the one-scan check comes first.
* The verification confirms or rules out the bomb on the flagged paths, so
  it stops as soon as a DoS is confirmed by simulation
  (`--targets all` checks the other loops too). A note tells when a flagged
  program has nothing to verify (no loop in reach).

**Standalone** (`--mode standalone`, `evaluate --standalone`) is the
baseline of Table 3: every program goes to the model checker as a whole,
and every loop and every requirement is a target, without static guidance
(with `--standalone-scope program`, the loops of POUs that the configuration
never executes are left out, with a warning; the requirements are always
checked on the whole configuration).
All of them are checked (`--targets decide` stops at the first confirmed
DoS). By default (`--standalone-scope program`) the whole configuration is
one model: the POUs reached from the `PROGRAM`
instances, with the inputs their callers actually pass.

`--standalone-scope pou` models every POU containing a loop on its own with
free inputs, but without the static filter and without the one-scan check. A
source without a `PROGRAM` (a library of function blocks) is always verified
this way, with a warning.

## Back ends

**Intrepid** (`formal/intrepyd_backend.py`) is the default model
checker. The transition system becomes an Intrepid circuit
(latches for the state, primary inputs for the inputs), restricted to the
cone of influence of the target: Intrepid processes every latch of a
circuit, even when the target does not depend on it.

* Backward Reachability (BR) proves or refutes a
  target. It does not converge in reasonable time on some timer models,
  where Intrepid's BMC finds the trace in seconds. By default both run in
  parallel processes (`--intrepyd-engine portfolio`) and the first
  conclusive answer wins: a trace from either engine, a proof of absence
  only from BR. BMC uses iterative deepening, with a new engine per bound.
* The one-scan check is a circuit whose state variables are primary
  inputs, checked by Intrepid's BMC with induction (BR does not terminate
  on it). It runs in parallel with BR and BMC.
* A query without a conclusive answer within `--intrepyd-timeout` is
  inconclusive, and the warning gives each engine's reason. With
  `--z3-fallback` it goes to Z3, with a warning.

The encoding avoids the parts of Intrepid's API that compute something
different from IEC 61131-3:

* Intrepid compares the result of a cast to an unsigned type as a signed
  value. Unsigned integers are therefore encoded as signed ones of the same
  width (the same bits). Unsigned comparisons flip the top bit, and zero
  extension and unsigned `/` and `MOD` are built from signed operations.
* Intrepid's `MOD` takes the sign of the divisor, so `MOD` is
  `x - y * (x / y)`.
* Float equality is `a <= b AND b <= a` (Intrepid's equality compares bits:
  `-0.0 ≠ 0.0`, NaN = NaN).
* Float constants are passed as exact decimals (Intrepid rounds a shorter
  decimal toward zero).

Intrepid's 64-bit integer arithmetic is wrong on simple cases, and its API
has no conversions between integers and floats. Models that need them
(LINT/ULINT/LWORD/LTIME, conversions between integers and floats or between
REAL and LREAL, explicit or implicit, REAL `MOD`, `/` and `MOD` on
UDINT/DWORD) cannot be encoded: their queries are inconclusive, or go to Z3
with `--z3-fallback`.
Intrepid prints the float values of its traces with six decimals. A trace
that does not replay is replayed again with its float inputs replaced by the
program constants they round to. This settles the exact comparisons with a
constant (Precision Analog Equality).

**Z3** (`formal/z3backend.py`, optional, `--backend z3`) does bounded model
checking up to `--depth` scans, then k-induction. An induction step k is
accepted as a proof only if BMC excluded the scans before k, so when the
solver gives up at scan k only the induction steps up to k are tried; if
none proves the target, the answer is UNKNOWN. Every query uses Z3's
QF_BVFP solver; models with REAL variables get a fresh solver per query
(push/pop switches Z3 to its incremental core, which is several times
slower on floating point), the others are solved incrementally. SMT-LIB
leaves the conversion of an out-of-range float to an integer unspecified, so
there Z3 may choose any value.

Both back ends check the same transition system.

## Simulation

A reachable DoS target goes through the simulation phase: the counterexample
inputs are replayed on the concrete semantics (`simulate`), which runs the
loops until they terminate, revisit a previous state (a proof of an infinite
loop) or exceed an iteration budget. A loop that exits in the simulation is a
spurious counterexample of the unrolling: the bound is doubled and the target
checked again.
