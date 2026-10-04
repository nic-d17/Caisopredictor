"""The README and the docs pages as published artefacts: the results block is what the renderer
produces from the committed results.json and quotes no number outside it; the live record the
prose states is the one every live row of results.json rests on; the price refresh the pages hand
a reader is a refetch; the Prefect setup commands of the Scheduling section are intact; the
forecaster-package block is filled exactly when the package exists; every relative link resolves;
the phrases that would over-claim are absent; the decisions page is a table of at least ten rows.
Offline, reads the tree only."""

import json
import re
from datetime import date, timedelta
from pathlib import Path

import pytest

from caiso_platform import report
from caiso_platform.paths import REPO_ROOT

README = REPO_ROOT / "README.md"
DOCS = REPO_ROOT / "docs"
RESULTS_JSON = DOCS / "results.json"
PACKAGE_START = "<!-- forecaster-package:start -->"
PACKAGE_END = "<!-- forecaster-package:end -->"

# The Scheduling section's one-time setup, as production was registered with it: literal lines,
# never compared with a commit.
PREFECT_SETUP_LINES = (
    "prefect work-pool create caiso-managed --type prefect:managed",
    'python -c "from prefect.blocks.system import Secret; import getpass; '
    "Secret(value=getpass.getpass('token: ')).save('caiso-github-token')\"",
    "prefect --no-prompt deploy --all",
)

# Assembled at run time so this file does not contain them.
BANNED_PHRASES = tuple(
    " ".join(words)
    for words in (
        ("would", "have", "earned"),
        ("real-time", "PnL"),
        ("deployed", "on", "Flyte"),
        ("live", "dashboard"),
        ("production", "PnL"),
    )
)

DATE_TOKEN = re.compile(r"\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?")
NUMBER_TOKEN = re.compile(r"\d[\d,]*(?:\.\d+)?")
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")

LIVE_WINDOW = "live_2026q3"
LIVE_PARAGRAPH = "**Forecast skill.**"
LIVE_COUNT = re.compile(r"rest on (\d+) forecasts")
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
DATE_RANGE = re.compile(r"(\d{4}-\d{2}-\d{2}) to (\d{4}-\d{2}-\d{2})")
PRICE_INGEST = re.compile(r"run --sources fmm_lmp\b[^\"`\n]*")


def _block(text: str, start: str, end: str) -> str:
    i, j = text.find(start), text.find(end)
    assert i >= 0 and j > i, f"{start} / {end} markers missing or out of order"
    return text[i + len(start) : j]


def _tokens(text: str) -> set[str]:
    """Dates and numbers in a rendered string, dates taken out first so their digits are not
    read as numbers."""
    dates = set(DATE_TOKEN.findall(text))
    rest = DATE_TOKEN.sub(" ", text)
    return dates | set(NUMBER_TOKEN.findall(rest))


def _paragraph(text: str, lead: str) -> str:
    start = text.index(lead)
    end = text.find("\n\n", start)
    return text[start:] if end < 0 else text[start:end]


def _named_days(text: str) -> list[str]:
    """The ISO dates a sentence names, each "A to B" read as every day from A to B."""
    days: set[str] = set()
    for first, last in DATE_RANGE.findall(text):
        d, end = date.fromisoformat(first), date.fromisoformat(last)
        while d <= end:
            days.add(d.isoformat())
            d += timedelta(days=1)
    days |= set(ISO_DATE.findall(DATE_RANGE.sub(" ", text)))
    return sorted(days)


@pytest.fixture(scope="module")
def results() -> dict:
    return json.loads(RESULTS_JSON.read_text())


@pytest.fixture(scope="module")
def readme() -> str:
    return README.read_text()


def test_readme_results_block_is_the_fresh_render_of_results_json(readme, results):
    rendered = report.render_readme_block(results)
    assert report.RESULTS_START in readme and report.RESULTS_END in readme
    block = _block(readme, report.RESULTS_START, report.RESULTS_END)
    assert report.RESULTS_START + block + report.RESULTS_END == rendered


def test_every_number_in_the_results_block_comes_from_results_json(readme, results):
    """The renderer rounds one way per unit; a number the block shows must be a metric value or
    baseline at that rounding, a day count, a window date, a platform count or the build time.
    Table cells are read by column (value, baseline, days) so that identifiers such as
    `band_fade_k100` are not read as numbers; the platform sentence is read whole."""
    allowed: set[str] = set()
    for m in results["metrics"]:
        allowed |= _tokens(report.format_value(m["value"], m["unit"]))
        if m.get("baseline_value") is not None:
            allowed |= _tokens(report.format_value(m["baseline_value"], m["unit"]))
        for field in ("n_days", "n_days_in_window", "first_date", "last_date"):
            if m.get(field) is not None:
                allowed |= _tokens(str(m[field]))
    allowed |= {str(v) for v in results["platform"].values()}
    generated = results["generated"]
    if generated.get("build_seconds") is not None:
        allowed.add(f"{generated['build_seconds']:.0f}")
    for stamp in generated.get("data_through", {}).values():
        if stamp:
            allowed |= _tokens(str(stamp))

    block = _block(readme, report.RESULTS_START, report.RESULTS_END)
    shown: set[str] = set()
    for line in block.splitlines():
        if line.startswith("|") and not line.startswith("|---") and "| what |" not in line:
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            assert len(cells) == 5, line
            for cell in (cells[1], cells[2], cells[4]):
                shown |= _tokens(cell)
        elif line.startswith("Platform:"):
            shown |= _tokens(re.sub(r"`[^`]*`", " ", line))
    assert shown, "the results block shows no number"
    assert shown <= allowed, f"numbers not traceable to results.json: {sorted(shown - allowed)}"


def test_the_live_record_the_prose_states_is_the_one_every_live_row_rests_on(readme, results):
    """Outside the block the README states the live record's size and names its delivery days,
    so that a reader sees how short and gappy it is. Every live-window row of results.json rests
    on the same days; the count the prose states and the days it names are those days (their
    number, first and last), and every named day lies inside the window."""
    rows = [m for m in results["metrics"] if m["window_id"] == LIVE_WINDOW]
    assert rows
    spans = {(m["n_days"], m["first_date"], m["last_date"]) for m in rows}
    assert len(spans) == 1, f"live rows on different day sets: {sorted(spans)}"
    ((n_days, first, last),) = spans
    paragraph = _paragraph(readme, LIVE_PARAGRAPH)
    count = LIVE_COUNT.search(paragraph)
    assert count, f"{LIVE_PARAGRAPH} paragraph states no live count"
    assert int(count.group(1)) == n_days
    days = _named_days(paragraph)
    assert len(days) == n_days and days[0] == first and days[-1] == last, days
    (window,) = [w for w in results["windows"] if w["window_id"] == LIVE_WINDOW]
    assert all(window["start_date"] <= d <= window["end_date"] for d in days)


def test_the_readme_reading_of_the_results_holds_on_results_json(results):
    """The paragraphs under the block read the numbers in words. Each claim is checked against
    results.json, so a regeneration that moves a number cannot leave the prose saying the
    opposite; the comment above each assertion is the sentence it holds."""
    m = {r["metric_id"]: r for r in results["metrics"]}
    battery = "storage.bess_sp15_100mw_4h."
    capture = {
        w: m[f"{battery}model_p50.{w}.capture_vs_perfect"]
        for w in ("oos_selection", "oos_post_training", "oos_pristine", "oos_all", "live_2026q3")
    }
    # Storage: yesterday's prices capture more on every window after the training date and on
    # the live window; the replay advantage is confined to oos_selection and oos_all.
    ahead = {w for w, r in capture.items() if r["value"] > r["baseline_value"]}
    assert ahead == {"oos_selection", "oos_all"}, ahead
    # ... the perfect-foresight ceiling falls from 2024 to 2025 with the top-four-hours spread.
    years = (2024, 2025)
    ceiling = [m[f"{battery}perfect_foresight.cy{y}.usd_per_kw_year"]["value"] for y in years]
    spread = [m[f"prices.cy{y}.tb4_spread"]["value"] for y in years]
    assert ceiling[0] > ceiling[1] and spread[0] > spread[1]
    # Trading: the flat premium, the hour-shape term and selection on oos_all sum to gross PnL;
    # oos_all is the larger sample and oos_pristine's selection reads the same way; both
    # t-statistics of daily selection are below 2, as is oos_pristine's.
    replay = "trading.band_fade_k100.replay.oos_all.gross."
    pristine = "trading.band_fade_k100.replay.oos_pristine.gross."
    terms = sum(m[replay + k]["value"] for k in ("premium_flat", "hour_shape", "selection"))
    assert terms == pytest.approx(m[replay + "gross"]["value"], abs=1e-6)
    assert m[replay + "selection"]["n_days"] > m[pristine + "selection"]["n_days"]
    assert (m[replay + "selection"]["value"] > 0) == (m[pristine + "selection"]["value"] > 0)
    for t_stat in (replay, pristine, "trading.band_fade_k100.live.live_2026q3.gross."):
        assert abs(m[t_stat + "t_stat_selection"]["value"]) < 2
    # Forecast skill: the P50 beats yesterday's price at horizon 1 on the live and the pristine
    # replay rows; the live P10-P90 band holds fewer actual prices than the 80% it is built for;
    # the P50 loses to yesterday's price at every horizon from 2 to 7 on the pristine window.
    for key in ("forecast.live.k1.live_2026q3.mae", "forecast.replay.k1.oos_pristine.mae"):
        assert m[key]["value"] < m[key]["baseline_value"], key
    assert m["forecast.live.k1.live_2026q3.coverage"]["value"] < 0.8
    for k in range(2, 8):
        row = m[f"forecast.replay.k{k}.oos_pristine.mae"]
        assert row["value"] > row["baseline_value"], k


def test_every_documented_price_refresh_is_a_refetch():
    """`ingest run` defaults to `--mode missing`, which skips every chunk whose days are all
    present and never reads the fetch stamp, so a refresh in that mode leaves the prices the
    previous refresh committed as provisional exactly as they were. A price ingest a page hands
    a reader without a `--start` is therefore a refetch, which begins no later than the first
    day still holding a provisional price."""
    pages = [README, REPO_ROOT / "lake" / "raw" / "README.md", *sorted(DOCS.glob("*.md"))]
    commands = [(page, c) for page in pages for c in PRICE_INGEST.findall(page.read_text())]
    assert commands, "no page shows the price ingest"
    wrong = [
        f"{page.relative_to(REPO_ROOT)}: {c}"
        for page, c in commands
        if "--start" not in c and "--mode refetch" not in c
    ]
    assert not wrong, wrong


def test_prefect_setup_commands_are_present_verbatim(readme):
    scheduling = readme[readme.index("## Scheduling") :]
    for line in PREFECT_SETUP_LINES:
        assert line in scheduling, line


def test_forecaster_package_block_is_filled_exactly_when_the_package_exists(readme):
    block = _block(readme, PACKAGE_START, PACKAGE_END).strip()
    package = (REPO_ROOT / "caiso_dam" / "__init__.py").exists()
    if package:
        assert block, "caiso_dam exists but the README's forecaster-package block is empty"
    else:
        assert not block, (
            "the forecaster-package block is filled but caiso_dam/__init__.py is absent"
        )


def _markdown_pages() -> list[Path]:
    return [README, *sorted(DOCS.rglob("*.md"))]


def _links(text: str) -> list[str]:
    return [
        t for t in LINK.findall(text) if not t.startswith(("http://", "https://", "mailto:", "#"))
    ]


@pytest.mark.parametrize("page", _markdown_pages(), ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_every_relative_link_resolves(page: Path):
    """An archived page keeps its body as it was written (its banner is the only edit), so only
    the banner above its first heading is checked there: the body's line links are dead by
    construction, which the banner states."""
    text = page.read_text()
    if page.parent == DOCS / "archive":
        text = text[: text.index("\n# ")]
    broken = [t for t in _links(text) if not (page.parent / t.split("#", 1)[0]).exists()]
    assert not broken, f"{page.relative_to(REPO_ROOT)}: {broken}"


@pytest.mark.parametrize(
    "page", [README, *sorted(DOCS.glob("*.md"))], ids=lambda p: str(p.relative_to(REPO_ROOT))
)
def test_pages_do_not_over_claim(page: Path):
    text = page.read_text().lower()
    found = [phrase for phrase in BANNED_PHRASES if phrase.lower() in text]
    assert not found, f"{page.relative_to(REPO_ROOT)} contains {found}"


def test_decisions_page_is_a_table_of_at_least_ten_rows():
    page = DOCS / "decisions.md"
    assert page.exists()
    rows = [
        line
        for line in page.read_text().splitlines()
        if line.startswith("|") and not line.startswith("|---") and not line.startswith("| choice")
    ]
    assert len(rows) >= 10, f"{len(rows)} decision rows"
