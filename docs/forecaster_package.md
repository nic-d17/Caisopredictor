# The forecaster package

The day-ahead forecaster lives in the package [`caiso_dam/`](../caiso_dam/), one module per
concern. [`caiso_dam_estimator.py`](../caiso_dam_estimator.py) at the repository root stays the
entry point: both production runners execute it as a script with the repository root as the
working directory, and `battery_sim.py`, `exp_bundle_value.py` and
`caiso_platform/estimator_api.py` import names from it. It holds the original module docstring and
import block, one import per package module that re-exports every function and constant (55 and
35, private names included), and the closing `if __name__ == "__main__": sys.exit(main())`. It has
no logic, no fallback path and no `sys.path` manipulation. Every subcommand, flag and default,
everything printed to standard output and every file written is what the single-file script
produced. The package was cut from that script in a short series of commits, leaves first, each of
which passes the checks below.

## Module map

| module | what lives there |
|---|---|
| `config.py` | the default node, the weather sites and variables, the source URLs and request pacing, the weather-vintage boundaries, the near and far feature lists, `_all_sites` |
| `cache.py` | `_save_cache`, `_load_cache` and its public alias `load_cache` |
| `session.py` | `SESSION`, the one `requests.Session` every fetcher shares |
| `oasis.py` | the OASIS request with retries, the five CSV parsers, the chunked cache extension, the fetchers of prices, gas, GHG allowances and CAISO's load and renewable forecasts |
| `outages.py` | `fetch_outages`, the daily outage workbook |
| `weather.py` | the Open-Meteo request with retries, the chunked cache extension, the three archive fetchers and the live forecast |
| `vintage.py` | `select_issue_vintage`, the issue-legal weather for horizon k |
| `features.py` | the seven feature builders, including the outage features and the far training set |
| `training.py` | `_make_model`, `train_models`, `run_ablation`, `_load_training_weather` |
| `walkforward.py` | `estimate_for_frame`, the walk-forward layer and its window constants |
| `guards.py` | `assert_day_ahead_safe`, the leakage tripwire |
| `plotting.py` | `_plot_curve`, the forecast band chart |
| `predict.py` | `cmd_predict`, `predict_date`, `predict_naive`, `_emit_forecast` and their helpers |
| `evaluation.py` | `cmd_evaluate` |
| `backtest.py` | `cmd_backtest` (its horizon-curve plot stays inline), `cmd_compare`, `cmd_replay` |
| `selftest.py` | `selftest` |
| `cli.py` | `main` (the parser and its dispatch), `cmd_fetch`, `cmd_train` |

Every name keeps its spelling, and every section comment and explanatory comment moved with the
code it describes.

## Import graph

| module | imports from the package |
|---|---|
| `config`, `cache`, `session`, `plotting` | nothing |
| `oasis`, `outages`, `weather` | `config`, `cache`, `session` |
| `vintage`, `features`, `walkforward`, `guards` | `config` |
| `training` | `config`, `cache`, `vintage` |
| `predict` | `config`, `cache`, `oasis`, `outages`, `weather`, `vintage`, `features`, `walkforward`, `guards`, `plotting` |
| `evaluation` | `config`, `cache`, `oasis` |
| `backtest` | `config`, `cache`, `vintage`, `features`, `walkforward`, `guards`, `plotting` |
| `selftest` | `config`, `vintage`, `features`, `training`, `walkforward`, `guards` |
| `cli` | `config`, `cache`, `oasis`, `outages`, `weather`, `features`, `training`, `predict`, `evaluation`, `backtest`, `selftest` |
| `caiso_dam_estimator.py` | every module |

The graph is acyclic. A module imports the standard-library and third-party modules its code uses,
under the names the code uses (`np`, `pd`, `requests`, `time`, ...), and package names only as
`from caiso_dam.<module> import <name>`; no module imports the root script.

## How the move is proven

1. **The pure-move verifier**, standard library only:

   ```bash
   python tests/refactor_proof/proof_verify.py \
       --reference tests/refactor_proof/reference/caiso_dam_estimator_9fd8376.py \
       --shim caiso_dam_estimator.py --package caiso_dam
   ```

   It prints `OK` when every function and constant of the frozen reference copy exists exactly
   once in the root script or a package module, with the same syntax tree and the same source
   text; nothing else sits at the top level of a package module; the root script exports every
   name as the object its defining module holds; `__file__` appears nowhere in the package; and,
   the binding rule, every global name each moved function loads is bound to the same object as in
   the reference: the root script's export for a moved name, the reference module's binding for an
   imported one, and nothing for a builtin. Identical bodies with identical bindings behave the same
   on every path, including the network paths no offline run reaches (`from datetime import time`
   written where `import time` stood passes every offline run and fails only on a retry).
2. **The differential suite** (`make verify-split`) runs the reference copy and the root script as
   subprocesses on the committed data, one thread, sockets blocked, and requires byte-identical
   stdout and output files: five replays (horizons 1, 3 and 7, both DST days, the
   `--weather-source era5` branch), `compare`, `backtest`, every help page, a frozen-clock
   `predict` and four frozen-clock `evaluate` runs. `selftest` runs with `-m slow`.
3. **The production anchors** (`make test-estimator`) replay production's own outputs on the data
   of the anchor commit: a frozen-clock `predict` reproduces the forecast issued for 2026-08-27
   byte for byte, four `evaluate` runs leave `scorecard.csv` and `reissues.csv` unchanged,
   `backtest` reproduces the committed routing, and a replay over a closed window gives the same
   bytes on the anchor data and on the current data.
4. **The issue rehearsal** runs the real `predict` and `evaluate`, network included, with the base
   and the candidate code, and requires the same caches, the same log lines and the same forecast
   ([`operations.md`](operations.md#rehearse-an-issue-before-changing-the-forecaster)).

`make safety` adds the import boundary (nothing on the issue path imports the platform or its
dependencies) and the lean import: `import caiso_dam_estimator` loads none of scikit-learn, SciPy,
matplotlib or holidays. The proof is retired once the move has issued in production
([`operations.md`](operations.md#after-the-first-intentional-change-to-the-forecaster)).

## Rules for changing the code

- Keep lazy imports lazy. scikit-learn (in `training.py`), matplotlib (in `plotting.py` and the
  inline curve of `backtest.py`) and holidays (in `features.py`) are imported inside the functions
  that use them, so importing the forecaster stays light and `predict` writes its forecast CSV
  before matplotlib is first loaded.
- Keep paths relative to the working directory. The `--data-dir`, `--model-dir` and `--out-dir`
  defaults and `routing.json` resolve against the process's working directory; nothing in the
  package uses `__file__`.
- Never normalise the order of `bundle["features"]`. The shipped near bundle lists its features in
  the order of its ablation ladder, not in the order of `FEATURES`, and prediction selects columns
  by the bundle's own list.
- Keep the graph above acyclic: package modules never import the root script, command modules never
  import `cli`, and dispatch lives only in `cli.main`.
- Name no module like a standard-library module (hence `session.py`, not `http.py`): with the
  package directory first on `sys.path`, such a file would shadow the standard library.
- Patch a name where it is used. Replacing a name on `caiso_dam_estimator` no longer reaches the
  module that calls it: patch the object itself (`SESSION.get`, `time.sleep`) or every module that
  binds the name, as `tests/estimator/est_frozen_driver.py` does.
- The code no longer runs as `__main__`, so Python's default warning filter hides the
  `DeprecationWarning`s it triggers. Run `python -W default caiso_dam_estimator.py ...` when
  upgrading a dependency.

## Known issues

Behaviour carried over unchanged from the single-file script, on purpose: the move alters no
output, so none of these is fixed by it.

- `evaluate` without `--date` targets tomorrow, the same default as `predict`; the daily loop always
  passes `--date`.
- `compare` does not check that its caches exist; a missing one ends in a traceback.
- `train` prints its seasonal price diagnostic for the literal years 2025 and 2026.
- `--node` is only partly honoured: the price cache, the bundle names and the forecast file names
  follow it; the gas, GHG, load and renewable inputs (the SP15 trading hub's) and `routing.json`
  do not.
- A forecast issued after the bid deadline can be overwritten by a later run; only an issue made
  by the deadline is kept.
- There is no pause between OASIS datasets: the five-second spacing applies between the chunks of
  one dataset only.
- `backtest` writes `routing.json` in the working directory, whatever `--out-dir` says.
- A forecast file without `issued_at_utc` is scored as a live issue, under the generation
  `untagged`.
- `backtest` prints a hard-coded gate that compares the recentered horizon-1 MAE with the literal
  4.13 ("within 0.05 of 4.13"); like every printed gate it never changes the exit code.
