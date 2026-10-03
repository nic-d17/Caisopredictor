"""Warehouse builds shared by every `-m warehouse` test, each into its own temp directory.

`warehouse` builds on the committed files as they are. `warehouse_steady` builds on the
morning state: the shape production leaves data/ and forecasts/ in after a normal issue, which
the committed snapshot only shows after a late scoring-only run. Both run the whole project,
tests included: every evaluation window ends before the newest issued forecast, so the morning
state leaves every window closed. Both read the repo's inputs and write nothing into the tree
except dbt's gitignored target/, logs/ and dbt_packages/.

A test asserts a property of one build. It never compares the two builds with each other (a
day count, a row count): what differs between them on one commit is equal on the next.
"""

import dataclasses

import pytest
from core_steady import morning_state


class Warehouse:
    def __init__(self, ctx):
        self.ctx = ctx

    def query(self, sql: str, *, time_zone: str = "UTC"):
        """Run a read-only query and return a pandas DataFrame. The session time zone defaults
        to UTC, as in the dbt profile; tests of zone independence pass another one."""
        import duckdb

        con = duckdb.connect(str(self.ctx.duckdb_path), read_only=True)
        try:
            con.execute(f"set TimeZone = '{time_zone}'")
            return con.sql(sql).df()
        finally:
            con.close()


def _build(ctx, **kwargs):
    from caiso_platform import build

    assert build.build(ctx, **kwargs) == 0, (
        "python -m caiso_platform build failed; see the dbt output"
    )
    return Warehouse(ctx)


@pytest.fixture(scope="session")
def warehouse(tmp_path_factory):
    from caiso_platform.paths import default_context

    tmp = tmp_path_factory.mktemp("warehouse")
    ctx = dataclasses.replace(
        default_context(), derived_dir=tmp / "derived", duckdb_path=tmp / "caiso.duckdb"
    )
    return _build(ctx)


@pytest.fixture(scope="session")
def warehouse_steady(tmp_path_factory):
    """The morning-state build: the DA price cache cut at 00:00 Pacific of the newest issued
    forecast's day, that day unscored, everything else as committed. The same project and the
    same tests as `warehouse`; no exclusion."""
    from caiso_platform.paths import default_context

    tmp = tmp_path_factory.mktemp("warehouse_steady")
    ctx = morning_state(default_context(), tmp)
    ctx = dataclasses.replace(ctx, derived_dir=tmp / "derived", duckdb_path=tmp / "caiso.duckdb")
    return _build(ctx)
