# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
from prometheus_client import CollectorRegistry

from github_runners_exporter.metrics import History


def test_a_new_series_waits_until_prometheus_has_seen_its_zero():
    now = [0.0]
    registry = CollectorRegistry()
    history = History(registry, lambda: now[0])
    labels = {"owner": "o", "repo": "r", "workflow": "w", "conclusion": "success"}

    def total():
        return registry.get_sample_value("github_workflow_runs_total", labels)

    history.run("o", "r", "w", "success")
    now[0] = 19
    history.flush()  # too soon: a poll that took long must not hide the zero
    assert total() == 0
    now[0] = 20
    history.flush()
    assert total() == 1
