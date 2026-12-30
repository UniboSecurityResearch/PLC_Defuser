# Architecture

![Architecture of PLC-Defuser](img/architecture.png)

| Component (Fig. 7) | Module |
|----------------|--------|
| PLCopen XML parsing and translation of LD (Sec. 5.4, Algorithm 2), FBD and SFC bodies | `plc_defuser/plcopen.py`, `loader.py` |
| ST parsing | `plc_defuser/st/` (hand-written lexer and recursive-descent parser with error recovery; `sfc.py` turns charts into ST) |
| ① CFG builder (Algorithm 1) | `plc_defuser/cfg/` (in memory; `neo4j_export.py` mirrors it in Neo4j) |
| ② Trigger Detector (six categories) | `plc_defuser/dataflow.py`, `triggers.py` |
| ③ PLC program translation | `plc_defuser/formal/symexec.py` (transition system of a scan cycle), `terms.py` |
| ④ Formal Verification | `formal/intrepyd_backend.py` (Intrepid BR / BMC), `formal/z3backend.py` (optional: BMC + k-induction), `formal/verifier.py` |
| Simulation of counterexamples | `formal/symexec.py:simulate` |
| Requirements (Sec. 5.5, App. C) | `formal/extraction.py` (rung invariants of the legitimate ladder code), `formal/requirements.py`; `specs/swat.json` holds the twelve of Section 5.5 and Appendix C |
| Standard functions and function blocks, variables with an address | `stdlib.py`, `locations.py` |
| Pipeline, CLI, dataset evaluation | `pipeline.py`, `cli.py`, `evaluate.py`, `report.py` |

`legitimate/`, `malicious/` and `utils/` hold a hand-written Intrepid model
of the SWaT program and of its requirements; `intrepyd/` holds the Python
part of Intrepid used by the back end.

## Ladder Diagram front end

`plcopen.py` translates the LD (and FBD) bodies of a PLCopen XML project into
ST, the way OpenPLC Editor's code generator (`PLCGenerator.py`) does:

* contacts in series become `AND`, parallel branches `OR`;
* functions are evaluated into `_TMP_<type><id>_OUT` temporaries, typed like
  OpenPLC types them (from the inputs, the outputs of earlier temporaries or
  FB instances, or the variable the result is written to);
* an output variable fed by a block whose `EN` pin has a wire or an
  expression is written only when its `ENO` is TRUE;
* negated contacts, coils, block pins and variables become `NOT`;
  transition-sensing contacts, coils, block pins and variables
  (`edge="rising|falling"`) use hidden `R_TRIG`/`F_TRIG` instances;
  set/reset coils and output variables become `IF c THEN x := TRUE/FALSE;
  END_IF;` (`inOutVariable` uses its `negatedIn/Out`, `edgeIn/Out`,
  `storageIn` attributes). A set or reset on a contact or on a pin that is
  only read has no meaning in the standard: it is ignored, with a warning;
* a variable written on an output pin itself, without a wire, is assigned
  right after the call, with the negation, edge, set or reset of the pin; an
  expression on an input pin is its argument;
* connectors and continuations, FB instances with `EN`/`ENO` and the
  `executionOrderId` of FBD bodies are supported; a function call with an
  unconnected input, with pins in another order or with `EN`/`ENO` names its
  arguments, so that each keeps its place;
* the pins of a function can have any name: the result is `OUT` in OpenPLC,
  `Out1`, the name of the function or nothing in other editors, and unnamed
  inputs are taken in their order;
* a contact with nothing connected on its left gets no power flow (FALSE),
  with a warning, and so does a ring of contacts; `jump`, `label` and
  `return` elements are not translated, with a warning, and neither is any
  element that is not in this list (`vendorElement`, action blocks), has no
  `localId`, or has that of another element of the network.

Every POU keeps the language of its original body, so the Trigger Detector
and the requirement extraction know which ones were Ladder. ST bodies are
taken verbatim. The rest of a project is written in ST too:

* the actions of a POU follow its body (`ACTION name: ... END_ACTION`), and
  the parser puts their code where they are called (see
  [ST parser](#st-parser)); actions can be in ST, LD or FBD;
* the data types become a `TYPE` section, and the initial values of
  structures, function block instances and arrays are written as in ST. A
  STRING value gets the quotes that it does not have, as in OpenPLC Editor;
* a comment or a pragma that is not closed ends with its body, with a warning;
* IL bodies are not translated, with a warning, and of several bodies of a POU
  only the first is. The code that an editor keeps in an `addData` element
  (methods, properties, ST in an `EXECUTE` box, the CFC that CODESYS puts next
  to an empty ST body, its lists of global variables) is not read, with a
  warning, and neither is what a block has from the one that it extends.

Rung order (`--ld-order`):

* `rung` (default): Algorithm 2 (lines 13–21) and step 3 of Sec. 5.4, and
  IEC 61131-3. The network is split into rungs (connected components, via
  `refLocalId`), which run from the top to the bottom. A coil in the middle
  of a rung passes its power flow on unchanged.
* `openplc`: the ST that the current OpenPLC Editor generates, which is what
  the PLC runs. Its `SortInstances` compares positions with `operator.eq`,
  so the instances stay in document order. A coil in the middle of a rung
  turns the parallel branches before it into a series after it
  (`valve := open_req AND NOT(low) AND valve` instead of
  `(open_req AND NOT low) OR valve`). Older versions of the editor sorted by
  position, like `rung`.

The translation was checked against the `.st` files of the 600 dataset
samples, which OpenPLC Editor generated from the same `plc.xml`:

* statement by statement (up to the order of the operands of `AND`/`OR`):
  in both orders, all 2880 LD POUs translate to the statements of the `.st`
  file. In the order of the `.st` file, they match in `rung` order (all of
  GRFICS, whose `.st` files come from the older editor, and 169 SWaT POUs)
  or in `openplc` order (731 SWaT and 60 Water tank POUs). Every `_TMP_`
  temporary has the type OpenPLC gives it;
* by co-simulation (random inputs around the program constants, several scan
  cycles, all variables compared after every scan), all 600 samples behave
  identically in at least one of the two orders (GRFICS in `rung` order).

The datasets contain plain and negated contacts, plain coils, function and
function block calls, but no negated, edge or set/reset coils, edge
contacts or connectors.
`tests/test_plcopen_ld.py` covers those on synthetic networks, both on the
generated ST and on their behaviour over several scans. `F_TRIG` follows
matiec (OpenPLC's compiler): no pulse on the first scan.

## Sequential function charts

An SFC body of a PLCopen project becomes the textual form of the chart
(`STEP`, `TRANSITION`, `ACTION`), as in OpenPLC Editor. Selection and
simultaneous sequences and jumps are resolved into the steps before and after
each transition; actions, and the conditions with a name, can be in ST, in LD
or in FBD. A condition written in the transition itself (`<inline>`) is read in
ST only. What a condition loses can make it hold or not at every scan, with a
warning. The action that CODESYS runs in a step without an action block is
linked in an `addData`: it is not read, and is reported as an action that is not
called.
`st/sfc.py` then replaces a chart, from a project or from an `.st` file, with
the ST statements that execute one scan of it, so the CFG, the Trigger
Detector and the formal model treat it like any other program. The step
flags (`_SFC_X_<step>`) are state variables: an action of a step is a State
Dependency, as a branch of a `CASE` on a state variable is.

The statements follow the C code that the matiec of OpenPLC generates, for all
the qualifiers (`N R S L D P P0 P1 SD DS SL`) and for transition priorities.
Two points of it differ from what one may expect: an action is not executed a
last time when its step is left, and a `P` action of the initial step is not
executed in the first scan. The matiec of Beremiz differs in this and in other
points. The translation was compared with the compiled C on 300 random charts,
60 scans each, with the same values of all variables after every scan; five of
them, enough to notice nine deliberate faults in the translation, are in
`tests/sfc_matiec.json`.

`<step>.X` and `<step>.T` can be read in conditions and actions, for every step
(that matiec accepts them only for the initial one).

## ST parser

`st/lexer.py` and `st/parser.py` parse IEC 61131-3 Structured Text as matiec,
OpenPLC's compiler, accepts it: programs, function blocks and functions, their
declaration sections, located variables (`x AT %IX0.0 : BOOL`, also written
`x : BOOL AT %IX0.0`), arrays, subranges (as
their base type), `TYPE` sections (skipped: a variable of one of those types, of
a structure or an enumeration written in its declaration, or a pointer can hold
any value, with a warning), `IF/CASE/FOR/WHILE/REPEAT`, `EXIT`, `CONTINUE`,
`RETURN`, function and function block calls with positional, named (`:=`),
output (`=>`) and negated output (`NOT Q => x`) arguments, `EN`/`ENO`, typed,
based and time literals (`T#1h2m3s4ms`, signed), and the Codesys
`__TRY/__CATCH/__ENDTRY` exception handling (Fig. 10). Operator precedence
follows IEC 61131-3 (`NOT` binds tighter than comparisons, `AND` tighter than
`XOR` tighter than `OR`). Syntax errors and malformed literals (`2#102`,
`T#5.5`) are reported as warnings and the parser resumes at the next statement,
so a broken POU does not hide the others. The warnings about code that is left
out (`Program.omitted`) keep the program from being called benign: a comment
that is not closed, a text (`'abc`) that is not closed on its line, a missing
`END_VAR` or `END_TYPE`, a declaration that cannot be read, two POUs with the
same name and different code, two global variables with the same name in
different programs, the address of a `VAR_TEMP` or of a variable of a function,
another view of a variable (`b AT w`), the connections of a
program in the configuration (`PROGRAM p1 WITH t : main(x := g)`) and the calls
of a block in an array are among them. The lines that start with `(*DBG:` and
end with `*)` are dropped before tokenising, as the OpenPLC runtime does: they
hold C code of its debugger. Expressions are printed back with the parentheses
that keep their structure (`a - (b + c)`).

The code of an `ACTION` that follows the body of a POU replaces the calls
`name();` (or `THIS^.name();`, or with the name of the POU) in that body and in
the other actions. An action is code left out if it has a `RETURN`, if it calls
itself, if it has the name of a previous one, if its POU never uses it, if the
copies after the first add more than 5000 statements to a POU, or in a chain of
more than 200 calls. Every other call of an action is reported too: from another
POU (`instance.name()`), with arguments, in an expression (the condition of a
transition is one), and in a box of a LD or FBD network. The actions of the steps of a chart are not
copied: `RETURN` in one of them ends the scan of its POU, as with matiec.

Pragmas (`{ ... }`) are skipped. Those that change what the program does are
code left out as well: the C code that matiec copies into its output
(`{ y = 5; }`, `{ while(1) }`, `{{ ... }}`), conditional compilation
(`{IF defined (X)}`: every branch is read) and `{disable code generation}`.
Attributes (`{attribute 'hide'}`, `{ S7_Optimized_Access := 'TRUE' }`), regions
(`{region 'Motor'}`), messages (`{warning 'to do'}`), the settings of the
static analysis (`{analysis -33}`) and pragmas made only of words and texts are
skipped silently.

### Siemens SCL

Sources of STEP 7 and TIA Portal are recognised by their contents
(`ORGANIZATION_BLOCK`, `#name`, quoted names ...). In them, `"name"` and
`#name` are identifiers (characters that ST does not allow become `_`);
elsewhere double quotes still delimit a string. `ORGANIZATION_BLOCK` is read
as `PROGRAM`; block attributes, `BEGIN`, `REGION`, `CONST` sections, `+=` and the
IEC timers and counters of TIA Portal (`TON_TIME`, `CTU_INT`, `#t.TON(...)`)
are supported. Data blocks are not modelled: their variables can hold any
value, with a warning. STL sources and the XML files of TIA Portal are not
read.

## CFG builder

`cfg/builder.py` builds one graph `G = (B, E)` per POU (Algorithm 1):

* an entry block;
* decision blocks for the instructions that can generate several branches:
  `IF`, `ELSIF`, `CASE`, `__TRY`, and the `EN` of calls (e.g. a block driven
  by a timer output);
* execution blocks of consecutive instructions;
* a termination block.

Every block has a unique ID and the name of its POU. The
entry block lists the declared variables with data type, class and initial
value; execution blocks hold their instructions; edges carry the condition
under which the next block runs (true/false branch, one label per `CASE`
branch, try/catch, enable/skip).

A loop is an instruction of an execution block, like the `WHILE` of block b5
in Fig. 8. Only a loop whose body contains branching instructions gets a
ConditionBlock and a back edge, so that the conditions inside it have their
own path conditions: `EXIT` leaves the loop, `CONTINUE` goes back to its
test. `RETURN` goes to the termination block; statements after it get blocks
without predecessors. Call edges link the block that calls a user POU, in a
statement or in a condition, to the entry of the callee's CFG.

## Neo4j export

`cfg/neo4j_export.py` mirrors the graphs in Neo4j, for inspection with
Cypher queries:

* nodes `(:Block:InitBlock|ConditionBlock|ExecutionBlock|TerminationBlock)`
  with `name` (block id), `entity` (the program: several PLCs share one
  database), `pou`, `kind`, `firstLine`, `lastLine` and `instructions` (the
  ST statements). InitBlocks also have `vars_input`, `vars_output`,
  `vars_local`, `vars_inout`, `vars_external`, `vars_temp` and
  `vars_global` (`name:type[:=init]`); ConditionBlocks have `type` (the
  construct) and `condition`;
* relationships `nextBlk {label, kind, condition, back}` between blocks and
  `calls {instance}` from a calling block to the entry of the callee.

Each program is written in one transaction with `UNWIND` batches, keyed by an
index on `(entity, name)`. `--clear` first deletes the nodes of that entity,
and exporting twice does not duplicate anything.

This was verified on Neo4j 5 with every program of the datasets (600 samples
plus `project/legitimate`): 36,879 nodes and 50,726 relationships. They were
read back and compared with the in-memory CFGs (labels, POU, kind,
conditions, instructions, edges with labels and back flags), with no
difference. The explorer's queries (`MATCH (n:ConditionBlock)`,
`MATCH (n:InitBlock)`, the root-block in-degree query, successors via
`nextBlk`) return the expected blocks. The export takes 0.034 s per program
on average. `tests/test_neo4j.py` repeats the check on a small program when
`NEO4J_BOLT_URL` is set.

## Trigger Detector

`dataflow.py` tags every variable with where its value can come from:

* `INPUT`: VAR_INPUT/VAR_IN_OUT, `%I`, Modbus-writable `%M`, the
  Modbus-writable `%Q` locations that no POU writes or that are written under
  another name, and the globals that the file does not declare;
* `TIME`: timers, RTC;
* `STATE`: values persisting across scans and updated by the POU, directly,
  through a call, or under another name of their address;
* `ERROR`: exception codes;
* `ENO`: the enable outputs that OpenPLC propagates between LD/FBD elements.

The tags are propagated through assignments and calls to a fixed point,
within each POU and between POUs: the outputs of a user function block
instance (also inside another one) and the result of a user function carry the
tags their body gives them, a global variable carries the tags of every POU that
writes it, and the variables that share an address have the same tags. `INPUT`
does not leave a block that only got the value from its caller.

The detector does not see every trigger, and the guided verification does not
look where it sees none:

* a BOOL that another POU computes (`q := x = 75` in a block, a function or
  through a global variable) does not show its comparison where it is tested
  (`IF b1.q THEN`): only a timer, a counter or a kept value behind it is seen;
* a BOOL that more than one assignment sets does not show its comparisons either
  (`b := FALSE; IF go THEN b := x = 75; END_IF; IF b THEN`);
* a number that is set to a constant under a condition
  (`IF v > 100 THEN mode := 77; END_IF;`) does not get the tags of the condition;
* the counters kept in the elements of an array or in the members of a structure
  do not get `STATE`, and neither do those that need two POUs (`a := b + 1` in
  one, `b := a` in the other);
* the `VAR` counter of a `WHILE` without branches does not get `STATE` if nothing
  else names it, although it keeps its value from one scan to the next;
* a name that the file does not declare, an unknown function and the variables of
  a type that is not modelled have no tag;
* a comparison with a variable that only has its initial value is not a trigger.

`--mode standalone` checks every loop and does not depend on the detector.

`triggers.py` computes the boolean path condition of every block: the
conjunction of the edge conditions along a path from the entry, combined by
disjunction where paths merge, with back edges not followed. For b5 of Fig. 8
this gives `IN1 = 75 ∧ (IN1 <= IN2 ∨ IN1 > IN2)`. When every path leaving a
block rejoins at a later one, which it dominates, the two have the same path
condition. Comparisons hidden behind variables are made visible: the `_TMP_`
results of LD compare blocks, Boolean locals assigned once (a coil read by a
contact), the standard functions written as operators (`EQ(IN1, 75)` is `IN1 =
75`), and comparisons of a condition with TRUE or FALSE. If a variable changes
between the definition of a Boolean and its use (`old := x; x := NOT x; IF x
AND NOT old`), the Boolean stands for the value that the variable had, written
`x@old`: the condition becomes `x AND NOT x@old`. A condition can still look
impossible because a variable changes on the path (`IF x THEN x := FALSE; IF NOT
x THEN`): the detector then looks at every part of it. A Boolean that only the
body of a loop sets can also have its value of the previous scan, `x@previous`.
Each condition is classified, in an equivalent simplified form, by the six
categories of Section 5.3 (the triggers of Section 2.2):

* **Input Constraints**: equality checks on input variables;
* **Input Permutations**: chains of comparisons among inputs, or a specific
  combination of several boolean inputs;
* **Time Dependencies**: timer outputs and time values;
* **Precision Analog Equality**: exact equality on REAL values;
* **Error Handling**: code reached only through an exception (`__CATCH`) or
  depending on error variables;
* **State Dependencies**: values persisting across scans (state machines,
  counters, latches).

The condition of a loop kept whole in an execution block (`WHILE IN1 = 75
DO`) guards the loop body and is classified as well.

Conditions that only activate standard function blocks do not make a
program suspicious. Neither do the `ENO` guards that OpenPLC generates for
LD/FBD elements (the `ENO` of a user block that computes it is a condition
like any other). Each suspicious condition is attributed to the decision
that introduces it: the nearest edge carrying it on which the block is
control dependent. It is reported with the region it guards: the blocks
whose path condition contains it, including those that only call standard
blocks, their loops and the user POUs they call. That region is where formal
verification starts. The formal stage is described in
[formal-verification.md](formal-verification.md).
