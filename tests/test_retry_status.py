from __future__ import annotations

from pathlib import Path

from conftest import init_workspace

import evolve.driver as driver
from evolve.archive import append_event
from evolve.report import format_status


def test_force_retry_reaches_evaluator_after_terminal_failure(tmp_path: Path, monkeypatch) -> None:
    workspace, _evolve_home = init_workspace(tmp_path)
    append_event(
        workspace,
        workspace.name,
        {
            "genid": "1",
            "parent": "0",
            "tag": "gen/1",
            "mutated": [],
            "surface_violations": [],
        },
    )
    append_event(
        workspace,
        workspace.name,
        {
            "genid": "1",
            "status": "operator_failed",
            "failure_stage": "mutate",
            "reason": "operator mutate failed",
        },
    )
    calls: list[str] = []
    sentinel = object()

    def stamp(*_args, **_kwargs):
        calls.append("evaluation")
        return sentinel

    monkeypatch.setattr(driver, "_stamp_evaluation", stamp)

    assert driver.eval_child(workspace, "1") is None
    assert driver.eval_child(workspace, "1", force=True) is sentinel
    assert calls == ["evaluation"]


def test_status_exposes_latest_failure_stage(tmp_path: Path) -> None:
    workspace, _evolve_home = init_workspace(tmp_path)
    append_event(
        workspace,
        workspace.name,
        {
            "genid": "1",
            "parent": "0",
            "tag": "gen/1",
            "status": "operator_failed",
            "failure_stage": "rollout",
            "reason": "operator rollout failed",
        },
    )

    status = format_status(workspace)

    assert "latest.genid: 1" in status
    assert "latest.status: operator_failed" in status
    assert "latest.failure_stage: rollout" in status


def test_status_orders_fanout_generations_and_children_numerically(tmp_path: Path) -> None:
    workspace, _ = init_workspace(tmp_path)
    append_event(
        workspace,
        workspace.name,
        {"genid": "10-10", "status": "operator_failed", "failure_stage": "mutate"},
    )
    for genid in ("9-11", "10-9", "8"):
        append_event(workspace, workspace.name, {"genid": genid, "status": "complete"})

    fields = dict(line.split(": ", 1) for line in format_status(workspace).splitlines())
    assert fields["latest.genid"] == "10-10"
    assert fields["latest.status"] == "operator_failed"
    assert fields["latest.failure_stage"] == "mutate"


def test_status_counts_unparseable_child_ids_but_prefers_numeric_ids(tmp_path: Path) -> None:
    workspace, _ = init_workspace(tmp_path)
    append_event(workspace, workspace.name, {"genid": "0", "status": "complete"})
    append_event(workspace, workspace.name, {"genid": "1-²", "status": "no_proposal"})

    fields = dict(line.split(": ", 1) for line in format_status(workspace).splitlines())
    assert fields["status.no_proposal"] == "1"
    assert fields["latest.genid"] == "0"
