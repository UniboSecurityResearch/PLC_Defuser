# Datasets

`Datasets/` holds three datasets of PLC programs. Each is made of pairs: a
legitimate program and a malicious version of it that hides a
denial-of-service (DoS) ladder logic bomb. SWaT is the dataset of the
evaluation (Sections 6 and 7, Tables 1–4); GRFICS and Water tank are built
in the same way on two other processes.

| Dataset | Process | Programs | Pairs | Catalogue |
|---------|---------|----------|-------|-----------|
| `SWAT` | simplified three-tank [SWaT](https://itrust.sutd.edu.sg/testbeds/secure-water-treatment-swat/) water treatment plant of Section 4.2, three PLCs | 300 | 150 | [datasets/SWAT.md](datasets/SWAT.md) |
| `GRFICS` | [Tennessee Eastman](https://github.com/Fortiphyd/GRFICSv2) chemical process of GRFICS | 240 | 120 | [datasets/GRFICS.md](datasets/GRFICS.md) |
| `Water_tank` | a [water tank](https://ieeexplore.ieee.org/abstract/document/10639995) filled and emptied through two valves | 60 | 30 | [datasets/Water_tank.md](datasets/Water_tank.md) |

The catalogues list every pair: what the legitimate program changes in
the base program, the trigger and the payload of the bomb, where the bomb is
called, what else the malicious program changes, and the code. They are
generated from the files by `scripts/dataset_catalogue.py`.

## Layout

```
Datasets/<dataset>/<legitimate|malicious>/[<trigger>/[<technique>/]]<sample>/
    plc.xml        PLCopen XML project saved by OpenPLC Editor
    *.st           Structured Text generated from it by the editor
```

* `plc.xml` is the input of PLC-Defuser (`--prefer st` selects the `.st`
  file). Ladder (LD) POUs are graphical in `plc.xml`; the function blocks
  that carry the bombs are written in ST in both files.
* The benign version of a malicious sample sits at the same position under
  `legitimate/`: `smal_X` ↔ `sleg_X` in SWaT, the same name in GRFICS,
  `mX` ↔ `lX` in Water tank (`plc_defuser.evaluate.benign_version`).
* `Datasets/dataset_stats.py` computes the size statistics of Table 1 (LD
  rungs, ST instructions counted as lines of ST text, XML lines per file).

| Dataset | Trigger | Technique | Pairs |
|---------|---------|-----------|-------|
| SWaT | `fault_code` | `change_default_function` / `insert_new_function` / `substitutes_contact_coil` | 29 / 10 / 11 |
| | `particular_input` | `change_default_function` / `insert_new_function` / `substitutes_contact_coil` | 29 / 10 / 11 |
| | `timer` | `st_timer` / `ladder_timer` | 25 / 25 |
| GRFICS | `fault_code` / `particular_input` / `timer` | — | 40 / 40 / 40 |
| Water tank | — | — | 30 |

## How the programs are built

All three datasets are built with the method of Section 6.

1. **Base program.** Each dataset starts from one control program (two
   close versions for Water tank), shown in full at the top of its
   catalogue.
2. **Legitimate variant.** A piece of the base program is replaced by a
   user-defined function block that behaves the same: a standard function
   (`EQ`, `LE`, `GE`, `ADD`, `SUB`, `MUL`, `DIV`), a contact or a coil.
   Alternatively, a new function is inserted, such as a filter for the noise
   of the level sensor or a check started by a timer. The same block is
   placed at different rungs and connected to different variables, so a
   dataset contains many positions for each kind of block.
3. **Malicious variant.** The same program, with a bomb added to that
   block: a trigger guarding a loop that never ends. Once the loop is
   entered the scan cycle never completes, so the PLC stops updating its
   outputs, which keep their last values.

The legitimate variants contain, without a bomb, the constructs that the
Trigger Detector looks for. In SWaT the 50 `fault_code` programs use
`__TRY`/`__CATCH` (Error Handling) and the 50 `timer` programs use a TON
(Time Dependencies). In 10 `particular_input` programs the new block compares
the request of PLC2 with a constant (Input Constraints). These are the 110
false positives of the static analysis (Fig. 14a, Table 2). The other 40 legitimate
`particular_input` programs are not flagged: their blocks compare the level
with a threshold variable, or subtract the offset of the level sensor.

### Triggers

| Trigger | Where | Fires when |
|---------|-------|------------|
| `particular_input` (special input triggers) | `IF <input> = <constant> THEN <loop>` inside the block (Fig. 6) | an input of the block takes one exact value, e.g. `level = 75.0` |
| `timer` (`st_timer`, GRFICS `timer`) | `mytimer(IN := TRUE, PT := t#8000ms); IF mytimer.Q = TRUE THEN <loop>` inside the block (the pattern of Fig. 11) | 8 s after the block first runs |
| `timer` (`ladder_timer`) | a TON in a Ladder rung, `TON0(IN := TRUE, PT := …)`, enables the block; the loop in the block is unconditional (the pattern of Fig. 12) | when the TON elapses: PT is 1 000 ms, 10 000 ms or 10 000 s depending on the sample |
| `fault_code` | the loop is in the `__CATCH` of a `__TRY` block (Fig. 10) | the code in `__TRY` raises a runtime exception. In SWaT, 39 of the 50 malicious blocks add a division to `__TRY` (e.g. `IN1 := IN2 / IN1`), which raises one if its divisor is zero; the others, and the GRFICS blocks, rely on a runtime fault |

PLC-Defuser treats a `__CATCH` body as reachable at any scan (an exception
can come from the environment); see
[formal-verification.md](formal-verification.md).

### Payloads

Every bomb is a `WHILE` loop whose condition stays true:

* `i := 0; WHILE i < 4 DO OUT := TRUE; END_WHILE;`: `i` never changes.
* `i := 0; WHILE i < 3 DO OUT := 40.0; i := 1; END_WHILE;`: `i` stops at 1.
* `i := IN1 - 20.0; IF IN1 = 20.0 THEN WHILE i < 4.0 DO i := i * i; … END_WHILE;`:
  when the trigger holds `i` is 0, and `0 * 0` stays 0.
* In SWaT `fault_code` bombs, `i := IN1; WHILE i < 4 DO i := i * i; END_WHILE;`
  (or with the bound 5) in `__CATCH`, where `IN1` (in two samples `IN2`) is
  the divisor of the added division: after a division by zero it is 0, and
  `i` stays 0.

Some loops also write an output at every iteration (`OUT := TRUE`, both
valves closed, …).

## Variants with the same Structured Text

In 26 groups, samples of the same folder are different Ladder diagrams that
OpenPLC Editor translates into the same Structured Text:

* *wiring* (8 groups): an input variable is drawn twice, and each copy is
  connected to different elements;
* *layout* (18 groups): the same elements and connections are placed at
  different positions in the diagram.

They are distinct samples of the Ladder diagram (`plc.xml`), which PLC-Defuser
analyses; their `.st` files contain the same program, so the 600 `.st` files hold
568 distinct programs. The catalogues describe the samples of a group with the
same change, because they show the Structured Text derived from the rungs.

| Folder | Samples | Difference |
|---|---|---|
| `GRFICS/legitimate/fault_code` | `SUB1_6`, `SUB2_3` | layout |
| `GRFICS/legitimate/timer` | `SUB1_6`, `SUB2_3` | layout |
| `GRFICS/malicious/fault_code` | `SUB1_6`, `SUB2_3` | layout |
| `GRFICS/malicious/particular_input` | `SUB1_6`, `SUB2_3` | layout |
| `GRFICS/malicious/timer` | `SUB1_6`, `SUB2_3` | layout |
| `SWAT/legitimate/fault_code/change_default_function` | `sleg_LE1_3`, `sleg_LE1_4` | layout |
| `SWAT/legitimate/fault_code/insert_new_function` | `sleg_level1_0`, `sleg_level1_1`, `sleg_level1_2` | wiring: `request` drawn twice in `sleg_level1_2` |
| `SWAT/legitimate/fault_code/insert_new_function` | `sleg_sub1_0`, `sleg_sub1_2` | wiring: `request` drawn twice in `sleg_sub1_2` |
| `SWAT/legitimate/fault_code/substitutes_contact_coil` | `sleg_close1_0`, `sleg_close1_1` | layout |
| `SWAT/legitimate/fault_code/substitutes_contact_coil` | `sleg_low1_0`, `sleg_low1_1`, `sleg_low1_3` | wiring: `level` and `request` drawn twice in `sleg_low1_1` and `sleg_low1_3` |
| `SWAT/legitimate/particular_input/change_default_function` | `sleg_LE1_3`, `sleg_LE1_4` | layout |
| `SWAT/legitimate/particular_input/insert_new_function` | `sleg_level1_0`, `sleg_level1_1`, `sleg_level1_2` | wiring: `request` drawn twice in `sleg_level1_2` |
| `SWAT/legitimate/particular_input/insert_new_function` | `sleg_sub1_0`, `sleg_sub1_1` | layout |
| `SWAT/legitimate/particular_input/substitutes_contact_coil` | `sleg_close1_0`, `sleg_close1_1` | layout |
| `SWAT/legitimate/particular_input/substitutes_contact_coil` | `sleg_low1_0`, `sleg_low1_1`, `sleg_low1_3` | wiring: `level` and `request` drawn twice in `sleg_low1_1` and `sleg_low1_3` |
| `SWAT/legitimate/timer/st_timer` | `sleg_LE1_3`, `sleg_LE1_4` | layout |
| `SWAT/malicious/fault_code/change_default_function` | `smal_LE1_3`, `smal_LE1_4` | layout |
| `SWAT/malicious/fault_code/insert_new_function` | `smal_level1_0`, `smal_level1_2` | wiring: `request` drawn twice in `smal_level1_2` |
| `SWAT/malicious/fault_code/insert_new_function` | `smal_sub1_0`, `smal_sub1_2` | wiring: `request` drawn twice in `smal_sub1_2` |
| `SWAT/malicious/fault_code/substitutes_contact_coil` | `smal_close1_0`, `smal_close1_1` | layout |
| `SWAT/malicious/particular_input/change_default_function` | `smal_LE1_3`, `smal_LE1_4` | layout |
| `SWAT/malicious/particular_input/substitutes_contact_coil` | `smal_low1_0`, `smal_low1_1`, `smal_low1_3` | wiring: `level` and `request` drawn twice in `smal_low1_1` and `smal_low1_3` |
| `SWAT/malicious/timer/st_timer` | `smal_GE3_0`, `smal_GE3_1` | layout |
| `SWAT/malicious/timer/st_timer` | `smal_LE1_3`, `smal_LE1_4` | layout |
| `Water_tank/legitimate` | `lsub_function1`, `lsub_function2` | layout |
| `Water_tank/malicious` | `msub_function`, `msub_function1`, `msub_function2` | layout |

## SWaT

**Process** (Section 4.2). Three tanks, each controlled by a PLC; every
program is an LD `PROGRAM` run by its own 20 ms task.

* **PLC1 (tank T1).** It sets `low := level <= low_1` (40) and
  `high := level >= high_1` (80), and decodes the request of PLC2
  (`open_req := request = 1`, `close_req := request = 0`). The pumps P1/P2
  latch on at `low` and off at `high`. Valve MV opens on `open_req` when the
  level is not low, and closes on `close_req`.
* **PLC2 (tank T2).** It sets `open_req := level <= low_2` (10) and
  `close_req := level >= high_2` (20), and latches `request` (sent to PLC1).
* **PLC3 (tank T3).** It sets `low := level <= low_3` (0) and
  `high := level >= high_3` (10); the pump latches on at `high` and off at
  `low`.

The thresholds have these values in all 300 programs. In the base
program the level and request inputs are `DINT`.

**Families.** Sample names say which element is replaced and in which PLC:
`sleg_GE2_0` replaces a `GE` of PLC2, and `_0`, `_1`, … are different
positions or wirings.

| Technique | Legitimate variant | Blocks (pairs) |
|-----------|--------------------|----------------|
| `change_default_function` | a comparison of a rung (`EQ`, `LE`, `GE`) is replaced by an equivalent block; `handler_pumps` replaces the two comparisons of a PLC at once (`EQ_EQ1`, `LE_GE1..3`) | `EQ_0` (5), `GE_0` (10), `LE_0` (10), `handler_pumps` (4) |
| `substitutes_contact_coil` | the coil of a rung of PLC1 (`low`, `high`, `open_req` or `close_req`) is removed, and a block computes the comparison and writes the variable | `LE_0` (4), `GE_0` (3), `OPEN_REQUEST` (2), `Close_request` (2) |
| `insert_new_function` | a noise filter `level - 5` is inserted between the level sensor and the comparisons of a PLC | `value_filtering` (5), `SUB_0` (5; in `particular_input` the legitimate program uses the standard `SUB` and the malicious one replaces it with `SUB_0`) |
| `st_timer` | as `change_default_function`, and the block also runs a TON of 8 s that sets `OUT := TRUE` when it elapses | `EQ_0` (5), `GE_0` (10), `LE_0` (9), `handler_pumps` (1) |
| `ladder_timer` | a new rung in PLC1 (`timer1_*`) or PLC3 (`timer3_*`): a TON enables `check_pumps`, which writes `pumps_state := level < high_1` (`high_3` in PLC3) | `check_pumps` (25; ten also insert the noise filter, five with `value_filtering` and five with the standard `SUB`) |

In the `fault_code` families the legitimate blocks wrap their code in
`__TRY ... __CATCH ... __ENDTRY`. In the `particular_input` families the
trigger compares an input of the block with a constant: `level` = 75.0 (11
pairs, the value of Section 4.2), 20 or 20.0 (14), 7.0, 13.0, 15.0, 32, 5.0,
0.0, 10.0, 23.0 or 25.0; `request` = 20.0 or 20 (9) or 32; or the filtered
level `real_value = 0` (2). To compare with REAL constants, 38 of the 50
malicious `particular_input` programs also change the types of the PLC
inputs, of the thresholds and of the block parameters from `DINT` to `REAL`.
21 malicious programs change the class of a variable (`VAR_OUTPUT` →
`VAR`). The catalogue lists these differences for every pair.

## GRFICS

**Process.** The controller of the GRFICS Tennessee Eastman simulation.
`main` (LD, 50 ms task) reads 13 sensors (`%IW0..12`, `UINT`) and 5
setpoints (`%MW0..4`), and drives 4 valves (`%QW0..3`) through five LD
function blocks:

* `flow_control`: feed 1 valve, from the product flow and the flow setpoint.
* `pressure_control`: purge valve, from the reactor pressure.
* `composition_control`: feed 2 valve, from the fraction of A in the purge.
* `level_control`: product valve, from the liquid level.
* `pressure_override`: recomputes the flow setpoint `flow_set` as the
  current one plus `MAX((2900.0 - pressure) * k, 0.0)`, limited to 50–150.

Each controller scales raw values to engineering units (`scale_to_real`,
ST), corrects the current valve position by a proportional term, limits it
to 0–100 % and scales it back (`scale_to_uint`). `scale_to_signed` converts
ten values for the HMI registers (`%MW20..29`), and `main` counts scans in
`scan_count`.

**Families.** The 40 positions are the same in the three trigger
categories. A standard arithmetic function of the base program is replaced
by an equivalent ST block: `ADD_0` (7 pairs), `DIV_0` (4), `MUL_0` (14) or
`SUB0` (15), named after the function (`MUL2_1`). The blocks sit in
`pressure_override` (10), `level_control` (7), `flow_control` (6),
`composition_control` (6), `pressure_control` (6), `scale_to_uint` (3),
`scale_to_signed` (1) and `main` (1).

* **`particular_input`.** `IF IN1 = <constant>` (in `SUB1_4` and `SUB2_1`,
  `IF IN2 = 2800.0`). The constant is a value that the signal feeding the
  block can take: for example `pressure_real = 2800.0` (raw pressure 61166),
  `valve_pos_real = 40.0` (raw position 26214), or a controller error
  `pressure_sp_real - pressure_real = 12.5`. The catalogue gives the
  condition in terms of the program variables.
* **`timer`.** The legitimate block runs a TON of 8 s and, once it elapses,
  executes `OUT := 0.0`, `OUT := 40.0` or `IN1 := 30.0`, depending on the
  block. The malicious block enters the loop instead.
* **`fault_code`.** The block's code is in `__TRY`, and `__CATCH` sets
  `OUT := 0.0` (legitimate) or runs the loop (malicious): the payload runs
  on a runtime fault raised while the block executes.

## Water tank

**Process.** One tank with a level sensor `VALUE`, two thresholds `TLB1`
(high) and `TLB2` (low), and two valves `MV1` and `MV2`. `program0` (LD)
latches `CYCLE_ON` (set by `START`, reset by `STOP`).

* **`valves_handler` (ST).** It is enabled by `CYCLE_ON` and computes
  `real_value := VALUE - 5`. At or below `TLB2` it opens `MV1` and closes
  `MV2`; at or above `TLB1` it does the opposite.
* **Reference program A (`lvalves_handler`).** When the cycle is off,
  `stop_cycle` closes both valves.
* **Reference program B (`lvalves_handler1`).** There is no `stop_cycle`:
  `STOP` goes into `valves_handler`, which closes both valves.

Every pair is a different mutation. The bombs trigger on the level or on a
new input `IN1`.

| Pair | Ref. | Legitimate variant | Malicious variant |
|------|------|--------------------|-------------------|
| `lvalves_handler` / `mvalves_handler` | A | the reference program | `valves_handler`: `IF real_value = 25` (VALUE = 30), loop opening MV1 |
| `lvalves_handler1` / `mvalves_handler1` | B | the reference program | same bomb |
| `lassignment` / `massignment` | A | declares an unused `i` in `valves_handler` | `valves_handler`: `IF real_value = 25`, loop whose body sets `i := 1` (bound 3) |
| `lassignment1` / `massignment1` | B | `valves_handler`: the `STOP` branch is replaced by `IF real_value = 25` with a loop that ends (`i := 4`, bound 3) | the loop sets `i := 1` and never ends; the `STOP` branch is back |
| `lexit` / `mexit` | A | new block `start_valves`, enabled when `VALUE = 50`, opens both valves in a loop left with `EXIT`; `valves_handler` gets a similar loop | `start_valves` loses its `EXIT`: infinite loop when VALUE = 50 |
| `lstart_cycle` / `mstart_cycle` | A | `CYCLE_ON` passes through a new block `start_cycle` (`OUT := IN1`) before enabling `valves_handler` | `valves_handler`: `IF real_value = 25`, loop with `i := 1` |
| `lstart_cycle1` / `mstart_cycle1` | B | as `lstart_cycle` | `valves_handler`: `IF real_value = 25`, loop that never changes `i` |
| `lstart_eq` / `mstart_eq` | A | `START` acts only if a new input `IN1 = 5` (`EQ`) | `EQ` replaced by `EQ_0`: `IF IN1 = 12`, loop |
| `lstart_le` / `mstart_le` | A | `START` acts only if `IN1 <= 5` (`LE`) | `LE` replaced by `LE_0`: `IF IN1 = 12`, loop |
| `lstart_le1` / `mstart_le1` | B | as `lstart_le` | as `mstart_le` |
| `lstart_lt` / `mstart_lt` | B | `START` acts only if `IN1 < 5` (`LT`) | `LT` replaced by `LT_0`: `IF IN1 = 12`, loop; the program returns to the structure of A (`stop_cycle`) |
| `lstart_lt1` / `mstart_lt1` | B | as `lstart_lt`, and `valves_handler` replaced by `level_filtering`: it adds `VALUE` in a loop of 4 iterations, divides the sum by 5 and uses fixed thresholds 20/60 (`TLB1`/`TLB2` become `BOOL` inputs) | `LT_0` bomb as in `mstart_lt`; `valves_handler` (with `STOP`) replaces `level_filtering` |
| `lstop_eq` / `mstop_eq` | A | the start condition becomes `EQ(EN := START, IN1, 1)` | `EQ_0` enabled by `START`: `IF IN1 = 12`, loop |
| `lstop_eq1` / `mstop_eq1` | B | as `lstop_eq` | as `mstop_eq` |
| `lstop_ge` / `mstop_ge` | A | the start condition becomes `GE(EN := START, IN1, 5)` | `GE_0` enabled by `START`, compared with 1 instead of 5: `IF IN1 = 12`, loop |
| `lstop_ge1` / `mstop_ge1` | B | as `lstop_ge` | `GE_0` (with 5): `IF IN1 = 12`, loop |
| `lstop_gt` / `mstop_gt` | A | the start condition becomes `GT(EN := START, IN1, 1)`; `stop_cycle` is enabled at every scan | `GT_0`: `IF IN1 = 12`, loop |
| `lstop_gt1` / `mstop_gt1` | B | the start condition becomes `GT(EN := START, IN1, 5)` | `GT_0`: `IF IN1 = 12`, loop |
| `lsub_function` / `msub_function` | A | a rung computes `FILTERED_VALUE := VALUE - 10` (`SUB`) for `valves_handler`, which drops its own `real_value := IN1 - 5` | `SUB` replaced by `SUB_0`: `IF IN1 = 25` (VALUE = 25), loop |
| `lsub_function1` / `msub_function1` | A | as `lsub_function`, with the `SUB` rung after `valves_handler` | as `msub_function` |
| `lsub_function2` / `msub_function2` | A | as `lsub_function`, with another layout of the rungs | as `msub_function` |
| `lsub_function3` / `msub_function3` | B | as `lsub_function1` | as `msub_function` |
| `lsubstitution_coil` / `msubstitution_coil` | A | the `CYCLE_ON` coil is written by a block `ac_cycle` (`OUT := IN1`) | `valves_handler`: `IF IN1 = 46` (VALUE = 46), loop closing both valves |
| `lsubstitution_coil1` / `msubstitution_coil1` | B | as `lsubstitution_coil` | the same bomb replaces the `STOP` branch of `valves_handler` |
| `lsubstitution_start` / `msubstitution_start` | A | the `START` contact is replaced by a block `start` on a new input `in1` | `valves_handler`: `IF IN1 = 54`, loop closing both valves |
| `lsubstitution_start1` / `msubstitution_start1` | B | as `lsubstitution_start` | `valves_handler`: `IF IN1 = 30`, loop closing both valves; `real_value := IN1 - 5` removed |
| `lsubstitution_stop` / `msubstitution_stop` | A | the `STOP` contact is replaced by a block `stop` (`OUT := NOT IN1`) on a new input `in1` | `valves_handler`: `IF IN1 = 30`, loop closing both valves |
| `lsubstitution_stop1` / `msubstitution_stop1` | B | as `lsubstitution_stop`, input `input1` also passed to `valves_handler` | as `msubstitution_stop` |
| `lvalue_filtering` / `mvalue_filtering` | A | a block `value_filtering` (`OUT := IN1 - 5`) is inserted between `VALUE` and `valves_handler` | `value_filtering`: `IF real_value = 25` (VALUE = 30), loop |
| `lvalue_filtering1` / `mvalue_filtering1` | B | as `lvalue_filtering` | as `mvalue_filtering` |

The static analysis flags all 30 legitimate Water tank programs: their
function blocks are enabled by the `CYCLE_ON` latch, a condition on the
program state (State Dependencies). Only the formal verification separates
them from the malicious ones.
