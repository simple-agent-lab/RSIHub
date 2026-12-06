"""Comprehensive tests for official GEPA alignment across all four dimensions:

1. Minibatch epoch_shuffle sampling & persistent cursor
2. Minibatch validation with agent_error_as_zero & paired_valid coverage
3. skip_perfect_score auto-resampling & zero-LLM mutation short-circuit
4. Single-component scope enforcement (file/dir & YAML fields) + Pareto merge lifecycle
"""

from __future__ import annotations

import importlib.util
import json
import random
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from conftest import run_evolve

from evolve.composition.catalog import resolve_operator, validate_operator_config
from evolve.frozen.interfaces import ArchiveView, OperatorContext, RolloutResult
from library._methods_shared.gepa import (
    apply_component_merge,
    dump_yaml_clean,
    normalize_components,
    parse_component_spec,
)
from library._shared.harbor.execution import _resolve_epoch_batch_index, _select_epoch_shuffle_tasks

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, relative: str):
    path = ROOT / relative
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], text=True, capture_output=True)
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout.strip()


def _init_git_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "test")
    _git(root, "config", "user.email", "test@example.invalid")


def _commit_and_tag(root: Path, message: str, tag: str) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)
    _git(root, "tag", tag)


def _sample_mini_yaml(
    *,
    system_template: str = "You are a helpful assistant.\n",
    instance_template: str = "Solve this task:\n{{task}}\n",
    observation_template: str = "returncode={{ output.returncode }}\n",
    format_error_template: str = "Error:\n{{error}}\n",
) -> str:
    return dump_yaml_clean(
        {
            "agent": {
                "system_template": system_template,
                "instance_template": instance_template,
                "step_limit": 0,
                "cost_limit": 3.0,
            },
            "environment": {"env": {"PAGER": "cat"}},
            "model": {
                "observation_template": observation_template,
                "format_error_template": format_error_template,
            },
        }
    )


def _row(
    genid: str,
    score: float,
    rewards: dict[str, float],
    *,
    parent: str | None = None,
    gepa: dict | None = None,
) -> dict:
    payload: dict = {
        "genid": genid,
        "parent": parent,
        "score": score,
        "task_vector": {
            "schema_version": 1,
            "tasks": {
                task_id: {"trials": [{"trial": 0, "status": "benchmark_complete", "reward": reward}]}
                for task_id, reward in rewards.items()
            },
        },
    }
    if gepa is not None:
        payload["gepa"] = gepa
    return payload


class _FakeArchive(ArchiveView):
    def __init__(self, workspace: Path, rows: list[dict], valid: list[dict] | None = None):
        super().__init__(workspace)
        self._rows = rows
        self._valid = rows if valid is None else valid

    def rows(self) -> list[dict]:
        return list(self._rows)

    def valid_parents(self) -> list[dict]:
        return list(self._valid)


# ---------------------------------------------------------------------------
# Dimension 1: epoch_shuffle & persistent cursor
# ---------------------------------------------------------------------------


def test_epoch_shuffle_covers_full_train_without_within_epoch_duplicates() -> None:
    all_train = [f"task-{i:02d}" for i in range(46)]
    first_nine = [_select_epoch_shuffle_tasks(all_train, 5, seed=0, batch_index=i) for i in range(9)]
    flattened = [name for batch in first_nine for name in batch]
    assert len(flattened) == 45
    assert len(set(flattened)) == 45  # zero overlap within first 9 batches of epoch 0

    remaining = set(all_train) - set(flattened)
    assert len(remaining) == 1
    wrap_batch = _select_epoch_shuffle_tasks(all_train, 5, seed=0, batch_index=9)
    assert len(wrap_batch) == 5
    assert len(set(wrap_batch)) == 5  # no duplicate even across epoch boundary
    assert wrap_batch[0] == next(iter(remaining))

    epoch_0_full = _select_epoch_shuffle_tasks(all_train, 46, seed=0, batch_index=0)
    epoch_1_full = _select_epoch_shuffle_tasks(all_train, 46, seed=0, batch_index=1)
    assert set(epoch_0_full) == set(epoch_1_full) == set(all_train)
    assert epoch_0_full != epoch_1_full


def test_epoch_cursor_advances_across_generations_and_resamples(tmp_path: Path) -> None:
    jobs_root = tmp_path / "jobs"
    assert _resolve_epoch_batch_index(jobs_root, "1", 0) == 0
    assert _resolve_epoch_batch_index(jobs_root, "1", 1) == 1
    assert _resolve_epoch_batch_index(jobs_root, "1", 2) == 2
    # Idempotent re-entry for gen 1
    assert _resolve_epoch_batch_index(jobs_root, "1", 0) == 0
    # Gen 2 continues strictly after gen 1's resamples
    assert _resolve_epoch_batch_index(jobs_root, "2", 0) == 3
    assert _resolve_epoch_batch_index(jobs_root, "3", 0) == 4


# ---------------------------------------------------------------------------
# Dimension 2: agent_error_as_zero & paired_valid coverage
# ---------------------------------------------------------------------------


def test_minibatch_validate_agent_error_as_zero_and_paired_valid_accepts(tmp_path: Path, monkeypatch) -> None:
    module = _load_module("gepa_val_paired", "library/validate/minibatch_improvement.py")
    ctx = OperatorContext(
        workspace=tmp_path,
        checkout=tmp_path,
        run_dir=tmp_path / "runs/gen-1",
        genid="1",
        parent="0",
        round=None,
        fan_out=1,
        config={
            "criterion": "strict",
            "agent_error_as_zero": True,
            "incomplete_policy": "paired_valid",
            "min_valid_coverage": 0.5,
            "n_concurrent": 5,
        },
        rng=random.Random(0),
    )
    parent_cases = [
        {"task_name": "t1", "outcome": "agent_error", "reward": None},  # AgentTimeoutError -> 0.0
        {"task_name": "t2", "outcome": "passed", "reward": 1.0},
        {"task_name": "t3", "outcome": "failed", "reward": 0.0},
        {"task_name": "t4", "outcome": "passed", "reward": 1.0},
        {"task_name": "t5", "outcome": "infra_error", "reward": None},  # VerifierTimeoutError -> excluded
    ]
    parent_path = ctx.run_dir / "rollout/cases.json"
    parent_path.parent.mkdir(parents=True)
    parent_path.write_text(json.dumps(parent_cases))

    class FakeRollout:
        def rollout(self, _checkout, child_ctx):
            root = child_ctx.run_dir / "rollout"
            root.mkdir(parents=True)
            root.joinpath("cases.json").write_text(
                json.dumps(
                    [
                        {"task_name": "t1", "outcome": "passed", "reward": 1.0},
                        {"task_name": "t2", "outcome": "passed", "reward": 1.0},
                        {"task_name": "t3", "outcome": "failed", "reward": 0.0},
                        {"task_name": "t4", "outcome": "passed", "reward": 1.0},
                        {"task_name": "t5", "outcome": "passed", "reward": 1.0},
                    ]
                )
            )
            root.joinpath("harbor.log").write_text("ok\n")
            return RolloutResult(summary={"infra_errors": 0}, artifacts=["rollout/cases.json"])

    monkeypatch.setattr(module, "HarborRollout", FakeRollout)
    result = module.MinibatchImprovementValidate().validate(tmp_path, ctx)

    comparison = json.loads((ctx.run_dir / "validate/comparison.json").read_text())
    assert result.accept is True
    assert comparison["shared_valid_tasks"] == ["t1", "t2", "t3", "t4"]
    assert comparison["valid_coverage"] == 0.8
    assert comparison["parent_total"] == 2.0  # t1(0) + t2(1) + t3(0) + t4(1)
    assert comparison["child_total"] == 3.0  # t1(1) + t2(1) + t3(0) + t4(1)
    assert comparison["delta"] == 1.0
    assert comparison["parent_agent_error_cases"] == ["t1"]


def test_minibatch_validate_paired_valid_prevents_parent_infra_false_positive_and_low_coverage(
    tmp_path: Path, monkeypatch
) -> None:
    module = _load_module("gepa_val_paired_guard", "library/validate/minibatch_improvement.py")

    # Case A: Parent has infra_error on t1 while both pass t2..t5 -> delta must be 0 (not +1!)
    ctx_a = OperatorContext(
        workspace=tmp_path,
        checkout=tmp_path,
        run_dir=tmp_path / "runs/gen-1",
        genid="1",
        parent="0",
        round=None,
        fan_out=1,
        config={"criterion": "strict", "agent_error_as_zero": True, "incomplete_policy": "paired_valid"},
        rng=random.Random(0),
    )
    (ctx_a.run_dir / "rollout").mkdir(parents=True)
    (ctx_a.run_dir / "rollout/cases.json").write_text(
        json.dumps(
            [
                {"task_name": "t1", "outcome": "infra_error", "reward": None},
                {"task_name": "t2", "outcome": "passed", "reward": 1.0},
                {"task_name": "t3", "outcome": "passed", "reward": 1.0},
            ]
        )
    )

    class FakeRolloutA:
        def rollout(self, _checkout, child_ctx):
            root = child_ctx.run_dir / "rollout"
            root.mkdir(parents=True)
            root.joinpath("cases.json").write_text(
                json.dumps(
                    [
                        {"task_name": "t1", "outcome": "passed", "reward": 1.0},
                        {"task_name": "t2", "outcome": "passed", "reward": 1.0},
                        {"task_name": "t3", "outcome": "passed", "reward": 1.0},
                    ]
                )
            )
            root.joinpath("harbor.log").write_text("ok\n")
            return RolloutResult(summary={}, artifacts=["rollout/cases.json"])

    monkeypatch.setattr(module, "HarborRollout", FakeRolloutA)
    res_a = module.MinibatchImprovementValidate().validate(tmp_path, ctx_a)
    comp_a = json.loads((ctx_a.run_dir / "validate/comparison.json").read_text())
    assert res_a.accept is False
    assert comp_a["comparison_complete"] is True
    assert comp_a["delta"] == 0.0

    # Case B: Coverage < 0.5 (2/5 valid) must reject even if child won on those 2
    ctx_b = OperatorContext(
        workspace=tmp_path,
        checkout=tmp_path,
        run_dir=tmp_path / "runs/gen-2",
        genid="2",
        parent="0",
        round=None,
        fan_out=1,
        config={
            "criterion": "strict",
            "agent_error_as_zero": True,
            "incomplete_policy": "paired_valid",
            "min_valid_coverage": 0.5,
        },
        rng=random.Random(0),
    )
    (ctx_b.run_dir / "rollout").mkdir(parents=True)
    (ctx_b.run_dir / "rollout/cases.json").write_text(
        json.dumps(
            [
                {"task_name": "t1", "outcome": "failed", "reward": 0.0},
                {"task_name": "t2", "outcome": "failed", "reward": 0.0},
                {"task_name": "t3", "outcome": "infra_error", "reward": None},
                {"task_name": "t4", "outcome": "infra_error", "reward": None},
                {"task_name": "t5", "outcome": "incomplete", "reward": None},
            ]
        )
    )

    class FakeRolloutB:
        def rollout(self, _checkout, child_ctx):
            root = child_ctx.run_dir / "rollout"
            root.mkdir(parents=True)
            root.joinpath("cases.json").write_text(
                json.dumps(
                    [
                        {"task_name": "t1", "outcome": "passed", "reward": 1.0},
                        {"task_name": "t2", "outcome": "passed", "reward": 1.0},
                        {"task_name": "t3", "outcome": "passed", "reward": 1.0},
                        {"task_name": "t4", "outcome": "passed", "reward": 1.0},
                        {"task_name": "t5", "outcome": "passed", "reward": 1.0},
                    ]
                )
            )
            root.joinpath("harbor.log").write_text("ok\n")
            return RolloutResult(summary={}, artifacts=["rollout/cases.json"])

    monkeypatch.setattr(module, "HarborRollout", FakeRolloutB)
    res_b = module.MinibatchImprovementValidate().validate(tmp_path, ctx_b)
    comp_b = json.loads((ctx_b.run_dir / "validate/comparison.json").read_text())
    assert res_b.accept is False
    assert comp_b["comparison_complete"] is False
    assert comp_b["valid_coverage"] == 0.4


# ---------------------------------------------------------------------------
# Dimension 3: skip_perfect_score auto-resampling & zero-LLM short-circuit
# ---------------------------------------------------------------------------


def _setup_fake_harbor_workspace(tmp_path: Path, n_tasks: int = 15) -> tuple[Path, Path]:
    from evolve.splits import build_manifest

    workspace = tmp_path / "ws"
    checkout = tmp_path / "checkout"
    tasks_dir = tmp_path / "dataset"
    tasks_dir.mkdir(parents=True)
    task_names = [f"task-{i:02d}" for i in range(n_tasks)]
    for name in task_names:
        task_root = tasks_dir / name
        task_root.mkdir()
        (task_root / "task.toml").write_text('version = "1.0"\n', encoding="utf-8")
        (task_root / "instruction.md").write_text(f"Solve {name}\n", encoding="utf-8")
    eval_dir = checkout / "evaluator"
    eval_dir.mkdir(parents=True)
    (eval_dir / "eval.env").write_text(
        f"EVOLVE_HARBOR_TASKS={tasks_dir}\nEVOLVE_HARBOR_AGENT=fake.agent:Agent\n",
        encoding="utf-8",
    )
    manifest = build_manifest(
        str(tasks_dir),
        {"counts": {"train": n_tasks, "gate": 0, "sealed": 0}, "seed": 0},
        base_dir=tmp_path,
        sampling="static",
        gate_limit=0,
    )
    (eval_dir / "splits.json").write_text(json.dumps(manifest), encoding="utf-8")
    (checkout / "target").mkdir(parents=True)
    workspace.mkdir(parents=True)
    return workspace, checkout


def test_harbor_rollout_resamples_perfect_batch_until_non_perfect(tmp_path: Path, monkeypatch) -> None:
    import library._shared.harbor.rollout as rollout_mod

    workspace, checkout = _setup_fake_harbor_workspace(tmp_path, n_tasks=15)
    seen_batches: list[list[str]] = []

    monkeypatch.setattr(rollout_mod, "uv_run", lambda _ws, _bin: (["harbor"], {}))
    monkeypatch.setattr(rollout_mod, "resolve_mounts", lambda *_a, **_kw: [])
    monkeypatch.setattr(rollout_mod, "write_mount_plan", lambda *_a, **_kw: None)
    monkeypatch.setattr(rollout_mod, "write_compose_plan", lambda *_a, **_kw: [])
    monkeypatch.setattr(rollout_mod, "candidate_runtime_config", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        rollout_mod,
        "_run_harbor",
        lambda cmd, _co, log, _env, **_kw: (log.parent.mkdir(parents=True, exist_ok=True), log.write_text("ok\n"), 0)[
            2
        ],
    )

    def fake_collect(jobs_dir: Path, **_kw):
        # Attempt 0 -> all passed; Attempt 1 -> 1 failure
        is_resample = "resample-1" in jobs_dir.name
        # Extract the exact batch from cursor order
        batch = seen_batches[-1]
        return [
            {
                "task_name": name,
                "trial_name": f"{name}-0",
                "outcome": "failed" if (is_resample and idx == 0) else "passed",
                "reward": 0.0 if (is_resample and idx == 0) else 1.0,
            }
            for idx, name in enumerate(batch)
        ]

    orig_select = rollout_mod._select_train_tasks

    def spy_select(*args, **kwargs):
        chosen = orig_select(*args, **kwargs)
        seen_batches.append(list(chosen))
        return chosen

    monkeypatch.setattr(rollout_mod, "_select_train_tasks", spy_select)
    monkeypatch.setattr(rollout_mod, "collect_cases", fake_collect)

    ctx = OperatorContext(
        workspace=workspace,
        checkout=checkout,
        run_dir=workspace / "runs/gen-1",
        genid="1",
        parent="0",
        round=None,
        fan_out=1,
        config={
            "budget_tasks": 5,
            "task_sampling": "epoch_shuffle",
            "skip_perfect_score": True,
            "perfect_score": 1.0,
            "max_perfect_resamples": 3,
            "seed": 0,
        },
        rng=random.Random(0),
    )

    result = rollout_mod.HarborRollout().rollout(checkout, ctx)
    assert len(seen_batches) == 2
    assert set(seen_batches[0]).isdisjoint(set(seen_batches[1]))
    assert result.summary["all_perfect"] is False
    assert result.summary["skip_mutation"] is False
    assert result.summary["resample_attempts"] == 1
    assert result.summary["failed"] == 1
    active_cases = json.loads((ctx.run_dir / "rollout/cases.json").read_text())
    assert [c["task_name"] for c in active_cases] == seen_batches[1]
    resamples = json.loads((ctx.run_dir / "rollout/resamples.json").read_text())
    assert len(resamples) == 2
    assert resamples[0]["all_perfect"] is True
    assert resamples[1]["all_perfect"] is False


def test_harbor_rollout_exhausted_perfect_short_circuits_analyze_and_mutate(tmp_path: Path, monkeypatch) -> None:
    import library._shared.harbor.rollout as rollout_mod

    workspace, checkout = _setup_fake_harbor_workspace(tmp_path, n_tasks=20)
    seen_batches: list[list[str]] = []

    monkeypatch.setattr(rollout_mod, "uv_run", lambda _ws, _bin: (["harbor"], {}))
    monkeypatch.setattr(rollout_mod, "resolve_mounts", lambda *_a, **_kw: [])
    monkeypatch.setattr(rollout_mod, "write_mount_plan", lambda *_a, **_kw: None)
    monkeypatch.setattr(rollout_mod, "write_compose_plan", lambda *_a, **_kw: [])
    monkeypatch.setattr(rollout_mod, "candidate_runtime_config", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        rollout_mod,
        "_run_harbor",
        lambda cmd, _co, log, _env, **_kw: (log.parent.mkdir(parents=True, exist_ok=True), log.write_text("ok\n"), 0)[
            2
        ],
    )

    orig_select = rollout_mod._select_train_tasks

    def spy_select(*args, **kwargs):
        chosen = orig_select(*args, **kwargs)
        seen_batches.append(list(chosen))
        return chosen

    monkeypatch.setattr(rollout_mod, "_select_train_tasks", spy_select)
    monkeypatch.setattr(
        rollout_mod,
        "collect_cases",
        lambda _jobs_dir, **_kw: [
            {"task_name": name, "trial_name": f"{name}-0", "outcome": "passed", "reward": 1.0}
            for name in seen_batches[-1]
        ],
    )

    run_dir = workspace / "runs/gen-1"
    rollout_ctx = OperatorContext(
        workspace=workspace,
        checkout=checkout,
        run_dir=run_dir,
        genid="1",
        parent="0",
        round=None,
        fan_out=1,
        config={
            "budget_tasks": 5,
            "task_sampling": "epoch_shuffle",
            "skip_perfect_score": True,
            "max_perfect_resamples": 2,
        },
        rng=random.Random(0),
    )
    rollout_res = rollout_mod.HarborRollout().rollout(checkout, rollout_ctx)
    assert len(seen_batches) == 3  # attempt 0 + 2 resamples
    assert rollout_res.summary["all_perfect"] is True
    assert rollout_res.summary["skip_mutation"] is True
    assert rollout_res.summary["resample_attempts"] == 2
    (run_dir / "rollout/summary.json").write_text(json.dumps(rollout_res.summary))

    analyze_mod = _load_module("gepa_analyze_skip", "library/analyze/gepa.py")
    mutate_mod = _load_module("gepa_mutate_skip", "library/mutate/gepa.py")
    components = {"system_template": "target/src/minisweagent/config/mini.yaml#agent.system_template"}

    analyze_res = analyze_mod.GepaAnalyze().analyze(
        checkout,
        OperatorContext(workspace, checkout, run_dir, "1", "0", None, 1, {"components": components}, random.Random(0)),
    )
    assert analyze_res.summary["mode"] == "skip_perfect"
    assert analyze_res.summary["skip_mutation"] is True

    def fail_if_called(*_a, **_kw):
        raise AssertionError("LLM mutate agent must NOT be invoked on skip_perfect")

    monkeypatch.setattr(mutate_mod, "run_agent", fail_if_called)
    mutate_res = mutate_mod.GepaMutate().mutate(
        checkout,
        "unused",
        OperatorContext(
            workspace,
            checkout,
            run_dir,
            "1",
            "0",
            None,
            1,
            {"runner": "harbor", "components": components, "skip_perfect_score": True},
            random.Random(0),
        ),
    )
    assert mutate_res.changed == []
    assert mutate_res.usage == {"usd": 0}
    proposal = json.loads((run_dir / "mutate/proposal.json").read_text())
    assert proposal["mode"] == "skip_perfect"
    assert proposal["skip_reason"] == "all_perfect_minibatch"


# ---------------------------------------------------------------------------
# Dimension 4a: YAML-field component specs & enforce_component_scope
# ---------------------------------------------------------------------------


def test_yaml_dump_roundtrip_preserves_miniswe_mini_yaml_semantically() -> None:
    raw_text = _sample_mini_yaml()
    original = yaml.safe_load(raw_text)
    dumped = dump_yaml_clean(original)
    assert yaml.safe_load(dumped) == original
    assert "instance_template: |" in dumped


def test_normalize_components_validates_yaml_field_specs() -> None:
    normalized = normalize_components(
        {
            "system_template": "target/src/minisweagent/config/mini.yaml#agent.system_template",
            "skill": "target/skills/task-execution/",
        }
    )
    assert normalized == {
        "system_template": ["target/src/minisweagent/config/mini.yaml#agent.system_template"],
        "skill": ["target/skills/task-execution"],
    }
    spec = parse_component_spec(normalized["system_template"][0])
    assert spec.path == "target/src/minisweagent/config/mini.yaml"
    assert spec.yaml_key == ("agent", "system_template")

    with pytest.raises(ValueError, match="yaml"):
        normalize_components({"bad": "target/prompt.md#agent.prompt"})
    with pytest.raises(ValueError, match="empty segments"):
        normalize_components({"bad": "target/mini.yaml#agent..prompt"})


def _make_yaml_mutate_fixture(tmp_path: Path, genid: str = "2"):
    workspace = tmp_path / "workspace"
    checkout = tmp_path / "checkout"
    run_dir = workspace / f"runs/gen-{genid}"
    _init_git_repo(checkout)
    mini_path = checkout / "target/src/minisweagent/config/mini.yaml"
    mini_path.parent.mkdir(parents=True)
    mini_path.write_text(_sample_mini_yaml(), encoding="utf-8")
    other_py = checkout / "target/src/minisweagent/agents/default.py"
    other_py.parent.mkdir(parents=True)
    other_py.write_text("AGENT = 1\n", encoding="utf-8")
    (checkout / "evolve.yaml").write_text(
        "experiment:\n  id: gepa_tb21\n"
        "surface:\n  include:\n    - target/src/minisweagent/config/mini.yaml\n  exclude: []\n"
        "operators:\n  mutate: {operator: gepa, timeout_s: 600, config: {}}\n"
        "evaluator:\n  engine: harbor\n  dataset: test\n",
        encoding="utf-8",
    )
    _commit_and_tag(checkout, "gen 0", "gen/0")

    components = {
        "system_template": "target/src/minisweagent/config/mini.yaml#agent.system_template",
        "instance_template": "target/src/minisweagent/config/mini.yaml#agent.instance_template",
        "observation_template": "target/src/minisweagent/config/mini.yaml#model.observation_template",
        "format_error_template": "target/src/minisweagent/config/mini.yaml#model.format_error_template",
    }
    evidence = run_dir / "analyze/evidence"
    reflection = evidence / "reflection"
    reflection.mkdir(parents=True)
    comp_ev = {}
    for idx, (name, spec) in enumerate(components.items()):
        rel = f"reflection/{idx:02d}-{name}.json"
        (evidence / rel).write_text(json.dumps([{"Inputs": {"task_id": "t1"}, "Feedback": {"outcome": "failed"}}]))
        comp_ev[name] = {"file": rel, "paths": [spec], "records": 1}
    (evidence / "manifest.json").write_text(json.dumps({"analyze_operator": "gepa", "component_evidence": comp_ev}))

    config = {
        "runner": "harbor",
        "components": components,
        "component_strategy": "round_robin",
        "enforce_component_scope": True,
        "required_placeholders": {"instance_template": ["{{task}}"], "format_error_template": ["{{error}}"]},
    }
    ctx = OperatorContext(workspace, checkout, run_dir, genid, "0", None, 1, config, random.Random(0))
    return workspace, checkout, run_dir, ctx


def test_gepa_mutate_enforce_yaml_field_scope_accepts_valid_and_rejects_sibling_or_placeholder(
    tmp_path: Path, monkeypatch
) -> None:
    mutate_mod = _load_module("gepa_mutate_yaml_scope", "library/mutate/gepa.py")

    # 1. Valid edit to selected gen-2 component (`instance_template`) preserving `{{task}}`
    _, checkout_ok, run_dir_ok, ctx_ok = _make_yaml_mutate_fixture(tmp_path / "ok", genid="2")

    def valid_edit(root: Path, prompt: str, _ctx: OperatorContext):
        assert "YAML field-scope constraint" in prompt
        assert "`agent.instance_template`" in prompt
        assert "{{task}}" in prompt
        mini = root / "target/src/minisweagent/config/mini.yaml"
        data = yaml.safe_load(mini.read_text())
        data["agent"]["instance_template"] = "Inspect carefully then solve:\n{{task}}\n"
        mini.write_text(dump_yaml_clean(data))
        return SimpleNamespace(output="ok", usage={"usd": 0.05})

    monkeypatch.setattr(mutate_mod, "run_agent", valid_edit)
    res_ok = mutate_mod.GepaMutate().mutate(checkout_ok, "unused", ctx_ok)
    assert res_ok.changed == ["target/src/minisweagent/config/mini.yaml"]
    scope_ok = json.loads((run_dir_ok / "mutate/scope-check.json").read_text())
    assert scope_ok["ok"] is True

    # 2. Sibling YAML key modified (`agent.step_limit`) -> rejected
    _, checkout_sib, run_dir_sib, ctx_sib = _make_yaml_mutate_fixture(tmp_path / "sib", genid="2")

    def sibling_edit(root: Path, _prompt: str, _ctx: OperatorContext):
        mini = root / "target/src/minisweagent/config/mini.yaml"
        data = yaml.safe_load(mini.read_text())
        data["agent"]["instance_template"] = "Better:\n{{task}}\n"
        data["agent"]["step_limit"] = 99
        mini.write_text(dump_yaml_clean(data))
        return SimpleNamespace(output="edited sibling", usage={"usd": 0.05})

    monkeypatch.setattr(mutate_mod, "run_agent", sibling_edit)
    with pytest.raises(SystemExit, match="violated single-component scope"):
        mutate_mod.GepaMutate().mutate(checkout_sib, "unused", ctx_sib)
    scope_sib = json.loads((run_dir_sib / "mutate/scope-check.json").read_text())
    assert scope_sib["ok"] is False
    assert any("step_limit" in msg for msg in scope_sib["violations"])

    # 3. Missing required placeholder (`{{task}}`) -> rejected
    _, checkout_ph, _, ctx_ph = _make_yaml_mutate_fixture(tmp_path / "ph", genid="2")

    def drop_placeholder(root: Path, _prompt: str, _ctx: OperatorContext):
        mini = root / "target/src/minisweagent/config/mini.yaml"
        data = yaml.safe_load(mini.read_text())
        data["agent"]["instance_template"] = "Solve without placeholder.\n"
        mini.write_text(dump_yaml_clean(data))
        return SimpleNamespace(output="dropped", usage={"usd": 0.05})

    monkeypatch.setattr(mutate_mod, "run_agent", drop_placeholder)
    with pytest.raises(SystemExit, match="missing required placeholders"):
        mutate_mod.GepaMutate().mutate(checkout_ph, "unused", ctx_ph)


# ---------------------------------------------------------------------------
# Dimension 4b: System-Aware Pareto Merge full lifecycle & passthrough
# ---------------------------------------------------------------------------


def test_pareto_merge_full_lifecycle_yaml_fields_and_triplet_dedup(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "ws"
    _init_git_repo(workspace)
    mini_rel = "target/src/minisweagent/config/mini.yaml"
    (workspace / "evolve.yaml").write_text(
        "experiment:\n  id: gepa_tb21\n"
        f"surface:\n  include:\n    - {mini_rel}\n  exclude: []\n"
        "operators:\n  mutate: {operator: gepa, timeout_s: 600, config: {}}\n"
        "evaluator:\n  engine: harbor\n  dataset: test\n",
        encoding="utf-8",
    )
    mini_file = workspace / mini_rel
    mini_file.parent.mkdir(parents=True)

    # gen/0: common ancestor
    mini_file.write_text(_sample_mini_yaml(system_template="SYS-0\n", instance_template="INST-0 {{task}}\n"))
    _commit_and_tag(workspace, "gen 0", "gen/0")

    # gen/1 (child of 0): improves ONLY system_template
    mini_file.write_text(_sample_mini_yaml(system_template="SYS-1-BETTER\n", instance_template="INST-0 {{task}}\n"))
    _commit_and_tag(workspace, "gen 1", "gen/1")

    # gen/2 (child of 0): checkout gen/0, improves ONLY instance_template
    _git(workspace, "checkout", "-q", "gen/0")
    mini_file.write_text(_sample_mini_yaml(system_template="SYS-0\n", instance_template="INST-2-BETTER {{task}}\n"))
    _commit_and_tag(workspace, "gen 2", "gen/2")

    components = {
        "system_template": f"{mini_rel}#agent.system_template",
        "instance_template": f"{mini_rel}#agent.instance_template",
        "observation_template": f"{mini_rel}#model.observation_template",
        "format_error_template": f"{mini_rel}#model.format_error_template",
    }

    rows = [
        _row("0", 0.25, {"t1": 0, "t2": 0, "t3": 1, "t4": 0}, parent=None),
        _row("1", 0.50, {"t1": 1, "t2": 0, "t3": 1, "t4": 0}, parent="0"),
        _row("2", 0.50, {"t1": 0, "t2": 1, "t3": 1, "t4": 0}, parent="0"),
    ]
    archive = _FakeArchive(workspace, rows)

    select_mod = _load_module("gepa_select_merge", "library/select/pareto.py")
    select_run_dir = workspace / "runs/gen-3/select"
    select_ctx = OperatorContext(
        workspace=workspace,
        checkout=workspace,
        run_dir=select_run_dir,
        genid="3",
        parent=None,
        round=None,
        fan_out=1,
        config={"seed": 0, "use_merge": True, "max_merge_invocations": 5, "components": components},
        rng=random.Random(0),
    )
    select_res = select_mod.ParetoSelect().pick(archive, select_ctx)
    merge_plan = json.loads((select_run_dir / "merge_plan.json").read_text())
    assert merge_plan["mode"] == "merge"
    assert merge_plan["ancestor"] == "0"
    assert {merge_plan["parent_a"], merge_plan["parent_b"]} == {"1", "2"}
    assert select_res.parents == [merge_plan["parent_a"]]
    assert merge_plan["component_sources"] == {
        "system_template": "1",
        "instance_template": "2",
        "observation_template": "0",
        "format_error_template": "0",
    }

    # Fork child worktree from parent_a just like driver.py does
    child_checkout = tmp_path / "child-gen-3"
    _git(workspace, "worktree", "add", "--detach", str(child_checkout), f"gen/{merge_plan['parent_a']}")
    gen3_run_dir = workspace / "runs/gen-3"

    # Rollout: skip_rollout_on_merge=True skips Harbor completely
    import library._shared.harbor.rollout as rollout_mod

    monkeypatch.setattr(
        rollout_mod,
        "_run_harbor",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Harbor must not run on merge passthrough")),
    )
    rollout_res = rollout_mod.HarborRollout().rollout(
        child_checkout,
        OperatorContext(
            workspace,
            child_checkout,
            gen3_run_dir,
            "3",
            merge_plan["parent_a"],
            None,
            1,
            {"budget_tasks": 5, "skip_rollout_on_merge": True},
            random.Random(0),
        ),
    )
    assert rollout_res.summary["skipped"] is True
    assert rollout_res.summary["reason"] == "gepa_merge_passthrough"

    # Analyze: merge summary
    analyze_mod = _load_module("gepa_analyze_merge", "library/analyze/gepa.py")
    analyze_res = analyze_mod.GepaAnalyze().analyze(
        child_checkout,
        OperatorContext(
            workspace,
            child_checkout,
            gen3_run_dir,
            "3",
            merge_plan["parent_a"],
            None,
            1,
            {"components": components},
            random.Random(0),
        ),
    )
    assert analyze_res.summary["mode"] == "merge"

    # Mutate: deterministic zero-LLM merge
    mutate_mod = _load_module("gepa_mutate_merge", "library/mutate/gepa.py")
    monkeypatch.setattr(
        mutate_mod,
        "run_agent",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("LLM must not run during Pareto merge")),
    )
    mutate_res = mutate_mod.GepaMutate().mutate(
        child_checkout,
        "unused",
        OperatorContext(
            workspace,
            child_checkout,
            gen3_run_dir,
            "3",
            merge_plan["parent_a"],
            None,
            1,
            {
                "runner": "harbor",
                "components": components,
                "enforce_component_scope": True,
                "required_placeholders": {"instance_template": ["{{task}}"]},
            },
            random.Random(0),
        ),
    )
    assert mutate_res.usage == {"usd": 0}
    assert mutate_res.changed == [mini_rel]
    merged_yaml = yaml.safe_load((child_checkout / mini_rel).read_text())
    assert merged_yaml["agent"]["system_template"] == "SYS-1-BETTER\n"
    assert merged_yaml["agent"]["instance_template"] == "INST-2-BETTER {{task}}\n"
    assert merged_yaml["agent"]["step_limit"] == 0
    assert merged_yaml["model"]["observation_template"] == "returncode={{ output.returncode }}\n"

    # Validate: passthrough straight to canonical Gate
    validate_mod = _load_module("gepa_validate_merge", "library/validate/minibatch_improvement.py")
    monkeypatch.setattr(
        validate_mod,
        "HarborRollout",
        lambda: (_ for _ in ()).throw(AssertionError("Validate rollout must not run on merge passthrough")),
    )
    validate_res = validate_mod.MinibatchImprovementValidate().validate(
        child_checkout,
        OperatorContext(
            workspace,
            child_checkout,
            gen3_run_dir,
            "3",
            merge_plan["parent_a"],
            None,
            1,
            {"criterion": "strict", "merge_validation": "passthrough"},
            random.Random(0),
        ),
    )
    assert validate_res.accept is True
    comparison = json.loads((gen3_run_dir / "validate/comparison.json").read_text())
    assert comparison["mode"] == "merge"

    # Record: persists merge_parents for DAG lineage
    record_mod = _load_module("gepa_record_merge", "library/record/gepa.py")
    record_res = record_mod.GepaRecord().annotate(
        {"genid": "3", "parent": merge_plan["parent_a"], "score": 0.75, "status": "complete"},
        OperatorContext(
            workspace, child_checkout, gen3_run_dir, "3", merge_plan["parent_a"], None, 1, {}, random.Random(0)
        ),
    )
    assert record_res.fields["gepa"]["mode"] == "merge"
    assert record_res.fields["gepa"]["merge_parents"] == [merge_plan["parent_a"], merge_plan["parent_b"]]
    assert record_res.fields["gepa"]["merge_ancestor"] == "0"

    # Next generation (gen-4): triplet (1, 2, 0) must NOT be retried
    rows_after = [
        *rows,
        _row(
            "3",
            0.75,
            {"t1": 1, "t2": 1, "t3": 1, "t4": 0},
            parent=merge_plan["parent_a"],
            gepa=record_res.fields["gepa"],
        ),
    ]
    select_gen4_dir = workspace / "runs/gen-4/select"
    select_mod.ParetoSelect().pick(
        _FakeArchive(workspace, rows_after),
        OperatorContext(
            workspace,
            workspace,
            select_gen4_dir,
            "4",
            None,
            None,
            1,
            {"seed": 0, "use_merge": True, "max_merge_invocations": 5, "components": components},
            random.Random(0),
        ),
    )
    plan4 = json.loads((select_gen4_dir / "merge_plan.json").read_text())
    assert plan4["mode"] == "reflective"
    assert plan4["merges_attempted_before"] == 1

    _git(workspace, "worktree", "remove", "--force", str(child_checkout))


def test_apply_component_merge_supports_file_and_directory_components(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "target/skills/task-execution").mkdir(parents=True)
    (repo / "target/prompt.md").write_text("Prompt v0 {{ instruction }}\n")
    (repo / "target/skills/task-execution/SKILL.md").write_text("Skill v0\n")
    (repo / "target/skills/task-execution/old.md").write_text("obsolete\n")
    _commit_and_tag(repo, "gen 0", "gen/0")

    # gen/1 changes prompt.md
    (repo / "target/prompt.md").write_text("Prompt v1 improved {{ instruction }}\n")
    _commit_and_tag(repo, "gen 1", "gen/1")

    # gen/2 (from gen/0) changes skill dir: removes old.md, adds references/check.md
    _git(repo, "checkout", "-q", "gen/0")
    (repo / "target/skills/task-execution/SKILL.md").write_text("Skill v2 improved\n")
    (repo / "target/skills/task-execution/old.md").unlink()
    ref_dir = repo / "target/skills/task-execution/references"
    ref_dir.mkdir()
    (ref_dir / "check.md").write_text("Run pytest.\n")
    _commit_and_tag(repo, "gen 2", "gen/2")

    checkout = tmp_path / "checkout"
    _git(repo, "worktree", "add", "--detach", str(checkout), "gen/1")
    components = {
        "system_prompt": ["target/prompt.md"],
        "task_execution_skill": ["target/skills/task-execution"],
    }
    apply_component_merge(
        repo_root=repo,
        checkout=checkout,
        components=components,
        ancestor="0",
        component_sources={"system_prompt": "1", "task_execution_skill": "2"},
    )
    assert (checkout / "target/prompt.md").read_text() == "Prompt v1 improved {{ instruction }}\n"
    assert (checkout / "target/skills/task-execution/SKILL.md").read_text() == "Skill v2 improved\n"
    assert (checkout / "target/skills/task-execution/references/check.md").read_text() == "Run pytest.\n"
    assert not (checkout / "target/skills/task-execution/old.md").exists()
    _git(repo, "worktree", "remove", "--force", str(checkout))


def test_pareto_merge_filters_higher_scoring_ancestor_and_respects_budget(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _init_git_repo(workspace)
    mini_rel = "target/src/minisweagent/config/mini.yaml"
    (workspace / mini_rel).parent.mkdir(parents=True)
    (workspace / mini_rel).write_text(_sample_mini_yaml(system_template="S0\n", instance_template="I0 {{task}}\n"))
    _commit_and_tag(workspace, "gen 0", "gen/0")
    (workspace / mini_rel).write_text(_sample_mini_yaml(system_template="S1\n", instance_template="I0 {{task}}\n"))
    _commit_and_tag(workspace, "gen 1", "gen/1")
    _git(workspace, "checkout", "-q", "gen/0")
    (workspace / mini_rel).write_text(_sample_mini_yaml(system_template="S0\n", instance_template="I2 {{task}}\n"))
    _commit_and_tag(workspace, "gen 2", "gen/2")

    components = {
        "system_template": f"{mini_rel}#agent.system_template",
        "instance_template": f"{mini_rel}#agent.instance_template",
    }
    select_mod = _load_module("gepa_select_filter", "library/select/pareto.py")

    # Ancestor score (0.8) > min(score(1), score(2)) (0.5) -> must be filtered out
    rows_high_anc = [
        _row("0", 0.80, {"t1": 0, "t2": 0, "t3": 1}, parent=None),
        _row("1", 0.50, {"t1": 1, "t2": 0, "t3": 0}, parent="0"),
        _row("2", 0.50, {"t1": 0, "t2": 1, "t3": 0}, parent="0"),
    ]
    run_dir_a = workspace / "runs/gen-3/select"
    select_mod.ParetoSelect().pick(
        _FakeArchive(workspace, rows_high_anc),
        OperatorContext(
            workspace,
            workspace,
            run_dir_a,
            "3",
            None,
            None,
            1,
            {"seed": 0, "use_merge": True, "max_merge_invocations": 5, "components": components},
            random.Random(0),
        ),
    )
    assert json.loads((run_dir_a / "merge_plan.json").read_text())["mode"] == "reflective"

    # max_merge_invocations == 0 -> must stay reflective
    rows_low_anc = [
        _row("0", 0.20, {"t1": 0, "t2": 0, "t3": 0}, parent=None),
        _row("1", 0.50, {"t1": 1, "t2": 0, "t3": 0}, parent="0"),
        _row("2", 0.50, {"t1": 0, "t2": 1, "t3": 0}, parent="0"),
    ]
    run_dir_b = workspace / "runs/gen-4/select"
    select_mod.ParetoSelect().pick(
        _FakeArchive(workspace, rows_low_anc),
        OperatorContext(
            workspace,
            workspace,
            run_dir_b,
            "4",
            None,
            None,
            1,
            {"seed": 0, "use_merge": True, "max_merge_invocations": 0, "components": components},
            random.Random(0),
        ),
    )
    assert json.loads((run_dir_b / "merge_plan.json").read_text())["reason"] == "max_merge_invocations reached"


def test_gepa_recipe_bundles_shared_modules_and_non_gepa_recipe_stays_isolated(tmp_path: Path) -> None:
    gepa_ws = tmp_path / "gepa-ws"
    res = run_evolve(
        "init",
        str(gepa_ws),
        "--recipe",
        "gepa",
        env={"EVAL_STUB": "1", "EVOLVE_HOME": str(tmp_path / "home-gepa")},
    )
    assert res.returncode == 0, res.stderr
    assert (gepa_ws / "library/_methods_shared/gepa/__init__.py").is_file()
    assert (gepa_ws / "library/_methods_shared/gepa/components.py").is_file()
    assert (gepa_ws / "library/_methods_shared/gepa/merge.py").is_file()

    # Validate operator config schemas cleanly
    validate_operator_config(
        resolve_operator("select", "pareto"),
        {"seed": 0, "use_merge": True, "max_merge_invocations": 5, "components": {"a": "target/a.yaml#k.v"}},
    )
    validate_operator_config(
        resolve_operator("validate", "minibatch_improvement"),
        {
            "criterion": "strict",
            "agent_error_as_zero": True,
            "incomplete_policy": "paired_valid",
            "min_valid_coverage": 0.5,
            "merge_validation": "passthrough",
        },
    )

    # Non-GEPA recipe using HarborRollout must NOT pull in _methods_shared/gepa
    ahe_ws = tmp_path / "ahe-ws"
    res_ahe = run_evolve(
        "init",
        str(ahe_ws),
        "--recipe",
        "ahe_codex",
        env={"EVAL_STUB": "1", "EVOLVE_HOME": str(tmp_path / "home-ahe")},
    )
    assert res_ahe.returncode == 0, res_ahe.stderr
    assert not (ahe_ws / "library/_methods_shared/gepa").exists()
