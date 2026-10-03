"""dim_hour.he_caiso equals the OPR_HR label OASIS published for every interval of the two DST
days, as observed in the fifteen-minute market payloads kept as a fixture: 1, 2, 25, 3..24 on
the 25-hour day and 1, 2, 4..24 on the 23-hour day."""

from pathlib import Path

import pandas as pd
import pytest

pytestmark = pytest.mark.warehouse

FIXTURE = Path(__file__).parent.parent / "platform" / "ingest" / "fixtures" / "opr_hr_dst_days.csv"


def test_he_caiso_matches_the_observed_opr_hr_on_both_dst_days(warehouse):
    observed = pd.read_csv(FIXTURE, dtype=str)
    assert set(observed["OPR_DT"]) == {"2025-11-02", "2026-03-08"}
    assert observed.groupby("OPR_DT").size().to_dict() == {"2025-11-02": 100, "2026-03-08": 92}
    ts = pd.to_datetime(observed["INTERVALSTARTTIME_GMT"], utc=True)
    hours = pd.DataFrame({"ts_utc": ts.dt.floor("h"), "opr_hr": observed["OPR_HR"].astype(int)})
    hours = hours.drop_duplicates().set_index("ts_utc").sort_index()
    assert len(hours) == 48  # 25 + 23 distinct hours

    built = warehouse.query(
        "select ts_utc, opr_date, he_caiso, he_pt, hour_seq from marts.dim_hour "
        "where opr_date in (date '2025-11-02', date '2026-03-08') order by ts_utc"
    )
    built["ts_utc"] = built["ts_utc"].dt.tz_convert("UTC")
    built = built.set_index("ts_utc")
    assert list(built.index) == list(hours.index)
    assert built["he_caiso"].tolist() == hours["opr_hr"].tolist()
    fall_back = built[built["opr_date"].astype(str) == "2025-11-02"]
    assert fall_back["he_caiso"].tolist() == [1, 2, 25, *range(3, 25)]
    assert fall_back["he_pt"].tolist() == [1, 2, 2, *range(3, 25)]
    spring = built[built["opr_date"].astype(str) == "2026-03-08"]
    assert spring["he_caiso"].tolist() == [1, 2, *range(4, 25)]
