"""The five OASIS parsers on small synthetic frames: what no offline command reaches, because
every offline command starts from the parsed caches. Each parser takes the raw CSV frame of
one OASIS report and returns a UTC-indexed frame with the cache's columns, sorted, with
duplicate timestamps resolved keep-last."""

import pandas as pd
import pytest

import caiso_dam_estimator as est

T0, T1, T2 = "2026-01-01T00:00:00-00:00", "2026-01-01T01:00:00-00:00", "2026-01-01T02:00:00-00:00"


def _lmp_raw(value_col: str, selector: str = "LMP_TYPE") -> pd.DataFrame:
    # Unsorted, with one duplicated LMP hour (the later row wins).
    lmp_tag, mcc_tag = ("LMP", "MCC") if selector == "LMP_TYPE" else ("LMP_PRC", "LMP_CONG_PRC")
    rows = [
        (T2, lmp_tag, 30.0),
        (T0, lmp_tag, 10.0),
        (T1, lmp_tag, 20.0),
        (T1, lmp_tag, 25.0),
        (T1, mcc_tag, -1.5),
        (T0, mcc_tag, 0.5),
        (T2, mcc_tag, 2.5),
    ]
    return pd.DataFrame(rows, columns=["INTERVALSTARTTIME_GMT", selector, value_col])


@pytest.mark.parametrize("value_col", ["MW", "VALUE", "PRC"])
def test_parse_oasis_lmp_accepts_every_value_column(value_col):
    out = est._parse_oasis_lmp(_lmp_raw(value_col))
    assert list(out.columns) == ["lmp", "mcc"]
    assert str(out.index.tz) == "UTC" and out.index.is_monotonic_increasing and out.index.is_unique
    assert out["lmp"].tolist() == [10.0, 25.0, 30.0]
    assert out["mcc"].tolist() == [0.5, -1.5, 2.5]


def test_parse_oasis_lmp_falls_back_to_xml_data_item():
    out = est._parse_oasis_lmp(_lmp_raw("MW", selector="XML_DATA_ITEM"))
    assert out["lmp"].tolist() == [10.0, 25.0, 30.0]
    assert out["mcc"].tolist() == [0.5, -1.5, 2.5]


def test_parse_oasis_lmp_rejects_an_unexpected_layout():
    with pytest.raises(RuntimeError, match="Unexpected OASIS CSV columns"):
        est._parse_oasis_lmp(pd.DataFrame({"INTERVALSTARTTIME_GMT": [T0], "LMP_TYPE": ["LMP"]}))
    with pytest.raises(RuntimeError, match="Unexpected OASIS CSV columns"):
        est._parse_oasis_lmp(pd.DataFrame({"OPR_DT": ["2026-01-01"], "MW": [1.0]}))


def test_parse_gas_averages_the_two_socal_regions_and_drops_the_rest():
    raw = pd.DataFrame(
        {
            "INTERVALSTARTTIME_GMT": [T1, T0, T0, T0, T1],
            "FUEL_REGION_ID": ["FRSCE1", "FRSCE1", "FRSDG1", "FRPGE1", "FRSDG1"],
            "PRC": [3.0, 2.0, 4.0, 99.0, 5.0],
        }
    )
    out = est._parse_gas(raw)
    assert list(out.columns) == ["gas"]
    assert out["gas"].tolist() == [3.0, 4.0]
    assert out.index.tolist() == [pd.Timestamp(T0), pd.Timestamp(T1)]


def test_parse_ghg_keeps_the_last_duplicate():
    raw = pd.DataFrame(
        {"INTERVALSTARTTIME_GMT": [T1, T0, T0], "GHG_PRC_IDX": ["30.1", "28.0", "29.0"]}
    )
    out = est._parse_ghg(raw)
    assert list(out.columns) == ["ghg"]
    assert out["ghg"].tolist() == [29.0, 30.1]


def test_parse_load_fc_keeps_the_caiso_tac_area_only():
    raw = pd.DataFrame(
        {
            "INTERVALSTARTTIME_GMT": [T1, T0, T0, T1],
            "TAC_AREA_NAME": ["CA ISO-TAC", "CA ISO-TAC", "PGE-TAC", "SCE-TAC"],
            "MW": [25000, 24000, 9000, 8000],
        }
    )
    out = est._parse_load_fc(raw)
    assert list(out.columns) == ["load_fc"]
    assert out["load_fc"].tolist() == [24000.0, 25000.0]


def test_parse_ren_fc_splits_solar_and_wind_for_sp15():
    raw = pd.DataFrame(
        {
            "INTERVALSTARTTIME_GMT": [T1, T0, T0, T1, T0, T0],
            "TRADING_HUB": ["SP15", "SP15", "SP15", "SP15", "NP15", "SP15"],
            "RENEWABLE_TYPE": ["Solar", "Solar", "Wind", "Wind", "Solar", "Solar"],
            "MW": [5000.0, 0.0, 800.0, 700.0, 1.0, 10.0],
        }
    )
    out = est._parse_ren_fc(raw)
    assert list(out.columns) == ["solar_fc", "wind_fc"]
    assert out["solar_fc"].tolist() == [10.0, 5000.0]  # duplicate hour: the later row wins
    assert out["wind_fc"].tolist() == [800.0, 700.0]
    assert out.index.tolist() == [pd.Timestamp(T0), pd.Timestamp(T1)]


def test_parsers_coerce_non_numeric_values_to_nan():
    raw = pd.DataFrame({"INTERVALSTARTTIME_GMT": [T0, T1], "GHG_PRC_IDX": ["n/a", "29.0"]})
    out = est._parse_ghg(raw)
    assert out["ghg"].isna().tolist() == [True, False]
