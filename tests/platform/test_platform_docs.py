"""The README and the docs pages as published artefacts: the results block is what the renderer
produces from the committed results.json and quotes no number outside it; the Prefect setup
commands of the Scheduling section are intact; the forecaster-package block is filled exactly
when the package exists; every relative link resolves; the phrases that would over-claim are
absent; the decisions page is a table of at least ten rows. Offline, reads the tree only."""

import json
import re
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
