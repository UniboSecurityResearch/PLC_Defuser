# Datasets

Three datasets of PLC programs, each made of pairs of a legitimate program
and a malicious version hiding a denial-of-service ladder logic bomb:

| Folder | Process | Programs |
|--------|---------|----------|
| `SWAT` | simplified SWaT water treatment plant (three PLCs) | 300 |
| `GRFICS` | Tennessee Eastman chemical process of GRFICS | 240 |
| `Water_tank` | a water tank with two valves | 60 |

Every sample is a folder with the PLCopen XML project (`plc.xml`) and the
Structured Text generated from it by OpenPLC Editor. The description of the
datasets (processes, layout, how each program differs from the base program
and what its malicious version does) is in
[project/docs/datasets.md](../project/docs/datasets.md), with a catalogue of
every pair in [project/docs/datasets/](../project/docs/datasets/).
`dataset_stats.py` computes the size statistics of the programs (LD rungs,
ST instructions, XML lines).
