"""Fixtures shared by the platform unit tests."""

import dataclasses

import pytest


@pytest.fixture
def tmp_ctx(tmp_path):
    """A BuildContext whose outputs (derived facts, the DuckDB file) live under tmp_path while
    the inputs still point at the committed data/, forecasts/, models/ and lake/raw/."""
    from caiso_platform.paths import default_context

    return dataclasses.replace(
        default_context(), derived_dir=tmp_path / "derived", duckdb_path=tmp_path / "caiso.duckdb"
    )


@pytest.fixture
def tmp_lake_ctx(tmp_ctx, tmp_path):
    """Like tmp_ctx, with an empty platform raw lake under tmp_path as well: for tests that
    write raw files."""
    lake = tmp_path / "lake_raw"
    lake.mkdir()
    return dataclasses.replace(tmp_ctx, lake_raw_dir=lake)
