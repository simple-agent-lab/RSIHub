"""Task identity and nested JSON strings shared by Harbor evidence producers and consumers."""

from __future__ import annotations

import json
import re
from typing import Any


def trajectory_matches_task(task: str, declared: Any) -> bool:
    """A named trajectory may add a Harbor trial ID to the expected task."""
    if declared is None:
        return True
    if not isinstance(declared, str):
        return False
    name = declared.strip()
    if name in {"", "unknown"}:
        return True
    expected = task.strip().rsplit("/", 1)[-1]
    leaf = name.rsplit("/", 1)[-1]
    if not expected:
        return False
    return leaf == expected or bool(re.fullmatch(re.escape(expected) + r"__[A-Za-z0-9_-]+", leaf))


def mismatched_trajectory_case(task: str, trial: str) -> dict[str, Any]:
    """Keep a diagnostic slot without exposing the foreign body, its path or a usable label."""
    return {
        "task_name": task,
        "trial_name": trial,
        "outcome": "incomplete",
        "reward": None,
        "exception": {"type": "TrajectoryTaskMismatch", "message": "Trajectory task differs from rollout task"},
        "execution": {"trajectory_available": False, "trajectory": {"format": "atif", "status": "invalid"}},
        "info": {"call_journal": []},
        "result_path": "",
    }


def json_string_forms(value: str) -> set[str]:
    """Include raw text, JSON string contents, and nested tool arguments in a JSON document."""
    forms = {value}
    level = forms
    for _ in range(2):
        level = {json.dumps(text, ensure_ascii=ascii_only)[1:-1] for text in level for ascii_only in (True, False)}
        forms.update(level)
    return forms
