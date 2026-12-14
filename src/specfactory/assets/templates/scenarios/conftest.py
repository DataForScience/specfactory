"""Hidden-exam harness for specfactory. Every scenario carries exactly one category marker:

    @pytest.mark.category("conservation")
    def test_population_is_conserved(): ...

The run writes a per-category pass/fail summary to $SCENARIO_REPORT (JSON). specfactory
shows agents ONLY that summary (category + count), never test names, text or output, so
the suite stays a fair exam. Keep this directory outside every repo the agents can read.
"""
import json
import os
from collections import defaultdict

import pytest

# Edit to match the properties your library must always satisfy.
CATEGORIES = {"correctness", "invariants", "edge_cases", "regression", "round_trip"}

# Fixed seeds for every stochastic check, so results are reproducible.
SEEDS = [11, 23, 37, 41, 53, 67, 79, 83, 97, 101]

_results: dict[str, dict[str, int]] = defaultdict(lambda: {"passed": 0, "failed": 0})


def pytest_configure(config):
    config.addinivalue_line("markers", "category(name): hidden-exam scenario category")


def pytest_collection_modifyitems(items):
    for item in items:
        marks = [m.args[0] for m in item.iter_markers("category")]
        if len(marks) != 1 or marks[0] not in CATEGORIES:
            raise pytest.UsageError(f"{item.nodeid}: needs exactly one known category marker")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if rep.when == "call" or (rep.when == "setup" and rep.failed):
        cat = item.get_closest_marker("category").args[0]
        _results[cat]["passed" if rep.passed else "failed"] += 1


def pytest_sessionfinish(session, exitstatus):
    path = os.environ.get("SCENARIO_REPORT")
    if path:
        with open(path, "w") as f:
            json.dump({"categories": _results, "exitstatus": int(exitstatus)}, f, indent=1)


def within_band(samples, target, n_se=4.0, floor=0.0):
    """Mean of `samples` lies within n_se standard errors (plus `floor`) of `target`."""
    import statistics
    m = statistics.fmean(samples)
    se = statistics.stdev(samples) / len(samples) ** 0.5
    return abs(m - target) <= n_se * se + floor
