"""The oracle of the refactor proof: a byte-identical copy of the forecaster as it issued in
production before the package split. Every other proof compares the root script with it.
The copy is never imported under the name `caiso_dam_estimator`; the differential suite runs
it through a temp copy of that name, so argparse prints the same program name on both sides."""

import hashlib

from est_harness import REFERENCE

REFERENCE_SHA256 = "f4a4cbbaed2986a435f5c888127f1c85c611cd98c20cacca5fc7868ccb4358e9"


def test_reference_copy_is_the_frozen_monolith():
    assert REFERENCE.is_file(), REFERENCE
    assert hashlib.sha256(REFERENCE.read_bytes()).hexdigest() == REFERENCE_SHA256


def test_reference_copy_is_not_importable_under_the_production_name():
    # The directory holds no `caiso_dam_estimator.py` and no package marker, so nothing can
    # pick the copy up as the production module by accident.
    assert not (REFERENCE.parent / "caiso_dam_estimator.py").exists()
    assert not (REFERENCE.parent / "__init__.py").exists()
