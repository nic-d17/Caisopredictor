"""The catalog command on a small fixture manifest: the rendered tables, the key and test
lookups, the incremental label, and the refusal of a mart without grain, key or description."""

import copy
import dataclasses
import json

import pytest

from caiso_platform import catalog
from caiso_platform.paths import default_context


def _model(name, layer, area, description, *, grain=None, materialized="table", **config):
    uid = f"model.p.{name}"
    node = {
        "unique_id": uid,
        "name": name,
        "resource_type": "model",
        "fqn": ["p", layer, area, name],
        "description": description,
        "config": {
            "materialized": materialized,
            "meta": {"grain": grain} if grain else {},
            **config,
        },
        "constraints": [],
        "depends_on": {"nodes": []},
    }
    return uid, node


def _test(name, *, on, generic=None, attached=None, **kwargs):
    node = {
        "unique_id": f"test.p.{name}",
        "name": name,
        "resource_type": "test",
        "depends_on": {"nodes": list(on)},
        "attached_node": attached,
    }
    if generic:
        node["test_metadata"] = {"name": generic, "kwargs": kwargs}
    return node["unique_id"], node


FMM, PRICES, STG = (
    "model.p.fct_fmm_prices_15min",
    "model.p.fct_prices_hourly",
    "model.p.stg_caiso__dam_lmp",
)


def manifest():
    nodes = {}
    uid, node = _model(
        "fct_prices_hourly",
        "marts",
        "prices",
        "Day-ahead and real-time price per node and hour. The RT leg is provisional for 14 days.",
        grain="one row per node and UTC hour",
        contract={"enforced": True},
    )
    node["constraints"] = [{"type": "primary_key", "columns": ["node", "ts_utc"]}]
    nodes[uid] = node
    uid, node = _model(
        "fct_fmm_prices_15min",
        "marts",
        "prices",
        "Fifteen-minute prices.\n  One row per interval.",
        grain="one row per node and interval",
        materialized="incremental",
        incremental_strategy="delete+insert",
    )
    nodes[uid] = node
    uid, node = _model("stg_caiso__dam_lmp", "staging", "caiso", "Hourly LMP | as fetched.")
    nodes[uid] = node
    uid, node = _model("int_prices__fmm_hourly", "intermediate", "prices", "", materialized="view")
    nodes[uid] = node
    tests = [
        _test(
            "ucc_fmm",
            on=[FMM],
            generic="unique_combination_of_columns",
            attached=FMM,
            combination_of_columns=["node", "interval_start_utc"],
        ),
        _test("unique_fmm_id", on=[FMM], generic="unique", attached=FMM, column_name="row_id"),
        _test("unique_stg", on=[STG], generic="unique", attached=STG, column_name="ts_utc"),
        _test("rel_prices_to_stg", on=[PRICES, STG], generic="relationships", attached=PRICES),
        _test("prices__dart", on=[PRICES]),
        _test(
            "seed_unique", on=["seed.p.strategies"], generic="unique", attached="seed.p.strategies"
        ),
    ]
    for uid, node in tests:
        nodes[uid] = node
    nodes["seed.p.strategies"] = {
        "unique_id": "seed.p.strategies",
        "name": "strategies",
        "resource_type": "seed",
        "description": "Every strategy. Read by Python too.",
        "depends_on": {"nodes": []},
    }
    return {
        "nodes": nodes,
        "sources": {
            "source.p.caiso.dam_lmp": {
                "source_name": "caiso",
                "name": "dam_lmp",
                "description": "OASIS PRC_LMP. Hourly.",
            },
        },
        "unit_tests": {
            "unit_test.p.fmm": {
                "name": "int_prices__fmm_hourly__mean",
                "model": "int_prices__fmm_hourly",
                "depends_on": {"nodes": ["model.p.int_prices__fmm_hourly"]},
            },
        },
    }


def test_first_sentence_stops_at_the_first_period_and_flattens_folded_text():
    assert (
        catalog.first_sentence("Fifteen-minute prices.\n  One row per interval.")
        == "Fifteen-minute prices."
    )
    assert catalog.first_sentence("No period at all") == "No period at all"
    assert catalog.first_sentence("Day-ahead LMP (v12). Then more.") == "Day-ahead LMP (v12)."
    assert catalog.first_sentence(None) == ""


def test_model_rows_carry_grain_key_materialisation_contract_and_test_counts():
    rows = {r["name"]: r for r in catalog.model_rows(manifest())}
    prices = rows["fct_prices_hourly"]
    assert prices["layer"] == "marts" and prices["area"] == "prices"
    assert prices["key"] == "node, ts_utc"  # the primary-key constraint wins
    assert prices["grain"] == "one row per node and UTC hour"
    assert prices["materialisation"] == "table" and prices["contract"] == "yes"
    assert prices["data_tests"] == 2  # the relationship test and the singular test
    assert prices["description"] == "Day-ahead and real-time price per node and hour."
    fmm = rows["fct_fmm_prices_15min"]
    assert fmm["materialisation"] == "incremental (delete+insert)"
    assert fmm["key"] == "row_id"  # the shortest unique test when there is no constraint
    assert fmm["contract"] == "no" and fmm["data_tests"] == 2
    assert rows["stg_caiso__dam_lmp"]["key"] == "ts_utc"
    assert rows["stg_caiso__dam_lmp"]["data_tests"] == 2  # its own unique test and the relationship
    assert rows["int_prices__fmm_hourly"]["unit_tests"] == 1
    assert [r["name"] for r in catalog.model_rows(manifest())] == [
        "int_prices__fmm_hourly",
        "fct_fmm_prices_15min",
        "fct_prices_hourly",
        "stg_caiso__dam_lmp",
    ]


def test_catalog_page_has_one_table_per_layer_then_seeds_and_sources():
    page = catalog.render_catalog(manifest())
    assert page.startswith("# Data model\n")
    assert "4 models, 6 data tests, 1 unit tests, 1 seeds, 1 source tables" in page
    headings = [line for line in page.splitlines() if line.startswith("## ")]
    assert headings == ["## Staging", "## Intermediate", "## Marts", "## Seeds", "## Sources"]
    assert (
        "| `fct_fmm_prices_15min` | prices | one row per node and interval | row_id "
        "| incremental (delete+insert) | no | 2 | 0 | Fifteen-minute prices. |"
    ) in page
    assert (
        "| `stg_caiso__dam_lmp` | caiso |  | ts_utc | table | no | 2 | 0 "
        "| Hourly LMP \\| as fetched. |"
    ) in page
    assert "| `int_prices__fmm_hourly` | prices |  |  | view | no | 0 | 1 |  |" in page
    assert "| `strategies` | 1 | Every strategy. |" in page
    assert "| caiso | `dam_lmp` | OASIS PRC_LMP. |" in page


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("grain", "fct_prices_hourly: no grain"),
        ("key", "fct_prices_hourly: no key"),
        ("description", "fct_prices_hourly: no description"),
    ],
)
def test_a_mart_without_grain_key_or_description_is_refused(field, message):
    m = manifest()
    node = m["nodes"]["model.p.fct_prices_hourly"]
    if field == "grain":
        node["config"]["meta"] = {}
    elif field == "key":
        node["constraints"] = []
    else:
        node["description"] = ""
    assert catalog.mart_problems(catalog.model_rows(m)) == [message]
    with pytest.raises(SystemExit, match=message):
        catalog.render_catalog(m)
    # the same omission on a staging model is not an error
    m = manifest()
    m["nodes"]["model.p.stg_caiso__dam_lmp"]["description"] = ""
    assert catalog.mart_problems(catalog.model_rows(m)) == []


def test_write_then_check_round_trips_and_check_fails_on_a_stale_page(tmp_path, capsys):
    warehouse = tmp_path / "warehouse"
    (warehouse / "target").mkdir(parents=True)
    (warehouse / "target" / "manifest.json").write_text(json.dumps(manifest()))
    ctx = dataclasses.replace(default_context(), warehouse_dir=warehouse)
    page = warehouse / "MODELS.md"
    assert catalog.write(ctx, page) == 0
    assert page.read_text() == catalog.render_catalog(manifest())
    assert catalog.check(ctx, page) == 0
    page.write_text(page.read_text().replace("Fifteen-minute prices.", "Fifteen-minute prices!"))
    assert catalog.check(ctx, page) == 1
    out = capsys.readouterr().out
    assert "run `make catalog`" in out and "+| `fct_fmm_prices_15min`" in out


def test_missing_manifest_says_to_build_first(tmp_path):
    ctx = dataclasses.replace(default_context(), warehouse_dir=tmp_path)
    with pytest.raises(SystemExit, match="run `make warehouse` first"):
        catalog.load_manifest(ctx)


def test_rendering_does_not_mutate_the_manifest():
    m = manifest()
    before = copy.deepcopy(m)
    catalog.render_catalog(m)
    assert m == before
