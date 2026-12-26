# PLC-Defuser: the tool

This folder holds PLC-Defuser, the tool described in
*PLC-Defuser: Detecting hidden Ladder Logic Bombs in PLCs via Control Flow
Graph and model checking* (Computers & Security 169, 2026, 104983).

![Architecture of PLC-Defuser](docs/img/architecture.png)

| Path | Contents |
|------|----------|
| `plc_defuser/` | the tool: PLCopen front end (Ladder, FBD, SFC), ST parser, CFG builder, Trigger Detector, translation, model checking, dataset evaluation |
| `docs/` | [documentation](docs/README.md) |
| `tests/` | unit tests, regression tests and checks on dataset samples |
| `libs/linux/` | native library of the Intrepid model checker (intrepyd 0.11.0, BSD 3-Clause, CPython 3.9, Linux x86-64) with its license |
| `intrepyd/` | the Python part of Intrepid |
| `scripts/` | `fetch_intrepid.py` (downloads the native library again from PyPI), `dataset_catalogue.py` (the per-sample catalogues of [docs/datasets/](docs/datasets/)) |
| `legitimate/`, `malicious/`, `utils/` | a hand-written Intrepid model of the SWaT program and of its requirements |

## Quick start

```bash
pip install -e '.[test]'
python -m plc_defuser analyze ../Datasets/SWAT/malicious/timer/st_timer/smal_EQ1_0
python -m plc_defuser evaluate ../Datasets/Water_tank --spec benign --standalone
python -m plc_defuser cfg ../Datasets/Water_tank/malicious/mexit --dot mexit.dot
python -m pytest
```

or with Docker:

```bash
docker build -t plc-defuser .
docker run --rm -v "$PWD/../Datasets:/data" plc-defuser analyze /data/SWAT/malicious/timer/st_timer/smal_EQ1_0
```

`--spec benign` extracts the requirements from the benign version of each
dataset sample; they are checked by the verification without static
guidance (`--standalone`, `--mode standalone`). Intrepid is the default
model checker; where its library cannot be loaded (another Python or
platform), use `--backend z3`. See [docs/usage.md](docs/usage.md) for every
command and option.

## License

PLC-Defuser is distributed under the GNU GPL v3 or later ([LICENSE](../LICENSE)).
The Intrepid native library is not part of it: it comes from the intrepyd
0.11.0 package (BSD 3-Clause) and must be distributed with
`libs/linux/LICENSE.intrepyd` and `libs/linux/CREDITS.intrepyd.md`.
