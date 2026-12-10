# Model artifacts (not committed)

Trained models are build outputs. They are not stored in git because they are binary, large,
and tied to the exact library versions that produced them.

| Command | Output | Time (2 vCPU) |
|---|---|---|
| `make models` | full suite, 3 seeds, writes this directory | ~12 min |
| `make models-quick` | smoke models in `quick/` (used automatically if no full models exist) | ~1 min |
| `rcp models verify` | checksum + library-compatibility report for every artifact | instant |

Each artifact `X` has a sidecar `X.meta.json` (sha256, training command, git commit, Python /
NumPy / scikit-learn / torch versions, feature schema), and `MANIFEST.json` lists them all.
The platform refuses to load an artifact whose checksum or library versions do not match
(`ml/artifacts.py`). The dataset generator and training are seeded, so retraining with the
locked dependencies (`uv.lock`) reproduces the reported metrics within seed variance.
