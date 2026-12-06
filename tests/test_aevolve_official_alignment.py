"""Tests for RSIHub alignment with official A-EVO-Lab/a-evolve (arXiv:2602.00359)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import random
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from evolve.composition.catalog import OperatorLibraryError, resolve_operator, validate_operator_config
from evolve.frozen.interfaces import OperatorContext
from evolve.integrations.harbor.miniswe_candidate import (
    EVOLVED_CONTEXT_SETUP,
    CandidateMiniSweAgent,
)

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


def _ctx(
    tmp_path: Path,
    *,
    config: dict[str, Any] | None = None,
    genid: str = "2",
    parent: str | None = "1",
) -> OperatorContext:
    workspace = tmp_path / "workspace"
    checkout = tmp_path / "checkout"
    run_dir = workspace / "runs" / f"gen-{genid}"
    workspace.mkdir(parents=True, exist_ok=True)
    checkout.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir(parents=True, exist_ok=True)
    return OperatorContext(workspace, checkout, run_dir, genid, parent, None, 1, dict(config or {}), random.Random(0))


def _aevolve_fixture(tmp_path: Path, *, config_overrides: dict[str, Any] | None = None):
    workspace = tmp_path / "workspace"
    checkout = tmp_path / "checkout"
    run_dir = workspace / "runs" / "gen-3"
    target = checkout / "target"
    (target / "skills" / "existing").mkdir(parents=True)
    (target / "skills" / "existing" / "SKILL.md").write_text(
        "---\nname: existing\ndescription: existing skill\n---\n\n# Existing\n",
        encoding="utf-8",
    )
    (target / "prompt.md").write_text("Solve carefully.\n\n{{ instruction }}\n", encoding="utf-8")
    (target / "agent.py").write_text("# frozen solver code\n", encoding="utf-8")
    (checkout / "evolve.yaml").write_text(
        "experiment:\n  id: aevolve\n"
        "surface:\n  include:\n    - target/**\n  exclude: []\n"
        "operators:\n  mutate: {operator: aevolve, timeout_s: 600, config: {runner: harbor}}\n"
        "evaluator:\n  engine: harbor\n  dataset: test\n",
        encoding="utf-8",
    )
    workspace.mkdir(parents=True, exist_ok=True)
    (run_dir / "rollout").mkdir(parents=True, exist_ok=True)
    (run_dir / "rollout" / "cases.json").write_text(
        json.dumps(
            [{"task_name": "task-current", "outcome": "failed", "reward": 0, "verifier_output": "assertion failed"}]
        ),
        encoding="utf-8",
    )
    evidence = run_dir / "feedback" / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / "manifest.json").write_text(
        json.dumps({"analyze_operator": "failure_patterns", "cases": 1}),
        encoding="utf-8",
    )
    (evidence / "selected.md").write_text("# Failure Patterns\n\nCheck exact output path.\n", encoding="utf-8")
    (run_dir / "feedback" / "index.md").write_text("# Feedback\n\nCheck exact output path.\n", encoding="utf-8")

    _git(checkout, "init", "-q")
    _git(checkout, "config", "user.name", "test")
    _git(checkout, "config", "user.email", "test@example.invalid")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-qm", "parent")
    _git(checkout, "tag", "gen/1")

    config: dict[str, Any] = {
        "runner": "harbor",
        "prompt_path": "target/prompt.md",
        "skills_dir": "target/skills",
        "memory_dir": "target/memory",
        "evolve_prompts": True,
        "evolve_skills": True,
        "evolve_memory": False,
        "enforce_layer_scope": True,
        "history_cycles": 2,
        "max_observations": 30,
        "feedback_chars": 300,
    }
    if config_overrides:
        config.update(config_overrides)
    ctx = OperatorContext(workspace, checkout, run_dir, "3", "1", None, 1, config, random.Random(0))
    return workspace, checkout, run_dir, ctx


# 1. Greedy select tie-breaking + non-regression hillclimb loop


class _FakeArchive:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = list(rows)

    def valid_parents(self) -> list[dict[str, Any]]:
        return [row for row in self._rows if row.get("valid_parent")]


def test_greedy_select_tie_break_first_vs_latest_and_schema(tmp_path: Path) -> None:
    greedy = _load_module("library/select/greedy.py", "aevolve_align_greedy")
    archive = _FakeArchive(
        [
            {"genid": "0", "score": 0.75, "valid_parent": True, "status": "complete"},
            {"genid": "1", "score": 0.75, "valid_parent": True, "status": "complete"},
            {"genid": "2", "score": 0.50, "valid_parent": True, "status": "complete"},
            {"genid": "3", "score": 0.75, "valid_parent": True, "status": "complete"},
        ]
    )

    # Default schema normalization must NOT inject tie_break into existing configs.
    greedy_op = resolve_operator("select", "greedy")
    normalized_default = validate_operator_config(greedy_op, {})
    assert normalized_default == {"seed": 0}
    assert "tie_break" not in normalized_default

    # Runtime default remains "first" for backward compatibility.
    assert greedy.GreedySelect().pick(archive, _ctx(tmp_path, config=normalized_default)).parents == ["0"]

    # Explicit "latest" advances to the newest tied valid parent.
    normalized_latest = validate_operator_config(greedy_op, {"tie_break": "latest"})
    assert normalized_latest == {"seed": 0, "tie_break": "latest"}
    assert greedy.GreedySelect().pick(archive, _ctx(tmp_path, config=normalized_latest)).parents == ["3"]

    with pytest.raises(OperatorLibraryError, match="tie_break"):
        validate_operator_config(greedy_op, {"tie_break": "random"})


def test_non_regression_hillclimb_paired_with_latest_greedy_advances_on_tie_and_rolls_back_on_drop(
    tmp_path: Path,
) -> None:
    greedy = _load_module("library/select/greedy.py", "aevolve_align_greedy_loop")
    hillclimb = _load_module("library/gate/hillclimb.py", "aevolve_align_hillclimb")

    gen0 = {"genid": "0", "score": 0.75, "valid_parent": True, "status": "complete"}
    archive_rows = [gen0]
    gate_ctx = _ctx(tmp_path, config={"strict": False}, genid="1", parent="0")
    # Tie (0.75 == 0.75) is accepted under strict=False
    tie_decision = hillclimb.HillclimbGate().decide(
        {"score": 0.75, "task_set_hash": "h1"},
        gen0,
        gate_ctx,
    )
    assert tie_decision.decision == "accept"
    gen1 = {"genid": "1", "score": 0.75, "valid_parent": True, "status": "complete"}
    archive_rows.append(gen1)

    # Greedy with tie_break=latest advances HEAD to gen/1
    sel_ctx = _ctx(tmp_path, config={"tie_break": "latest"}, genid="2", parent="1")
    assert greedy.GreedySelect().pick(_FakeArchive(archive_rows), sel_ctx).parents == ["1"]

    # Regression (0.70 < 0.75) is rejected -> HEAD stays at gen/1
    drop_decision = hillclimb.HillclimbGate().decide(
        {"score": 0.70, "task_set_hash": "h1"},
        gen1,
        _ctx(tmp_path, config={"strict": False}, genid="2", parent="1"),
    )
    assert drop_decision.decision == "reject"
    archive_rows.append({"genid": "2", "score": 0.70, "valid_parent": False, "status": "rejected"})
    assert greedy.GreedySelect().pick(_FakeArchive(archive_rows), sel_ctx).parents == ["1"]


# 2. Harbor opt-in skill draft collection


def test_harbor_collect_skill_drafts_redacts_bounds_and_avoids_collisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from library._shared.harbor.execution import _collect_skill_drafts

    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret12345678901234567890")
    # Schema must NOT inject collect_skill_drafts by default.
    harbor_op = resolve_operator("rollout", "harbor")
    assert "collect_skill_drafts" not in validate_operator_config(harbor_op, {})
    assert validate_operator_config(harbor_op, {"collect_skill_drafts": True})["collect_skill_drafts"] is True

    jobs_dir = tmp_path / "jobs"
    trial_a = jobs_dir / "job-1" / "task-alpha__aaa"
    trial_b = jobs_dir / "job-1" / "task-beta__bbb"
    for trial_dir, task_name in ((trial_a, "task-alpha"), (trial_b, "task-beta")):
        (trial_dir / "agent" / "skill-drafts").mkdir(parents=True)
        (trial_dir / "result.json").write_text(json.dumps({"task_name": task_name}), encoding="utf-8")

    # Both parallel trials emit the same filename "verify.md" -> must not collide; secrets must be redacted.
    (trial_a / "agent" / "skill-drafts" / "verify.md").write_text(
        "# Verify\nUse clean checks, never leak sk-secret12345678901234567890 or Bearer tok-abc123456789.\n",
        encoding="utf-8",
    )
    (trial_b / "agent" / "skill-drafts" / "verify.md").write_text(
        "# Verify B\n" + ("word " * 100),
        encoding="utf-8",
    )
    # Empty draft and symlink must be ignored.
    (trial_a / "agent" / "skill-drafts" / "empty.md").write_text("   \n\t", encoding="utf-8")
    outside = tmp_path / "secret.md"
    outside.write_text("SHOULD NOT BE READ", encoding="utf-8")
    (trial_a / "agent" / "skill-drafts" / "link.md").symlink_to(outside)

    dest = tmp_path / "rollout" / "skill-drafts"
    dest.mkdir(parents=True)
    (dest / "stale-from-previous-resample.md").write_text("stale", encoding="utf-8")

    manifest = _collect_skill_drafts(jobs_dir, dest, max_files=8, max_file_bytes=120, max_total_bytes=4096)

    assert len(manifest) == 2
    assert not (dest / "stale-from-previous-resample.md").exists()
    files = {entry["file"] for entry in manifest}
    assert len(files) == 2
    assert {entry["task_name"] for entry in manifest} == {"task-alpha", "task-beta"}

    alpha_entry = next(entry for entry in manifest if entry["task_name"] == "task-alpha")
    alpha_text = (tmp_path / alpha_entry["file"]).read_text(encoding="utf-8")
    assert "sk-secret12345678901234567890" not in alpha_text
    assert "tok-abc123456789" not in alpha_text
    assert "[REDACTED]" in alpha_text
    assert "SHOULD NOT BE READ" not in alpha_text

    beta_entry = next(entry for entry in manifest if entry["task_name"] == "task-beta")
    assert beta_entry["truncated"] is True
    assert beta_entry["bytes"] <= 121


def test_harbor_rollout_injects_skill_drafts_env_only_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from library._shared.harbor import rollout as harbor_rollout

    def _run_once(collect: bool) -> tuple[list[str], Any]:
        case_root = tmp_path / ("enabled" if collect else "disabled")
        workspace = case_root / "workspace"
        checkout = case_root / "checkout"
        run_dir = workspace / "runs" / "gen-1"
        (checkout / "evaluator").mkdir(parents=True)
        (checkout / "evaluator" / "eval.env").write_text(
            "EVOLVE_HARBOR_TASKS=fake-ds\nEVOLVE_HARBOR_AGENT=target.agent:HarborAgent\n",
            encoding="utf-8",
        )
        (checkout / "evolve.yaml").write_text(
            "experiment:\n  id: aevolve\n"
            "surface:\n  include: [target/**]\n  exclude: []\n"
            "evaluator:\n  engine: harbor\n  dataset: fake-ds\n  agent: target.agent:HarborAgent\n",
            encoding="utf-8",
        )
        manifest = checkout / "evaluator" / "splits.json"
        manifest.write_text(
            json.dumps(
                {
                    "version": 1,
                    "dataset": "fake-ds",
                    "tasks": {"train": ["task-1"], "gate": ["task-2"], "sealed": []},
                }
            ),
            encoding="utf-8",
        )
        run_dir.mkdir(parents=True)

        captured_commands: list[list[str]] = []

        def fake_run_harbor(command, _checkout, log_path, _env, **_kwargs):
            captured_commands.append(list(command))
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text("ok\n", encoding="utf-8")
            jobs_dir = Path(command[command.index("--jobs-dir") + 1])
            trial_dir = jobs_dir / "job-1" / "task-1__t1"
            (trial_dir / "agent" / "skill-drafts").mkdir(parents=True)
            (trial_dir / "agent" / "skill-drafts" / "tip.md").write_text(
                "# Tip\nReuse verify script.\n", encoding="utf-8"
            )
            (trial_dir / "result.json").write_text(
                json.dumps(
                    {
                        "trial_name": "task-1__t1",
                        "task_name": "task-1",
                        "finished_at": "2026-12-06T00:00:00Z",
                        "verifier_result": {"rewards": {"reward": 1.0}},
                    }
                ),
                encoding="utf-8",
            )
            return 0

        monkeypatch.setattr(harbor_rollout, "_run_harbor", fake_run_harbor)
        monkeypatch.setattr(harbor_rollout, "_select_train_tasks", lambda *_a, **_k: ["task-1"])
        monkeypatch.setattr(harbor_rollout, "resolve_mounts", lambda *_a, **_k: [])
        monkeypatch.setattr(harbor_rollout, "write_mount_plan", lambda *_a, **_k: None)
        monkeypatch.setattr(harbor_rollout, "write_compose_plan", lambda *_a, **_k: [])
        monkeypatch.setattr(harbor_rollout, "candidate_runtime_config", lambda *_a, **_k: None)
        monkeypatch.setattr(harbor_rollout, "uv_run", lambda *_a, **_k: (["uv", "run", "harbor"], {}))

        cfg: dict[str, Any] = {"budget_tasks": 1, "n_concurrent": 1}
        if collect:
            cfg["collect_skill_drafts"] = True
        ctx = OperatorContext(workspace, checkout, run_dir, "1", "0", None, 1, cfg, random.Random(0))
        result = harbor_rollout.HarborRollout().rollout(checkout, ctx)
        return captured_commands[0], result

    cmd_disabled, res_disabled = _run_once(False)
    assert not any("EVOLVE_SKILL_DRAFTS_DIR=" in arg for arg in cmd_disabled)
    assert "skill_drafts_collected" not in res_disabled.summary
    assert "rollout/skill-drafts.json" not in res_disabled.artifacts

    cmd_enabled, res_enabled = _run_once(True)
    assert "EVOLVE_SKILL_DRAFTS_DIR=/logs/agent/skill-drafts" in cmd_enabled
    assert res_enabled.summary["skill_drafts_collected"] == 1
    assert "rollout/skill-drafts.json" in res_enabled.artifacts
    draft_files = list(
        (tmp_path / "enabled" / "workspace" / "runs" / "gen-1" / "rollout" / "skill-drafts").glob("*.md")
    )
    assert len(draft_files) == 1
    assert "Reuse verify script." in draft_files[0].read_text(encoding="utf-8")


# 3. Solver opt-in draft skill prompts (Codex + MiniSWE)


def test_codex_seed_appends_skill_draft_prompt_and_env_only_when_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_mod = _load_module("seeds/codex/agent.py", "aevolve_align_codex_seed")
    monkeypatch.delenv("EVOLVE_SKILL_DRAFTS_DIR", raising=False)

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    agent_plain = codex_mod.HarborAgent(logs_dir=logs_dir, model_name="gpt-5.4")
    plain_prompt = agent_plain.render_instruction("Fix the failing build.")
    assert "EVOLVE_SKILL_DRAFTS_DIR" not in plain_prompt
    assert "Optional skill draft note" not in plain_prompt

    agent_draft = codex_mod.HarborAgent(
        logs_dir=logs_dir,
        model_name="gpt-5.4",
        extra_env={"EVOLVE_SKILL_DRAFTS_DIR": "/logs/agent/skill-drafts"},
    )
    draft_prompt = agent_draft.render_instruction("Fix the failing build.")
    assert draft_prompt.startswith(plain_prompt)
    assert "/logs/agent/skill-drafts/<slug>.md" in draft_prompt
    assert "$EVOLVE_SKILL_DRAFTS_DIR" in draft_prompt

    seen_commands: list[str] = []

    async def fake_super_exec(self, environment, command, env=None, cwd=None, timeout_sec=None):
        seen_commands.append(command)
        return SimpleNamespace(return_code=0, stdout="", stderr="")

    monkeypatch.setattr(codex_mod.Codex, "exec_as_agent", fake_super_exec)
    asyncio.run(agent_plain.exec_as_agent(object(), "codex exec --prompt hi"))
    asyncio.run(agent_draft.exec_as_agent(object(), "codex exec --prompt hi"))
    assert "EVOLVE_SKILL_DRAFTS_DIR" not in seen_commands[0]
    assert (
        "mkdir -p /logs/agent/skill-drafts; export EVOLVE_SKILL_DRAFTS_DIR=/logs/agent/skill-drafts;"
        in seen_commands[1]
    )


def test_miniswe_candidate_forwards_and_renders_skill_drafts_only_when_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("EVOLVE_SKILL_DRAFTS_DIR", raising=False)
    logs_dir = tmp_path / "trial" / "agent"
    logs_dir.mkdir(parents=True)

    plain_agent = CandidateMiniSweAgent(logs_dir=logs_dir, model_name="openai/gpt-5.4")
    assert "EVOLVE_SKILL_DRAFTS_DIR" not in plain_agent._source_env()

    draft_agent = CandidateMiniSweAgent(
        logs_dir=logs_dir,
        model_name="openai/gpt-5.4",
        extra_env={"EVOLVE_SKILL_DRAFTS_DIR": "/logs/agent/skill-drafts"},
    )
    assert draft_agent._source_env()["EVOLVE_SKILL_DRAFTS_DIR"] == "/logs/agent/skill-drafts"

    # Execute the embedded EVOLVED_CONTEXT_SETUP helpers directly against a temp source tree.
    ns: dict[str, Any] = {}
    exec(EVOLVED_CONTEXT_SETUP, ns)
    source_dir = tmp_path / "source"
    source_dir.mkdir()

    kwargs_plain = {"system_template": "Base system prompt."}
    stats_plain = ns["_apply_evolved_context"](kwargs_plain, str(source_dir))
    assert stats_plain == {"skills_loaded": 0, "memories_loaded": 0}
    assert kwargs_plain["system_template"] == "Base system prompt."

    drafts_dir = tmp_path / "container-drafts"
    monkeypatch.setenv("EVOLVE_SKILL_DRAFTS_DIR", str(drafts_dir))
    kwargs_opt_in = {"system_template": "Base system prompt."}
    stats_opt_in = ns["_apply_evolved_context"](kwargs_opt_in, str(source_dir))
    assert stats_opt_in == {"skills_loaded": 0, "memories_loaded": 0}
    assert drafts_dir.is_dir()
    assert f"`{drafts_dir}/<slug>.md`" in kwargs_opt_in["system_template"]
    assert "$EVOLVE_SKILL_DRAFTS_DIR" in kwargs_opt_in["system_template"]


# 4. mutate/aevolve: layer scope, artifact format validation, merged drafts, accepted lineage


def test_aevolve_enforce_layer_scope_accepts_valid_prompt_and_skill_and_merges_rollout_drafts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module("library/mutate/aevolve.py", "aevolve_align_mutate_ok")
    _workspace, checkout, run_dir, ctx = _aevolve_fixture(tmp_path)

    # Seed BOTH rollout/skill-drafts/*.md and target/skills/_drafts/*.md
    rollout_drafts = run_dir / "rollout" / "skill-drafts"
    rollout_drafts.mkdir(parents=True)
    (rollout_drafts / "task-a__check-paths.md").write_text("Verify output file paths exist.\n", encoding="utf-8")
    ws_drafts = checkout / "target" / "skills" / "_drafts"
    ws_drafts.mkdir(parents=True)
    (ws_drafts / "legacy.md").write_text("Legacy workspace draft.\n", encoding="utf-8")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-qm", "with-draft")
    _git(checkout, "tag", "-f", "gen/1")

    def fake_run_agent(root: Path, prompt: str, _ctx: OperatorContext):
        assert "Layer scope enforcement is active" in prompt
        assert "Verify output file paths exist." in prompt
        assert "(from train rollout)" in prompt
        assert "Legacy workspace draft." in prompt
        (root / "target" / "prompt.md").write_text(
            "Always verify exact paths.\n\n{{ instruction }}\n", encoding="utf-8"
        )
        new_skill = root / "target" / "skills" / "path-checks"
        new_skill.mkdir(parents=True)
        (new_skill / "SKILL.md").write_text(
            "---\nname: path-checks\ndescription: Verify output file paths\n---\n\n# Path Checks\n",
            encoding="utf-8",
        )
        return SimpleNamespace(output="promoted draft", usage={"usd": 0.05})

    monkeypatch.setattr(module, "run_agent", fake_run_agent)
    result = module.AEvolveMutate().mutate(checkout, "", ctx)

    assert "layer-scope: ok" in result.notes
    scope = json.loads((run_dir / "mutate" / "scope-check.json").read_text(encoding="utf-8"))
    assert scope == {
        "enforced": True,
        "ok": True,
        "enabled_layers": ["prompts", "skills"],
        "out_of_scope": [],
        "format_errors": [],
    }
    report = json.loads((run_dir / "mutate" / "aevolve-report.json").read_text(encoding="utf-8"))
    assert report["drafts_reviewed"] == 2
    assert report["skills_added"] == ["path-checks"]
    # Workspace _drafts cleared, immutable rollout/skill-drafts preserved for audit
    assert not (checkout / "target" / "skills" / "_drafts" / "legacy.md").exists()
    assert (rollout_drafts / "task-a__check-paths.md").is_file()


@pytest.mark.parametrize(
    ("case_name", "config_overrides", "mutate_fn", "expected_error"),
    [
        (
            "code_file_out_of_scope",
            {},
            lambda root: (root / "target" / "agent.py").write_text("# hacked solver\n", encoding="utf-8"),
            "target/agent.py",
        ),
        (
            "disabled_memory_layer",
            {"evolve_memory": False},
            lambda root: (
                (root / "target" / "memory").mkdir(parents=True, exist_ok=True),
                (root / "target" / "memory" / "notes.jsonl").write_text('{"lesson": "x"}\n', encoding="utf-8"),
            ),
            "target/memory",
        ),
        (
            "missing_prompt_placeholder",
            {},
            lambda root: (root / "target" / "prompt.md").write_text("No placeholder left.\n", encoding="utf-8"),
            "missing required placeholder '{{ instruction }}'",
        ),
        (
            "invalid_skill_yaml_frontmatter",
            {},
            lambda root: (
                (root / "target" / "skills" / "bad-skill").mkdir(parents=True, exist_ok=True),
                (root / "target" / "skills" / "bad-skill" / "SKILL.md").write_text(
                    "---\n- not-a-mapping\n---\n\n# Bad\n", encoding="utf-8"
                ),
            ),
            "skill frontmatter must be a mapping",
        ),
        (
            "unclosed_skill_yaml_frontmatter",
            {},
            lambda root: (
                (root / "target" / "skills" / "unclosed").mkdir(parents=True, exist_ok=True),
                (root / "target" / "skills" / "unclosed" / "SKILL.md").write_text(
                    "---\nname: unclosed\n# Forgot closing fence\n", encoding="utf-8"
                ),
            ),
            "unclosed YAML frontmatter",
        ),
        (
            "skill_dir_missing_entrypoint",
            {},
            lambda root: (
                (root / "target" / "skills" / "no-entry").mkdir(parents=True, exist_ok=True),
                (root / "target" / "skills" / "no-entry" / "notes.md").write_text("orphan\n", encoding="utf-8"),
            ),
            "missing required SKILL.md entrypoint",
        ),
        (
            "invalid_memory_jsonl",
            {"evolve_memory": True},
            lambda root: (
                (root / "target" / "memory").mkdir(parents=True, exist_ok=True),
                (root / "target" / "memory" / "lessons.jsonl").write_text(
                    '{"ok": 1}\n["not-an-object"]\n', encoding="utf-8"
                ),
            ),
            "memory entry must be a JSON object",
        ),
        (
            "non_jsonl_memory_markdown",
            {"evolve_memory": True},
            lambda root: (
                (root / "target" / "memory").mkdir(parents=True, exist_ok=True),
                (root / "target" / "memory" / "cli-service-workflows.md").write_text("# Notes\n", encoding="utf-8"),
            ),
            "memory files must be top-level *.jsonl files",
        ),
        (
            "nested_memory_jsonl",
            {"evolve_memory": True},
            lambda root: (
                (root / "target" / "memory" / "sub").mkdir(parents=True, exist_ok=True),
                (root / "target" / "memory" / "sub" / "lessons.jsonl").write_text('{"ok": 1}\n', encoding="utf-8"),
            ),
            "memory files must be top-level *.jsonl files",
        ),
    ],
)
def test_aevolve_enforce_layer_scope_rejects_violations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    config_overrides: dict[str, Any],
    mutate_fn,
    expected_error: str,
) -> None:
    module = _load_module("library/mutate/aevolve.py", f"aevolve_align_reject_{case_name}")
    _workspace, checkout, run_dir, ctx = _aevolve_fixture(tmp_path, config_overrides=config_overrides)

    def fake_run_agent(root: Path, _prompt: str, _ctx: OperatorContext):
        mutate_fn(root)
        return SimpleNamespace(output="attempted edit", usage={"usd": 0.03})

    monkeypatch.setattr(module, "run_agent", fake_run_agent)
    with pytest.raises(SystemExit) as excinfo:
        module.AEvolveMutate().mutate(checkout, "", ctx)

    assert expected_error in str(excinfo.value)
    scope = json.loads((run_dir / "mutate" / "scope-check.json").read_text(encoding="utf-8"))
    assert scope["enforced"] is True
    assert scope["ok"] is False
    # Usage & patch artifacts must still be persisted for audit/cost accounting
    assert json.loads((run_dir / "mutate" / "usage.json").read_text(encoding="utf-8")) == {"usd": 0.03}
    assert (run_dir / "mutate" / "patch.diff").is_file()


def test_aevolve_enforce_layer_scope_accepts_valid_memory_jsonl_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module("library/mutate/aevolve.py", "aevolve_align_memory_ok")
    _workspace, checkout, run_dir, ctx = _aevolve_fixture(tmp_path, config_overrides={"evolve_memory": True})

    def fake_run_agent(root: Path, _prompt: str, _ctx: OperatorContext):
        (root / "target" / "memory").mkdir(parents=True, exist_ok=True)
        (root / "target" / "memory" / "lessons.jsonl").write_text(
            '{"lesson": "Verify exit codes before claiming success"}\n',
            encoding="utf-8",
        )
        return SimpleNamespace(output="added memory", usage={"usd": 0.02})

    monkeypatch.setattr(module, "run_agent", fake_run_agent)
    result = module.AEvolveMutate().mutate(checkout, "", ctx)
    assert "layer-scope: ok" in result.notes
    scope = json.loads((run_dir / "mutate" / "scope-check.json").read_text(encoding="utf-8"))
    assert scope["ok"] is True
    assert "memory" in scope["enabled_layers"]


def test_aevolve_supervised_case_summaries_follow_accepted_parent_lineage_not_rejected_siblings(
    tmp_path: Path,
) -> None:
    module = _load_module("library/mutate/aevolve.py", "aevolve_align_lineage")
    workspace, checkout, run_dir, ctx = _aevolve_fixture(tmp_path, config_overrides={"history_cycles": 2})

    # Archive: gen/0 -> gen/1 (accepted) -> gen/2 (rejected sibling, parent=1); now gen/3 has parent=1.
    (workspace / "archive.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"genid": "0", "parent": None, "score": 0.5, "status": "complete", "valid_parent": True}),
                json.dumps({"genid": "1", "parent": "0", "score": 0.7, "status": "complete", "valid_parent": True}),
                json.dumps({"genid": "2", "parent": "1", "score": 0.4, "status": "rejected", "valid_parent": False}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    for gid, task_name in (("1", "task-accepted-parent"), ("2", "task-rejected-sibling")):
        rollout_dir = workspace / "runs" / f"gen-{gid}" / "rollout"
        rollout_dir.mkdir(parents=True, exist_ok=True)
        (rollout_dir / "cases.json").write_text(
            json.dumps([{"task_name": task_name, "outcome": "failed", "reward": 0, "verifier_output": gid}]),
            encoding="utf-8",
        )
    # Chronological history.json contains rejected gen/2 most recently
    (run_dir / "feedback" / "evidence" / "history.json").write_text(
        json.dumps([{"genid": "1"}, {"genid": "2"}]),
        encoding="utf-8",
    )

    prompt, state = module.build_prompt(checkout, ctx)
    task_ids = [item["task_id"] for item in state["summaries"]]
    assert task_ids == ["task-accepted-parent", "task-current"]
    assert "task-rejected-sibling" not in prompt


def test_workspace_contract_documents_skill_and_memory_jsonl_runtime_formats(tmp_path: Path) -> None:
    from library.mutate._support.workspace import workspace_contract

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "evolve.yaml").write_text(
        "experiment:\n  id: test\n"
        "surface:\n  include: [target/**]\n  exclude: []\n"
        "evaluator:\n  engine: harbor\n  dataset: test\n",
        encoding="utf-8",
    )

    configured = workspace_contract(
        checkout,
        {"skills_dir": "target/skills", "memory_dir": "target/memory", "prompt_path": "target/prompt.md"},
    )
    assert "`target/skills` (each skill is `<name>/SKILL.md` with optional YAML frontmatter)" in configured
    assert "`target/memory` (top-level `*.jsonl`, one JSON object per line" in configured

    unconfigured = workspace_contract(checkout, {})
    assert "- Reusable skills: not configured or detected" in unconfigured
    assert "- Long-term memory: not configured or detected" in unconfigured
