"""Fakes for the ingest tests: an OASIS request function that answers with synthetic
`PRC_RTPD_LMP` payloads in the report's own layout (five component rows per interval, grouped
by component, not time-sorted) and can be told to fail, come back short, or corrupt rows."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pandas as pd

COMPONENT_ORDER = ["LMP", "MCC", "MCE", "MCL", "MGHG"]  # the order the real file groups by


def price_of(ts: pd.Timestamp) -> dict[str, float]:
    """Deterministic components for an interval: the identity holds exactly."""
    mce = 30.0 + ts.hour + ts.minute / 60 + ts.dayofyear / 1000
    mcc, mcl, mghg = 1.5, -1.0, 2.25
    return {"mce": mce, "mcc": mcc, "mcl": mcl, "mghg": mghg, "lmp": mce + mcc + mcl + mghg}


class FakeOasis:
    """Stands in for `estimator_api.oasis_chunk`.

    `now` bounds what is published: intervals starting before it exist, later ones do not, so
    the current UTC day is partial as on OASIS. Faults, keyed by UTC date or interval string:
    `fail_days` raise for any request covering one of them; `max_days` raises for any request
    longer than that (the range limit of a report); `short_days` return that many intervals for
    the day; `drop` omits (interval, component) rows; `break_identity` adds one dollar to the
    LMP of an interval; `price_shift` moves the energy component of an interval.
    """

    def __init__(self, now: datetime):
        self.now = now
        self.calls: list[tuple[date, date]] = []
        self.fail_days: set[date] = set()
        self.max_days: int | None = None
        self.short_days: dict[date, int] = {}
        self.drop: set[tuple[str, str]] = set()
        self.break_identity: set[str] = set()
        self.price_shift: dict[str, float] = {}
        self.fail_message = "OASIS request failed after retries: boom"

    @property
    def today(self) -> date:
        return self.now.date()

    def __call__(self, params: dict, a: date, b: date) -> pd.DataFrame:
        assert params["queryname"] == "PRC_RTPD_LMP" and params["market_run_id"] == "RTPD"
        self.calls.append((a, b))
        days = [a + timedelta(days=i) for i in range((b - a).days)]
        if any(d in self.fail_days for d in days):
            raise RuntimeError(self.fail_message)
        if self.max_days is not None and len(days) > self.max_days:
            raise RuntimeError("OASIS request failed after retries: range too long")
        stamps: list[pd.Timestamp] = []
        for day in days:
            start = pd.Timestamp(day, tz="UTC")
            idx = pd.date_range(start, start + pd.Timedelta(days=1), freq="15min", inclusive="left")
            idx = idx[idx < pd.Timestamp(self.now)]
            if day in self.short_days:
                idx = idx[: self.short_days[day]]
            stamps.extend(idx)
        records = []
        for component in COMPONENT_ORDER:
            for ts in stamps:
                key = ts.strftime("%Y-%m-%dT%H:%M:%S-00:00")
                if (key, component) in self.drop:
                    continue
                prices = price_of(ts)
                if key in self.price_shift:
                    prices["mce"] += self.price_shift[key]
                    prices["lmp"] += self.price_shift[key]
                value = prices[component.lower()]
                if component == "LMP" and key in self.break_identity:
                    value += 1.0
                records.append(
                    {
                        "INTERVALSTARTTIME_GMT": key,
                        "INTERVALENDTIME_GMT": (ts + pd.Timedelta(minutes=15)).strftime(
                            "%Y-%m-%dT%H:%M:%S-00:00"
                        ),
                        "OPR_DT": ts.tz_convert("America/Los_Angeles").strftime("%Y-%m-%d"),
                        "OPR_HR": f"{ts.tz_convert('America/Los_Angeles').hour + 1:02d}",
                        "NODE": params["node"],
                        "MARKET_RUN_ID": "RTPD",
                        "LMP_TYPE": component,
                        "PRC": f"{value:.5f}",
                        "OPR_INTERVAL": ts.minute // 15 + 1,
                    }
                )
        return pd.DataFrame(records)


def at(day: date, hour: int = 21, minute: int = 30) -> datetime:
    """A UTC instant on `day`: the daily refresh runs at 21:30 UTC."""
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


def no_sleep(seconds: float) -> None:
    pass
