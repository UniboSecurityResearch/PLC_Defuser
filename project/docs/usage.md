# Installation and usage

## Installation

PLC-Defuser is a Python package (`project/plc_defuser`). Its default model
checker is Intrepid, whose native library is included in the repository
(`project/libs/linux/_api.so`) and runs with **CPython 3.9 on Linux
x86-64**. On other systems or Python versions, use Docker, or the Z3
back end (`--backend z3`).

### With Docker (any system)

```bash
git clone https://github.com/UniboSecurityResearch/PLC_Defuser.git
cd PLC_Defuser/project
docker build -t plc-defuser .
docker run --rm -v "$PWD/../Datasets:/data" plc-defuser analyze /data/SWAT/malicious/timer/st_timer/smal_EQ1_0
```

The image runs `python -m plc_defuser`: the arguments after the image name
are those of the commands below. Files outside the image are mounted with
`-v`, e.g. `docker run --rm -v "$PWD:/work" plc-defuser analyze /work/program.st`.

### With Python (Linux x86-64)

1. Clone the repository and create a virtual environment with Python 3.9
   (from the distribution packages or pyenv):

   ```bash
   git clone https://github.com/UniboSecurityResearch/PLC_Defuser.git
   cd PLC_Defuser/project
   python3.9 -m venv .venv
   source .venv/bin/activate
   ```

2. Install the package in editable mode, with the optional Z3 back end:

   ```bash
   pip install -e '.[z3]'
   ```

   The editable mode (`-e`) is needed: the Intrepid back end loads the
   Python part of Intrepid (`intrepyd/`) and its native library from the
   project folder.

3. Check the installation:

   ```bash
   python -m plc_defuser --version
   python -m plc_defuser analyze ../Datasets/Water_tank/malicious/mexit   # Verdict: LADDER LOGIC BOMB
   ```

4. Optionally, run the tests (`pip install -e '.[test]'` installs pytest):

   ```bash
   python -m pytest
   ```

With another Python (≥ 3.9, e.g. 3.12) or operating system the same steps
work with `pip install -e '.[z3]'`; add `--backend z3` to the commands, since
the Intrepid library cannot be loaded there (without it, PLC-Defuser stops
with a message saying so).

| Extra | Installs |
|-------|----------|
| `z3` | `z3-solver`, the Z3 back end (`--backend z3`) |
| `test` | `pytest` and `z3-solver` |
| `neo4j` | the Neo4j driver, for the optional CFG export |

`requirements.txt` lists, besides these, the dependencies of the hand-written
Intrepid model in `legitimate/`, `malicious/` and `utils/` and of the Python
part of Intrepid (numpy, pandas, antlr4, matplotlib); they are not needed by
PLC-Defuser.

### The Intrepid library

`libs/linux/_api.so` is the native library of **intrepyd 0.11.0**,
byte-identical to `libs/linux64/_api.so` in the 0.11.0 sdist on PyPI. It is
released under the BSD 3-Clause license (Copyright (c) 2016 Roberto
Bruttomesso) and links Z3 (MIT). Its license and the Z3 notice
are in `libs/linux/LICENSE.intrepyd` and `libs/linux/CREDITS.intrepyd.md`;
both must accompany the library when it is redistributed. If the library is
missing, the same file can be downloaded from PyPI again:

```bash
python3 scripts/fetch_intrepid.py        # writes libs/linux/_api.so, checksums verified
```

The back end looks for the library in `$INTREPID_API`, then in the
`intrepyd` package folder, then in `libs/linux/_api.so`. The library is
linked against `libpython3.9.so.1.0`. A statically linked `python3.9`
(Debian/Ubuntu without the `libpython3.9` package) does not provide that
file; in that case an empty stand-in is compiled once into
`~/.cache/plc_defuser/` (this needs `cc`). Intrepid writes a trace of its API
calls (`trace.cpp`) into its working directory; PLC-Defuser runs it in a
private temporary directory. Where the library cannot be loaded (another
Python, another platform), use `--backend z3`.

The C++ sources of the library are not public: PyPI releases ship it
prebuilt, and the former `github.com/formalmethods/intrepid` repository no
longer exists. intrepyd 1.x (Python ≥ 3.11) is distributed under different
terms: PolyForm Noncommercial 1.0.0, with a proprietary bundled library and
an end-user license agreement. The back end has not been ported to it.

### Docker image

The image uses `libs/linux/_api.so` from the build context. If the file is
missing, the build downloads it with `scripts/fetch_intrepid.py`. The
hand-written Intrepid model of the SWaT requirements runs with
`docker run --rm --entrypoint python3 plc-defuser malicious/check_requirements.py`.

### Neo4j (optional)

The CFG lives in memory. It can be mirrored in Neo4j and inspected with
Cypher (see [architecture.md](architecture.md#neo4j-export)):

```bash
pip install neo4j
docker run -d -p 127.0.0.1:7474:7474 -p 127.0.0.1:7687:7687 -e NEO4J_AUTH=neo4j/<password> neo4j:5
NEO4J_BOLT_URL=bolt://neo4j:<password>@localhost:7687 \
    python -m plc_defuser cfg ../Datasets/SWAT/malicious/timer/st_timer/smal_EQ1_0 --neo4j --clear
```

`--neo4j` takes an optional URL. Without it, `$NEO4J_BOLT_URL` and
`$NEO4J_PASSWORD` are used.

## Commands

```bash
python -m plc_defuser analyze      <plc.xml | program.st | sample_dir> [options]
python -m plc_defuser evaluate     <dataset_dir> [--standalone] [--jobs N] [--out results/] [options]
python -m plc_defuser requirements <legitimate plc.xml> [--program PLC1] [-o spec.json]
python -m plc_defuser cfg          <program> [--pou NAME] [--dot cfg.dot] [--json cfg.json] [--neo4j [URL]] [--clear]
python -m plc_defuser st           <plc.xml> [-o out.st] [--ld-order rung|openplc]
```

The programs can be:

* PLCopen XML projects (`.xml`) with bodies in LD, FBD, ST or SFC;
* Structured Text (any other file): IEC 61131-3 as OpenPLC and CODESYS write
  it, sequential function charts in textual form included, or Siemens SCL,
  which is recognised by its contents.

Instruction List, STL and the XML files of TIA Portal are not read (see
[architecture.md](architecture.md#siemens-scl)).

The commands:

* `analyze` runs the pipeline on one program. A sample directory of the
  datasets holds `plc.xml` and the `.st` file that OpenPLC Editor generated
  from it. `plc.xml` is analysed unless `--prefer st` is
  given, and a warning names the POUs on which the two files differ. In a
  folder with several XML files, `plc.xml` is taken; files that are not
  PLCopen projects (OpenPLC Editor's `beremiz.xml`) are ignored.
* `evaluate` analyses every sample of a labelled dataset (folders named
  `legitimate` and `malicious`). It prints the confusion matrices and the
  timings in the layout of Tables 2–4, including the matrix of
  the formal stage on the programs that the static stage flags (Fig. 14b)
  and the times of legitimate and malicious programs separately (Table 4).
  `--out` writes `results.csv` (one row per sample), `summary.json`,
  `summary.txt` and, if some samples could not be analysed, `errors.txt`
  with their tracebacks. Measure times with `--jobs 1`: parallel jobs slow
  every program down, and on hybrid CPUs they slow it more than they gain.
* `requirements` prints the rung invariants extracted from a legitimate
  program, or saves them as JSON with `-o`. The JSON can be passed to
  `--spec`.
* `cfg` builds the CFG and exports it as Graphviz, as JSON or to Neo4j.
  `--pou` (case-insensitive, repeatable) restricts the listing, the Graphviz
  and the JSON output to some POUs; the Neo4j export holds the whole program.
* `st` prints the Structured Text translation of a PLCopen XML project.

A program that could be read only in part (a body in Instruction List, a
statement that is not ST, C code in a pragma, an action that its POU does not
use ...) is never reported as benign: if no bomb is found
in the rest, the verdict is inconclusive and names what is missing.

Exit status: 0 benign (`--mode static`: no suspicious trigger), 2 ladder
logic bomb (`--mode static`: suspicious), 3 inconclusive, 1 error (missing
file, invalid option, samples that `evaluate` could not analyse, no
requirement found by `requirements`). `evaluate` counts an inconclusive
verdict as a detection.

Example:

```
$ python -m plc_defuser analyze ../Datasets/Water_tank/malicious/mexit
PLC-Defuser report: ../Datasets/Water_tank/malicious/mexit/plc.xml
  POUs: PROGRAM program0 (LD), FUNCTION_BLOCK valves_handler (ST), FUNCTION_BLOCK stop_cycle (ST), FUNCTION_BLOCK start_valves (ST)
  CFG: 38 blocks, 46 edges, 12 decision blocks

Trigger Detector: 3 suspicious path condition(s)
  [0] program0, line 23 (B2, edge enable) -> State Dependencies
      path condition: CYCLE_ON
      guarded region: activates VALVES_HANDLER
  ...
  [2] program0, line 38 (B15, edge enable) -> Input Constraints
      path condition: VALUE = 50 ∧ (stop_cycle0.ENO ∨ ¬stop_cycle0.ENO) ∧ ...
      guarded region: activates START_VALVES

Formal verification (guided, pou scope, back end intrepyd, 0.017s):
  dos         DoS valves_handler:WHILE@79        UNREACHABLE [translation, depth 0] loop exits within 4 iterations
  dos         DoS start_valves:WHILE@113         REACHABLE   [intrepyd-br, depth 0] infinite loop: the loop state repeats (lasso), confirmed by simulation ...
      scan 0 inputs: PROGRAM0.VALUE=50

Verdict: LADDER LOGIC BOMB
Time: parse 0.005s, cfg 0.000s, detection 0.001s, formal 0.017s, total 0.024s
```

The path conditions are printed in the notation of Section 5.3 (`c ∨ ¬c`
where two branches rejoin); they are classified in a simplified form. Line
numbers refer to the Structured Text that `plc_defuser st` prints for the
same file and `--ld-order`.

With the default portfolio of Intrepid engines, the engine reported for a
target is the one that answered first (`intrepyd-br`, `intrepyd-bmc`, or
`intrepyd-free-state` for the one-scan proof); `translation` marks a loop
that the translation already shows to exit.

## Options of `analyze` and `evaluate`

| Option | Meaning |
|--------|---------|
| `--mode static\|guided\|standalone` (`analyze`) | `static`: Trigger Detector only. `guided` (default): PLC-Defuser, static guidance then model checking of the suspicious blocks (DoS targets). `standalone`: model checking of the whole program, every loop and every requirement, without static guidance (the baseline of Table 3). `evaluate --standalone` runs guided and standalone. |
| `--scope pou\|program` | guided mode: each POU containing a suspicious trigger modelled on its own with unconstrained inputs (default), or inside the calling configuration (if the file has a PROGRAM) |
| `--standalone-scope program\|pou` | standalone mode: the whole configuration as one model (default), or each POU containing a loop on its own |
| `--spec` | functional requirements, checked by the standalone verification (guided verification checks only the suspicious blocks). `benign`: the rung invariants of the benign version of each dataset sample (the sample itself if it is legitimate, its counterpart under `legitimate/` if it is malicious). A legitimate program (`plc.xml`, `.st` or sample directory): its rung invariants. `swat`: the twelve requirements of Section 5.5 and Appendix C. Or a JSON file. Without `--spec` the only targets are the DoS conditions (non-terminating loops). |
| `--fault-model environment\|code` | whether a `__TRY` body can be aborted by a runtime fault at any scan (default), or only by the exceptions the code raises (integer division by zero, floating point overflow) |
| `--memory-model environment\|program` | whether an external client (Modbus, HMI) can overwrite at any scan the `%M` memory that the program writes (default), or only the program does (see [formal-verification.md](formal-verification.md#model)) |
| `--backend intrepyd\|z3` | model checker: Intrepid (default) or Z3 |
| `--intrepyd-engine portfolio\|br\|bmc` | Intrepid's Backward Reachability, its BMC, or both in parallel (default: the first conclusive answer wins) |
| `--intrepyd-timeout` | seconds per Intrepid query (default 20; 0 = none). A query without a conclusive answer is inconclusive; the warning gives each engine's reason. |
| `--targets decide\|all` | `decide`: stop as soon as a DoS is confirmed by simulation, since the verdict cannot change (default in guided mode); `all`: check every target and report every violation (default in standalone mode, the baseline) |
| `--z3-fallback` | hand the targets that Intrepid cannot settle (timeout, construct it cannot encode) to Z3, with a warning |
| `--unroll`, `--depth`, `--timeout` | initial loop unrolling bound (default 4, doubled when needed as long as it stays within 160), BMC depth in scan cycles (default 10), Z3 timeout per query in seconds (default none) |
| `--div-zero` | also report integer divisions by zero outside `__TRY` blocks (they halt the runtime) |
| `--categories` | comma-separated trigger categories to enable, by name or first word (`input,time`; `input` enables both input categories) |
| `--prefer xml\|st` | which file of a sample directory to analyse |
| `--ld-order rung\|openplc` | evaluation order of Ladder rungs (see [architecture.md](architecture.md#ladder-diagram-front-end)) |
| `--json`, `--dot`, `-v` (`analyze`) | full result as JSON; CFG with the suspicious regions highlighted, as Graphviz; verbose report (the reasons of each trigger, every requirement and warning; with `--json`, also the path condition of every block) |
| `--jobs`, `--out`, `-q` (`evaluate`) | samples analysed in parallel; output folder; no progress lines |

## Tests

```bash
python -m pytest
NEO4J_BOLT_URL=bolt://neo4j:<password>@localhost:7687 python -m pytest tests/test_neo4j.py
```

Every formal test runs with both back ends. The Intrepid runs are skipped,
with the reason, when the native library cannot be loaded, and they fail if
a verdict comes from Z3. The dataset tests are skipped without
`../Datasets`, the Neo4j tests without a database. The suite needs only
`pytest` and `z3-solver` (plus `neo4j` for the Neo4j tests).

