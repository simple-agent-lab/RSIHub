"""Tests for official AHE alignment and bug fixes:

1. Multi-line _diagnosis_line extraction (fixes empty FAILURE POINT:/KEY STRATEGY: overview lines)
2. Train-only history_source='rollouts' & 'auto' (zero Gate leakage into overview.md)
3. Cross-task LLM overview synthesis (happy path + graceful fallback on AgentCommandError)
4. Pre-Mutate deterministic Git auto_rollback + rollback-aware attribution baseline in gen+1
5. manifest_policy ('strict' vs 'best_effort') and stdout <AHE_CHANGE_MANIFEST> fallback
6. Optional n_attempts passthrough in HarborRollout
"""

from __future__ import annotations

import importlib.util
import json
import random
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from evolve.agent import AgentCommandError, AgentRunResult
from evolve.composition.catalog import resolve_operator, validate_operator_config
from evolve.frozen.interfaces import OperatorContext
from evolve.splits import build_manifest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, relative: str):
    path = ROOT / relative
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _git(root: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(root), *args], text=True, capture_output=True)
    assert res.returncode == 0, f"git {' '.join(args)} failed: {res.stderr}"
    return res.stdout.strip()


def _init_git(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "test")
    _git(root, "config", "user.email", "test@example.invalid")


def _commit_tag(root: Path, msg: str, tag: str) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", msg)
    _git(root, "tag", tag)


def _case(task_name: str, outcome: str, reward: float | None) -> dict:
    return {
        "trial_name": f"{task_name}-0",
        "task_name": task_name,
        "outcome": outcome,
        "reward": reward,
        "instruction": f"Solve {task_name}",
        "agent_messages": [f"working on {task_name}"],
        "tool_calls": [{"name": "bash", "arguments": "ls"}],
        "observations": ["ok"],
        "events": [],
        "verifier_output": f"verifier {outcome}",
        "verifier_rewards": {"reward": reward},
        "exception": {},
        "usage": {},
        "timing_s": {},
    }


def _write_cases(run_dir: Path, cases: list[dict]) -> None:
    rollout = run_dir / "rollout"
    rollout.mkdir(parents=True, exist_ok=True)
    (rollout / "cases.json").write_text(json.dumps(cases), encoding="utf-8")


def _base_analyze_ctx(tmp_path: Path, *, genid: str = "1", parent: str = "0", extra_config: dict | None = None):
    workspace = tmp_path / "workspace"
    checkout = workspace / "checkout"
    run_dir = workspace / "runs" / f"gen-{genid}"
    checkout.mkdir(parents=True, exist_ok=True)
    (checkout / "evolve.yaml").write_text(
        "operators:\n"
        "  mutate:\n"
        "    operator: ahe\n"
        "    timeout_s: 3600\n"
        "    config:\n"
        "      runner: harbor\n"
        "      agent: evolve.integrations.harbor.miniswe_task_file:InstalledMiniSweAgent\n"
        "      model: gpt-test\n"
        "      environment: docker\n"
        "      editable_roots: [target]\n",
        encoding="utf-8",
    )
    config = {
        "field_limit": 200,
        "max_tasks": 90,
        "max_concurrent": 2,
        "timeout_per_task": 30,
        "debugger_max_retries": 0,
        **(extra_config or {}),
    }
    return OperatorContext(workspace, checkout, run_dir, genid, parent, None, 1, config, random.Random(0))


# ---------------------------------------------------------------------------
# 1. Multi-line _diagnosis_line fix
# ---------------------------------------------------------------------------


def test_ahe_diagnosis_line_parses_multiline_and_markdown_headings() -> None:
    mod = _load("ahe_analyze_diag", "library/analyze/ahe.py")

    debug_resp = (
        "FAILURE POINT:\n"
        "Verifier crashed on subprocess exit code 4.\n\n"
        "ROOT CAUSE:\n"
        "The harness ignored nonzero exit codes when cloning the repo.\n\n"
        "GENERAL LESSON:\n"
        "Always check command exit codes.\n"
    )
    line_debug = mod._diagnosis_line(debug_resp, mode="debug")
    assert line_debug.startswith("ROOT CAUSE: ")
    assert "ignored nonzero exit codes" in line_debug

    summary_resp = (
        "KEY STRATEGY:\nInspect Makefile first and run unit tests iteratively.\n\nSUCCESS FACTORS:\nClean diffs.\n"
    )
    line_summary = mod._diagnosis_line(summary_resp, mode="summary")
    assert line_summary.startswith("KEY STRATEGY: ")
    assert "Inspect Makefile first" in line_summary

    bold_resp = "**ROOT CAUSE:**\nPrompt omitted the final submission check.\n"
    line_bold = mod._diagnosis_line(bold_resp, mode="debug")
    assert line_bold == "ROOT CAUSE: Prompt omitted the final submission check."


# ---------------------------------------------------------------------------
# 2. Train-only history_source='rollouts' & 'auto' (zero Gate leakage)
# ---------------------------------------------------------------------------


def test_ahe_rollout_history_eliminates_gate_leakage_and_tracks_train_stability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load("ahe_analyze_history", "library/analyze/ahe.py")
    ctx = _base_analyze_ctx(tmp_path, genid="2", parent="1", extra_config={"history_source": "rollouts"})

    # Write Gate tasks into archive.jsonl — these MUST NOT appear in overview.md
    (ctx.workspace / "archive.jsonl").write_text(
        json.dumps(
            {
                "genid": "0",
                "parent": None,
                "score": 0.263,
                "selection_eligible": True,
                "task_vector": {
                    "schema_version": 1,
                    "tasks": {
                        "secret-gate-task-alpha": {
                            "trials": [{"status": "benchmark_complete", "reward": 1.0, "owner": "benchmark"}]
                        },
                        "secret-gate-task-beta": {
                            "trials": [{"status": "benchmark_complete", "reward": 0.0, "owner": "benchmark"}]
                        },
                    },
                },
            }
        )
        + "\n"
        + json.dumps({"genid": "1", "parent": "0", "score": 0.157, "selection_eligible": True})
        + "\n",
        encoding="utf-8",
    )

    # Gen-1 rollout evaluated gen/0 on Train tasks (2/3 passed)
    _write_cases(
        ctx.workspace / "runs/gen-1",
        [
            _case("train-stable-pass", "passed", 1.0),
            _case("train-flip", "passed", 1.0),
            _case("train-stable-fail", "failed", 0.0),
        ],
    )
    # Gen-2 rollout evaluated gen/1 on Train tasks (1/3 passed)
    _write_cases(
        ctx.run_dir,
        [
            _case("train-stable-pass", "passed", 1.0),
            _case("train-flip", "failed", 0.0),
            _case("train-stable-fail", "failed", 0.0),
        ],
    )

    def _fake_train_debugger(_co, prompt, *_a, **_kw):
        text = "ROOT CAUSE:\nLoop stopped early.\n" if "ROOT CAUSE:" in prompt else "KEY STRATEGY:\nTested changes.\n"
        return AgentRunResult(text, "", text, 0, 0.1, {"usd": 0.05})

    monkeypatch.setattr(mod, "run_readonly_agent", _fake_train_debugger)

    res = mod.AheAnalyze().analyze(ctx.checkout, ctx)
    overview = (ctx.run_dir / "analyze/analysis/overview.md").read_text()
    history = json.loads((ctx.run_dir / "analyze/analysis/history_analysis.json").read_text())

    assert res.summary["history_source"] == "rollouts"
    assert "secret-gate-task-alpha" not in overview
    assert "secret-gate-task-beta" not in overview
    assert "0.263" not in overview
    assert "train-stable-pass" in overview
    assert "train-flip" in overview
    assert "train-stable-fail" in overview
    assert "ROOT CAUSE: Loop stopped early." in overview
    assert "KEY STRATEGY: Tested changes." in overview
    assert history["best_ever"]["genid"] == "0"
    assert history["best_ever"]["rollout_genid"] == "1"
    assert history["best_ever"]["passed"] == 2
    assert history["stability"]["possibly_unstable"] == ["train-flip"]
    assert history["stability"]["stable_pass"] == ["train-stable-pass"]
    assert history["stability"]["stable_fail"] == ["train-stable-fail"]

    # Also verify history_source='auto' picks 'rollouts' when splits.json defines gate tasks
    (ctx.checkout / "evaluator").mkdir(parents=True, exist_ok=True)
    (ctx.checkout / "evaluator/splits.json").write_text(
        json.dumps(
            {"version": 2, "tasks": {"train": ["train-stable-pass"], "gate": ["secret-gate-task-alpha"], "sealed": []}}
        ),
        encoding="utf-8",
    )
    auto_ctx = _base_analyze_ctx(tmp_path, genid="2", parent="1", extra_config={"history_source": "auto"})
    auto_hist = mod._history_analysis(
        auto_ctx, auto_ctx.checkout, [_case("train-stable-pass", "passed", 1.0)], 200, 1.0
    )
    assert auto_hist["source"] == "rollouts"


# ---------------------------------------------------------------------------
# 3. Cross-task LLM overview synthesis (happy path + graceful fallback)
# ---------------------------------------------------------------------------


def test_ahe_overview_synthesis_prepends_clusters_and_falls_back_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load("ahe_analyze_synth", "library/analyze/ahe.py")
    ctx = _base_analyze_ctx(
        tmp_path / "ok",
        genid="1",
        parent="0",
        extra_config={"history_source": "rollouts", "synthesize_overview": True},
    )
    _write_cases(ctx.run_dir, [_case("task-a", "failed", 0.0), _case("task-b", "passed", 1.0)])

    calls: list[str] = []

    def fake_agent(_co, prompt, _ctx, *, job_name, response_file=None, input_files=None, **_kw):
        calls.append(job_name)
        if job_name == "ahe-overview-synthesis":
            assert response_file is None
            assert "synthesis-input.json" in (input_files or {})
            assert "/logs/artifacts/ahe-debugger-response.md" in prompt
            body = "## Cross-Task Root-Cause Clusters\n- Cluster 1: task-a lacks final test run.\n"
            return AgentRunResult(body, "", body, 0, 0.1, {"usd": 0.12})
        body = "ROOT CAUSE:\nForgot verification.\n"
        return AgentRunResult(body, "", body, 0, 0.1, {"usd": 0.05})

    monkeypatch.setattr(mod, "run_readonly_agent", fake_agent)
    res = mod.AheAnalyze().analyze(ctx.checkout, ctx)

    assert "ahe-overview-synthesis" in calls
    assert res.summary["synthesis_ok"] is True
    assert res.summary["synthesis_usd"] == 0.12
    assert "analyze/analysis/synthesis.md" in res.artifacts
    overview = (ctx.run_dir / "analyze/analysis/overview.md").read_text()
    assert overview.index("## Cross-Task Synthesis") < overview.index("## Failures and timeouts")
    assert "Cluster 1: task-a lacks final test run." in overview

    # Failure fallback: synthesis raises AgentCommandError -> must NOT crash analyze
    ctx_fail = _base_analyze_ctx(
        tmp_path / "fallback",
        genid="1",
        parent="0",
        extra_config={"history_source": "rollouts", "synthesize_overview": True},
    )
    _write_cases(ctx_fail.run_dir, [_case("task-a", "failed", 0.0)])

    def fail_on_synth(_co, _prompt, _ctx, *, job_name, **_kw):
        if job_name == "ahe-overview-synthesis":
            raise AgentCommandError("synthesis timeout", output="", returncode=124, usage={"usd": 0.01})
        body = "ROOT CAUSE:\nForgot verification.\n"
        return AgentRunResult(body, "", body, 0, 0.1, {"usd": 0.05})

    monkeypatch.setattr(mod, "run_readonly_agent", fail_on_synth)
    res_fail = mod.AheAnalyze().analyze(ctx_fail.checkout, ctx_fail)
    assert res_fail.summary["synthesis_ok"] is False
    assert "synthesis timeout" in res_fail.summary["synthesis_error"]
    fallback_overview = (ctx_fail.run_dir / "analyze/analysis/overview.md").read_text()
    assert "## Cross-Task Synthesis" not in fallback_overview
    assert "ROOT CAUSE: Forgot verification." in fallback_overview


def test_ahe_overview_synthesis_passes_real_harbor_readonly_agent_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the real run_readonly_agent MiniSWE contract (no mocking of run_readonly_agent)."""
    from library._shared.runners import harbor as harbor_runner

    mod = _load("ahe_analyze_synth_real_harbor", "library/analyze/ahe.py")
    ctx = _base_analyze_ctx(
        tmp_path / "real_harbor",
        genid="1",
        parent="0",
        extra_config={
            "history_source": "rollouts",
            "synthesize_overview": True,
            "debugger": {
                "runner": "harbor",
                "agent": "evolve.integrations.harbor.miniswe_task_file:InstalledMiniSweAgent",
                "model": "openai/gpt-5.4",
                "environment": "docker",
            },
        },
    )
    job = mod.TaskAnalysisJob(
        task_name="task-a",
        mode="debug",
        cases=[_case("task-a", "failed", 0.0)],
        n_pass=0,
        n_fail=1,
        n_timeout=0,
    )
    dbg_results = [mod.DebuggerResult(job, "ROOT CAUSE:\nForgot verification.\n", {"usd": 0.05})]
    history = {
        "source": "rollouts",
        "best_ever": {"genid": "0", "score": 0.5},
        "stability": {"stable_fail": ["task-a"]},
    }
    change_eval = {"status": "skipped", "summary": "genesis"}

    monkeypatch.setattr(harbor_runner, "uv_run", lambda _ws, _bin: (["harbor"], {}))
    monkeypatch.setattr(harbor_runner, "_harbor_process_env", lambda _cfg, env, **_kw: dict(env))
    monkeypatch.setattr(harbor_runner, "_redaction_environment", lambda _cfg: {})
    monkeypatch.setattr(harbor_runner, "_base_command", lambda *_a, **_kw: ["harbor", "run"])

    synth_markdown = (
        "## Cross-Task Root-Cause Clusters\n"
        "- Cluster 1: missing end-to-end verification (`task-a`).\n\n"
        "## Attribution & Regression Assessment\n"
        "- Baseline generation.\n\n"
        "## Top Recommended Harness Actions\n"
        "1. Require verification before submission.\n"
    )

    def fake_run_harbor(_cmd, _checkout, log_path: Path, _env, **_kw):
        output_dir = log_path.parent
        trial_dir = output_dir / "jobs" / "ahe-overview-synthesis" / "task__1"
        collected = trial_dir / "artifacts" / "collected"
        collected.mkdir(parents=True, exist_ok=True)
        (collected / "ahe-debugger-response.md").write_text(synth_markdown, encoding="utf-8")
        (trial_dir / "artifacts" / "manifest.json").write_text(
            json.dumps(
                [
                    {
                        "source": "/logs/artifacts",
                        "destination": "artifacts/collected",
                        "status": "ok",
                    }
                ]
            ),
            encoding="utf-8",
        )
        (trial_dir / "result.json").write_text(
            json.dumps({"trial_name": "task__1", "exception_info": None, "agent_result": {"cost_usd": 0.07}}),
            encoding="utf-8",
        )
        return 0, 1.5

    monkeypatch.setattr(harbor_runner, "_run_harbor", fake_run_harbor)
    assert harbor_runner._uses_miniswe_artifact("evolve.integrations.harbor.miniswe_task_file:InstalledMiniSweAgent")

    text, usage, err = mod._synthesize_overview(ctx.checkout, ctx, dbg_results, history, change_eval)
    assert err is None
    assert text is not None
    assert "Cluster 1: missing end-to-end verification" in text
    assert usage["usd"] == 0.07
    synth_dir = ctx.run_dir / "analyze" / "debugger" / "_overview_synthesis"
    assert (synth_dir / "task" / "inputs" / "synthesis-input.json").is_file()
    rendered_prompt = (synth_dir / "prompt.md").read_text(encoding="utf-8")
    assert "/logs/artifacts/ahe-debugger-response.md" in rendered_prompt
    assert "Write the complete JSON response" not in rendered_prompt


# ---------------------------------------------------------------------------
# 4. Pre-Mutate deterministic Git auto_rollback + rollback-aware attribution
# ---------------------------------------------------------------------------


def test_ahe_auto_rollback_restores_best_baseline_and_reanchors_next_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    analyze_mod = _load("ahe_analyze_rb", "library/analyze/ahe.py")
    mutate_mod = _load("ahe_mutate_rb", "library/mutate/ahe.py")

    workspace = tmp_path / "ws"
    _init_git(workspace)
    (workspace / "evolve.yaml").write_text(
        "experiment:\n  id: ahe_rb\n"
        "surface:\n  include:\n    - target/**\n  exclude: []\n"
        "operators:\n"
        "  mutate:\n"
        "    operator: ahe\n"
        "    timeout_s: 3600\n"
        "    config:\n"
        "      runner: harbor\n"
        "      agent: evolve.integrations.harbor.miniswe_task_file:InstalledMiniSweAgent\n"
        "      model: gpt-test\n"
        "      environment: docker\n"
        "      editable_roots: [target]\n"
        "evaluator:\n  engine: harbor\n  dataset: test\n",
        encoding="utf-8",
    )
    (workspace / "target/src/minisweagent/agents").mkdir(parents=True)
    (workspace / "target/src/minisweagent/config").mkdir(parents=True)
    (workspace / "target/src/minisweagent/agents/default.py").write_text("BASELINE = True\n", encoding="utf-8")
    (workspace / "target/src/minisweagent/config/mini.yaml").write_text(
        "agent:\n  system_template: base\n", encoding="utf-8"
    )
    _commit_tag(workspace, "gen 0", "gen/0")

    # gen/1 broke default.py and added an unwanted extra file
    (workspace / "target/src/minisweagent/agents/default.py").write_text("BROKEN_REGRESSION = True\n", encoding="utf-8")
    (workspace / "target/src/minisweagent/agents/bad_helper.py").write_text("BAD = 1\n", encoding="utf-8")
    _commit_tag(workspace, "gen 1", "gen/1")

    # Archive lineage (gen-1 parent is 0)
    (workspace / "archive.jsonl").write_text(
        json.dumps({"genid": "0", "parent": None, "score": 0.5, "selection_eligible": True})
        + "\n"
        + json.dumps({"genid": "1", "parent": "0", "score": 0.25, "selection_eligible": True})
        + "\n",
        encoding="utf-8",
    )

    # Gen-1 rollout evaluated gen/0: 3/4 passed (t1, t2, t3 pass; t4 fail)
    _write_cases(
        workspace / "runs/gen-1",
        [
            _case("t1", "passed", 1.0),
            _case("t2", "passed", 1.0),
            _case("t3", "passed", 1.0),
            _case("t4", "failed", 0.0),
        ],
    )
    (workspace / "runs/gen-1/mutate").mkdir(parents=True, exist_ok=True)
    (workspace / "runs/gen-1/mutate/change_manifest.json").write_text(
        json.dumps(
            {
                "iteration": "1",
                "changes": [
                    {
                        "id": "chg-1",
                        "description": "risky loop rewrite",
                        "files": ["target/src/minisweagent/agents/default.py"],
                        "predicted_fixes": ["t4"],
                        "risk_tasks": ["t1"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Gen-2 rollout evaluated gen/1: regressed to 1/4 (t1, t2 regressed!)
    gen2_run = workspace / "runs/gen-2"
    _write_cases(
        gen2_run,
        [
            _case("t1", "failed", 0.0),
            _case("t2", "failed", 0.0),
            _case("t3", "passed", 1.0),
            _case("t4", "failed", 0.0),
        ],
    )

    checkout_gen2 = tmp_path / "wt-gen-2"
    _git(workspace, "worktree", "add", "--detach", str(checkout_gen2), "gen/1")

    monkeypatch.setattr(
        analyze_mod,
        "run_readonly_agent",
        lambda *_a, **_kw: AgentRunResult("ROOT CAUSE:\nLoop regression.\n", "", "", 0, 0.1, {"usd": 0.02}),
    )
    analyze_mod.AheAnalyze().analyze(
        checkout_gen2,
        OperatorContext(
            workspace,
            checkout_gen2,
            gen2_run,
            "2",
            "1",
            None,
            1,
            {"history_source": "rollouts", "field_limit": 200, "max_tasks": 10, "max_concurrent": 2},
            random.Random(0),
        ),
    )
    ce2 = json.loads((gen2_run / "analyze/analysis/change_evaluation.json").read_text())
    assert ce2["net_transitions"]["net_delta"] == -2
    assert ce2["has_harmful_change"] is True
    assert ce2["unattributed_regressions"] == ["t2"]

    # Mutate gen-2 with auto_rollback='on_regression':
    # Checkout MUST be deterministically rolled back to gen/0 BEFORE LLM runs!
    def fake_pivot_agent(root: Path, prompt: str, _ctx: OperatorContext):
        assert "# Automatic Rollback Applied" in prompt
        assert "gen/0" in prompt
        assert (root / "target/src/minisweagent/agents/default.py").read_text() == "BASELINE = True\n"
        assert not (root / "target/src/minisweagent/agents/bad_helper.py").exists()
        # Pivot cleanly onto prompt instead of default.py
        (root / "target/src/minisweagent/config/mini.yaml").write_text(
            "agent:\n  system_template: pivoted prompt\n", encoding="utf-8"
        )
        return SimpleNamespace(output="pivoted cleanly", usage={"usd": 0.1})

    monkeypatch.setattr(mutate_mod, "run_agent", fake_pivot_agent)
    mutate_res = mutate_mod.AheMutate().mutate(
        checkout_gen2,
        "unused",
        OperatorContext(
            workspace,
            checkout_gen2,
            gen2_run,
            "2",
            "1",
            None,
            1,
            {"runner": "harbor", "auto_rollback": "on_regression", "manifest_policy": "best_effort"},
            random.Random(0),
        ),
    )
    assert any("auto-rollback: gen/1 -> gen/0" in note for note in mutate_res.notes)
    rollback_meta = json.loads((gen2_run / "mutate/rollback.json").read_text())
    assert rollback_meta["rolled_back"] is True
    assert rollback_meta["from_parent"] == "1"
    assert rollback_meta["to_base"] == "0"
    assert rollback_meta["base_rollout_genid"] == "1"
    assert (checkout_gen2 / "target/src/minisweagent/agents/default.py").read_text() == "BASELINE = True\n"
    assert (
        checkout_gen2 / "target/src/minisweagent/config/mini.yaml"
    ).read_text() == "agent:\n  system_template: pivoted prompt\n"

    # Now Gen-3 evaluates gen/2 (4/4 passed!): change_evaluation MUST compare against gen/0 (3/4, gen-1 rollout), NOT regressed gen/1 (1/4)!
    gen3_run = workspace / "runs/gen-3"
    _write_cases(
        gen3_run,
        [
            _case("t1", "passed", 1.0),
            _case("t2", "passed", 1.0),
            _case("t3", "passed", 1.0),
            _case("t4", "passed", 1.0),
        ],
    )
    analyze_mod.AheAnalyze().analyze(
        checkout_gen2,
        OperatorContext(
            workspace,
            checkout_gen2,
            gen3_run,
            "3",
            "2",
            None,
            1,
            {"history_source": "rollouts", "field_limit": 200, "max_tasks": 10, "max_concurrent": 2},
            random.Random(0),
        ),
    )
    ce3 = json.loads((gen3_run / "analyze/analysis/change_evaluation.json").read_text())
    assert ce3["after_auto_rollback"] is True
    assert ce3["baseline_genid"] == "0"
    assert ce3["baseline_rollout_genid"] == "1"
    # Only t4 flipped relative to gen/0 (t1 and t2 were already passing in gen/0!)
    assert ce3["transitions"] == {
        "t1": "unchanged_pass",
        "t2": "unchanged_pass",
        "t3": "unchanged_pass",
        "t4": "fail_to_pass",
    }
    assert ce3["net_transitions"]["net_delta"] == 1

    # On Gen-3 mutate (improvement, net_delta=+1), auto_rollback MUST NOT trigger
    rb3 = mutate_mod._maybe_auto_rollback(
        checkout_gen2,
        OperatorContext(
            workspace, checkout_gen2, gen3_run, "3", "2", None, 1, {"auto_rollback": "on_regression"}, random.Random(0)
        ),
    )
    assert rb3 is None

    _git(workspace, "worktree", "remove", "--force", str(checkout_gen2))


# ---------------------------------------------------------------------------
# 5. manifest_policy ('best_effort') and stdout <AHE_CHANGE_MANIFEST> fallback
# ---------------------------------------------------------------------------


def test_ahe_mutate_manifest_stdout_fallback_and_best_effort_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mutate_mod = _load("ahe_mutate_manifest", "library/mutate/ahe.py")

    def _setup(subdir: str):
        ws = tmp_path / subdir / "ws"
        co = tmp_path / subdir / "co"
        run_dir = ws / "runs/gen-1"
        _init_git(co)
        (co / "target").mkdir()
        (co / "target/prompt.md").write_text("v0\n")
        (co / "evolve.yaml").write_text(
            "experiment:\n  id: ahe\nsurface:\n  include:\n    - target/**\n  exclude: []\n"
            "operators:\n  mutate: {operator: ahe, timeout_s: 600, config: {runner: harbor}}\n"
            "evaluator:\n  engine: harbor\n  dataset: test\n"
        )
        _commit_tag(co, "gen 0", "gen/0")
        ws.mkdir(parents=True, exist_ok=True)
        return ws, co, run_dir

    # Case A: agent prints <AHE_CHANGE_MANIFEST> in stdout instead of writing control file
    ws_a, co_a, run_a = _setup("stdout")
    manifest_payload = {"iteration": "1", "changes": [{"id": "chg-1", "description": "improved prompt"}]}
    monkeypatch.setattr(
        mutate_mod,
        "run_agent",
        lambda root, _p, _c: (
            (root / "target/prompt.md").write_text("v1\n"),
            SimpleNamespace(
                output=f"Done.\n<AHE_CHANGE_MANIFEST>\n{json.dumps(manifest_payload)}\n</AHE_CHANGE_MANIFEST>\n",
                usage={"usd": 0.05},
            ),
        )[1],
    )
    res_a = mutate_mod.AheMutate().mutate(
        co_a,
        "unused",
        OperatorContext(ws_a, co_a, run_a, "1", "0", None, 1, {"runner": "harbor"}, random.Random(0)),
    )
    assert res_a.changed == ["target/prompt.md"]
    assert "change-manifest: parsed" in res_a.notes
    assert "change-manifest-source: stdout" in res_a.notes
    assert json.loads((run_a / "mutate/change_manifest.json").read_text()) == manifest_payload

    # Case B: manifest completely missing + manifest_policy='best_effort' -> preserves valid patch!
    ws_b, co_b, run_b = _setup("best-effort")
    monkeypatch.setattr(
        mutate_mod,
        "run_agent",
        lambda root, _p, _c: (
            (root / "target/prompt.md").write_text("v2\n"),
            SimpleNamespace(output="Edited prompt without manifest.", usage={"usd": 0.05}),
        )[1],
    )
    res_b = mutate_mod.AheMutate().mutate(
        co_b,
        "unused",
        OperatorContext(
            ws_b,
            co_b,
            run_b,
            "1",
            "0",
            None,
            1,
            {"runner": "harbor", "manifest_policy": "best_effort"},
            random.Random(0),
        ),
    )
    assert res_b.changed == ["target/prompt.md"]
    assert "change-manifest: missing (best_effort)" in res_b.notes
    assert (run_b / "mutate/manifest-error.txt").is_file()
    assert not (run_b / "mutate/change_manifest.json").exists()


# ---------------------------------------------------------------------------
# 6. Optional n_attempts passthrough in HarborRollout
# ---------------------------------------------------------------------------


def test_harbor_rollout_passes_optional_n_attempts_to_harbor_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import library._shared.harbor.rollout as rollout_mod

    # Schema accepts optional n_attempts without injecting it when omitted
    normalized_omitted = validate_operator_config(resolve_operator("rollout", "harbor"), {"budget_tasks": 2})
    assert "n_attempts" not in normalized_omitted
    normalized_set = validate_operator_config(
        resolve_operator("rollout", "harbor"), {"budget_tasks": 2, "n_attempts": 3}
    )
    assert normalized_set["n_attempts"] == 3

    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    for name in ("t1", "t2"):
        (tasks_dir / name).mkdir()
        (tasks_dir / name / "task.toml").write_text('version = "1.0"\n')
    checkout = tmp_path / "co"
    (checkout / "evaluator").mkdir(parents=True)
    (checkout / "target").mkdir()
    (checkout / "evaluator/eval.env").write_text(
        f"EVOLVE_HARBOR_TASKS={tasks_dir}\nEVOLVE_HARBOR_AGENT=fake.agent:Agent\n"
    )
    manifest = build_manifest(
        str(tasks_dir),
        {"counts": {"train": 2, "gate": 0, "sealed": 0}, "seed": 0},
        base_dir=tmp_path,
        sampling="static",
        gate_limit=0,
    )
    (checkout / "evaluator/splits.json").write_text(json.dumps(manifest))

    captured_cmd: list[str] = []
    monkeypatch.setattr(rollout_mod, "uv_run", lambda _ws, _b: (["harbor"], {}))
    monkeypatch.setattr(rollout_mod, "resolve_mounts", lambda *_a, **_kw: [])
    monkeypatch.setattr(rollout_mod, "write_mount_plan", lambda *_a, **_kw: None)
    monkeypatch.setattr(rollout_mod, "write_compose_plan", lambda *_a, **_kw: [])
    monkeypatch.setattr(rollout_mod, "candidate_runtime_config", lambda *_a, **_kw: None)

    def spy_run(cmd, _co, log, _env, **_kw):
        captured_cmd.extend(cmd)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("ok\n")
        return 0

    monkeypatch.setattr(rollout_mod, "_run_harbor", spy_run)
    monkeypatch.setattr(
        rollout_mod,
        "collect_cases",
        lambda *_a, **_kw: [_case("t1", "passed", 1.0), _case("t2", "failed", 0.0)],
    )

    workspace = tmp_path / "ws"
    workspace.mkdir()
    rollout_mod.HarborRollout().rollout(
        checkout,
        OperatorContext(
            workspace,
            checkout,
            workspace / "runs/gen-1",
            "1",
            "0",
            None,
            1,
            {"budget_tasks": 2, "n_attempts": 3, "n_concurrent": 4},
            random.Random(0),
        ),
    )
    idx = captured_cmd.index("--n-attempts")
    assert captured_cmd[idx + 1] == "3"
    assert captured_cmd[captured_cmd.index("-n") + 1] == "4"
    assert captured_cmd[captured_cmd.index("--n-tasks") + 1] == "2"
