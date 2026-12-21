import json
from pathlib import Path

from conftest import run_evolve, write_identity_dataset, write_locked_miniswe_seed, write_tb20_dataset

from evolve.config import operator_blocks, surface_lists


def test_hyperagents_recipe_initializes_broad_harbor_bundle(tmp_path: Path) -> None:
    workspace = tmp_path / "hyperagents-workspace"
    seed = write_locked_miniswe_seed(tmp_path / "miniswe-seed")
    dataset = write_tb20_dataset(tmp_path / "terminal-bench")
    result = run_evolve(
        "init",
        str(workspace),
        "--recipe",
        "hyperagents",
        "--seed",
        str(seed),
        "--dataset",
        str(dataset),
        env={"EVAL_STUB": "1", "EVOLVE_HOME": str(tmp_path / "evolve-home")},
    )
    assert result.returncode == 0, result.stderr
    assert surface_lists(workspace) == (["target/**", "operators/**"], [])
    config = (workspace / "evolve.yaml").read_text()
    assert "operator: hyperagents" in config
    assert "runner: harbor" in config
    assert "expose_gate_data: false" in config
    assert "agent: evolve.integrations.harbor.miniswe_task_file:InstalledMiniSweAgent" in config
    assert "editable_mutate_agent_source: operators/mutate_agent" in config
    assert "reasoning_effort: high" in config
    assert "editable_roots:" in config
    assert "- target" in config and "- operators" in config
    assert "agent_env" not in operator_blocks(workspace)["mutate"]["config"]
    assert json.loads((workspace / ".evolve-components.json").read_text())["integrations"] == [
        "evolve.integrations.harbor.miniswe_candidate",
        "evolve.integrations.harbor.miniswe_task_file",
    ]
    assert (workspace / "operators/mutate_agent/src/minisweagent/__init__.py").is_file()
    assert operator_blocks(workspace)["select"]["config"]["child_count_mode"] == "valid_parents"
    assert operator_blocks(workspace)["select"]["config"]["select_source"] == "latest_valid"
    assert operator_blocks(workspace)["rollout"]["operator"] == "harbor"
    assert operator_blocks(workspace)["rollout"]["config"]["budget_tasks"] == 50
    assert operator_blocks(workspace)["rollout"]["config"]["task_sampling"] == "head"
    assert (workspace / "evaluator/agent.env").read_text() == (
        "MINISWE_COST_LIMIT=3.0\nMINISWE_ENV_TIMEOUT=30\nMINISWE_MAX_OUTPUT_LIMIT=10000\n"
        "MINISWE_REASONING_EFFORT=high\nMINISWE_STEP_LIMIT=100\n"
    )
    manifest = json.loads((workspace / "evaluator/splits.json").read_text())
    assert {split: len(tasks) for split, tasks in manifest["tasks"].items()} == {
        "train": 50,
        "gate": 19,
        "sealed": 20,
    }
    assert "task_scope:" not in config
    assert "tasks_per_round: 19" in config
    assert "repetitions: 1" in config
    assert "n_concurrent: 10" in config
    prompt = (workspace / "operators/mutate.py").read_text()
    assert "Strongly prefer a substantive `target/**`" in prompt
    assert "operator-only proposal is allowed" in prompt
    assert "`operators/**` remains editable" in prompt
    assert "def _install_bundle(" in (workspace / "library/_shared/runners/harbor.py").read_text()


def test_hyperagents_codex_recipe_exposes_plugin_without_editable_mutate_agent(tmp_path: Path) -> None:
    workspace = tmp_path / "hyperagents-codex-workspace"
    dataset = write_tb20_dataset(tmp_path / "terminal-bench")

    result = run_evolve(
        "init",
        str(workspace),
        "--recipe",
        "hyperagents_codex",
        "--dataset",
        str(dataset),
        env={"EVAL_STUB": "1", "EVOLVE_HOME": str(tmp_path / "evolve-home")},
    )

    assert result.returncode == 0, result.stderr
    manifest = json.loads((workspace / "evaluator/splits.json").read_text())
    assert {split: len(tasks) for split, tasks in manifest["tasks"].items()} == {
        "train": 50,
        "gate": 19,
        "sealed": 20,
    }
    assert set(manifest["tasks"]["train"]).isdisjoint(manifest["tasks"]["gate"])
    assert set(manifest["tasks"]["train"]).isdisjoint(manifest["tasks"]["sealed"])
    assert set(manifest["tasks"]["gate"]).isdisjoint(manifest["tasks"]["sealed"])
    assert surface_lists(workspace) == (["target/**", "operators/**"], [])
    assert (workspace / "target/plugins/evolve-target/.codex-plugin/plugin.json").is_file()
    assert (workspace / "target/plugins/evolve-target/hooks/hooks.json").is_file()
    assert (workspace / "target/.agents/plugins/marketplace.json").is_file()
    mutate = operator_blocks(workspace)["mutate"]["config"]
    assert mutate["agent"] == "codex"
    assert mutate["editable_roots"] == ["target", "operators"]
    assert mutate["expose_gate_data"] is False
    assert "editable_mutate_agent_source" not in mutate
    assert not (workspace / "operators/mutate_agent").exists()
    assert operator_blocks(workspace)["rollout"]["operator"] == "harbor"
    assert operator_blocks(workspace)["rollout"]["config"]["budget_tasks"] == 50
    assert operator_blocks(workspace)["rollout"]["config"]["task_sampling"] == "head"
    assert operator_blocks(workspace)["select"]["config"]["child_count_mode"] == "valid_parents"
    assert operator_blocks(workspace)["select"]["config"]["select_source"] == "latest_valid"


def test_tb20_pinned_split_rejects_mismatched_dataset_membership(tmp_path: Path) -> None:
    workspace = tmp_path / "mismatched-workspace"
    wrong_dataset = write_identity_dataset(tmp_path / "wrong-89", count=89)

    result = run_evolve(
        "init",
        str(workspace),
        "--recipe",
        "hyperagents_codex",
        "--dataset",
        str(wrong_dataset),
        env={"EVAL_STUB": "1", "EVOLVE_HOME": str(tmp_path / "evolve-home")},
    )

    assert result.returncode != 0
    assert "differ from the pinned membership" in result.stderr
    assert not (workspace / "evolve.yaml").exists()
    assert not (workspace / ".git").exists()
