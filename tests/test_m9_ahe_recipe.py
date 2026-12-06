import json
from pathlib import Path

from conftest import run_evolve, write_locked_miniswe_seed, write_tb20_dataset

from evolve.config import operator_blocks, surface_lists
from evolve.operators import operator_timeout


def test_ahe_recipe_initializes_harbor_miniswe_composition(tmp_path: Path) -> None:
    workspace = tmp_path / "ahe-workspace"
    seed = write_locked_miniswe_seed(tmp_path / "miniswe-seed")
    result = run_evolve(
        "init",
        str(workspace),
        "--recipe",
        "ahe",
        "--dataset",
        str(write_tb20_dataset(tmp_path / "tasks")),
        "--seed",
        str(seed),
        env={"EVOLVE_HOME": str(tmp_path / "evolve-home")},
    )
    assert result.returncode == 0, result.stderr
    assert (workspace / "target/pyproject.toml").is_file()
    assert (workspace / "target/uv.lock").is_file()
    assert surface_lists(workspace) == (["target/**"], [])
    assert "source=library/rollout/harbor.py" in (workspace / "operators/rollout.py").read_text()
    assert "source=library/analyze/ahe.py" in (workspace / "operators/analyze.py").read_text()
    assert "source=library/mutate/ahe.py" in (workspace / "operators/mutate.py").read_text()
    assert "source=library/select/ahe_latest.py" in (workspace / "operators/select.py").read_text()
    assert "source=library/gate/ahe_artifact_valid.py" in (workspace / "operators/gate.py").read_text()
    for relative in (
        "library/_shared/runners/__init__.py",
        "library/_shared/runners/local.py",
        "library/_shared/runners/harbor.py",
        "library/mutate/_support/evidence.py",
    ):
        assert (workspace / relative).is_file(), relative
    assert (workspace / ".evolve/evolve/integrations/harbor/codex_candidate.py").is_file()
    assert (workspace / ".evolve/evolve/integrations/harbor/miniswe_candidate.py").is_file()
    assert (workspace / ".evolve/evolve/integrations/harbor/miniswe_task_file.py").is_file()
    assert not (workspace / "evolve_harbor_adapter").exists()
    assert not (workspace / "evolve_harbor_agent").exists()
    assert not (workspace / "library/mutate/_support/ahe_manifest.py").exists()
    assert json.loads((workspace / ".evolve-components.json").read_text())["integrations"] == [
        "evolve.integrations.harbor.miniswe_candidate",
    ]
    assert (workspace / "evaluator/agent.env").read_text() == (
        "MINISWE_COST_LIMIT=3.0\nMINISWE_ENV_TIMEOUT=30\nMINISWE_MAX_OUTPUT_LIMIT=10000\n"
        "MINISWE_REASONING_EFFORT=high\nMINISWE_STEP_LIMIT=100\n"
    )
    config = (workspace / "evolve.yaml").read_text()
    assert "operator: ahe" in config
    assert "runner: harbor" in config
    assert "expose_gate_data: false" in config
    assert "agent: codex" in config
    assert "reasoning_effort: xhigh" in config
    assert "editable_roots:" in config
    operators = operator_blocks(workspace)
    assert "agent_env" not in operators["mutate"]["config"]
    assert {name: operator_timeout(operators, name) for name in ("rollout", "analyze", "mutate")} == {
        "rollout": 43200,
        "analyze": 28800,
        "mutate": 3600,
    }
    assert operators["analyze"] == {
        "operator": "ahe",
        "timeout_s": 28800,
        "config": {
            "max_tasks": 50,
            "max_concurrent": 10,
            "timeout_per_task": 600.0,
            "retry_attempts": 1,
            "debugger_agent_kwargs": {"reasoning_effort": "high", "max_tokens": 64000},
            "field_limit": 2000,
            "history_source": "rollouts",
            "pass_threshold": 1.0,
            "synthesize_overview": True,
        },
    }
    assert "budget_usd" not in config
    assert "max_cases" not in config
    assert "  task_scope:" not in config
    assert "  tasks_per_round: 19" in config
    assert "  repetitions: 1" in config
    assert "  n_concurrent: 10" in config
    manifest = json.loads((workspace / "evaluator/splits.json").read_text())
    assert {split: len(tasks) for split, tasks in manifest["tasks"].items()} == {
        "train": 50,
        "gate": 19,
        "sealed": 20,
    }
