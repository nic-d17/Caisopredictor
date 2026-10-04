# Every documented command. PY is the interpreter of the environment to use, for example
#   make warehouse PY=.venv-dev/bin/python
PY ?= python
ARGS ?=

# Local runs never use a logged-in Prefect profile: every recipe gets a private PREFECT_HOME
# under the gitignored lake/derived/ and no API URL or key from the calling shell. Prefect
# creates only the leaf of that path, so the parents are made here for a clean clone.
export PREFECT_HOME := $(CURDIR)/lake/derived/.prefect
$(shell mkdir -p $(PREFECT_HOME))
unexport PREFECT_API_URL
unexport PREFECT_API_KEY
export PYTHONDONTWRITEBYTECODE := 1
export OMP_NUM_THREADS := 1

# Legacy scripts and the forecaster package: real errors only, never reformatted.
LEGACY := caiso_dam_estimator.py battery_sim.py daily_loop.py flows.py exp_bundle_value.py $(wildcard caiso_dam)

.PHONY: setup lint test test-all test-estimator test-estimator-full verify-split test-warehouse \
        warehouse-steady test-flyte warehouse facts dbt dbt-parse docs report report-check \
        catalog catalog-check ingest simulate refresh backfill safety acceptance clean

setup:
	@$(PY) -c "import sys; v = sys.version_info[:2]; sys.exit(0 if v in ((3, 12), (3, 13)) else 'Python 3.12 or 3.13 is required, not %d.%d: the pinned numpy and scipy need 3.12 or newer, and 3.12 and 3.13 are the versions verified' % v)"
	$(PY) -m pip install -r requirements-dev.txt -c constraints.txt

lint:
	$(PY) -m ruff check .
	$(PY) -m ruff format --check caiso_platform tests scripts
	$(PY) -m ruff check --isolated --target-version py312 --select E9,F63,F7,F82 $(LEGACY)

test:
	$(PY) -m pytest tests/platform -q

test-all:
	$(PY) -m pytest -q

test-estimator:
	$(PY) -m pytest tests/estimator tests/prod_contract -q

test-estimator-full:
	$(PY) -m pytest tests/estimator tests/prod_contract tests/refactor_proof -q -m "not network"

verify-split:
	$(PY) -m pytest tests/refactor_proof -q

test-warehouse:
	$(PY) -m pytest tests/warehouse -q -m warehouse

warehouse-steady:
	$(PY) -m pytest tests/warehouse -q -m warehouse -k steady

test-flyte:
	$(PY) -m pytest tests/platform/orchestration -q -m flyte

warehouse:
	$(PY) -m caiso_platform build

facts:
	$(PY) -m caiso_platform facts $(ARGS)

dbt:
	$(PY) -m caiso_platform dbt -- $(ARGS)

dbt-parse:
	$(PY) -m caiso_platform dbt -- parse --warn-error --no-partial-parse

docs:
	$(PY) -m caiso_platform dbt -- docs generate --static

report:
	$(PY) -m caiso_platform report --write

report-check:
	$(PY) -m caiso_platform report --check

catalog:
	$(PY) -m caiso_platform catalog --write

catalog-check:
	$(PY) -m caiso_platform catalog --check

ingest:
	$(PY) -m caiso_platform ingest $(ARGS)

simulate:
	$(PY) -m caiso_platform simulate $(ARGS)

refresh:
	$(PY) -m caiso_platform.orchestration.prefect_flows refresh $(ARGS)

backfill:
	$(PY) -m caiso_platform.orchestration.prefect_flows backfill $(ARGS)

safety:
	$(PY) -m pytest tests/prod_contract -q

acceptance:
	PY=$(PY) bash scripts/acceptance.sh

clean:
	rm -rf warehouse/target warehouse/logs warehouse/caiso.duckdb warehouse/caiso.duckdb.wal lake/derived
