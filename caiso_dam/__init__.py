"""The CAISO day-ahead price forecaster, one module per concern.

`caiso_dam_estimator.py` at the repository root is the entry point: production runs it as a script
with the repository root as the working directory, and `battery_sim.py`, `exp_bundle_value.py` and
the platform's `estimator_api.py` import names from it. It re-exports every function and constant
defined here. The modules import one another along a fixed graph and never import the root script;
docs/forecaster_package.md has the module map.
"""
