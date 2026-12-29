"""Records every test's outcome by node id, and can restrict a run to listed node ids."""

import json
import os

_results: dict[str, str] = {}
_messages: dict[str, str] = {}
_RANK = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}


def pytest_collection_modifyitems(config, items):
    only = os.environ.get("ARCOMPAT_ONLY")
    if not only:
        return
    with open(only) as f:
        keep = set(f.read().splitlines())
    config.hook.pytest_deselected(items=[i for i in items if i.nodeid not in keep])
    items[:] = [i for i in items if i.nodeid in keep]


def pytest_collectreport(report):
    if report.failed:
        _results[f"COLLECT {report.nodeid}"] = "error"
        _messages[f"COLLECT {report.nodeid}"] = str(report.longrepr)[-500:]


def pytest_runtest_logreport(report):
    # worst phase wins: a failing setup or teardown is an error
    if report.failed:
        outcome = "failed" if report.when == "call" else "error"
        crash = getattr(report.longrepr, "reprcrash", None)
        _messages.setdefault(
            report.nodeid, str(getattr(crash, "message", report.longrepr))[:500]
        )
    else:
        outcome = report.outcome  # passed or skipped (xfail counts as skipped)
    prev = _results.get(report.nodeid)
    if prev is None or _RANK[outcome] > _RANK[prev]:
        _results[report.nodeid] = outcome


def pytest_sessionfinish(session):
    if hasattr(session.config, "workerinput"):  # xdist worker; the controller writes
        return
    with open(os.environ["ARCOMPAT_OUT"], "w") as f:
        json.dump(
            {"outcomes": _results, "messages": _messages}, f, indent=0, sort_keys=True
        )
