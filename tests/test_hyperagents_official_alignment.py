"""Tests for RSIHub alignment with official facebookresearch/HyperAgents (DGM-H, arXiv:2603.19461)."""

from __future__ import annotations

import importlib.util
import json
import math
import os
import random
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from conftest import git, init_fixture_workspace, rows_by_genid

from evolve.composition.catalog import OperatorLibraryError, resolve_operator, validate_operator_config
from evolve.driver import RunOptions
from evolve.driver import run as driver_run
from evolve.feedback import write_feedback_bundle
from evolve.frozen.interfaces import OperatorContext
from evolve.integrations.harbor import miniswe_task_file
from library._shared.runners import harbor as harbor_runner

ROOT = Path(__file__).resolve().parents[1]


def _load_module(rel_path: str, name: str):
    path = ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(root: Path, *args: str) -> None:
    result = subprocess.run(["git", "-C", str(root), *args], text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr


# 1. score_child_prop child_count_mode + schema contract


def test_score_child_prop_child_count_mode_all_vs_valid_parents_and_schema() -> None:
    module = _load_module("library/select/score_child_prop.py", "hyperagents_align_select")
    select_op = resolve_operator("select", "score_child_prop")

    # Default schema must NOT inject child_count_mode or select_source.
    normalized_default = validate_operator_config(select_op, {})
    assert normalized_default == {"seed": 0}
    assert "child_count_mode" not in normalized_default
    assert "select_source" not in normalized_default

    normalized_valid = validate_operator_config(
        select_op,
        {"child_count_mode": "valid_parents", "select_source": "latest_valid"},
    )
    assert normalized_valid == {
        "seed": 0,
        "child_count_mode": "valid_parents",
        "select_source": "latest_valid",
    }

    with pytest.raises(OperatorLibraryError, match="child_count_mode"):
        validate_operator_config(select_op, {"child_count_mode": "invalid"})
    with pytest.raises(OperatorLibraryError, match="select_source"):
        validate_operator_config(select_op, {"select_source": "oldest"})

    parents = [
        {"genid": "0", "parent": None, "score": 0.6, "valid_parent": True, "outcome": "benchmark_complete"},
        {"genid": "1", "parent": "0", "score": 0.6, "valid_parent": True, "outcome": "benchmark_complete"},
    ]
    rows = [
        *parents,
        *[
            {"genid": f"fail-{i}", "parent": "0", "status": "rejected_validation", "valid_parent": False}
            for i in range(7)
        ],
    ]

    weights_all = dict(module.selection_weights(parents, rows, child_count_mode="all"))
    weights_valid = dict(module.selection_weights(parents, rows, child_count_mode="valid_parents"))

    # Under "all", gen/0 has 8 children (1 valid + 7 failed) -> exp(-1) penalty.
    assert weights_all["0"] == pytest.approx(0.5 * math.exp(-((8 / 8) ** 3)))
    # Under "valid_parents", gen/0 only has 1 valid child -> exp(-(1/8)^3) penalty.
    assert weights_valid["0"] == pytest.approx(0.5 * math.exp(-((1 / 8) ** 3)))
    assert weights_valid["0"] > weights_all["0"]


# 2. driver._select_generation_parents: latest_valid vs best + automatic fallback


def _setup_select_source_workspace(
    tmp_path: Path,
    *,
    select_source: str | None,
    gen1_select_code: str,
) -> tuple[Path, Path]:
    workspace = tmp_path / "ws"
    evolve_home = tmp_path / "home"
    init_fixture_workspace(workspace, "hyperagents-smoke")
    if select_source is not None:
        cfg_path = workspace / "evolve.yaml"
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        loaded["operators"]["select"].setdefault("config", {})["select_source"] = select_source
        cfg_path.write_text(yaml.safe_dump(loaded, sort_keys=False), encoding="utf-8")
    failed_task = json.loads((workspace / "evaluator/splits.json").read_text(encoding="utf-8"))["tasks"]["gate"][0]
    (workspace / "operators/select.py").write_text(
        "from evolve.frozen import sdk\n"
        "from evolve.frozen.config import Config\n"
        "from evolve.frozen.interfaces import SelectOperator, SelectResult\n"
        "class BaseSelect(SelectOperator):\n"
        "    def pick(self, archive, ctx):\n"
        "        (ctx.run_dir / 'select-marker.txt').write_text('base-gen0\\n')\n"
        "        return SelectResult(parents=['0'])\n"
        "if __name__ == '__main__':\n"
        "    sdk.main(BaseSelect, config_schema=Config({}))\n",
        encoding="utf-8",
    )
    (workspace / "operators/mutate.py").write_text(
        "from evolve.frozen import sdk\n"
        "from evolve.frozen.config import Config\n"
        "from evolve.frozen.interfaces import MutateOperator, MutateResult\n"
        "class M(MutateOperator):\n"
        "    def mutate(self, checkout, observation, ctx):\n"
        "        agent = checkout / 'target' / 'agent.py'\n"
        f"        agent.write_text(agent.read_text() + f'\\n# gen {{ctx.genid}}\\n# FAIL {failed_task}\\n')\n"
        "        changed = ['target/agent.py']\n"
        "        if str(ctx.genid) == '1':\n"
        f"            (checkout / 'operators' / 'select.py').write_text({gen1_select_code!r})\n"
        "            changed.append('operators/select.py')\n"
        "        return MutateResult(changed=changed, notes=['test'], usage={'usd': 0})\n"
        "if __name__ == '__main__':\n"
        "    sdk.main(M, config_schema=Config({}))\n",
        encoding="utf-8",
    )
    git(workspace, "add", "-A")
    git(workspace, "commit", "-qm", "setup select source test")
    git(workspace, "tag", "-f", "gen/0")
    return workspace, evolve_home


def test_driver_select_source_latest_valid_activates_non_best_select_edit_while_best_ignores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gen1_select = (
        "from evolve.frozen import sdk\n"
        "from evolve.frozen.config import Config\n"
        "from evolve.frozen.interfaces import SelectOperator, SelectResult\n"
        "class EvolvedSelect(SelectOperator):\n"
        "    def pick(self, archive, ctx):\n"
        "        (ctx.run_dir / 'select-marker.txt').write_text('evolved-gen1\\n')\n"
        "        return SelectResult(parents=['1'])\n"
        "if __name__ == '__main__':\n"
        "    sdk.main(EvolvedSelect, config_schema=Config({}))\n"
    )

    # Default policy is latest_valid: even though gen/1 scores LOWER than gen/0, gen/2 executes gen/1's select.py.
    ws_latest, home_latest = _setup_select_source_workspace(
        tmp_path / "latest",
        select_source=None,
        gen1_select_code=gen1_select,
    )
    monkeypatch.setenv("EVAL_STUB", "1")
    monkeypatch.setenv("EVOLVE_HOME", str(home_latest))
    driver_run(RunOptions(workspace=ws_latest, max_generations=2, children_per_gen=1))

    rows_latest = rows_by_genid(ws_latest)
    assert rows_latest["1"]["score"] < rows_latest["0"]["score"]
    assert rows_latest["2"]["parent"] == "1"
    assert (ws_latest / "runs/gen-2/select/select-marker.txt").read_text(encoding="utf-8").strip() == "evolved-gen1"
    meta_latest = json.loads((ws_latest / "runs/gen-2/select/select-source.json").read_text(encoding="utf-8"))
    assert meta_latest["policy"] == "latest_valid"
    assert meta_latest["executed_tag"] == "gen/1"
    assert meta_latest["fallback_used"] is False

    # Explicit select_source=best sticks with gen/0's select.py.
    ws_best, home_best = _setup_select_source_workspace(
        tmp_path / "best",
        select_source="best",
        gen1_select_code=gen1_select,
    )
    monkeypatch.setenv("EVOLVE_HOME", str(home_best))
    driver_run(RunOptions(workspace=ws_best, max_generations=2, children_per_gen=1))

    rows_best = rows_by_genid(ws_best)
    assert rows_best["2"]["parent"] == "0"
    assert (ws_best / "runs/gen-2/select/select-marker.txt").read_text(encoding="utf-8").strip() == "base-gen0"
    meta_best = json.loads((ws_best / "runs/gen-2/select/select-source.json").read_text(encoding="utf-8"))
    assert meta_best["policy"] == "best"
    assert meta_best["executed_tag"] == "gen/0"


def test_driver_select_source_latest_valid_falls_back_cleanly_when_evolved_select_crashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crashing_select = "raise RuntimeError('broken evolved select')\n"
    ws, home = _setup_select_source_workspace(
        tmp_path / "fallback",
        select_source="latest_valid",
        gen1_select_code=crashing_select,
    )
    monkeypatch.setenv("EVAL_STUB", "1")
    monkeypatch.setenv("EVOLVE_HOME", str(home))
    driver_run(RunOptions(workspace=ws, max_generations=2, children_per_gen=1))

    rows = rows_by_genid(ws)
    assert rows["2"]["status"] == "complete"
    assert rows["2"]["parent"] == "0"
    meta = json.loads((ws / "runs/gen-2/select/select-source.json").read_text(encoding="utf-8"))
    assert meta["requested_tag"] == "gen/1"
    assert meta["executed_tag"] == "gen/0"
    assert meta["fallback_used"] is True
    assert len(meta["fallback_errors"]) == 1
    assert meta["fallback_errors"][0]["tag"] == "gen/1"


# 3. Sanitized archive-summary.json & cross-branch history-diffs/ + prompt links


def test_feedback_bundle_emits_sanitized_archive_summary_and_cross_branch_history_diffs(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "evolve.yaml").write_text(
        "experiment:\n  id: hyper\n  max_generations: 5\n"
        "surface:\n  include: [target/**, operators/**]\n  exclude: []\n"
        "evaluator:\n  engine: harbor\n  dataset: test\n",
        encoding="utf-8",
    )
    (workspace / "target").mkdir()
    (workspace / "target/agent.py").write_text("VALUE = 0\n", encoding="utf-8")
    _git(workspace, "init", "-q")
    _git(workspace, "config", "user.name", "test")
    _git(workspace, "config", "user.email", "test@example.invalid")
    _git(workspace, "add", ".")
    _git(workspace, "commit", "-qm", "gen0")
    _git(workspace, "tag", "gen/0")

    (workspace / "target/agent.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(workspace, "add", "target/agent.py")
    _git(workspace, "commit", "-qm", "gen1")
    _git(workspace, "tag", "gen/1")

    # Rejected gen/2 has no git tag, only runs/gen-2/mutate/patch.diff
    gen2_mutate = workspace / "runs/gen-2/mutate"
    gen2_mutate.mkdir(parents=True)
    (gen2_mutate / "patch.diff").write_text(
        "diff --git a/target/agent.py b/target/agent.py\n+VALUE = 2\n",
        encoding="utf-8",
    )

    archive_rows = [
        {"genid": "0", "parent": None, "tag": "gen/0", "status": "complete", "valid_parent": True, "score": 0.5},
        {
            "genid": "0",
            "purpose": "anchor",
            "kind": "anchor",
            "task_set_hash": "sealed-hash",
            "status": "complete",
            "score": 0.99,
            "task_set_members": ["secret-sealed-task"],
        },
        {
            "genid": "1",
            "parent": "0",
            "tag": "gen/1",
            "status": "complete",
            "valid_parent": True,
            "score": 0.7,
            "mutated": ["target/agent.py"],
            "trials": [{"task_id": "private-gate-task", "reward": 1.0}],
            "experience_record": "runs/gen-1/record/experience.json",
        },
        {
            "genid": "2",
            "parent": "1",
            "tag": "gen/2",
            "status": "rejected_validation",
            "valid_parent": False,
            "score": None,
            "mutated": ["target/agent.py"],
            "reason": "compile failed",
        },
    ]
    (workspace / "archive.jsonl").write_text(
        "\n".join(json.dumps(r) for r in archive_rows) + "\n",
        encoding="utf-8",
    )

    run_dir = workspace / "runs/gen-3"
    manifest = write_feedback_bundle(workspace=workspace, run_dir=run_dir)
    feedback = run_dir / "feedback"

    assert "feedback/archive-summary.json" in manifest
    assert "feedback/history-diffs/index.json" in manifest
    assert "feedback/history-diffs/gen-1.diff" in manifest
    assert "feedback/history-diffs/gen-2.diff" in manifest

    summary = json.loads((feedback / "archive-summary.json").read_text(encoding="utf-8"))
    summary_text = json.dumps(summary)
    assert "secret-sealed-task" not in summary_text
    assert "private-gate-task" not in summary_text
    assert [row["genid"] for row in summary] == ["0", "1", "2"]
    assert summary[1]["diff"] == "history-diffs/gen-1.diff"
    assert summary[2]["diff"] == "history-diffs/gen-2.diff"

    diff_index = json.loads((feedback / "history-diffs/index.json").read_text(encoding="utf-8"))
    assert [item["genid"] for item in diff_index] == ["1", "2"]
    assert "+VALUE = 1" in (feedback / "history-diffs/gen-1.diff").read_text(encoding="utf-8")
    assert "+VALUE = 2" in (feedback / "history-diffs/gen-2.diff").read_text(encoding="utf-8")

    index_md = (feedback / "index.md").read_text(encoding="utf-8")
    assert "[archive summary](archive-summary.json)" in index_md
    assert "[historical branch diffs](history-diffs/index.json)" in index_md


def test_hyperagents_prompt_respects_expose_gate_data_and_editable_mutate_agent_source(tmp_path: Path) -> None:
    module = _load_module("library/mutate/hyperagents.py", "hyperagents_align_mutate")
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True)
    checkout = tmp_path / "checkout"
    run_dir = workspace / "runs/gen-1"
    (workspace / "evolve.yaml").write_text(
        "experiment:\n  id: test\n  max_generations: 5\n"
        "surface:\n  include: [target/**, operators/**]\n  exclude: []\n"
        "evaluator:\n  engine: harbor\n  dataset: test\n",
        encoding="utf-8",
    )
    (checkout / "target").mkdir(parents=True)
    (checkout / "operators/mutate_agent/src/minisweagent").mkdir(parents=True)
    (checkout / "evolve.yaml").write_text((workspace / "evolve.yaml").read_text(encoding="utf-8"), encoding="utf-8")

    # 1. expose_gate_data=False, Codex (no editable_mutate_agent_source)
    ctx_codex = OperatorContext(
        workspace,
        checkout,
        run_dir,
        "1",
        "0",
        None,
        1,
        {"runner": "harbor", "expose_gate_data": False},
        random.Random(0),
    )
    prompt_codex = module.build_prompt(checkout, "", ctx_codex)
    assert "Archive: /app/task/workspace/runs/gen-1/feedback/archive-summary.json" in prompt_codex
    assert "Historical branch diffs: /app/task/workspace/runs/gen-1/feedback/history-diffs" in prompt_codex
    assert "Self-editable mutate agent runtime:" not in prompt_codex

    # 2. expose_gate_data=True -> points directly to archive.jsonl
    ctx_exposed = OperatorContext(
        workspace,
        checkout,
        run_dir,
        "1",
        "0",
        None,
        1,
        {"runner": "harbor", "expose_gate_data": True},
        random.Random(0),
    )
    prompt_exposed = module.build_prompt(checkout, "", ctx_exposed)
    assert "Archive: /app/task/workspace/archive.jsonl" in prompt_exposed

    # 3. editable_mutate_agent_source=operators/mutate_agent -> announced in prompt
    ctx_mswe = OperatorContext(
        workspace,
        checkout,
        run_dir,
        "1",
        "0",
        None,
        1,
        {"runner": "harbor", "expose_gate_data": False, "editable_mutate_agent_source": "operators/mutate_agent"},
        random.Random(0),
    )
    prompt_mswe = module.build_prompt(checkout, "", ctx_mswe)
    assert "Self-editable mutate agent runtime: `operators/mutate_agent/`" in prompt_mswe


# 4. validate/hyperagents.py compiles ALL operators/**/*.py + target/**/*.py


@pytest.mark.parametrize(
    "broken_relative",
    [
        "operators/select.py",
        "operators/analyze.py",
        "operators/mutate_agent/src/minisweagent/agents/default.py",
    ],
)
def test_hyperagents_validator_catches_syntax_errors_across_all_operators(tmp_path: Path, broken_relative: str) -> None:
    module = _load_module("library/validate/hyperagents.py", "hyperagents_align_validate")
    checkout = tmp_path / "checkout"
    run_dir = checkout / "runs/gen-1"
    (checkout / "operators/mutate_agent/src/minisweagent/agents").mkdir(parents=True)
    (checkout / "target").mkdir(parents=True)
    (checkout / "operators/mutate.py").write_text("OK = True\n", encoding="utf-8")
    (checkout / "operators/select.py").write_text("OK = True\n", encoding="utf-8")
    (checkout / "operators/analyze.py").write_text("OK = True\n", encoding="utf-8")
    (checkout / "operators/mutate_agent/src/minisweagent/agents/default.py").write_text("OK = True\n", encoding="utf-8")
    (checkout / "target/agent.py").write_text("OK = True\n", encoding="utf-8")

    ctx = OperatorContext(checkout, checkout, run_dir, "1", "0", None, 1, {}, random.Random(0))
    ok = module.HyperAgentsValidate().validate(checkout, ctx)
    assert ok.accept is True
    log_text = (run_dir / "validate/compile.log").read_text(encoding="utf-8")
    assert "PASS operators/select.py" in log_text
    assert "PASS operators/mutate_agent/src/minisweagent/agents/default.py" in log_text

    # Break one operator file and verify validator rejects it.
    (checkout / broken_relative).write_text("def broken(:\n", encoding="utf-8")
    bad = module.HyperAgentsValidate().validate(checkout, ctx)
    assert bad.accept is False
    assert bad.reason == f"compile failed for {broken_relative}"
    assert f"FAIL {broken_relative}" in (run_dir / "validate/compile.log").read_text(encoding="utf-8")


# 5. editable_mutate_agent_source resolution, harbor env injection, and isolated snapshot loading


def test_resolve_editable_mutate_agent_source_modes_and_harbor_env_injection(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / "target/src/minisweagent").mkdir(parents=True)
    (checkout / "operators/mutate_agent/src/minisweagent").mkdir(parents=True)

    # Unset -> None (Codex and non-editable recipes)
    assert harbor_runner.resolve_editable_mutate_agent_source(checkout, {}) is None
    # Explicit modes
    assert (
        harbor_runner.resolve_editable_mutate_agent_source(checkout, {"editable_mutate_agent_source": "target"})
        == "target"
    )
    assert (
        harbor_runner.resolve_editable_mutate_agent_source(
            checkout, {"editable_mutate_agent_source": "operators/mutate_agent"}
        )
        == "operators/mutate_agent"
    )
    # Auto prefers operators/mutate_agent when present, falls back to target when absent
    assert (
        harbor_runner.resolve_editable_mutate_agent_source(checkout, {"editable_mutate_agent_source": "auto"})
        == "operators/mutate_agent"
    )

    checkout_target_only = tmp_path / "target_only"
    (checkout_target_only / "target/src/minisweagent").mkdir(parents=True)
    assert (
        harbor_runner.resolve_editable_mutate_agent_source(
            checkout_target_only, {"editable_mutate_agent_source": "auto"}
        )
        == "target"
    )

    # Security & error checks
    with pytest.raises(ValueError, match="checkout-relative"):
        harbor_runner.resolve_editable_mutate_agent_source(checkout, {"editable_mutate_agent_source": "../outside"})
    with pytest.raises(ValueError, match="does not exist"):
        harbor_runner.resolve_editable_mutate_agent_source(
            checkout, {"editable_mutate_agent_source": "operators/missing"}
        )

    # Harbor _build_command injects EVOLVE_EDITABLE_MUTATE_AGENT_SOURCE for BOTH InstalledMiniSweAgent and generic agents
    bundle = SimpleNamespace(task_root=tmp_path / "task")
    bundle.task_root.mkdir()
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("Edit carefully.\n", encoding="utf-8")
    jobs_root = tmp_path / "jobs"
    tasks_dir = tmp_path / "tasks"

    mswe_cfg: dict[str, Any] = {
        "agent": "evolve.integrations.harbor.miniswe_task_file:InstalledMiniSweAgent",
        "editable_mutate_agent_source": "operators/mutate_agent",
        "model": "openai/gpt-5.4",
    }
    harbor_runner._build_command(
        ["harbor"], bundle, prompt_path, jobs_root, tasks_dir, "job-mswe", mswe_cfg, 300.0, checkout=checkout
    )
    exec_cfg = json.loads((prompt_path.parent / "exec-config.json").read_text(encoding="utf-8"))
    assert (
        exec_cfg["map"]["job"]["agents"][0]["env"]["EVOLVE_EDITABLE_MUTATE_AGENT_SOURCE"]
        == "/app/task/workspace/operators/mutate_agent"
    )

    generic_cfg: dict[str, Any] = {
        "agent": "custom.pkg:EditableMutateAgent",
        "editable_mutate_agent_source": "operators/mutate_agent",
    }
    generic_cmd = harbor_runner._build_command(
        ["harbor"], bundle, prompt_path, jobs_root, tasks_dir, "job-custom", generic_cfg, 300.0, checkout=checkout
    )
    assert "EVOLVE_EDITABLE_MUTATE_AGENT_SOURCE=/app/task/workspace/operators/mutate_agent" in generic_cmd

    codex_cfg: dict[str, Any] = {"agent": "codex"}
    codex_cmd = harbor_runner._build_command(
        ["harbor"], bundle, prompt_path, jobs_root, tasks_dir, "job-codex", codex_cfg, 300.0, checkout=checkout
    )
    assert not any("EVOLVE_EDITABLE_MUTATE_AGENT_SOURCE=" in arg for arg in codex_cmd)


def test_miniswe_shim_loads_isolated_snapshot_of_editable_mutate_agent_source(tmp_path: Path) -> None:
    shim_file = tmp_path / "shim.py"
    shim_file.write_text(miniswe_task_file._SHIM, encoding="utf-8")
    task_file = tmp_path / "task.md"
    task_file.write_text("improve target", encoding="utf-8")

    # Evolved minisweagent source tree under operators/mutate_agent/src/minisweagent
    source_root = tmp_path / "workspace/operators/mutate_agent"
    pkg = source_root / "src/minisweagent"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("MARKER = 'evolved-v1'\n", encoding="utf-8")

    # Fake CLI entrypoint that imports minisweagent, mutates the workspace file mid-run, and re-checks snapshot isolation.
    entrypoint = tmp_path / "fake-mini-swe-agent.py"
    entrypoint.write_text(
        "import importlib, json, sys\n"
        "from pathlib import Path\n"
        "import minisweagent\n"
        f"Path({str(pkg / '__init__.py')!r}).write_text(\"MARKER = 'mutated-mid-run'\\n\")\n"
        "importlib.reload(minisweagent)\n"
        "print(json.dumps({'marker': minisweagent.MARKER, 'file': minisweagent.__file__, 'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )

    snapshot_dir = tmp_path / "snapshot"
    env = {
        **os.environ,
        "EVOLVE_EDITABLE_MUTATE_AGENT_SOURCE": str(source_root),
        "EVOLVE_EDITABLE_MUTATE_AGENT_SNAPSHOT_DIR": str(snapshot_dir),
    }
    proc = subprocess.run(
        [sys.executable, str(shim_file), str(entrypoint), f"--task-file={task_file}"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout.strip())
    # Loaded from isolated snapshot, NOT directly from workspace (mid-run edit did not affect live process)
    assert payload["marker"] == "evolved-v1"
    assert str(snapshot_dir) in payload["file"]
    assert payload["argv"] == ["--task=improve target"]
    # Workspace file now has next-generation code ready for the next run
    assert "mutated-mid-run" in (pkg / "__init__.py").read_text(encoding="utf-8")
