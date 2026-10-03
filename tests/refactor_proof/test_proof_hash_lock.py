"""The issue path is locked while the forecaster is split: the two production runners, the
loop they share, the dependency list and the two legacy analytics scripts must stay byte for
byte what they are, so the package split is the only change on that path and can be reverted
alone. This lock guards that one change and is deleted together with the rest of the proof
once the split has issued in production; after that the files are edited freely."""

import hashlib

from est_harness import REPO_ROOT

LOCK = REPO_ROOT / "tests" / "refactor_proof" / "protected.sha256"
PROTECTED = [
    "flows.py",
    "daily_loop.py",
    "daily_loop.sh",
    "prefect.yaml",
    "requirements.txt",
    ".github/workflows/daily.yml",
    "battery_sim.py",
    "exp_bundle_value.py",
]


def _recorded() -> dict[str, str]:
    out = {}
    for line in LOCK.read_text().splitlines():
        digest, _, name = line.partition("  ")
        out[name.strip()] = digest.strip()
    return out


def test_lock_file_names_every_protected_file_once():
    assert list(_recorded()) == PROTECTED


def test_protected_files_match_the_lock():
    recorded = _recorded()
    drifted = []
    for name in PROTECTED:
        digest = hashlib.sha256((REPO_ROOT / name).read_bytes()).hexdigest()
        if digest != recorded[name]:
            drifted.append(name)
    assert drifted == [], f"protected files changed: {drifted}"
