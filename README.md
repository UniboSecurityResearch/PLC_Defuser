<!--
    Copyright (C) 2024 Antonio Iacobelli, Lorenzo Rinieri

    This program is free software: you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation, either version 3 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

    You should have received a copy of the GNU General Public License
    along with this program.  If not, see <https://www.gnu.org/licenses/>. 
-->

# PLC-Defuser

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.14014819.svg)](https://doi.org/10.5281/zenodo.14014819)

Code and datasets of the paper *PLC-Defuser: Detecting hidden Ladder Logic
Bombs in PLCs via Control Flow Graph and model checking* (Computers &
Security 169, 2026, 104983). The version of the paper is
[v1.0.0](https://github.com/UniboSecurityResearch/PLC_Defuser/tree/v1.0.0)
([10.5281/zenodo.14014820](https://doi.org/10.5281/zenodo.14014820)), which
contains the datasets. Version 2.0.0 adds the whole code of PLC-Defuser, with
some improvements over the paper: the CFG is built and analysed in memory,
without Neo4j, which makes the analysis faster (the Neo4j export is still
available), and Z3 can replace Intrepid as the model checker
(`--backend z3`). It also comes with a Docker image and a test suite.

PLC-Defuser checks a PLC program before it is loaded on the PLC. A static
stage builds the control flow graph of every POU and flags the path
conditions that can trigger a logic bomb (input constraints and
permutations, timers, exact analog values, error handling, state). A formal
stage then model-checks only the suspicious blocks with Intrepid, from the
scan in which the suspicious path condition holds, and looks for loops that
never terminate (denial of service). As a baseline, model checking without
static guidance verifies the whole program against every loop and the
requirements (rung invariants) extracted from the benign version of the
program.

![Architecture of PLC-Defuser](project/docs/img/architecture.png)

## Repository

| Path | Contents |
|------|----------|
| `Datasets/` | three datasets of PLCopen XML projects (`plc.xml`) and the Structured Text generated from them, each with a legitimate and a malicious version of every program: [SWaT](https://itrust.sutd.edu.sg/testbeds/secure-water-treatment-swat/) (`SWAT`, 300), the [Tennessee Eastman process](https://github.com/Fortiphyd/GRFICSv2) of GRFICS (`GRFICS`, 240), a [water tank](https://ieeexplore.ieee.org/abstract/document/10639995) (`Water_tank`, 60) |
| `project/plc_defuser/` | the tool ([project/README.md](project/README.md)) |
| `project/docs/` | [documentation](project/docs/README.md) |
| `project/tests/` | tests |
| `project/libs/linux/` | native library of the Intrepid model checker (intrepyd 0.11.0, BSD 3-Clause) |
| `project/intrepyd/`, `legitimate/`, `malicious/`, `utils/` | the Python part of Intrepid, and a hand-written Intrepid model of the SWaT program and of its requirements |

## Quick start

With Docker:

```bash
git clone https://github.com/UniboSecurityResearch/PLC_Defuser.git
cd PLC_Defuser/project
docker build -t plc-defuser .
docker run --rm -v "$PWD/../Datasets:/data" plc-defuser analyze /data/SWAT/malicious/timer/st_timer/smal_EQ1_0
docker run --rm -v "$PWD/../Datasets:/data" plc-defuser evaluate /data/SWAT --spec benign --standalone
```

Without Docker (Intrepid's library needs CPython 3.9 on Linux x86-64):

```bash
cd PLC_Defuser/project
pip install -e '.[test]'
python -m plc_defuser analyze ../Datasets/Water_tank/malicious/mexit
python -m plc_defuser evaluate ../Datasets/SWAT --spec benign --standalone
python -m pytest
```

`evaluate` runs PLC-Defuser on every sample of a dataset; `--standalone`
also runs the baseline without static guidance, and `--spec benign` gives
it the requirements extracted from the benign version of each sample. With
another Python, or where the native library cannot be loaded, add
`--backend z3` to use Z3 as the model checker.

## Documentation

* [Installation and usage](project/docs/usage.md): Intrepid and its license, Docker, commands, options, tests
* [Architecture](project/docs/architecture.md): front end, Ladder translation, ST parser, CFG, Trigger Detector
* [Formal verification](project/docs/formal-verification.md): model, targets, guided and standalone verification, back ends
* [Datasets](project/docs/datasets.md): processes, layout, how each legitimate and malicious program is built, per-sample catalogues

## Cite us

If you find this work interesting and use it in your academic research, please cite our paper!

```bibtex
@article{rinieri2026plc,
  title={PLC-Defuser: Detecting hidden Ladder Logic Bombs in PLCs via Control Flow Graph and model checking},
  author={Rinieri, Lorenzo and Iacobelli, Antonio and Melis, Andrea and Prandini, Marco and Callegati, Franco},
  journal={Computers \& Security},
  volume={169},
  pages={104983},
  year={2026},
  publisher={Elsevier},
  doi={10.1016/j.cose.2026.104983}
}
```

## License

PLC-Defuser is released under the GNU General Public License v3.0 or later
([LICENSE](LICENSE)). The Intrepid native library in `project/libs/linux/`
comes from intrepyd 0.11.0 and is distributed under the BSD 3-Clause
license (`project/libs/linux/LICENSE.intrepyd`).
